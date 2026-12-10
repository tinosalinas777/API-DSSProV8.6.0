#!/usr/bin/env python3
"""
dss-collector: consulta DSS Pro y envía el estado a Zabbix (trapper, sin binarios externos).

Cada ciclo:  login DSS -> /tree/devices -> normaliza -> envía a Zabbix.
  * Equipos con host propio en Zabbix (campo Asset tag = código DSS): sus datos van a ESE host
    (plantilla "DSS Device").
  * Equipos sin host propio: van al host "DSS Pro" (plantilla "DSS Pro Collector").
Si DSS falla, NO se marcan equipos como caídos: solo dss.collector.up = 0.
"""
import base64, hashlib, json, logging, os, re, signal, socket, struct, sys, time, uuid
import requests, urllib3

def env(name, default=None, required=False):
    v = os.getenv(name, default)
    if required and not v:
        sys.exit(f"Falta la variable de entorno {name}")
    return v

DSS_URL    = env("DSS_URL", required=True).rstrip("/")
DSS_USER   = env("DSS_USER", required=True)
DSS_PASS   = env("DSS_PASS", required=True)
DSS_REALM  = env("DSS_REALM", "")            # solo si el servidor no lo envía
VERIFY_TLS = env("DSS_VERIFY_TLS", "false").lower() == "true"
ZBX_SERVER = env("ZBX_SERVER", "zabbix-server")
ZBX_PORT   = int(env("ZBX_PORT", "10051"))
ZBX_HOST   = env("ZBX_HOST", "DSS Pro")      # host de Zabbix que recibe los datos
INTERVAL   = int(env("INTERVAL", "60"))
TIMEOUT    = int(env("TIMEOUT", "15"))
OK_FILE    = "/tmp/dss_last_ok"
STATE_FILE = env("STATE_FILE", "/data/state.json")
SNAPSHOT_FILE = env("SNAPSHOT_FILE", "/data/snapshot.json")   # lo lee report.py
GROUPS_FILE = env("GROUPS_FILE", "/config/groups.yaml")        # equipos lógicos (opcional)
ORGS_FILE = env("ORGS_FILE", "/config/orgs.yaml")              # nombres de las organizaciones (código -> nombre)
SESSIONS_FILE = env("SESSIONS_FILE", "/data/sessions.json")     # encendidos/apagados de unidades intermitentes (UMSAT)
INTER_OFF_CONFIRM = int(env("INTER_OFF_CONFIRM", "3"))          # muestras offline seguidas para dar por apagada la unidad
STREAM_FILE = env("STREAM_FILE", "/data/streams.json")         # última transmisión de las fuentes bajo demanda
ZBX_API_URL   = env("ZBX_API_URL", "")           # para saber qué host de Zabbix corresponde a cada equipo
ZBX_API_TOKEN = env("ZBX_API_TOKEN", "")
MAP_REFRESH   = int(env("MAP_REFRESH", "300"))   # segundos entre lecturas del vínculo

if not VERIFY_TLS:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

logging.basicConfig(level=env("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("dss-collector")


# ----------------------------- DSS -----------------------------
def md5(s): return hashlib.md5(s.encode()).hexdigest()

def rsa_b64(server_pub_b64, text):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_der_public_key(base64.b64decode(server_pub_b64))
    return base64.b64encode(key.encrypt(text.encode(), padding.PKCS1v15())).decode()

def local_mac():
    m = f"{uuid.getnode():012X}"
    return ":".join(m[i:i + 2] for i in range(0, 12, 2))

class DSS:
    def __init__(self):
        self._new_session()

    def _new_session(self):
        # Sesión limpia en cada login: sin cookies ni X-Subject-Token del ciclo anterior
        # (si quedan, DSS responde 200 sin randomKey y el login falla).
        self.http = requests.Session()
        self.http.verify = VERIFY_TLS
        self.http.headers.clear()
        self.http.headers.update({
            "Connection": "keep-alive", "Accept-Language": "es",
            "Time-Zone": "America/Buenos_Aires",
            "Content-Type": "application/json;charset=UTF-8"})

    def login(self):
        self._new_session()
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        url = f"{DSS_URL}/admin/API/accounts/authorize"
        r = self.http.post(url, json={"userName": DSS_USER, "ipAddress": "",
                                      "clientType": "WINPC_V2"}, timeout=TIMEOUT)
        ch = r.json()
        if "randomKey" not in ch:
            raise RuntimeError(f"DSS no devolvió randomKey (HTTP {r.status_code}): {r.text[:150]}")
        realm = ch.get("realm") or DSS_REALM
        t3 = md5(md5(DSS_USER + md5(DSS_PASS)))
        sig = md5(md5(f"{DSS_USER}:{realm}:{t3}") + ":" + ch["randomKey"])
        priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        my_pub = base64.b64encode(priv.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
        body = {
            "mac": local_mac(), "signature": sig, "clientType": "WINPC_V2",
            "userName": DSS_USER, "randomKey": ch["randomKey"],
            "secretKey": rsa_b64(ch["publickey"], os.urandom(16).hex()),
            "publicKey": my_pub, "encryptType": ch.get("encryptType", "MD5"),
            "ipAddress": "", "secretVector": rsa_b64(ch["publickey"], os.urandom(8).hex()),
            "userType": "0"}
        r2 = self.http.post(url, json=body, timeout=TIMEOUT)
        if r2.status_code != 200 or not r2.json().get("token"):
            raise RuntimeError(f"Login DSS falló (HTTP {r2.status_code})")
        self.http.headers["X-Subject-Token"] = r2.json()["token"]

    def devices(self):
        r = self.http.post(f"{DSS_URL}/admin/API/tree/devices", json={}, timeout=TIMEOUT)
        d = r.json()
        if str(d.get("code")) != "1000":
            raise RuntimeError(f"/tree/devices respondió code={d.get('code')} {d.get('desc')}")
        return d["data"]["devices"]


# ------------------------- árbol de organizaciones -------------------------
ORG_REFRESH = int(env("ORG_REFRESH", "300"))      # segundos entre lecturas del árbol de organizaciones
_orgs = {"ts": 0.0, "data": []}

def org_tree(dss):
    """Árbol de organizaciones de DSS (GET /admin/API/tree/deviceOrg): [{code, parent, name}], con las vacías incluidas.
    Se cachea ORG_REFRESH segundos; si falla se usa el último conocido (el árbol no es crítico para el monitoreo)."""
    if time.time() - _orgs["ts"] < ORG_REFRESH:
        return _orgs["data"]
    try:
        r = dss.http.get(f"{DSS_URL}/admin/API/tree/deviceOrg", timeout=TIMEOUT)
        d = r.json()
        if str(d.get("code")) != "1000":
            raise RuntimeError(f"code={d.get('code')} {d.get('desc')}")
        out = [{"code": x["code"], "parent": x.get("parentCode") or "", "name": x.get("name") or x["code"]}
               for x in (d.get("data") or {}).get("departments") or [] if x.get("code")]
        _orgs.update(ts=time.time(), data=out)
        log.info("árbol de organizaciones leído: %d organizaciones", len(out))
    except Exception as e:
        log.error("no se pudo leer el árbol de organizaciones (%s); se usa el anterior / orgs.yaml", e)
        _orgs["ts"] = time.time() - ORG_REFRESH + 30          # reintenta en 30 s
    return _orgs["data"]


# ------------------------- normalización -------------------------
REC_RE = re.compile(r"(NVR|XVR|DVR|NVD)", re.I)

def safe(s):  # parámetro de clave Zabbix: sin '$' ni caracteres raros
    return re.sub(r"[^A-Za-z0-9_.\-]", "_", str(s))

# Tipo "fino" para contar (no cambia 'kind', que decide cómo se monitorea en Zabbix).
TYPE_ORDER = ["camera", "dome", "nvr", "xvr", "nvd", "other"]
TYPE_ES = {"camera": "Cámara", "dome": "Domo", "nvr": "NVR", "xvr": "XVR / DVR", "nvd": "NVD", "other": "Otro"}
DOME_RE  = re.compile(env("DOME_MODEL_RE", r"(?:^|[-_ ])SD\d|DS-2D[EF]|SNC-ER|AXIS\s*(?:P55|P56|Q60)|PTZ|DOME|DOMO"), re.I)
OTHER_RE = re.compile(env("OTHER_MODEL_RE", r"ITVDesk|MediaMTX|Bridge"), re.I)
NVR_RE   = re.compile(r"NVR|DS-[79]\d{3}N", re.I)
XVR_RE   = re.compile(r"XVR|DVR", re.I)
NVD_RE   = re.compile(r"NVD", re.I)

def dev_type(kind, model, name):
    """camera | dome | nvr | xvr | nvd | other. Se ajusta con DOME_MODEL_RE / OTHER_MODEL_RE en el .env."""
    model, name = model or "", name or ""
    if kind == "decoder" or NVD_RE.search(model):
        return "nvd"
    if kind == "recorder":
        return "nvr" if NVR_RE.search(model) else "xvr" if XVR_RE.search(model) else "other"
    if NVR_RE.search(model):
        return "nvr"
    if OTHER_RE.search(model):
        return "other"
    return "dome" if DOME_RE.search(model) or DOME_RE.search(name) else "camera"

def normalize(dev):
    vch = [c for u in dev.get("units") or [] if u.get("unitType") == "1"
           for c in (u.get("channels") or [])]
    model = dev.get("deviceModelStr") or ""
    if dev.get("category") == "45":
        kind = "decoder"
    elif REC_RE.search(model) or NVR_RE.search(model) or XVR_RE.search(model) or \
            (dev.get("type") in ("1", "6") and len(vch) > 1):
        kind = "recorder"
    else:
        kind = "camera"
    ip, sn = dev.get("deviceIp") or "", dev.get("sn") or ""
    return {
        "code": dev["code"], "name": dev.get("name") or dev["code"],
        "kind": kind, "type": dev_type(kind, dev.get("deviceModelStr"), dev.get("name")), "ident": "ip" if ip else ("sn" if sn else "virtual"),
        "ip": ip, "sn": sn, "model": dev.get("deviceModelStr") or "",
        "org": dev.get("orgCode") or "",
        "online": 1 if dev.get("status") == "1" else 0,
        "reason": int(dev.get("offlineReason") or 0),
        "channels": [{"code": c["channelCode"], "name": c.get("channelName") or "",
                      "online": 1 if c.get("status") == "1" else 0} for c in vch],
    }

# ------------------- vínculo código DSS -> host de Zabbix -------------------
_map = {"ts": 0.0, "data": {}}

def host_map():
    """{código DSS: nombre técnico del host} según el Asset tag del inventario de Zabbix."""
    if not (ZBX_API_URL and ZBX_API_TOKEN):
        return {}
    if time.time() - _map["ts"] < MAP_REFRESH:
        return _map["data"]
    try:
        r = requests.post(ZBX_API_URL, timeout=30,
                          headers={"Content-Type": "application/json-rpc",
                                   "Authorization": f"Bearer {ZBX_API_TOKEN}"},
                          json={"jsonrpc": "2.0", "id": 1, "method": "host.get",
                                "params": {"output": ["host"], "selectInventory": ["asset_tag"],
                                           "filter": {"flags": "0", "status": "0"}}})
        d = r.json()
        if "error" in d:
            raise RuntimeError(d["error"].get("data") or d["error"])
        m = {}
        for h in d["result"]:
            inv = h.get("inventory")
            tag = (inv.get("asset_tag") or "").strip() if isinstance(inv, dict) else ""
            if tag:
                if tag in m:
                    log.warning("Asset tag %s repetido en '%s' y '%s'", tag, m[tag], h["host"])
                m[tag] = h["host"]
        _map.update(ts=time.time(), data=m)
        log.info("vínculo DSS -> Zabbix actualizado: %d hosts", len(m))
    except Exception as e:
        log.error("no se pudo leer los hosts de Zabbix (%s); se usa el vínculo anterior", e)
        _map["ts"] = time.time() - MAP_REFRESH + 30      # reintenta en 30 s
    return _map["data"]


# ------------------- equipos lógicos (varios equipos de DSS = un servidor) -------------------
def load_groups():
    """Lee config/groups.yaml. Cada grupo junta equipos de DSS que son en realidad un mismo servidor o PC
    (misma IP, distintos puertos) y los presenta como un grabador con sus canales."""
    if not os.path.exists(GROUPS_FILE):
        return []
    try:
        import yaml
        data = yaml.safe_load(open(GROUPS_FILE, encoding="utf-8")) or {}
        out = []
        for g in data.get("groups") or []:
            gid = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(g["id"]))
            out.append({"id": gid, "name": str(g.get("name") or gid), "ip": str(g.get("ip") or ""),
                        "kind": g.get("kind", "recorder"), "members": [str(m) for m in g.get("members") or []],
                        "match_ip": bool(g.get("match_ip", False)),
                        "channels": g.get("channels", "normal"),      # normal | on_demand | none
                        "status": g.get("status", "any")})            # any | all | ignore
        return out
    except Exception as e:
        log.error("no se pudo leer %s (%s): se ignoran los grupos", GROUPS_FILE, e)
        return []


def apply_groups(devs, groups):
    by_code = {d["code"]: d for d in devs}
    used, extra = set(), []
    for g in groups:
        ms = [by_code[c] for c in g["members"] if c in by_code]
        if g["match_ip"] and g["ip"]:
            ms += [d for d in devs if d["ip"] == g["ip"] and all(d is not m for m in ms)]
        missing = [c for c in g["members"] if c not in by_code]
        if missing:
            log.warning("grupo '%s': equipos de DSS no encontrados: %s", g["id"], ", ".join(missing))
        if not ms:
            continue
        for m in ms:
            m["type"] = "other"                  # servicios de un servidor/PC agrupado: no son cámaras ni grabadores
        od = g["channels"] == "on_demand"
        chans = [] if g["channels"] == "none" else [        # none: solo importa si el servidor está activo, sin canales
                 {"code": c["code"], "name": f"{m['name']} / {c['name']}" if len(ms) > 1 else c["name"],
                  "online": c["online"], "on_demand": od} for m in ms for c in m["channels"]]
        flags = [m["online"] == 1 for m in ms]
        online = {"any": any(flags), "all": all(flags), "ignore": True}.get(g["status"], any(flags))
        extra.append({"code": "G-" + g["id"], "name": g["name"], "kind": g["kind"], "type": "other",
                      "ident": "ip" if g["ip"] else "virtual", "ip": g["ip"], "sn": "",
                      "model": f"Grupo de {len(ms)} servicios DSS", "org": ms[0]["org"],
                      "online": 1 if online else 0,
                      "reason": 0 if online else max((m["reason"] for m in ms), default=0),
                      "channels": chans, "members": [m["code"] for m in ms]})
        used |= {m["code"] for m in ms}
    return [d for d in devs if d["code"] not in used] + extra


def load_org_names():
    """config/orgs.yaml -> {orgCode: nombre}. La jerarquía sale de los códigos (cada nivel agrega 3 dígitos);
    DSS no entrega los nombres en /tree/devices, por eso se declaran acá. Sin nombre se muestra el código."""
    if not os.path.exists(ORGS_FILE):
        return {}
    try:
        import yaml
        data = yaml.safe_load(open(ORGS_FILE, encoding="utf-8")) or {}
        return {str(k): str(v) for k, v in (data.get("orgs") or {}).items()}
    except Exception as e:
        log.error("no se pudo leer %s (%s): los nombres de organización se muestran como código", ORGS_FILE, e)
        return {}


def load_intermittent():
    """Unidades que se encienden solo a veces (p. ej. unidad satelital con XVR): config/groups.yaml, sección 'intermittent'."""
    if not os.path.exists(GROUPS_FILE):
        return []
    try:
        import yaml
        data = yaml.safe_load(open(GROUPS_FILE, encoding="utf-8")) or {}
        out = []
        for u in data.get("intermittent") or []:
            out.append({"id": str(u["id"]), "name": str(u.get("name") or u["id"]),
                        "match_name": re.compile(u["match_name"], re.I) if u.get("match_name") else None,
                        "members": {str(m) for m in u.get("members") or []},
                        "orgs": {str(o).strip().lower() for o in u.get("match_org") or []}})
        return out
    except Exception as e:
        log.error("no se pudo leer la sección 'intermittent' de %s (%s): se ignora", GROUPS_FILE, e)
        return []


def org_ancestors(orgs, names=None):
    """Devuelve f(orgCode) -> {códigos y nombres (en minúsculas) de esa organización y de todas las que la contienen}.
    Sirve para decir 'todo lo que está dentro de DOTE' (incluye sus sub-organizaciones)."""
    info = {o["code"]: o for o in orgs}
    names, cache = names or {}, {}

    def anc(code):
        if code not in cache:
            keys, cur, seen = set(), code, set()
            while cur and cur not in seen:
                seen.add(cur)
                keys.add(cur.lower())
                nm = (info.get(cur) or {}).get("name") or names.get(cur)
                if nm:
                    keys.add(nm.strip().lower())
                cur = info[cur]["parent"] if cur in info else (cur[:-3] if len(cur) > 3 else "")
            cache[code] = keys
        return cache[code]
    return anc


_warned_orgs = set()

def warn_unmatched_orgs(units, orgs):
    """Avisa (una vez) si un 'match_org' del config no coincide con ninguna organización de DSS (error de tipeo)."""
    if not orgs:
        return
    known = {o["code"].lower() for o in orgs} | {o["name"].strip().lower() for o in orgs}
    for u in units:
        for o in sorted(u["orgs"] - known - _warned_orgs):
            _warned_orgs.add(o)
            log.warning("unidad intermitente '%s': match_org '%s' no coincide con ninguna organización de DSS "
                        "(usá el nombre o el código tal como aparece en el árbol)", u["name"], o)


def mark_intermittent(devs, units, anc=None):
    """Marca los equipos que pertenecen a una unidad intermitente (d['inter_unit'] = nombre de la unidad):
    por código de DSS, por nombre (regex) o por organización (incluye sus sub-organizaciones)."""
    for d in devs:
        for u in units:
            if (d["code"] in u["members"] or (u["match_name"] and u["match_name"].search(d["name"]))
                    or (u["orgs"] and anc and d.get("org") and u["orgs"] & anc(d["org"]))):
                d["inter_unit"] = u["name"]
                break
    return devs


def update_sessions(devs):
    """Registra cuándo se enciende (empieza a transmitir) y cuándo se apaga cada equipo de una unidad intermitente.
    Encendida = online en DSS. Se da por apagada tras INTER_OFF_CONFIRM muestras offline seguidas y la hora de
    apagado es la de la última muestra online. Precisión: ~1 minuto (el ciclo del colector)."""
    mine = [d for d in devs if d.get("inter_unit")]
    if not mine:
        return
    try:
        st = json.load(open(SESSIONS_FILE, encoding="utf-8"))
    except Exception:
        st = {}
    now = int(time.time())
    for d in mine:
        e = st.setdefault(d["code"], {"first": now, "sessions": [], "off_n": 0, "last_on": 0})
        e["name"], e["unit"] = d["name"], d["inter_unit"]
        ses = e["sessions"]
        is_open = bool(ses and ses[-1][1] is None)
        if d["online"] == 1:
            e["off_n"], e["last_on"] = 0, now
            if not is_open:
                ses.append([now, None])
        elif is_open:
            e["off_n"] += 1
            if e["off_n"] >= INTER_OFF_CONFIRM:
                ses[-1][1] = e["last_on"] or now
                e["off_n"] = 0
        cut = now - 90 * 86400
        e["sessions"] = ses = [x for x in ses if x[1] is None or x[1] >= cut]
        is_open = bool(ses and ses[-1][1] is None)
        d["inter"] = {"unit": d["inter_unit"], "live": 1 if is_open else 0, "tracking_since": e["first"],
                      "sessions": [x for x in ses if x[1] is None or x[1] >= now - 14 * 86400]}
    try:
        tmp = SESSIONS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        os.replace(tmp, SESSIONS_FILE)
    except OSError as ex:
        log.error("no se pudo guardar el registro de encendidos: %s", ex)


def update_streams(devs):
    """Para las fuentes bajo demanda (p. ej. RTMP): calcula hace cuántos minutos no transmiten."""
    od = [(d, c) for d in devs for c in d["channels"] if c.get("on_demand")]
    if not od:
        return
    try:
        st = json.load(open(STREAM_FILE, encoding="utf-8"))
    except Exception:
        st = {}
    now = time.time()
    for d, c in od:
        e = st.setdefault(c["code"], {"seen": now, "live": None})
        if c["online"]:
            e["live"] = now
        ref = e["live"] or e["seen"]          # nunca vista en transmisión: se cuenta desde que la vimos por primera vez
        c["idle_min"] = 0 if c["online"] else int((now - ref) // 60)
        c["last_live"] = int(e["live"]) if e["live"] else 0
    keep = {c["code"] for _, c in od}
    st = {k: v for k, v in st.items() if k in keep}
    try:
        tmp = STREAM_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        os.replace(tmp, STREAM_FILE)
    except OSError as e:
        log.error("no se pudo guardar el estado de las transmisiones: %s", e)


def device_stats(raw):
    """Conteo REAL de DSS (todos los equipos que devuelve, sin agrupar ni descartar) por tipo.
    'standby' = apagados de unidades intermitentes (UMSAT): están offline pero no es una falla."""
    st = {t: {"total": 0, "online": 0, "offline": 0, "standby": 0} for t in TYPE_ORDER}
    for d in raw:
        e = st[d.get("type", "other")]
        e["total"] += 1
        if d["online"] == 1:
            e["online"] += 1
        elif d.get("inter_unit"):
            e["standby"] += 1
        else:
            e["offline"] += 1
    tot = {k: sum(e[k] for e in st.values()) for k in ("total", "online", "offline", "standby")}
    return st, tot


def stats_items(st, tot):
    out = []
    add = lambda k, v: out.append({"host": ZBX_HOST, "key": k, "value": str(v)})
    for k, v in tot.items():
        add(f"dss.stats.{k}", v)
    for t, e in st.items():
        for k, v in e.items():
            add(f"dss.stats.{k}[{t}]", v)
    return out


def panel_items(raw):
    """Estado de TODOS los equipos reales de DSS para el panel de Grafana (sin triggers).
    0 = offline, 1 = online, 2 = apagado por diseño (unidad intermitente)."""
    out, disc = [], []
    for d in raw:
        k = safe(d["code"])
        estado = 1 if d["online"] == 1 else 2 if d.get("inter_unit") else 0
        disc.append({"{#CODE}": k, "{#NAME}": d["name"]})
        out.append({"host": ZBX_HOST, "key": f"dss.panel.status[{k}]", "value": str(estado)})
    out.append({"host": ZBX_HOST, "key": "dss.panel.discovery", "value": json.dumps(disc)})
    return out


def build_items(devs, mp):
    out = []
    add = lambda h, k, v: out.append({"host": h, "key": k, "value": str(v)})
    disc, ch_disc = [], []
    for d in devs:
        if d.get("inter_unit"):                       # unidad intermitente: sin alertas, solo registro de encendidos para el informe
            continue
        target, k = mp.get(d["code"]), safe(d["code"])
        normal = [c for c in d["channels"] if not c.get("on_demand")]
        streams = [c for c in d["channels"] if c.get("on_demand")]
        ch_on = sum(c["online"] for c in normal)
        has_ch = d["kind"] in ("recorder", "decoder")
        if target:                                    # host propio: plantilla "DSS Device"
            add(target, "dss.status", d["online"])
            add(target, "dss.offline_reason", d["reason"])
            add(target, "dss.ch_total", len(normal))
            add(target, "dss.ch_online", ch_on)
            if has_ch:
                add(target, "dss.channels.discovery", json.dumps(
                    [{"{#CHCODE}": safe(c["code"]), "{#CHNAME}": c["name"]} for c in normal]))
                if d["online"]:                       # grabador offline: no se actualizan canales
                    for c in normal:
                        add(target, f"dss.channel.status[{safe(c['code'])}]", c["online"])
                if streams:                           # fuentes bajo demanda: sin alerta de caída, solo "sin transmitir hace N min"
                    add(target, "dss.streams.discovery", json.dumps(
                        [{"{#CHCODE}": safe(c["code"]), "{#CHNAME}": c["name"]} for c in streams]))
                    for c in streams:
                        add(target, f"dss.stream.status[{safe(c['code'])}]", c["online"])
                        add(target, f"dss.stream.idle_min[{safe(c['code'])}]", c.get("idle_min", 0))
            continue
        d = {**d, "channels": normal}                 # sin host propio: las transmisiones solo van al informe
        ch_on = sum(c["online"] for c in normal)
        # sin host propio: se monitorea desde "DSS Pro"
        add(ZBX_HOST, f"dss.device.status[{k}]", d["online"])
        add(ZBX_HOST, f"dss.device.offline_reason[{k}]", d["reason"])
        add(ZBX_HOST, f"dss.device.ch_total[{k}]", len(d["channels"]))
        add(ZBX_HOST, f"dss.device.ch_online[{k}]", ch_on)
        disc.append({"{#CODE}": k, "{#NAME}": d["name"], "{#KIND}": d["kind"],
                     "{#IDENT}": d["ident"], "{#IP}": d["ip"], "{#SN}": d["sn"],
                     "{#MODEL}": d["model"], "{#ORG}": d["org"]})
        if has_ch and d["online"]:
            for c in d["channels"]:
                ck = safe(c["code"])
                add(ZBX_HOST, f"dss.channel.status[{ck}]", c["online"])
                ch_disc.append({"{#CHCODE}": ck, "{#CHNAME}": c["name"],
                                "{#CODE}": k, "{#DEVNAME}": d["name"]})
    add(ZBX_HOST, "dss.devices.discovery", json.dumps(disc))
    add(ZBX_HOST, "dss.channels.discovery", json.dumps(ch_disc))
    return out


# ----------------------------- Zabbix -----------------------------
def _recv(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise RuntimeError("Zabbix cerró la conexión")
        buf += chunk
    return buf

def zbx_send(items):
    failed = 0
    for i in range(0, len(items), 200):
        payload = json.dumps({"request": "sender data", "data": items[i:i + 200]}).encode()
        with socket.create_connection((ZBX_SERVER, ZBX_PORT), timeout=10) as s:
            s.sendall(b"ZBXD\x01" + struct.pack("<Q", len(payload)) + payload)
            hdr = _recv(s, 13)
            resp = json.loads(_recv(s, struct.unpack("<Q", hdr[5:13])[0]))
        m = re.search(r"failed: (\d+)", resp.get("info", ""))
        failed += int(m.group(1)) if m else 0
    return failed


# ------------------- cambios de identidad (nombre / IP / serie) -------------------
def snapshot(devs):
    return {d["code"]: {"name": d["name"], "ip": d["ip"], "sn": d["sn"]} for d in devs}

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None
    except Exception as e:
        log.error("estado ilegible (%s): se rehace la línea base", e)
        return None

def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)

def detect_changes(prev, devs):
    """Lista de {code, kind (new|chg|gone), msg}."""
    cur, out = snapshot(devs), []
    show = lambda v: v or "-"
    for code, c in cur.items():
        p = prev.get(code)
        if p is None:
            out.append({"code": code, "kind": "new", "msg":
                        f"NUEVO en DSS: '{c['name']}' (IP {show(c['ip'])}, serie {show(c['sn'])}, cod {code})"})
            continue
        if p["name"] != c["name"]:
            out.append({"code": code, "kind": "chg", "msg":
                        f"NOMBRE cambio: '{p['name']}' -> '{c['name']}' (IP {show(c['ip'])}, cod {code})"})
        if p["ip"] != c["ip"]:
            out.append({"code": code, "kind": "chg", "msg":
                        f"IP cambio en '{c['name']}': {show(p['ip'])} -> {show(c['ip'])} (cod {code})"})
        if p["sn"] != c["sn"]:
            out.append({"code": code, "kind": "chg", "msg":
                        f"SERIE/MAC cambio en '{c['name']}': {show(p['sn'])} -> {show(c['sn'])} (cod {code})"})
    for code, p in prev.items():
        if code not in cur:
            out.append({"code": code, "kind": "gone", "msg":
                        f"ELIMINADO de DSS: '{p['name']}' (IP {show(p['ip'])}, serie {show(p['sn'])}, cod {code})"})
    return out

def check_changes(devs, mp):
    """Avisa al host del equipo (dss.change) o, si no tiene host propio, a DSS Pro (dss.change.event).
    Cada aviso se da por entregado SOLO si Zabbix lo aceptó; si no, se reintenta el próximo ciclo."""
    if not devs:                       # lista vacía = algo raro: no comparar
        return
    prev = load_state()
    if prev is None:
        save_state(snapshot(devs))
        log.info("línea base de identidad guardada (%d equipos); desde ahora se avisan cambios", len(devs))
        return
    changes = detect_changes(prev, devs)
    if not changes:
        return
    cur = snapshot(devs)
    log.warning("%d cambios de identidad detectados en DSS", len(changes))
    by_host, general = {}, []
    for c in changes:
        host = mp.get(c["code"]) if c["kind"] != "new" else None
        (by_host.setdefault(host, []) if host else general).append(c)
    def commit(cs):
        for c in cs:
            if c["code"] in cur:
                prev[c["code"]] = cur[c["code"]]
            else:
                prev.pop(c["code"], None)
        save_state(prev)
    for host, cs in by_host.items():
        msg = " | ".join(c["msg"] for c in cs)[:3000]
        if zbx_send([{"host": host, "key": "dss.change", "value": msg}]) == 0:
            commit(cs)
        else:                          # el host no tiene la plantilla DSS Device: aviso general
            log.warning("host '%s' rechazó dss.change (¿falta la plantilla DSS Device?)", host)
            general.extend({**c, "msg": f"[host {host}] {c['msg']}"} for c in cs)
    if general:
        msg = " | ".join(c["msg"] for c in general[:30])
        if len(general) > 30:
            msg += f" | ... y {len(general) - 30} cambios mas"
        if zbx_send([{"host": ZBX_HOST, "key": "dss.change.event", "value": msg[:3000]}]) == 0:
            commit(general)
        else:
            log.error("Zabbix rechazó el aviso general de cambios (¿falta actualizar la plantilla?); se reintenta")

def write_snapshot(devs, mp, raw=None, stats=None, totals=None, orgs=None):
    """Estado actual completo para el generador de informes (report.py)."""
    data = {"ts": int(time.time()), "devices": [
        {"code": d["code"], "name": d["name"], "kind": d["kind"], "ident": d["ident"],
         "ip": d["ip"], "sn": d["sn"], "model": d["model"], "online": d["online"],
         "reason": d["reason"], "host": mp.get(d["code"]),
         "ch_total": sum(1 for c in d["channels"] if not c.get("on_demand")),
         "ch_online": sum(c["online"] for c in d["channels"] if not c.get("on_demand")),
         "group": "members" in d, "org": d.get("org", ""),
         "inter": d.get("inter"),
         "streams": [{"name": c["name"], "online": c["online"], "idle_min": c.get("idle_min", 0),
                      "last_live": c.get("last_live", 0)} for c in d["channels"] if c.get("on_demand")]}
        for d in devs]}
    if raw is not None:                    # lista REAL de DSS (sin agrupar) + conteos por tipo, para informes y web
        data["real"] = [{"code": d["code"], "name": d["name"], "type": d.get("type", "other"), "kind": d["kind"],
                         "ip": d["ip"], "sn": d["sn"], "model": d["model"], "online": d["online"],
                         "org": d.get("org", ""), "inter": bool(d.get("inter_unit")),
                         # canales de grabadores/decodificadores, solo informativos (el árbol y el detalle de la web)
                         "ch": [[c["name"], c["online"]] for c in d["channels"]] if d["kind"] in ("recorder", "decoder") else []}
                        for d in raw]
        data["orgs"] = orgs or []
        # nombres: los de DSS mandan; orgs.yaml solo completa lo que DSS no dio (respaldo si falla la lectura)
        data["org_names"] = {**load_org_names(), **{o["code"]: o["name"] for o in data["orgs"]}}
        data["stats"], data["totals"] = stats, totals
    tmp = SNAPSHOT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, SNAPSHOT_FILE)


# ------------------------------ ciclo ------------------------------
def cycle(dss):
    t0 = time.time()
    try:
        dss.login()
        raw = [normalize(d) for d in dss.devices()]
    except Exception as e:
        log.error("DSS no disponible: %s", e)
        zbx_send([{"host": ZBX_HOST, "key": "dss.collector.up", "value": "0"},
                  {"host": ZBX_HOST, "key": "dss.collector.error", "value": str(e)[:200]}])
        return False
    units = load_intermittent()
    orgs = org_tree(dss)                          # árbol de organizaciones (cacheado), necesario para 'match_org'
    anc = org_ancestors(orgs, load_org_names())
    warn_unmatched_orgs(units, orgs)
    mark_intermittent(raw, units, anc)            # también los servicios que luego se agrupan
    devs = apply_groups(raw, load_groups())
    mark_intermittent(devs, units, anc)
    update_sessions(devs)
    update_streams(devs)
    mp = host_map()
    items = build_items(devs, mp)
    stats, totals = device_stats(raw)
    items += stats_items(stats, totals)
    items += panel_items(raw)
    items += [{"host": ZBX_HOST, "key": "dss.collector.up", "value": "1"},
              {"host": ZBX_HOST, "key": "dss.collector.error", "value": ""},
              {"host": ZBX_HOST, "key": "dss.collector.devices", "value": str(len(raw))},   # total REAL de DSS
              {"host": ZBX_HOST, "key": "dss.collector.duration",
               "value": f"{time.time() - t0:.2f}"}]
    failed = zbx_send(items)
    own = sum(1 for d in devs if d["code"] in mp)
    log.info("ciclo OK: %d equipos reales en DSS (%d online, %d offline, %d apagados por diseño); "
             "monitoreados: %d (%d en su host, %d en DSS Pro), %d items enviados, %d rechazados por Zabbix",
             totals["total"], totals["online"], totals["offline"], totals["standby"],
             len(devs), own, len(devs) - own, len(items), failed)
    if failed:
        log.warning("hay valores rechazados: normal al inicio; si persiste, revisar que los hosts "
                    "tengan la plantilla 'DSS Device' y que 'DSS Pro' tenga 'DSS Pro Collector'")
    check_changes(raw, mp)                      # los cambios de identidad se vigilan sobre los equipos reales de DSS
    try:
        write_snapshot(devs, mp, raw, stats, totals, orgs)
    except Exception as e:
        log.error("no se pudo escribir el snapshot para informes: %s", e)
    open(OK_FILE, "w").write(str(int(time.time())))
    return True

def main():
    stop = {"v": False}
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.update(v=True))
    dss = DSS()
    log.info("iniciado: DSS=%s Zabbix=%s:%s host='%s' cada %ss",
             DSS_URL, ZBX_SERVER, ZBX_PORT, ZBX_HOST, INTERVAL)
    while not stop["v"]:
        started = time.time()
        try:
            cycle(dss)
        except Exception as e:   # p. ej. Zabbix inalcanzable: no matar el proceso
            log.error("error en el ciclo: %s", e)
        for _ in range(int(max(1, INTERVAL - (time.time() - started)))):
            if stop["v"]:
                break
            time.sleep(1)

if __name__ == "__main__":
    main()
