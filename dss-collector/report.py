#!/usr/bin/env python3
"""
report.py - Informe de estado de DSS Pro (PDF + Excel) a las 08:00 y 20:00.

Fuentes:
  * Estado actual de todos los equipos: /data/snapshot.json (lo escribe dss-collector cada ciclo).
  * Incidentes, canales caídos y cambios de identidad: eventos de Zabbix (API de solo lectura).
Entrega: archivos en /reports y, si está configurado, adjuntos por Telegram y/o ntfy.
Si faltan datos (snapshot viejo, Zabbix sin respuesta) el informe lo dice: nunca muestra "todo bien"
por no haber podido consultar.

A pedido: desde Telegram, un operador autorizado escribe /informe (o /informe 24 para las últimas 24 h)
y recibe el PDF y el Excel; /estado devuelve un resumen en texto al instante.

Página web de informes (REPORT_WEB_PORT): un operador abre la página, ve el estado actual, toca un botón
para generar el informe y descarga el PDF o el Excel; también ve los informes anteriores. Protegida con usuario y clave.

Uso:
  python report.py                 # servicio: informes programados + comandos de Telegram + página web
  python report.py --now           # genera y envía ahora
  python report.py --now --no-send # genera solo los archivos (prueba)
"""
import argparse
import base64
import datetime as dt
import hmac
import json
import logging
import os
import re
import secrets
import signal
import sys
import threading
import time
import unicodedata
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import requests
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse


def env(name, default=""):
    return os.getenv(name, default)


TZ = ZoneInfo(env("REPORT_TZ", "America/Argentina/Buenos_Aires"))
TIMES = [t.strip() for t in env("REPORT_TIMES", "08:00,20:00").split(",") if t.strip()]
PERIOD_H = int(env("REPORT_PERIOD_HOURS", "12"))
FLAP_MAX_MIN = int(env("REPORT_FLAP_MAX_MIN", "30"))          # una caída más corta que esto cuenta como "intermitencia"
FLAP_MIN_EPISODES = int(env("REPORT_FLAP_MIN_EPISODES", "3")) # con esta cantidad de caídas cortas, el equipo se agrupa
OUT_DIR = env("REPORT_DIR", "/reports")
KEEP_DAYS = int(env("REPORT_KEEP_DAYS", "30"))
SNAPSHOT_FILE = env("SNAPSHOT_FILE", "/data/snapshot.json")
SNAPSHOT_MAX_AGE = int(env("SNAPSHOT_MAX_AGE", "600"))       # segundos
ZBX_API_URL = env("ZBX_API_URL")
ZBX_API_TOKEN = env("ZBX_API_TOKEN")
ZBX_HOST = env("ZBX_HOST", "DSS Pro")
NTFY_URL = env("NTFY_URL")                                    # ej. http://IP_SERVIDOR:8088
NTFY_TOPIC = env("NTFY_TOPIC", "informes-dss")
NTFY_TOKEN = env("NTFY_TOKEN")
TG_TOKEN = env("TELEGRAM_TOKEN")
TG_CHAT = env("TELEGRAM_CHAT_ID")
TG_ALLOWED_CHATS = {c.strip() for c in (env("TELEGRAM_ALLOWED_CHATS") or TG_CHAT).split(",") if c.strip()}
TG_ALLOWED_USERS = {u.strip() for u in env("TELEGRAM_ALLOWED_USERS").split(",") if u.strip()}
TG_COMMANDS = env("TELEGRAM_COMMANDS", "true").lower() == "true"
WEB_PORT = int(env("REPORT_WEB_PORT", "0"))                   # 0 = página web desactivada
WEB_USER = env("REPORT_WEB_USER", "informes")
WEB_PASS = env("REPORT_WEB_PASSWORD")
MANUAL_COOLDOWN = int(env("MANUAL_COOLDOWN", "60"))          # segundos entre pedidos del mismo chat

logging.basicConfig(level=env("LOG_LEVEL", "INFO"), stream=sys.stdout,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dss-report")

KIND_ES = {"camera": "Cámara / Domo", "recorder": "Grabador", "decoder": "Decodificador"}
TYPE_ORDER = ["camera", "dome", "nvr", "xvr", "nvd", "other"]
TYPE_ES = {"camera": "Cámara", "dome": "Domo", "nvr": "NVR", "xvr": "XVR / DVR", "nvd": "NVD", "other": "Otro"}


# ------------------------------- utilidades -------------------------------
def ascii_(s):
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def cp(s):
    """Texto seguro para las fuentes estándar del PDF (cp1252)."""
    return str(s).encode("cp1252", "replace").decode("cp1252")


def fmt_dt(ts):
    return dt.datetime.fromtimestamp(ts, TZ).strftime("%d/%m %H:%M")


def fmt_dur(sec):
    sec = int(max(sec, 0))
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return f"{d} d {h} h"
    if h:
        return f"{h} h {m} min"
    return f"{m} min"


def zbx(method, params):
    r = requests.post(ZBX_API_URL, timeout=60,
                      headers={"Content-Type": "application/json-rpc",
                               "Authorization": f"Bearer {ZBX_API_TOKEN}"},
                      json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    d = r.json()
    if "error" in d:
        raise RuntimeError(f"{method}: {d['error'].get('data') or d['error'].get('message')}")
    return d["result"]


# ------------------------------- datos -------------------------------
def load_snapshot(now_ts):
    try:
        with open(SNAPSHOT_FILE, encoding="utf-8") as fh:
            snap = json.load(fh)
    except Exception as e:
        return None, f"no se pudo leer el estado de DSS ({e})"
    age = now_ts - int(snap.get("ts", 0))
    warn = None
    if age > SNAPSHOT_MAX_AGE:
        warn = (f"el último estado de DSS tiene {fmt_dur(age)} de antigüedad: "
                "el recolector puede estar detenido")
    return snap, warn


def real_view(snap, hidden=frozenset()):
    """Conteo REAL de DSS: todos los equipos que devuelve (sin agrupar servicios ni descartar unidades intermitentes),
    desglosados por tipo. 'standby' = unidades intermitentes (UMSAT) apagadas: offline esperado, no es falla."""
    real = snap.get("real") if snap else None
    if real is None:                       # estado escrito por un colector anterior: se arma con lo que haya
        real = []
        for d in (snap or {}).get("devices", []):
            m = d.get("model") or ""
            t = ("nvd" if d["kind"] == "decoder" else
                 ("nvr" if "NVR" in m.upper() else "xvr" if re.search("XVR|DVR", m, re.I) else "other")
                 if d["kind"] == "recorder" else "camera")
            real.append({"name": d["name"], "type": t, "ip": d["ip"], "sn": d["sn"], "model": m,
                         "online": d["online"], "inter": bool(d.get("inter"))})
    real = [r for r in real if r["name"] not in hidden]
    by = {t: {"total": 0, "online": 0, "offline": 0, "standby": 0} for t in TYPE_ORDER}
    for r in real:
        e = by[r.get("type") if r.get("type") in by else "other"]
        e["total"] += 1
        if r["online"] == 1:
            e["online"] += 1
        elif r.get("inter"):
            e["standby"] += 1
        else:
            e["offline"] += 1
    total = len(real)
    online = sum(e["online"] for e in by.values())
    standby = sum(e["standby"] for e in by.values())
    base = total - standby                 # las unidades apagadas por diseño no cuentan contra el % operativo
    orgs = org_nodes(real, (snap or {}).get("org_names") or {}, (snap or {}).get("orgs"))
    byc = {n["code"]: n for n in orgs}

    def path(c):                           # "COV › SATELITALES" (sin la raíz, para que sea corto)
        parts, seen = [], set()
        while c in byc and c not in seen:
            seen.add(c)
            parts.append(byc[c]["name"])
            c = byc[c]["parent"]
        return " › ".join(reversed(parts[:-1] if len(parts) > 1 else parts)) or "-"
    return {"real": real, "orgs": orgs, "org_path": {c: path(c) for c in byc},
            "total": total, "online": online, "standby_n": standby,
            "offline_n": sum(e["offline"] for e in by.values()),
            "pct": round(100.0 * online / base, 1) if base else None,
            "by_type": [{"type": t, "label": TYPE_ES[t], **by[t]} for t in TYPE_ORDER if by[t]["total"]]}


def org_nodes(real, names, depts=None):
    """Árbol de organizaciones. 'depts' = [{code, parent, name}] tal como lo entrega DSS (incluye las vacías); sin él,
    la jerarquía se deduce de los orgCode (cada nivel agrega 3 dígitos). Cada nodo cuenta TODOS los equipos de su rama
    (online/total) y guarda los que cuelgan directamente de él. Devuelve el recorrido del árbol en orden."""
    info = {d["code"]: d for d in (depts or [])}
    for r in real:                                   # organizaciones con equipos que el árbol no trae
        o = r.get("org") or ""
        if o and o not in info:
            info[o] = {"code": o, "parent": o[:-3] if len(o) > 3 else "", "name": names.get(o) or o}
    if not info:
        return []
    nodes = {c: {"code": c, "parent": d["parent"] if d["parent"] in info else "", "name": d["name"] or names.get(c) or c,
                 "level": 0, "total": 0, "online": 0, "off": 0, "standby": 0, "own": []} for c, d in info.items()}
    for r in real:
        o = r.get("org") or ""
        if o not in nodes:
            continue
        nodes[o]["own"].append(r)
        is_on = r["online"] == 1
        seen, cur = set(), o
        while cur and cur in nodes and cur not in seen:      # suma al nodo y a todos sus ancestros
            seen.add(cur)
            n = nodes[cur]
            n["total"] += 1
            n["online"] += 1 if is_on else 0
            n["standby"] += 1 if (not is_on and r.get("inter")) else 0     # apagado por diseño (UMSAT): no es falla
            n["off"] += 1 if (not is_on and not r.get("inter")) else 0     # falla real
            cur = n["parent"]
    kids = {}
    for c, n in nodes.items():
        kids.setdefault(n["parent"], []).append(c)
    out, done = [], set()

    def dfs(c, lvl):
        if c in done:
            return
        done.add(c)
        nodes[c]["level"] = lvl
        out.append(nodes[c])
        for k in sorted(kids.get(c, [])):
            dfs(k, lvl + 1)
    for c in sorted(kids.get("", [])):
        dfs(c, 0)
    for c in sorted(nodes):                          # por si hubiera un ciclo raro en los datos
        dfs(c, 0)
    return out


def by_type_table(rep):
    """Tabla 'Equipos por tipo' (total real, online y offline según DSS). Comparte formato con report_sections."""
    sb = rep.get("standby_n", 0)
    rows = [[b["label"], b["total"], b["online"], b["offline"]] + ([b["standby"]] if sb else []) for b in rep["by_type"]]
    rows.append(["TOTAL", rep["total"], rep["online"], rep["offline_n"]] + ([sb] if sb else []))
    return {"headers": ["Tipo de equipo", "Total", "Online", "Offline"] + (["Apagados por diseño"] if sb else []),
            "rows": rows, "widths": [60, 30, 30, 30] + ([40] if sb else []), "keys": None}


def classify(e):
    n, scope = e["name"], e["tags"].get("scope")
    if scope in ("device", "channel", "identity"):
        return scope
    if e["host"] == ZBX_HOST:
        if "recolector" in n.lower():
            return "system"
        if n.startswith("DSS: cambio de identidad"):
            return "identity"
        if "canal offline" in n:
            return "channel"
        if " offline (" in n:
            return "device"
        return "system"
    return "other"


def fetch_events(now_ts):
    base = {"output": ["eventid", "clock", "r_eventid", "name", "severity"],
            "selectHosts": ["host", "name"], "selectTags": "extend",
            "source": 0, "object": 0, "value": 1,
            "time_from": now_ts - 30 * 86400, "sortfield": ["clock"], "sortorder": "ASC"}
    ev = {}
    for e in zbx("event.get", {**base, "tags": [{"tag": "scope", "operator": 4}], "evaltype": 0}):
        ev[e["eventid"]] = e
    hid = zbx("host.get", {"output": ["hostid"], "filter": {"host": [ZBX_HOST]}})
    if hid:
        for e in zbx("event.get", {**base, "hostids": [hid[0]["hostid"]]}):
            ev.setdefault(e["eventid"], e)
    rids = [e["r_eventid"] for e in ev.values() if str(e.get("r_eventid", "0")) != "0"]
    rec = {}
    for i in range(0, len(rids), 500):
        for r in zbx("event.get", {"output": ["eventid", "clock"], "eventids": rids[i:i + 500]}):
            rec[r["eventid"]] = int(r["clock"])
    out = []
    for e in ev.values():
        h = (e.get("hosts") or [{}])[0]
        item = {"name": e["name"], "start": int(e["clock"]),
                "end": rec.get(e["r_eventid"]) if str(e.get("r_eventid", "0")) != "0" else None,
                "host": h.get("host", ""), "host_name": h.get("name", ""),
                "tags": {t["tag"]: t["value"] for t in e.get("tags", [])}}
        item["type"] = classify(item)
        out.append(item)
    return out


def dev_key(host, name):
    return ("h", host) if host else ("n", name)


def ev_key(e):
    if e["host"] and e["host"] != ZBX_HOST:
        return ("h", e["host"])
    m = re.match(r"^DSS: (.*?) offline \(", e["name"])
    return ("n", m.group(1) if m else e["name"])


def merged_downtime(intervals, ps, pe):
    iv = sorted((max(a, ps), min(b, pe)) for a, b in intervals if min(b, pe) > max(a, ps))
    total, cur_s, cur_e = 0, None, None
    for a, b in iv:
        if cur_e is None or a > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = a, b
        else:
            cur_e = max(cur_e, b)
    if cur_e is not None:
        total += cur_e - cur_s
    return total


def merge_sessions(items):
    """items: (inicio, fin, abierta). Une los que se solapan."""
    out = []
    for a, b, o in sorted(items):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
            out[-1][2] = out[-1][2] or o
        else:
            out.append([a, b, o])
    return out


def build_inter(devs, ps, pe, now_ts, days_n=7):
    """Unidades intermitentes (p. ej. unidad satelital con XVR que se enciende solo cuando sale)."""
    units = {}
    for d in devs:
        units.setdefault(d["inter"]["unit"], []).append(d)
    hm = lambda ts: dt.datetime.fromtimestamp(ts, TZ).strftime("%H:%M")
    out = []
    for unit, ms in sorted(units.items()):
        track = min(m["inter"].get("tracking_since") or now_ts for m in ms)

        def sess_of(members):
            items = []
            for m in members:
                for a, b in m["inter"].get("sessions") or []:
                    items.append((a, b if b is not None else now_ts, b is None))
            return merge_sessions(items)

        sess = sess_of(ms)
        live = any(m["inter"].get("live") for m in ms)
        in_p = [x for x in sess if x[1] > ps and x[0] < pe]
        rng = lambda x: f"{fmt_dt(x[0])} a {'ahora' if x[2] else fmt_dt(x[1])}"
        if not in_p:
            txt = "No transmitió en el período."
            if sess:
                txt += f" Última transmisión: {rng(sess[-1])}."
        else:
            n = len(in_p)
            txt = f"Transmitió {n} {'vez' if n == 1 else 'veces'} en el período: " + "; ".join(rng(x) for x in in_p[:6])
            txt += f"; y {n - 6} más." if n > 6 else "."
        if ps < track:
            txt += f" Registro desde el {fmt_dt(track)}."
        state = "transmitiendo ahora" if live else (
            "sin transmisión" + (f", apagada desde {fmt_dt(sess[-1][1])}" if sess else ""))

        days = []
        if days_n:
            today = dt.datetime.fromtimestamp(pe, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
            for i in range(days_n - 1, -1, -1):
                d0 = today - dt.timedelta(days=i)
                a, b = int(d0.timestamp()), int((d0 + dt.timedelta(days=1)).timestamp())
                if a > now_ts or b <= track:          # futuro o anterior al inicio del registro: no se lista
                    continue
                parts, tot = [], 0
                for x in sess:
                    lo, hi = max(x[0], a), min(x[1], b, now_ts)
                    if hi - lo >= 60:                       # ignora fragmentos de segundos pegados a la medianoche
                        tot += hi - lo
                        end = "ahora" if x[2] and x[1] <= b else ("24:00" if x[1] > b else hm(hi))   # sigue después de medianoche
                        parts.append(f"{hm(lo)} a {end}")
                pre = f"(registro desde {hm(track)}) " if a < track else ""
                days.append({"day": d0.strftime("%d/%m"),
                             "text": pre + (", ".join(parts) if parts else "No transmitió"), "dur": tot})

        members = []
        for m in sorted(ms, key=lambda x: x["name"].lower()):
            msess = sess_of([m])
            on = bool(m["inter"].get("live"))
            members.append({"name": m["name"], "live": on,
                            "since": msess[-1][0] if (on and msess) else (msess[-1][1] if msess else 0),
                            "in_period": merged_downtime([(x[0], x[1]) for x in msess], ps, pe)})
        out.append({"unit": unit, "live": live, "state": state, "n_live": sum(1 for m in members if m["live"]),
                    "n": len(members), "text": txt, "days": days, "members": members})
    return out


# ------------------------------- opciones del informe (editables desde la web) -------------------------------
SECTIONS = [("offline", "Equipos offline ahora"), ("orgs", "Equipos por organización"),
            ("inventory", "Equipos y canales por organización (detalle)"),
            ("online", "Equipos online ahora (lista completa)"), ("channels", "Canales caídos"),
            ("streams", "Transmisiones bajo demanda (RTMP)"), ("inter", "Unidades intermitentes (se apagan y se prenden)"),
            ("incidents", "Incidentes del período"), ("flaps", "Equipos con intermitencias"),
            ("avail", "Disponibilidad"), ("changes", "Cambios detectados en DSS"),
            ("system", "Fallas del sistema de monitoreo")]
OPTS_FILE = os.path.join(OUT_DIR, "report_options.json")
SECTION_GROUPS = [("Estado ahora", ["offline", "orgs", "inventory", "online", "channels", "streams", "inter"]),
                  ("Lo ocurrido en el período", ["incidents", "flaps", "avail"]),
                  ("Otros", ["changes", "system"])]
PRESETS = [("Completo", "*"), ("Resumido", "offline,orgs,avail"), ("Solo problemas", "offline,channels,incidents,flaps")]
DEFAULT_OFF = {"online"}                 # secciones que NO van salvo que el operador las agregue (la lista online es larga)
DEFAULT_OPTS = {"sections": {k: k not in DEFAULT_OFF for k, _ in SECTIONS}, "exclude": [], "note": "", "inter_days": 7}


def clean_opts(raw):
    """Valida las opciones (vienen de un archivo o de un formulario web): nunca confía en el contenido."""
    raw = raw if isinstance(raw, dict) else {}
    secs = raw.get("sections") if isinstance(raw.get("sections"), dict) else {}
    note = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(raw.get("note") or "")).strip()[:600]
    ex = []
    for n in raw.get("exclude") or []:
        n = str(n).strip()[:200]
        if n and n not in ex:
            ex.append(n)
    try:
        idays = int(raw.get("inter_days", 7))
    except (TypeError, ValueError):
        idays = 7
    return {"sections": {k: bool(secs.get(k, k not in DEFAULT_OFF)) for k, _ in SECTIONS}, "exclude": ex[:2000],
            "note": note, "inter_days": min(max(idays, 0), 14)}


def load_opts():
    try:
        with open(OPTS_FILE, encoding="utf-8") as fh:
            return clean_opts(json.load(fh))
    except Exception:
        return clean_opts(DEFAULT_OPTS)


def save_opts(o):
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = OPTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(clean_opts(o), fh, ensure_ascii=False, indent=1)
    os.replace(tmp, OPTS_FILE)


def opts_from_form(qs, saved):
    """Opciones según el formulario de la web; si el formulario no las trae, las guardadas."""
    if "f" not in qs:
        return saved
    return clean_opts({"sections": {k: (k in qs.get("s", [])) for k, _ in SECTIONS},
                       "exclude": qs.get("x", []), "note": (qs.get("note") or [""])[0],
                       "inter_days": (qs.get("idays") or ["7"])[0]})


_ev_cache = {"t": 0.0, "v": None}


def build_report(run_dt, period_h=None, opts=None, cache=False):
    opts = opts or load_opts()
    pe = int(run_dt.timestamp())
    ps = pe - (period_h or PERIOD_H) * 3600
    now_ts = int(time.time())
    warnings = []
    snap, w = load_snapshot(now_ts)
    if w:
        warnings.append(w)
    devices = snap["devices"] if snap else []
    hidden = set(opts["exclude"])                                  # equipos que el operador no quiere en el informe
    inter_all = [d for d in devices if d.get("inter")]             # unidades que se encienden a veces (UMSAT)
    inter_devs = [d for d in inter_all if d["name"] not in hidden]
    skipped = [d for d in devices if not d.get("inter") and d["name"] in hidden]
    devices = [d for d in devices if not d.get("inter") and d["name"] not in hidden]
    events, ev_ok = [], True
    try:
        if not (ZBX_API_URL and ZBX_API_TOKEN):
            raise RuntimeError("falta ZBX_API_URL / ZBX_API_TOKEN")
        if cache and _ev_cache["v"] is not None and time.time() - _ev_cache["t"] < 25:
            events = list(_ev_cache["v"])               # vista previa en vivo: no consultar Zabbix en cada tecla
        else:
            events = fetch_events(now_ts)
            if cache:
                _ev_cache.update(t=time.time(), v=list(events))
    except Exception as e:
        ev_ok = False
        warnings.append(f"no se pudieron leer los incidentes de Zabbix ({e}): "
                        "las secciones de incidentes, canales y cambios están incompletas")

    rv = real_view(snap, hidden)                                  # total REAL de DSS y desglose por tipo
    gone = inter_all + skipped
    inter_names = {d["name"] for d in gone} | {d["host"] for d in gone if d.get("host")} | hidden

    def of_inter(e):
        """Evento (viejo o actual) de un equipo intermitente: apagado no es incidente."""
        if not inter_names:
            return False
        m = re.match(r"^DSS: canal offline .* en (.*)$", e["name"])
        return (ev_key(e)[1] in inter_names or e["host_name"] in inter_names
                or bool(m and m.group(1) in inter_names))
    events = [e for e in events if not of_inter(e)]
    mapped_names = {d["name"] for d in devices if d.get("host")}

    def stale(e):
        """Evento del host DSS Pro de un equipo que hoy tiene host propio: es un duplicado viejo."""
        if e["host"] != ZBX_HOST or e["type"] not in ("device", "channel"):
            return False
        m = re.match(r"^DSS: (.*?) offline \(", e["name"]) or re.match(r"^DSS: canal offline .* en (.*)$", e["name"])
        return bool(m) and m.group(1) in mapped_names
    events = [e for e in events if not stale(e)]
    key_dev = {dev_key(d["host"], d["name"]): d for d in devices}
    dev_ev = [e for e in events if e["type"] == "device"]
    open_since = {}
    for e in dev_ev:
        if e["end"] is None:
            k = ev_key(e)
            open_since[k] = min(open_since.get(k, e["start"]), e["start"])

    offline = []
    for d in sorted((x for x in devices if x["online"] == 0), key=lambda x: x["name"].lower()):
        since = open_since.get(dev_key(d["host"], d["name"]))
        offline.append({"name": d["name"], "kind": KIND_ES.get(d["kind"], d["kind"]),
                        "org": rv["org_path"].get(d.get("org") or "", "-"),
                        "id": d["ip"] or d["sn"] or "-", "since": since,
                        "dur": (now_ts - since) if since else None})

    chan = []
    for e in events:
        if e["type"] == "channel" and e["end"] is None:
            m = re.match(r"^DSS: canal offline (.*) en (.*)$", e["name"])
            ch, dv = (m.group(1), m.group(2)) if m else (e["name"], e["host_name"])
            chan.append({"device": dv, "channel": ch, "since": e["start"], "dur": now_ts - e["start"]})
    chan.sort(key=lambda c: (c["device"].lower(), c["channel"].lower()))

    incid = []
    for e in events:
        if e["type"] in ("device", "channel") and e["start"] < pe and (e["end"] is None or e["end"] >= ps):
            if e["type"] == "device":
                d = key_dev.get(ev_key(e))
                label, kind = (d["name"], KIND_ES.get(d["kind"], "")) if d else (ev_key(e)[1], "")
                dev = label
            else:
                m = re.match(r"^DSS: canal offline (.*) en (.*)$", e["name"])
                label, kind = (f"{m.group(2)} / canal {m.group(1)}", "Canal") if m else (e["name"], "Canal")
                dev = m.group(2) if m else e["host_name"]
            end = e["end"]
            incid.append({"name": label, "kind": kind, "start": e["start"], "end": end, "dev": dev,
                          "dur": (end or now_ts) - e["start"]})
    groups = {}
    for i in incid:
        groups.setdefault((i["name"], i["kind"]), []).append(i)
    incid, flaps = [], []
    span_s = pe - ps
    for (name, kind), eps in groups.items():
        short = [x for x in eps if x["end"] is not None and x["dur"] < FLAP_MAX_MIN * 60]
        if len(short) >= FLAP_MIN_EPISODES:
            total = sum(x["dur"] for x in short)
            flaps.append({"name": name, "kind": kind, "dev": eps[0].get("dev"), "n": len(short), "total": total,
                          "longest": max(x["dur"] for x in short), "last": max(x["start"] for x in short),
                          "pct": round(100.0 * total / span_s, 1) if span_s else 0})
            incid += [x for x in eps if all(x is not y for y in short)]
        else:
            incid += eps
    incid.sort(key=lambda i: i["start"])
    flaps.sort(key=lambda f: (-f["n"], -f["total"]))

    changes = [{"when": e["start"], "text": re.sub(r"^DSS: cambio de identidad[^:]*: ", "", e["name"])
                if ":" in e["name"] else e["name"], "host": e["host_name"] or e["host"]}
               for e in events if e["type"] == "identity" and ps <= e["start"] < pe]
    system = [{"name": e["name"], "start": e["start"], "end": e["end"]}
              for e in events if e["type"] == "system" and e["start"] < pe and (e["end"] is None or e["end"] >= ps)]

    avail, per_kind = [], {}
    span = pe - ps
    for k, d in key_dev.items():
        per_kind.setdefault(d["kind"], []).append(k)
    ivs = {}
    for e in dev_ev:
        ivs.setdefault(ev_key(e), []).append((e["start"], e["end"] or now_ts))
    def pct(keys):
        total = span * len(keys)
        down = sum(merged_downtime(ivs.get(k, []), ps, pe) for k in keys)
        return round(100.0 * (1 - down / total), 2) if total else None
    for kind in ("camera", "recorder", "decoder"):
        if kind in per_kind:
            avail.append({"kind": KIND_ES[kind], "n": len(per_kind[kind]), "pct": pct(per_kind[kind])})
    avail.append({"kind": "Todos", "n": len(key_dev), "pct": pct(list(key_dev))})

    streams = []
    for d in devices:
        for st in d.get("streams") or []:
            streams.append({"device": d["name"], "name": st["name"], "live": st["online"] == 1,
                            "idle": st.get("idle_min", 0) * 60, "last": st.get("last_live", 0)})
    streams.sort(key=lambda x: (x["live"], x["device"].lower(), x["name"].lower()))
    online_list = sorted((r for r in rv["real"] if r["online"] == 1), key=lambda r: r["name"].lower())
    return {"run": run_dt, "ps": ps, "pe": pe, "warnings": warnings, "ev_ok": ev_ok,
            "total": rv["total"], "online": rv["online"], "offline_n": rv["offline_n"],
            "standby_n": rv["standby_n"], "pct": rv["pct"], "by_type": rv["by_type"], "orgs": rv["orgs"], "org_path": rv["org_path"],
            "online_list": [{"name": r["name"], "type": TYPE_ES.get(r.get("type"), "Otro"),
                            "org": rv["org_path"].get(r.get("org") or "", "-"),
                            "id": r["ip"] or r["sn"] or "-", "model": r.get("model") or "-"} for r in online_list],
            "grouped_diff": rv["offline_n"] - len(offline),
            "offline": offline, "channels": chan, "incidents": incid, "flaps": flaps, "streams": streams, "changes": changes,
            "system": system, "avail": avail, "devices": devices,
            "inter": build_inter(inter_devs, ps, pe, now_ts, opts["inter_days"]),
            "opts": opts, "hidden_n": len(hidden)}


# ------------------------------- Excel -------------------------------
def make_xlsx(path, rep):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="1F3A5F")
    red, green = PatternFill("solid", fgColor="F8CBAD"), PatternFill("solid", fgColor="C6E0B4")

    def sheet(title, headers, rows, first=False):
        if not first and title in skip:
            return None
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        ws.append(headers)
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), head_fill
            c.alignment = Alignment(vertical="center", wrap_text=True)
        for r in rows:
            ws.append(r)
        for i, h in enumerate(headers, 1):
            width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows if i - 1 < len(r)] or [10])
            ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 60)
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = ws.dimensions
        return ws

    secs = rep["opts"]["sections"]
    skip = set()
    for k, names in (("offline", ["Offline ahora"]), ("online", ["Online ahora"]), ("orgs", ["Por organización"]), ("inventory", ["Inventario"]), ("channels", ["Canales caídos"]), ("incidents", ["Incidentes del período"]),
                     ("flaps", ["Intermitencias"]), ("streams", ["Transmisiones"]),
                     ("inter", ["Unidades satelitales", "Unidad por día"]), ("changes", ["Cambios detectados"]),
                     ("avail", ["Disponibilidad"])):
        if not secs.get(k, True):
            skip.update(names)
    period = f"{fmt_dt(rep['ps'])} a {fmt_dt(rep['pe'])}"
    rows = [["Informe generado", rep["run"].strftime("%d/%m/%Y %H:%M")], ["Período cubierto", period],
            ["Equipos en DSS (total real)", rep["total"]], ["Online", rep["online"]], ["Offline", rep["offline_n"]]]
    if rep.get("standby_n"):
        rows.append(["Apagados por diseño (unidades intermitentes)", rep["standby_n"]])
    rows += [["% operativo", rep["pct"]], ["Canales caídos (equipos online)", len(rep["channels"])],
            ["Incidentes del período", len(rep["incidents"])],
            ["Equipos con intermitencias", len(rep["flaps"])]]
    if rep["opts"].get("note"):
        rows.append(["Nota del informe", rep["opts"]["note"]])
    if custom_note(rep):
        rows.append(["Personalización", custom_note(rep)])
    for w in rep["warnings"]:
        rows.append(["ATENCIÓN", w])
    ws = sheet("Resumen", ["Dato", "Valor"], rows, first=True)
    ws.column_dimensions["B"].width = 80
    for r in range(2, ws.max_row + 1):
        ws.cell(r, 1).font = Font(bold=True)
    bt = by_type_table(rep)
    sheet("Por tipo", bt["headers"], bt["rows"])
    sheet("Por organización", ["Organización", "Código", "Nivel", "Total", "Online", "Offline (falla)", "Apagados por diseño"],
          [["    " * o["level"] + o["name"], o["code"], o["level"], o["total"], o["online"], o["off"], o["standby"]]
           for o in rep.get("orgs", [])])
    inv = []
    for o in rep.get("orgs", []):
        for r in sorted(o["own"], key=lambda r: r["name"].lower()):
            chs, up = r.get("ch") or [], r["online"] == 1
            inv.append([rep["org_path"].get(o["code"], o["name"]), r["name"], TYPE_ES.get(r.get("type"), "Otro"),
                        r.get("ip") or r.get("sn") or "-", r.get("model") or "-",
                        "Online" if up else "Apagado por diseño" if r.get("inter") else "Offline",
                        f"{sum(1 for c in chs if c[1] == 1)} / {len(chs)}" if chs else "-",
                        ", ".join(c[0] or "canal" for c in chs if c[1] != 1)[:500] if (chs and up) else ""])
    ws = sheet("Inventario", ["Organización", "Equipo", "Tipo", "IP / Serie", "Modelo", "Estado", "Canales online / total",
                              "Canales caídos"], inv)
    if ws:
        grey = PatternFill("solid", fgColor="E7E6E6")
        for r_ in range(2, ws.max_row + 1):
            c_ = ws.cell(r_, 6)
            c_.fill = green if c_.value == "Online" else grey if str(c_.value).startswith("Apagado") else red
    sheet("Online ahora", ["Equipo", "Tipo", "Organización", "IP / Serie", "Modelo"],
          [[o["name"], o["type"], o["org"], o["id"], o["model"]] for o in rep["online_list"]])
    sheet("Offline ahora", ["Equipo", "Tipo", "Organización", "IP / Serie", "Offline desde", "Duración"],
          [[o["name"], o["kind"], o["org"], o["id"], fmt_dt(o["since"]) if o["since"] else "n/d",
            fmt_dur(o["dur"]) if o["dur"] is not None else "n/d"] for o in rep["offline"]])
    sheet("Canales caídos", ["Equipo", "Canal", "Desde", "Duración"],
          [[c["device"], c["channel"], fmt_dt(c["since"]), fmt_dur(c["dur"])] for c in rep["channels"]])
    sheet("Incidentes del período", ["Equipo", "Tipo", "Caída", "Recuperación", "Duración"],
          [[i["name"], i["kind"], fmt_dt(i["start"]), fmt_dt(i["end"]) if i["end"] else "Sigue offline",
            fmt_dur(i["dur"])] for i in rep["incidents"]])
    sheet("Intermitencias", ["Equipo", "Tipo", "Caídas", "Tiempo total offline", "% del período offline", "Caída más larga", "Última caída"],
          [[f["name"], f["kind"], f["n"], fmt_dur(f["total"]), f["pct"], fmt_dur(f["longest"]), fmt_dt(f["last"])] for f in rep["flaps"]])
    if rep["streams"]:
        sheet("Transmisiones", ["Servidor", "Fuente", "Estado", "Última transmisión", "Sin transmitir hace"],
              [[x["device"], x["name"], "En transmisión" if x["live"] else "Sin transmisión",
                fmt_dt(x["last"]) if x["last"] else "sin registro", "" if x["live"] else fmt_dur(x["idle"])]
               for x in rep["streams"]])
    if rep.get("inter"):
        sheet("Unidades satelitales", ["Unidad", "Estado de la unidad", "Equipo", "Estado del equipo", "Desde / terminó", "Min. transmitiendo en el período", "Resumen de la unidad"],
              [[u["unit"], u["state"], m["name"], "Transmitiendo" if m["live"] else "Sin transmisión",
                fmt_dt(m["since"]) if m["since"] else "sin registro", round(m["in_period"] / 60), u["text"]]
               for u in rep["inter"] for m in u["members"]])
        sheet("Unidad por día", ["Unidad", "Día", "Actividad", "Minutos transmitiendo"],
              [[u["unit"], x["day"], x["text"], round(x["dur"] / 60)] for u in rep["inter"] for x in u["days"]])
    sheet("Cambios detectados", ["Fecha", "Equipo", "Detalle"],
          [[fmt_dt(c["when"]), c["host"], c["text"]] for c in rep["changes"]])
    sheet("Disponibilidad", ["Tipo", "Equipos", "% disponible en el período"],
          [[a["kind"], a["n"], a["pct"]] for a in rep["avail"]])
    ws = sheet("Todos los equipos", ["Equipo", "Tipo", "Organización", "IP", "Serie", "Modelo", "Estado en DSS", "Canales online / total"],
               [[d["name"], KIND_ES.get(d["kind"], d["kind"]), rep["org_path"].get(d.get("org") or "", "-"), d["ip"], d["sn"], d["model"],
                 "Online" if d["online"] else "Offline", f"{d['ch_online']} / {d['ch_total']}"]
                for d in sorted(rep["devices"], key=lambda x: (x["online"], x["name"].lower()))])
    for r in range(2, ws.max_row + 1):
        c = ws.cell(r, 7)
        c.fill = green if c.value == "Online" else red
    wb.save(path)


# ------------------------------- PDF -------------------------------
def report_sections(rep):
    """Contenido del informe como estructura común (PDF y vista previa web). Respeta las secciones elegidas."""
    on = lambda k: rep["opts"]["sections"].get(k, True)
    ok = rep["ev_ok"]
    nodata = "Sin datos (ver advertencias)."
    S = []

    def add(key, title, tables=None, intro="", empty="", blocks=None):
        tables = [t for t in (tables or []) if t["rows"]]
        S.append({"key": key, "title": title, "intro": intro, "tables": tables, "empty": empty, "blocks": blocks or []})

    T = lambda headers, rows, widths, keys=None: {"headers": headers, "rows": rows, "widths": widths, "keys": keys}
    if on("offline"):
        add("offline", "Equipos offline ahora",
            [T(["Equipo", "Tipo", "Organización", "IP / Serie", "Offline desde", "Duración"],
               [[o["name"], o["kind"], o["org"], o["id"], fmt_dt(o["since"]) if o["since"] else "n/d",
                 fmt_dur(o["dur"]) if o["dur"] is not None else "n/d"] for o in rep["offline"]], [70, 30, 55, 40, 32, 30],
               [o["name"] for o in rep["offline"]])],
            empty="Todos los equipos están online en DSS.")
    if on("orgs") and rep.get("orgs"):
        sb = any(o["standby"] for o in rep["orgs"])
        rows = [["\u00a0\u00a0\u00a0\u00a0\u00a0\u00a0" * o["level"] + o["name"], o["total"], o["online"], o["off"]]
                + ([o["standby"]] if sb else []) for o in rep["orgs"] if o["total"]]
        add("orgs", "Equipos por organización",
            [T(["Organización"] + [" Total", "Online", "Offline"] + (["Apagados por diseño"] if sb else []), rows,
               [110, 26, 26, 26] + ([40] if sb else []))],
            intro="Cada organización suma los equipos de sus sub-organizaciones (sangría = nivel). "
                  "Offline = falla; los apagados por diseño (unidades intermitentes: UMSAT, DOTE...) se cuentan aparte.")
    if on("inventory") and rep.get("orgs"):
        blocks = []                                   # una organización = un bloque con SUS equipos (orden alfabético)
        for o in rep["orgs"]:
            if not o["own"]:
                continue
            own = sorted(o["own"], key=lambda r: r["name"].lower())
            n_on = sum(1 for r in own if r["online"] == 1)
            blocks.append({"title": f"{rep['org_path'].get(o['code'], o['name'])}  -  {n_on} de {len(own)} online", "rows": own})
        add("inventory", "Equipos y canales por organización", intro=(
            "Qué hay en cada organización y si está funcionando: ONLINE (verde), OFFLINE (rojo) o APAGADO por diseño "
            "(gris, unidad intermitente: no es falla). En grabadores y decodificadores se listan sus canales; los caídos, en rojo."),
            empty="No hay equipos para mostrar.", blocks=blocks)
    if on("online"):
        add("online", f"Equipos online ahora ({len(rep['online_list'])})",
            [T(["Equipo", "Tipo", "Organización", "IP / Serie", "Modelo"],
               [[o["name"], o["type"], o["org"], o["id"], o["model"]] for o in rep["online_list"]], [70, 28, 55, 38, 70],
               [o["name"] for o in rep["online_list"]])],
            empty="No hay equipos online.")
    if on("channels"):
        add("channels", "Canales caídos en equipos que están online",
            [T(["Equipo", "Canal", "Desde", "Duración"],
               [[c["device"], c["channel"], fmt_dt(c["since"]), fmt_dur(c["dur"])] for c in rep["channels"]],
               [100, 90, 35, 35], [c["device"] for c in rep["channels"]])], empty="Sin canales caídos." if ok else nodata)
    if on("streams") and rep["streams"]:
        live = sum(1 for x in rep["streams"] if x["live"])
        add("streams", "Fuentes de transmisión bajo demanda (por ejemplo RTMP)",
            [T(["Servidor", "Fuente", "Estado", "Última transmisión", "Sin transmitir hace"],
               [[x["device"], x["name"], "En transmisión" if x["live"] else "Sin transmisión",
                 fmt_dt(x["last"]) if x["last"] else "sin registro", "-" if x["live"] else fmt_dur(x["idle"])]
                for x in rep["streams"]], [70, 80, 35, 40, 40],
               [x["device"] for x in rep["streams"]])],
            intro=f"{live} de {len(rep['streams'])} transmitiendo ahora. Estas fuentes transmiten a veces: "
                  "no cuentan como caídas ni en la disponibilidad.")
    if on("inter"):
        for u in rep.get("inter") or []:
            ms = u["members"]
            differ = len({(m["live"], round(m["in_period"] / 300)) for m in ms}) > 1
            tabs = []
            if differ:                                # si todos los equipos se comportaron igual, no se repite la tabla
                tabs.append(T(["Equipo", "Estado ahora", "Desde / terminó", "Tiempo transmitiendo en el período"],
                              [[m["name"], "Transmitiendo" if m["live"] else "Sin transmisión",
                                fmt_dt(m["since"]) if m["since"] else "sin registro", fmt_dur(m["in_period"])]
                               for m in ms], [60, 40, 40, 70], [m["name"] for m in ms]))
            if len(u["days"]) >= 2:                   # con un solo día, la tabla repetiría el resumen
                tabs.append(T(["Día", "Actividad (horas en que transmitió)", "Total"],
                              [[x["day"], x["text"], fmt_dur(x["dur"]) if x["dur"] else "-"] for x in u["days"]],
                              [25, 190, 35]))
            names = ", ".join(m["name"] for m in ms)
            add("inter", f"{u['unit']}: {u['state']}", tabs,
                intro=f"Se enciende y se apaga a propósito: apagada no cuenta como caída. {u['text']} "
                      f"Equipos ({u['n_live']} de {u['n']} transmitiendo): {names}.")
    if on("incidents"):
        add("incidents", "Incidentes del período (incluye los ya resueltos; las caídas cortas repetidas están en la sección siguiente)",
            [T(["Equipo / canal", "Tipo", "Caída", "Recuperación", "Duración"],
               [[i["name"], i["kind"], fmt_dt(i["start"]), fmt_dt(i["end"]) if i["end"] else "Sigue offline",
                 fmt_dur(i["dur"])] for i in rep["incidents"]], [105, 35, 30, 35, 30],
               [i.get("dev") for i in rep["incidents"]])],
            empty="No hubo incidentes en el período." if ok else nodata)
    if on("flaps"):
        add("flaps", "Equipos con intermitencias (caídas cortas que se repiten)",
            [T(["Equipo / canal", "Tipo", "Caídas", "Tiempo total offline", "% del período", "Caída más larga", "Última caída"],
               [[f["name"], f["kind"], f["n"], fmt_dur(f["total"]), f"{f['pct']} %", fmt_dur(f["longest"]), fmt_dt(f["last"])]
                for f in rep["flaps"]], [85, 32, 18, 38, 28, 35, 32],
               [f.get("dev") for f in rep["flaps"]])],
            intro=f"Equipos con {FLAP_MIN_EPISODES} o más caídas de menos de {FLAP_MAX_MIN} minutos en el período. "
                  "Se agrupan por equipo para no llenar el informe: indican una conexión inestable.",
            empty="Ningún equipo con intermitencias." if ok else nodata)
    if on("avail"):
        add("avail", "Disponibilidad en el período",
            [T(["Tipo de equipo", "Equipos", "% disponible"],
               [[a["kind"], a["n"], f"{a['pct']} %" if a["pct"] is not None else "n/d"] for a in rep["avail"]], [70, 30, 40])])
    if on("changes"):
        add("changes", "Cambios detectados en DSS (nombre, IP, serie, equipos nuevos o eliminados)",
            [T(["Fecha", "Equipo", "Detalle"], [[fmt_dt(c["when"]), c["host"], c["text"]] for c in rep["changes"]],
               [25, 55, 190], [c["host"] for c in rep["changes"]])], empty="Sin cambios en el período." if ok else nodata)
    if on("system") and rep["system"]:
        add("system", "Fallas del sistema de monitoreo en el período",
            [T(["Falla", "Desde", "Hasta"],
               [[s["name"], fmt_dt(s["start"]), fmt_dt(s["end"]) if s["end"] else "Sigue activa"] for s in rep["system"]],
               [150, 40, 40])])
    return S


def group_note(rep):
    return ("Los totales cuentan cada equipo de DSS; el detalle de 'Equipos offline ahora' junta como un solo servidor "
            "los servicios agrupados en groups.yaml, por eso puede mostrar menos filas que el contador de offline.")


def custom_note(rep):
    """Aviso de transparencia: qué se dejó fuera de este informe por decisión del operador."""
    off = [lbl for k, lbl in SECTIONS if k not in DEFAULT_OFF and not rep["opts"]["sections"].get(k, True)]
    add = [lbl for k, lbl in SECTIONS if k in DEFAULT_OFF and rep["opts"]["sections"].get(k)]
    parts = []
    if off:
        parts.append("secciones omitidas: " + ", ".join(off))
    if add:
        parts.append("secciones agregadas: " + ", ".join(add))
    if rep.get("hidden_n"):
        parts.append(f"{rep['hidden_n']} equipo(s) excluido(s) por el operador")
    return ("Informe personalizado - " + "; ".join(parts) + ".") if parts else ""


def make_pdf(path, rep):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ss = getSampleStyleSheet()
    title = ParagraphStyle("t", parent=ss["Title"], fontSize=18, alignment=0, spaceAfter=2)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontSize=12, textColor=colors.HexColor("#1F3A5F"),
                        spaceBefore=10, spaceAfter=4, keepWithNext=1)
    body = ParagraphStyle("b", parent=ss["BodyText"], fontSize=9, leading=11, spaceAfter=3)
    cell = ParagraphStyle("c", parent=body, fontSize=8, leading=9.5, spaceAfter=0)
    warn = ParagraphStyle("w", parent=body, textColor=colors.HexColor("#9C0006"),
                          backColor=colors.HexColor("#FFC7CE"), borderPadding=4, spaceAfter=4)
    notest = ParagraphStyle("n", parent=body, backColor=colors.HexColor("#DDEBF7"), borderPadding=5, spaceAfter=6)
    grey = ParagraphStyle("g", parent=body, fontSize=8, textColor=colors.grey)
    P = lambda s, st=cell: Paragraph(escape(cp(s)), st)

    def table(headers, rows, widths):
        data = [[P(h, ParagraphStyle("th", parent=cell, textColor=colors.white, fontName="Helvetica-Bold"))
                 for h in headers]] + [[P(c) for c in r] for r in rows]
        t = Table(data, colWidths=[w * mm for w in widths], repeatRows=1, hAlign="LEFT")
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3A5F")),
                               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F2F2F2")]),
                               ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#BFBFBF")),
                               ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
        return t

    def empty(msg):
        return Paragraph(escape(cp(msg)), ParagraphStyle("e", parent=body, textColor=colors.HexColor("#375623")))

    INV_ST = {"on": ("ONLINE", "#C6EFCE", "#006100"), "off": ("OFFLINE", "#FFC7CE", "#9C0006"),
              "sb": ("APAGADO (diseño)", "#E7E6E6", "#595959")}

    def inv_table(b):
        """Bloque de una organización: título + una fila por equipo con su estado y, si tiene, sus canales."""
        th = ParagraphStyle("ith", parent=cell, textColor=colors.white, fontName="Helvetica-Bold", fontSize=9)
        rows = [[Paragraph(escape(cp(b["title"])), th), "", "", "", ""]]
        paint = []
        for i, r in enumerate(b["rows"], 1):
            k = "on" if r["online"] == 1 else "sb" if r.get("inter") else "off"
            txt, bg, fg = INV_ST[k]
            chs = r.get("ch") or []
            if not chs:
                chp = P("-")
            elif k != "on":
                chp = P(f"{len(chs)} canales (equipo sin conexión)")
            else:
                con = sum(1 for c in chs if c[1] == 1)
                shown = sorted(chs, key=lambda c: c[1] == 1)[:80]            # los caídos primero, para que no se corten
                parts = [(f"<font color='#006100'>{escape(cp(c[0] or 'canal'))}</font>" if c[1] == 1 else
                          f"<font color='#9C0006'><b>{escape(cp(c[0] or 'canal'))} (OFFLINE)</b></font>") for c in shown]
                if len(chs) > 80:
                    parts.append(f"... y {len(chs) - 80} más")
                chp = Paragraph(f"<b>Canales {con}/{len(chs)}:</b> " + " · ".join(parts), cell)
            rows.append([P(r["name"]), P(TYPE_ES.get(r.get("type"), "Otro")), P(r.get("ip") or r.get("sn") or "-"),
                         Paragraph(txt, ParagraphStyle("st", parent=cell, fontName="Helvetica-Bold", textColor=colors.HexColor(fg))), chp])
            paint.append(("BACKGROUND", (3, i), (3, i), colors.HexColor(bg)))
        t = Table(rows, colWidths=[w * mm for w in (60, 24, 32, 40, 111)], repeatRows=1, hAlign="LEFT")
        t.setStyle(TableStyle([("SPAN", (0, 0), (-1, 0)), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2F5597")),
                               ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#BFBFBF")),
                               ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)] + paint))
        return t

    story = [Paragraph("Informe de estado - DSS Pro", title),
             Paragraph(escape(cp(f"Generado el {rep['run'].strftime('%d/%m/%Y a las %H:%M')} - "
                                 f"Período cubierto: {fmt_dt(rep['ps'])} a {fmt_dt(rep['pe'])}")), body),
             Spacer(1, 4)]
    for w in rep["warnings"]:
        story.append(Paragraph(escape(cp("ATENCIÓN - datos incompletos: " + w)), warn))
    if rep["opts"].get("note"):
        story.append(Paragraph(escape(cp("Nota: " + rep["opts"]["note"])).replace("\n", "<br/>"), notest))

    ok = rep["offline_n"] == 0
    kp = Table([[P("Equipos en DSS", cell), P("Online", cell), P("Offline", cell), P("% operativo", cell)],
                [Paragraph(f"<b>{rep['total']}</b>", ParagraphStyle("k", parent=body, fontSize=16)),
                 Paragraph(f"<b>{rep['online']}</b>", ParagraphStyle("k", parent=body, fontSize=16)),
                 Paragraph(f"<b>{rep['offline_n']}</b>", ParagraphStyle("k", parent=body, fontSize=16)),
                 Paragraph(f"<b>{rep['pct'] if rep['pct'] is not None else 'n/d'}%</b>",
                           ParagraphStyle("k", parent=body, fontSize=16))]],
               colWidths=[60 * mm] * 4, rowHeights=[6 * mm, 11 * mm], hAlign="LEFT")
    kp.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.grey), ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.grey),
                            ("BACKGROUND", (2, 0), (2, 1), colors.HexColor("#C6E0B4" if ok else "#F8CBAD")),
                            ("BACKGROUND", (1, 0), (1, 1), colors.HexColor("#E2EFDA")),
                            ("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]))
    story.append(kp)
    bt = by_type_table(rep)
    story += [Paragraph("Equipos por tipo (total real en DSS)", h2), table(bt["headers"], bt["rows"], bt["widths"])]
    if rep.get("grouped_diff"):
        story += [Spacer(1, 3), Paragraph(escape(cp(group_note(rep))), grey)]

    for sec in report_sections(rep):
        block = [Paragraph(escape(cp(sec["title"])), h2)]
        if sec["intro"]:
            block.append(Paragraph(escape(cp(sec["intro"])), body))
        if sec.get("blocks"):
            story += block
            for b in sec["blocks"]:
                story += [inv_table(b), Spacer(1, 5)]
            continue
        if sec["tables"]:
            for t in sec["tables"]:
                block += [table(t["headers"], t["rows"], t["widths"]), Spacer(1, 3)]
        else:
            block.append(empty(sec["empty"]))
        nrows = sum(len(t["rows"]) for t in sec["tables"])
        story += [KeepTogether(block)] if nrows <= 18 else block      # las secciones cortas no se parten entre páginas

    cn = custom_note(rep)
    if cn:
        story += [Spacer(1, 6), Paragraph(escape(cp(cn)), grey)]

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.grey)
        canvas.drawString(15 * mm, 8 * mm, cp("Informe automático de estado de DSS Pro - la disponibilidad se calcula "
                                                "según el estado que informa DSS"))
        canvas.drawRightString(landscape(A4)[0] - 15 * mm, 8 * mm, f"Página {doc.page}")
        canvas.restoreState()

    SimpleDocTemplate(path, pagesize=landscape(A4), leftMargin=15 * mm, rightMargin=15 * mm,
                      topMargin=12 * mm, bottomMargin=14 * mm,
                      title="Informe de estado DSS Pro").build(story, onFirstPage=footer, onLaterPages=footer)


# ------------------------------- entrega -------------------------------
def type_line(rep):
    """'Camara 36 (34 on/2 off), Domo 44 (...)' en ASCII, para mensajes de texto."""
    return "por tipo: " + ", ".join(f"{ascii_(b['label'])} {b['total']} ({b['online']} on/{b['offline']} off)"
                                    for b in rep["by_type"])


def summary_text(rep):
    s = (f"DSS {rep['run'].strftime('%d/%m %H:%M')}: online {rep['online']}/{rep['total']} "
         f"({rep['pct']}%), offline {rep['offline_n']}, canales caidos {len(rep['channels'])}, "
         f"incidentes del periodo {len(rep['incidents'])}, equipos con intermitencias {len(rep.get('flaps', []))}")
    s += " | " + type_line(rep)
    if rep.get("streams"):
        s += f", transmisiones {sum(1 for x in rep['streams'] if x['live'])}/{len(rep['streams'])}"
    for u in rep.get("inter") or []:
        s += f", {u['unit']} {'transmitiendo' if u['live'] else 'sin transmision'}"
    if rep["warnings"]:
        s += " - DATOS INCOMPLETOS"
    return s


def redact(e):
    t = str(e)
    for secret in (TG_TOKEN, NTFY_TOKEN):
        if secret:
            t = t.replace(secret, "***")
    return t


def send_telegram(files, text, chat=None):
    for i, f in enumerate(files):
        with open(f, "rb") as fh:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendDocument", timeout=120,
                              data={"chat_id": chat or TG_CHAT, "caption": text[:1000] if i == 0 else ""},
                              files={"document": (os.path.basename(f), fh)})
        if r.status_code != 200:
            raise RuntimeError(f"Telegram respondió HTTP {r.status_code}: {r.text[:150]}")


def send_ntfy(files, text, title):
    url = f"{NTFY_URL.rstrip('/')}/{NTFY_TOPIC}"
    base = {"Title": ascii_(title), "Tags": "bar_chart"}
    if NTFY_TOKEN:
        base["Authorization"] = f"Bearer {NTFY_TOKEN}"
    attached = True
    for i, f in enumerate(files):
        with open(f, "rb") as fh:
            r = requests.put(url, data=fh, timeout=120,
                             headers={**base, "Filename": os.path.basename(f),
                                      "Message": ascii_(text) if i == 0 else os.path.basename(f)})
        if r.status_code != 200:
            attached = False
            log.warning("ntfy no aceptó el adjunto (HTTP %s): probablemente el servidor ntfy no tiene "
                        "habilitados los adjuntos (attachment-cache-dir)", r.status_code)
            break
    if not attached:   # al menos el resumen en texto
        r = requests.post(url, data=ascii_(text + " (informe en la carpeta del servidor)").encode(),
                          headers=base, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"ntfy respondió HTTP {r.status_code}")


def deliver(files, rep):
    text, title = summary_text(rep), f"Informe DSS {rep['run'].strftime('%d/%m %H:%M')}"
    configured, ok = 0, 0
    if TG_TOKEN and TG_CHAT:
        configured += 1
        try:
            send_telegram(files, text); ok += 1; log.info("informe enviado por Telegram")
        except Exception as e:
            log.error("falló el envío por Telegram: %s", redact(e))
    if NTFY_URL:
        configured += 1
        try:
            send_ntfy(files, text, title); ok += 1; log.info("informe enviado por ntfy")
        except Exception as e:
            log.error("falló el envío por ntfy: %s", redact(e))
    if not configured:
        log.warning("no hay Telegram ni ntfy configurados: los archivos quedan solo en %s", OUT_DIR)
    return configured, ok


def notify_failure(msg):
    """Aviso de que el informe falló, para que no pase inadvertido."""
    text = f"El informe DSS NO se pudo generar: {msg}"[:300]
    try:
        if TG_TOKEN and TG_CHAT:
            requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", timeout=30,
                          data={"chat_id": TG_CHAT, "text": text})
        if NTFY_URL:
            requests.post(f"{NTFY_URL.rstrip('/')}/{NTFY_TOPIC}", data=ascii_(text).encode(),
                          headers={"Title": "Informe DSS con error", "Priority": "4"}, timeout=30)
    except Exception as e:
        log.error("tampoco se pudo avisar del error: %s", redact(e))


def cleanup():
    limit = time.time() - KEEP_DAYS * 86400
    for n in os.listdir(OUT_DIR):
        p = os.path.join(OUT_DIR, n)
        if n.startswith("informe_dss_") and os.path.getmtime(p) < limit:
            os.remove(p)


_gen_lock = threading.Lock()


def make_files(run_dt, period_h=None, tag="", opts=None):
    os.makedirs(OUT_DIR, exist_ok=True)
    rep = build_report(run_dt, period_h, opts)
    base = os.path.join(OUT_DIR, f"informe_dss_{tag}" + run_dt.strftime("%Y-%m-%d_%H%M"))
    files = [base + ".pdf", base + ".xlsx"]
    make_pdf(files[0], rep)
    make_xlsx(files[1], rep)
    log.info("informe generado: %s | %s", os.path.basename(base), summary_text(rep))
    return rep, files


def run_job(run_dt, send=True):
    with _gen_lock:
        rep, files = make_files(run_dt)
        if send:
            configured, ok = deliver(files, rep)
            if configured and not ok:
                raise RuntimeError("no se pudo entregar por ningún canal")
        cleanup()
        return files


# ------------------- comandos de Telegram (informe a pedido) -------------------
def tg_call(method, **kw):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", timeout=kw.pop("timeout", 30), **kw)
    j = r.json()
    if not j.get("ok"):
        raise RuntimeError(j.get("description", f"HTTP {r.status_code}"))
    return j["result"]


def tg_say(chat, text):
    try:
        tg_call("sendMessage", data={"chat_id": chat, "text": text[:4000]})
    except Exception as e:
        log.error("no se pudo responder en Telegram: %s", redact(e))


def status_text(rep):
    lines = [f"DSS - estado ahora ({rep['run'].strftime('%d/%m %H:%M')})",
             f"Online {rep['online']}/{rep['total']} ({rep['pct']}%) | Offline {rep['offline_n']} | "
             f"Canales caidos {len(rep['channels'])}",
             type_line(rep).capitalize()]
    for w in rep["warnings"]:
        lines.append(f"ATENCION, datos incompletos: {w}")
    if rep["offline"]:
        lines.append("")
        lines.append("Offline:")
        for o in rep["offline"][:30]:
            since = f"desde {fmt_dt(o['since'])} ({fmt_dur(o['dur'])})" if o["since"] else "desde n/d"
            lines.append(f"- {o['name']} [{o['kind']}] {since}")
        if len(rep["offline"]) > 30:
            lines.append(f"... y {len(rep['offline']) - 30} mas (ver /informe)")
    else:
        lines.append("Todos los equipos estan online.")
    for u in rep.get("inter") or []:
        lines.append("")
        lines.append(f"{u['unit']}: {'TRANSMITIENDO' if u['live'] else 'sin transmision'} ({u['n_live']}/{u['n']} equipos)")
        lines.append(u["text"])
    return "\n".join(lines)


_last_req = {}


def handle_command(msg):
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    parts = text.split()
    cmd, args = parts[0].split("@")[0].lower(), parts[1:]
    if cmd not in ("/informe", "/estado", "/ayuda", "/start"):
        return
    chat, user = str(msg["chat"]["id"]), str((msg.get("from") or {}).get("id", ""))
    if chat not in TG_ALLOWED_CHATS or (TG_ALLOWED_USERS and user not in TG_ALLOWED_USERS):
        log.warning("comando %s ignorado: chat %s / usuario %s no autorizado", cmd, chat, user)
        return
    if cmd in ("/ayuda", "/start"):
        tg_say(chat, "Comandos:\n/informe - PDF y Excel de las ultimas 12 h\n/informe 24 - ultimas 24 h (1 a 72)\n"
                     "/estado - resumen rapido en texto")
        return
    now = time.time()
    if now - _last_req.get(chat, 0) < MANUAL_COOLDOWN:
        tg_say(chat, f"Espera {MANUAL_COOLDOWN} segundos entre pedidos.")
        return
    if _gen_lock.locked():
        tg_say(chat, "Ya se esta generando un informe, intenta de nuevo en un momento.")
        return
    period = None
    if cmd == "/informe" and args:
        try:
            period = min(max(int(args[0]), 1), 72)
        except ValueError:
            tg_say(chat, "Uso: /informe o /informe 24 (horas, de 1 a 72)")
            return
    _last_req[chat] = now              # el límite de frecuencia solo corre si el pedido es válido
    who = (msg.get("from") or {}).get("username") or user
    log.info("pedido manual %s de %s (chat %s)", cmd, who, chat)
    try:
        with _gen_lock:
            if cmd == "/estado":
                tg_say(chat, status_text(build_report(dt.datetime.now(TZ), 1)))
                return
            tg_say(chat, f"Generando informe de las ultimas {period or PERIOD_H} h...")
            rep, files = make_files(dt.datetime.now(TZ), period, tag="manual_")
            send_telegram(files, summary_text(rep), chat=chat)
    except Exception as e:
        log.error("falló el pedido manual: %s", redact(e))
        tg_say(chat, f"No se pudo generar el informe: {redact(e)}"[:300])


def telegram_listener(stop):
    offset, wait, started = None, 5, False
    log.info("escuchando comandos de Telegram (chats autorizados: %s)", ", ".join(sorted(TG_ALLOWED_CHATS)))
    while not stop["v"]:
        try:
            if not started:                      # descarta lo que se escribió mientras el servicio estaba apagado
                old = tg_call("getUpdates", data={"offset": -1, "timeout": 0})
                if old:
                    offset = old[-1]["update_id"] + 1
                started = True
            ups = tg_call("getUpdates", timeout=40,
                          data={"offset": offset, "timeout": 25, "allowed_updates": json.dumps(["message"])})
            for u in ups:
                offset = u["update_id"] + 1
                if u.get("message"):
                    handle_command(u["message"])
            wait = 5
        except Exception as e:
            log.error("Telegram (comandos): %s", redact(e))
            time.sleep(wait)
            wait = min(wait * 2, 300)


# ------------------- página web (informe a pedido, sin comandos) -------------------
FILE_RE = re.compile(r"^informe_dss_[A-Za-z0-9_\-]+\.(pdf|xlsx)$")
BASE_RE = re.compile(r"^informe_dss_[A-Za-z0-9_\-]+$")
_web_last = {"t": 0.0}
_frag_sem = threading.Semaphore(3)
_flash = {}

CSS = """
:root{--bg:#0b0c0e;--panel:#181b1f;--panel2:#1f2329;--border:#2c3235;--text:#d8d9da;--muted:#8e9196;
--primary:#3d71d9;--primary-h:#5794f2;--green:#73bf69;--red:#f2495c;--orange:#ff9830;--blue:#5794f2;color-scheme:dark}
@media (prefers-color-scheme:light){:root{--bg:#f4f5f5;--panel:#fff;--panel2:#f7f8fa;--border:#dcdee3;--text:#24292e;
--muted:#6c7280;--primary:#3871dc;--primary-h:#2c5cc0;--green:#1f9d55;--red:#d6293e;--orange:#d97706;--blue:#2c5cc0;color-scheme:light}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,"Segoe UI",Roboto,Inter,Helvetica,Arial,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:0 20px;height:56px;background:var(--panel);border-bottom:1px solid var(--border);position:sticky;top:0;z-index:5}
header .t{font-size:16px;font-weight:600}header .t small{color:var(--muted);font-weight:400;margin-left:8px}
header .sp{flex:1}.chip{display:inline-flex;align-items:center;gap:7px;padding:4px 10px;border:1px solid var(--border);border-radius:14px;font-size:12px;color:var(--muted);background:var(--panel2)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--green);box-shadow:0 0 6px var(--green)}.dot.o{background:var(--orange);box-shadow:0 0 6px var(--orange)}.dot.r{background:var(--red);box-shadow:0 0 6px var(--red)}
.wrap{max-width:1240px;margin:0 auto;padding:20px}
.grid{display:grid;gap:16px}.stats{grid-template-columns:repeat(4,1fr);margin-bottom:16px}.cols{grid-template-columns:2fr 1fr;align-items:start;margin-bottom:16px}
@media (max-width:980px){.cols{grid-template-columns:1fr}.gen{order:-1}}@media (max-width:760px){.stats{grid-template-columns:repeat(2,1fr)}header .hide,header .t small{display:none}.wrap{padding:12px}}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:6px;overflow:hidden}
.ph{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 14px;border-bottom:1px solid var(--border);font-weight:600;font-size:13px}
.ph .sub{font-weight:400;color:var(--muted);font-size:12px}.pb{padding:14px}
.stat{padding:14px 18px;border-left:3px solid var(--ac,var(--blue))}.stat .l{font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.stat .v{font-size:38px;font-weight:600;line-height:1.15;color:var(--ac,var(--text))}.stat .s{font-size:12px;color:var(--muted)}
table{width:100%;border-collapse:collapse;font-size:13px}th{text-align:left;font-size:11px;letter-spacing:.05em;text-transform:uppercase;color:var(--muted);font-weight:600;padding:8px 14px;border-bottom:1px solid var(--border);background:var(--panel2)}
td{padding:8px 14px;border-bottom:1px solid var(--border)}tbody tr:last-child td{border-bottom:0}tbody tr:hover{background:var(--panel2)}
.scroll{max-height:420px;overflow:auto}.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px;color:var(--muted)}
.pill{display:inline-block;padding:1px 9px;border-radius:10px;font-size:11px;font-weight:600}
.p-off{background:color-mix(in srgb,var(--red) 16%,transparent);color:var(--red)}.p-on{background:color-mix(in srgb,var(--green) 16%,transparent);color:var(--green)}
.p-man{background:color-mix(in srgb,var(--blue) 16%,transparent);color:var(--blue)}.p-sch{background:var(--panel2);color:var(--muted);border:1px solid var(--border)}
.alert{display:flex;gap:12px;align-items:flex-start;padding:12px 14px;border-radius:6px;border:1px solid;margin-bottom:16px}
.a-warn{border-color:var(--red);background:color-mix(in srgb,var(--red) 10%,transparent)}.a-ok{border-color:var(--green);background:color-mix(in srgb,var(--green) 10%,transparent)}
.alert svg{flex:none;margin-top:2px}.alert .b{flex:1}.alert .act{margin-top:8px}
.seg{display:flex;border:1px solid var(--border);border-radius:4px;overflow:hidden;margin-bottom:12px}.seg input{position:absolute;opacity:0;pointer-events:none}
.seg label{flex:1;text-align:center;padding:8px 6px;cursor:pointer;font-size:13px;background:var(--panel2);border-right:1px solid var(--border);color:var(--muted)}
.seg label:last-of-type{border-right:0}.seg input:checked+label{background:var(--primary);color:#fff}.seg input:focus-visible+label{outline:2px solid var(--primary-h);outline-offset:-2px}
.btn{width:100%;display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:10px 16px;border:0;border-radius:4px;background:var(--primary);color:#fff;font-size:14px;font-weight:600;cursor:pointer}
.btn:hover{background:var(--primary-h)}.btn:disabled{opacity:.7;cursor:wait}
.dl{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;margin-right:8px;border:1px solid var(--border);border-radius:4px;font-size:12px;color:var(--text);text-decoration:none;background:var(--panel2)}
.dl:hover{border-color:var(--primary-h);color:var(--primary-h)}.dl.pdf svg{color:var(--red)}.dl.xls svg{color:var(--green)}
.search{width:200px;padding:5px 10px;background:var(--bg);border:1px solid var(--border);border-radius:4px;color:var(--text);font-size:12px}
.search:focus{outline:1px solid var(--primary-h)}.muted{color:var(--muted)}.empty{text-align:center;padding:30px 10px;color:var(--muted)}.empty b{display:block;color:var(--green);font-size:15px;margin:6px 0 2px}
.hint{font-size:12px;color:var(--muted);margin:12px 0 0}.spin{width:14px;height:14px;border:2px solid #fff6;border-top-color:#fff;border-radius:50%;display:inline-block;animation:r .8s linear infinite}
details{border:1px solid var(--border);border-radius:4px;margin-bottom:12px;background:var(--panel2)}
summary{cursor:pointer;padding:8px 12px;font-size:13px;font-weight:600}
.sub2{font-size:11px;letter-spacing:.05em;text-transform:uppercase;color:var(--muted);margin:10px 12px 4px}
.xl{margin:0 12px 6px}.chk{display:flex;gap:8px;align-items:flex-start;font-size:13px;padding:2px 0}.chk input{margin-top:3px}
.xlist{max-height:180px;overflow:auto;border:1px solid var(--border);border-radius:4px;padding:6px 10px;background:var(--bg)}
textarea,select{width:calc(100% - 24px);margin:0 12px 6px;background:var(--bg);border:1px solid var(--border);border-radius:4px;color:var(--text);font:inherit;padding:6px 8px}
.btn.sec{background:var(--panel2);color:var(--text);border:1px solid var(--border);margin-top:8px}.btn.sec:hover{border-color:var(--primary-h)}
button.dl{font:inherit;font-size:12px;cursor:pointer;margin:0}.danger:hover{border-color:var(--red);color:var(--red)}
td.ck,th.ck{width:30px;padding-right:0}
.ed{display:grid;grid-template-columns:350px 1fr;gap:16px;align-items:start}
.side{display:grid;gap:12px;position:sticky;top:72px;max-height:calc(100vh - 88px);overflow:auto;padding-right:2px}
@media (max-width:980px){.ed{grid-template-columns:1fr}.side{position:static;max-height:none}}
.rm{border:1px solid var(--border);background:var(--panel2);color:var(--muted);border-radius:4px;font-size:12px;cursor:pointer;padding:1px 8px;white-space:nowrap}
.rm:hover{border-color:var(--red);color:var(--red)}
.chipx{display:inline-block;margin:2px 6px 2px 0;padding:2px 10px;border:1px dashed var(--border);border-radius:12px;font-size:12px;color:var(--muted);cursor:pointer}
.chipx:hover{border-color:var(--primary-h);color:var(--primary-h)}
.org details{margin:6px 0 6px 16px}.org>details{margin-left:0}.org summary{display:flex;align-items:center;gap:8px}
.org .cnt{color:var(--muted);font-weight:400;font-size:12px}.org .code{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:11px;color:var(--muted)}
.org table{margin:4px 0 8px}
.tabs{display:flex;gap:2px;border-bottom:1px solid var(--border);padding:0 8px;overflow-x:auto}
.tab{background:none;border:0;border-bottom:2px solid transparent;color:var(--muted);padding:11px 14px;font:inherit;font-size:13px;font-weight:600;cursor:pointer;white-space:nowrap}
.tab:hover{color:var(--text)}.tab.on{color:var(--primary-h);border-bottom-color:var(--primary-h)}
.tabpane{display:none}.tabpane.on{display:block}
.badge{display:inline-block;min-width:20px;padding:0 6px;margin-left:6px;border-radius:9px;font-size:11px;font-weight:600;background:var(--panel2);border:1px solid var(--border);color:var(--muted);text-align:center}
.badge.r{background:color-mix(in srgb,var(--red) 16%,transparent);color:var(--red);border-color:transparent}
.tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 14px;border-bottom:1px solid var(--border)}
.tools .search{flex:1;min-width:150px;width:auto}.tools .dl{margin:0}
.legend{font-size:12px;color:var(--muted);padding:8px 14px 0}
.og-tree{padding:8px 14px 14px;max-height:640px;overflow:auto}
.og-tree details{margin:4px 0 4px 18px}.og-tree>details{margin-left:0}
.og-tree summary{display:flex;align-items:center;gap:8px;padding:7px 12px}
.og-tree summary .nm::before,details.dev>summary .nm::before{content:'\\25B8  ';color:var(--muted)}
.og-tree details[open]>summary .nm::before,details.dev[open]>summary .nm::before{content:'\\25BE  '}
.og-tree .nm{font-weight:600}.og-tree .cnt,.dev .cnt{color:var(--muted);font-weight:400;font-size:12px}
.og-tree .code{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:11px;color:var(--muted);margin-left:auto}
.devs{padding:0 6px}.dev{display:grid;grid-template-columns:minmax(0,1fr) 110px 130px 130px;gap:8px;align-items:center;padding:5px 8px;border-bottom:1px solid var(--border);font-size:13px}
.devs>.dev:last-child{border-bottom:0}.dev .nm{overflow:hidden;text-overflow:ellipsis;font-weight:400}
details.dev{display:block;padding:0;margin:0;background:none;border:0;border-bottom:1px solid var(--border);border-radius:0}
details.dev>summary{display:grid;grid-template-columns:minmax(0,1fr) 110px 130px 130px;gap:8px;align-items:center;padding:5px 8px;font-weight:400}
.dev .pill,details.dev>summary .pill{justify-self:start}
.ibt{padding:8px 14px;font-weight:600;font-size:13px;background:var(--panel2);border-top:1px solid var(--border)}
.chs{display:flex;flex-wrap:wrap;gap:6px;padding:2px 8px 10px 26px}
.ch{font-size:12px;padding:1px 9px;border-radius:10px;border:1px solid var(--border);color:var(--text)}
.ch.off{color:var(--red);border-color:var(--red)}.ch.na{color:var(--muted)}
@media (min-width:981px){.gen{position:sticky;top:72px}}
@media (max-width:700px){.dev,details.dev>summary{grid-template-columns:minmax(0,1fr) 110px}.dev .mono,details.dev>summary .mono,.dev .muted,details.dev>summary .muted{display:none}}
@keyframes r{to{transform:rotate(360deg)}}footer{text-align:center;color:var(--muted);font-size:12px;padding:8px 0 24px}
"""

JS = """(function(){
var q=document.getElementById('q');
if(q){q.addEventListener('input',function(){var v=q.value.toLowerCase();document.querySelectorAll('#off tbody tr').forEach(function(r){r.style.display=r.textContent.toLowerCase().indexOf(v)>-1?'':'none'})})}
var qo=document.getElementById('qo');
if(qo){qo.addEventListener('input',function(){var v=qo.value.toLowerCase();document.querySelectorAll('#on tbody tr').forEach(function(r){r.style.display=r.textContent.toLowerCase().indexOf(v)>-1?'':'none'})})}
var tabs=document.querySelectorAll('.tab'),panes=document.querySelectorAll('.tabpane');
function showTab(id){tabs.forEach(function(t){t.classList.toggle('on',t.getAttribute('data-tab')===id)});panes.forEach(function(p){p.classList.toggle('on',p.getAttribute('data-pane')===id)})}
tabs.forEach(function(t){t.addEventListener('click',function(){var id=t.getAttribute('data-tab');showTab(id);try{history.replaceState(null,'','#'+id)}catch(e){}})});
var hv=location.hash.slice(1);if(/^[a-z]+$/.test(hv)&&document.querySelector('.tab[data-tab='+hv+']'))showTab(hv);
var qt=document.getElementById('qt'),KEY='dss_open',st={};
try{st=JSON.parse(sessionStorage.getItem(KEY)||'{}')}catch(e){}
document.querySelectorAll('details.og').forEach(function(d){var c=d.getAttribute('data-c');if(c in st)d.open=st[c]});
document.addEventListener('toggle',function(e){var d=e.target;if(d.classList&&d.classList.contains('og')&&!(qt&&qt.value)){st[d.getAttribute('data-c')]=d.open;try{sessionStorage.setItem(KEY,JSON.stringify(st))}catch(x){}}},true);
function walk(d,v,force){var selfm=!v||d.getAttribute('data-s').indexOf(v)>-1,any=selfm,f=force||(selfm&&!!v);
 d.querySelectorAll(':scope > .devs > .dev').forEach(function(e){var m=!v||f||e.getAttribute('data-s').indexOf(v)>-1;e.style.display=m?'':'none';if(m)any=true});
 d.querySelectorAll(':scope > details.og').forEach(function(c){var m=walk(c,v,f);c.style.display=m?'':'none';if(m)any=true});
 if(v&&any)d.open=true;return any}
if(qt){qt.addEventListener('input',function(){var v=qt.value.toLowerCase().trim();document.querySelectorAll('.og-tree > details.og').forEach(function(r){var m=walk(r,v,false);r.style.display=m?'':'none'})})}
function setAll(o){document.querySelectorAll('details.og').forEach(function(d){d.open=o||d.parentNode.classList.contains('og-tree')})}
var ea=document.getElementById('exall'),ca=document.getElementById('coall');
if(ea)ea.addEventListener('click',function(){setAll(true)});if(ca)ca.addEventListener('click',function(){setAll(false)});
function typing(){return Array.prototype.some.call(document.querySelectorAll('.tools .search'),function(i){return i.value})}
var dirty=false;
var f=document.getElementById('gen');
if(f){
 f.addEventListener('input',function(){dirty=true});
 f.addEventListener('submit',function(e){var b=e.submitter||document.getElementById('go');setTimeout(function(){b.disabled=true;b.innerHTML='<span class=spin></span> Procesando...'},0)});
 var xq=document.getElementById('xq');
 if(xq){xq.addEventListener('input',function(){var v=xq.value.toLowerCase();document.querySelectorAll('.xlist label').forEach(function(l){l.style.display=l.textContent.toLowerCase().indexOf(v)>-1?'':'none'})})}
 var cd=document.getElementById('cust');
 if(cd){cd.addEventListener('toggle',function(){if(cd.open)dirty=true})}
}
var all=document.getElementById('all');
if(all){all.addEventListener('change',function(){document.querySelectorAll('#del input[name=f]').forEach(function(c){c.checked=all.checked})})}
if(!document.body.dataset.flash){setInterval(function(){if(!dirty&&!typing()&&!document.querySelector('#del input[name=f]:checked'))location.reload()},60000)}
})();"""

ICON_DL = ('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
           'stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12m0 0l-4-4m4 4l4-4M5 20h14"/></svg>')
ICON_OK = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="var(--green)" stroke-width="2" '
           'stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/></svg>')
ICON_WARN = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="var(--red)" stroke-width="2" '
             'stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l10 18H2z"/><path d="M12 10v5M12 18v.5"/></svg>')
LOGO = ('<svg width="30" height="30" viewBox="0 0 24 24"><rect width="24" height="24" rx="5" fill="#3d71d9"/>'
        '<path d="M6.5 17V12M12 17V7M17.5 17v-3.5" stroke="#fff" stroke-width="2" stroke-linecap="round"/></svg>')


def file_ts(base, fallback):
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})$", base)
    if not m:
        return fallback
    y, mo, d, h, mi = map(int, m.groups())
    return dt.datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp()


def file_when(base, fallback):
    return dt.datetime.fromtimestamp(file_ts(base, fallback), TZ).strftime("%d/%m/%Y %H:%M")


def put_flash(kind, html):
    tok = secrets.token_urlsafe(6)
    if len(_flash) > 50:
        _flash.clear()
    _flash[tok] = (kind, html)
    return tok


def dl_buttons(base):
    b = quote(base)
    return (f"<a class='dl pdf' href='/files/{b}.pdf'>{ICON_DL} PDF</a>"
            f"<a class='dl xls' href='/files/{b}.xlsx'>{ICON_DL} Excel</a>")


def qa(s):
    """Escapa texto para usarlo dentro de un atributo HTML."""
    return escape(str(s), {'"': "&quot;", "'": "&#x27;"})


def tbl_html(t, editable=False):
    keys = t.get("keys") if editable else None
    th = "".join(f"<th>{escape(str(x))}</th>" for x in t["headers"]) + ("<th></th>" if keys else "")
    rows = []
    for i, r in enumerate(t["rows"][:300]):
        cell = ""
        if keys:
            k = keys[i] if i < len(keys) else None
            cell = (f"<td style='width:28px;text-align:right'><button type='button' class='rm' data-dev='{qa(k)}' "
                    "title='Quitar este equipo del informe'>✕</button></td>") if k else "<td></td>"
        rows.append("<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in r) + cell + "</tr>")
    more = (f"<div class='pb muted'>... y {len(t['rows']) - 300} filas más (completas en el PDF y el Excel)</div>"
            if len(t["rows"]) > 300 else "")
    return f"<div class='scroll'><table><thead><tr>{th}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>{more}"


def report_html(rep, editable=False):
    """Vista previa del informe en la web: mismas secciones y datos que el PDF."""
    h = [f"<div class='muted' style='margin-bottom:12px'>Generado el {escape(rep['run'].strftime('%d/%m/%Y a las %H:%M'))}"
         f" · Período cubierto: {escape(fmt_dt(rep['ps']))} a {escape(fmt_dt(rep['pe']))}</div>"]
    for w in rep["warnings"]:
        h.append(f"<div class='alert a-warn'>{ICON_WARN}<div class='b'><b>Datos incompletos:</b> {escape(w)}</div></div>")
    if rep["opts"].get("note"):
        h.append(f"<div class='alert a-ok'><div class='b'><b>Nota:</b> {escape(rep['opts']['note'])}</div></div>")
    pc = "var(--green)" if rep["offline_n"] == 0 else "var(--red)"
    stat = lambda label, val, color: (f"<div class='panel stat' style='--ac:{color}'><div class='l'>{label}</div>"
                                      f"<div class='v'>{val}</div></div>")
    h.append("<div class='grid stats'>" + stat("Equipos en DSS", rep["total"], "var(--blue)")
             + stat("Online", rep["online"], "var(--green)") + stat("Offline", rep["offline_n"], pc)
             + stat("% operativo", f"{rep['pct']}%" if rep["pct"] is not None else "n/d", "var(--blue)") + "</div>")
    h.append("<section class='panel' style='margin-bottom:16px'><div class='ph'><span>Equipos por tipo "
             "<span class='sub'>· total real en DSS</span></span></div>" + tbl_html(by_type_table(rep)) + "</section>")
    if rep.get("grouped_diff"):
        h.append(f"<p class='hint' style='margin:-8px 0 16px'>{escape(group_note(rep))}</p>")
    for sec in report_sections(rep):
        rm = (f"<button type='button' class='rm' data-sec='{sec['key']}' title='Quitar esta sección del informe'>Quitar sección ✕</button>"
              if editable else "")
        h.append(f"<section class='panel' style='margin-bottom:16px'><div class='ph'><span>{escape(sec['title'])}</span>{rm}</div>")
        if sec["intro"]:
            h.append(f"<div class='pb muted'>{escape(sec['intro'])}</div>")
        if sec.get("blocks"):
            for b in sec["blocks"]:
                h.append(f"<div class='ibt'>{escape(b['title'])}</div><div class='devs' style='padding:0 14px 8px'>"
                         + "".join(dev_row(r) for r in b["rows"]) + "</div>")
        elif sec["tables"]:
            h += [tbl_html(t, editable) for t in sec["tables"]]
        else:
            h.append(f"<div class='empty'>{escape(sec['empty'])}</div>")
        h.append("</section>")
    cn = custom_note(rep)
    if cn:
        h.append(f"<p class='hint'>{escape(cn)}</p>")
    return "".join(h)


def fragment_html(rep):
    """Vista previa del editor: lo quitado aparece arriba para poder volver a incluirlo con un toque."""
    o = rep["opts"]
    h = []
    rs = [(k, lbl) for k, lbl in SECTIONS if not o["sections"].get(k, True)]
    if rs or o["exclude"]:
        h.append("<div class='panel' style='margin-bottom:16px'><div class='pb'><b>Quitado de este informe</b> "
                 "<span class='muted'>· tocá para volver a incluirlo</span><div style='margin-top:6px'>"
                 + "".join(f"<span class='chipx' data-sec-on='{k}'>+ {escape(lbl)}</span>" for k, lbl in rs)
                 + "".join(f"<span class='chipx' data-dev-on='{qa(n)}'>+ {escape(n)}</span>" for n in o["exclude"])
                 + "</div></div></div>")
    h.append(report_html(rep, editable=True))
    return "".join(h)


ED_JS = r"""(function(){
var form=document.getElementById('ed'),box=document.getElementById('pv'),busy=document.getElementById('busy'),cnt=document.getElementById('cnt');
var extra=new Set(),seq=0,timer=null,ctl=null;
function devs(){return Array.prototype.slice.call(document.querySelectorAll('input.dv'))}
function findDev(v){var a=devs();for(var i=0;i<a.length;i++){if(a[i].value===v)return a[i]}return null}
function sync(){
  form.querySelectorAll('input.gx').forEach(function(i){i.remove()});
  function add(v){var i=document.createElement('input');i.type='hidden';i.name='x';i.value=v;i.className='gx';form.appendChild(i)}
  devs().forEach(function(c){if(!c.checked)add(c.value)});
  extra.forEach(add);
  var n=devs().filter(function(c){return !c.checked}).length+extra.size;
  cnt.textContent=n?(n+' equipo(s) quitado(s)'):'';
}
function refresh(){
  clearTimeout(timer);
  timer=setTimeout(function(){
    sync();
    if(ctl)ctl.abort();
    ctl=new AbortController();var my=++seq;
    busy.style.display='inline-block';
    fetch('/fragment',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},
      body:new URLSearchParams(new FormData(form)).toString(),signal:ctl.signal})
    .then(function(r){return r.text()})
    .then(function(t){if(my===seq){box.innerHTML=t;busy.style.display='none'}})
    .catch(function(e){if(e.name!=='AbortError'){box.innerHTML='<div class="alert a-warn"><div class="b">No se pudo actualizar la vista previa. Probá de nuevo.</div></div>';busy.style.display='none'}});
  },350);
}
function secBox(v){return form.querySelector('input[name=s][value="'+v+'"]')}
form.addEventListener('input',refresh);
form.addEventListener('submit',function(e){sync();var b=e.submitter;if(b){setTimeout(function(){b.disabled=true;b.textContent='Procesando...'},0)}});
box.addEventListener('click',function(e){
  var t=e.target.closest('[data-sec],[data-dev],[data-sec-on],[data-dev-on]');if(!t)return;
  var v,c;
  if((v=t.getAttribute('data-sec'))){c=secBox(v);if(c)c.checked=false}
  else if((v=t.getAttribute('data-sec-on'))){c=secBox(v);if(c)c.checked=true}
  else if((v=t.getAttribute('data-dev'))){c=findDev(v);if(c)c.checked=false;else extra.add(v)}
  else if((v=t.getAttribute('data-dev-on'))){c=findDev(v);if(c)c.checked=true;else extra['delete'](v)}
  refresh();
});
var q=document.getElementById('xq');
q.addEventListener('input',function(){var v=q.value.toLowerCase();document.querySelectorAll('.xlist label').forEach(function(l){l.style.display=l.textContent.toLowerCase().indexOf(v)>-1?'':'none'})});
function bulk(on){devs().forEach(function(c){if(c.parentNode.style.display!=='none')c.checked=on});refresh()}
document.getElementById('xon').addEventListener('click',function(){bulk(true)});
document.getElementById('xoff').addEventListener('click',function(){bulk(false)});
document.getElementById('reset').addEventListener('click',function(){
  form.querySelectorAll('input[name=s]').forEach(function(c){c.checked=!c.hasAttribute('data-off')});
  devs().forEach(function(c){c.checked=true});extra.clear();refresh();
});
document.querySelectorAll('[data-preset]').forEach(function(b){b.addEventListener('click',function(){
  var on=b.getAttribute('data-preset').split(','),all=on[0]==='*';
  form.querySelectorAll('input[name=s]').forEach(function(c){c.checked=all||on.indexOf(c.value)>-1});refresh();
})});
refresh();
})();"""


def editor_page(opts, names):
    ex = set(opts["exclude"])
    lbls = dict(SECTIONS)
    secs = "".join(
        f"<div class='sub2' style='margin:8px 0 2px'>{escape(g)}</div>" + "".join(
            f"<label class='chk'><input type='checkbox' name='s' value='{k}'{' data-off=1' if k in DEFAULT_OFF else ''}"
            f"{' checked' if opts['sections'].get(k, True) else ''}> {escape(lbls[k])}</label>" for k in ks)
        for g, ks in SECTION_GROUPS)
    presets = ("<div style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:4px'>"
               + "".join(f"<button type='button' class='dl' data-preset='{v}'>{escape(n)}</button>" for n, v in PRESETS) + "</div>")
    devs = "".join(f"<label class='chk'><input type='checkbox' class='dv' value='{qa(n)}'"
                   f"{'' if n in ex else ' checked'}> {escape(n)}</label>" for n in names)
    idays = "".join(f"<option value='{v}'{' selected' if opts['inter_days'] == v else ''}>{lbl}</option>"
                    for v, lbl in ((0, "No mostrar"), (3, "Últimos 3 días"), (7, "Últimos 7 días"), (14, "Últimos 14 días")))
    return ("<!doctype html><html lang='es'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Editar informe</title><style>{CSS}</style></head><body data-flash=1>"
            f"<header>{LOGO}<div class='t'>Editar informe<small>quitá lo que no quieras y mirá cómo queda</small></div>"
            "<div class='sp'></div><a class='chip' href='/'>← Volver</a></header><main class='wrap'><div class='ed'>"
            "<form id='ed' method='post' action='/generate' class='side'><input type='hidden' name='f' value='1'>"
            "<section class='panel'><div class='ph'><span>Período</span></div><div class='pb'><div class='seg' style='margin:0'>"
            "<input type='radio' id='e12' name='hours' value='12' checked><label for='e12'>12 horas</label>"
            "<input type='radio' id='e24' name='hours' value='24'><label for='e24'>24 horas</label>"
            "<input type='radio' id='e72' name='hours' value='72'><label for='e72'>3 días</label></div></div></section>"
            "<section class='panel'><div class='ph'><span>Nota para el informe</span><span class='sub'>opcional</span></div><div class='pb'>"
            "<textarea name='note' rows='3' maxlength='600' style='width:100%;margin:0' "
            f"placeholder='Ej.: Mantenimiento programado en el sector norte.'>{escape(opts['note'])}</textarea></div></section>"
            f"<section class='panel'><div class='ph'><span>Secciones</span><span class='sub'>destildá para quitar</span></div><div class='pb'>{presets}{secs}"
            f"<div class='sub2' style='margin:10px 0 4px'>Actividad por día de las unidades intermitentes</div>"
            f"<select name='idays' style='width:100%;margin:0'>{idays}</select></div></section>"
            "<section class='panel'><div class='ph'><span>Equipos</span><span class='sub' id='cnt'></span></div><div class='pb'>"
            "<input id='xq' class='search' style='width:100%;margin-bottom:8px' placeholder='Buscar equipo...' autocomplete='off'>"
            "<div style='display:flex;gap:6px;margin-bottom:8px'><button type='button' class='dl' id='xon'>Incluir visibles</button>"
            "<button type='button' class='dl' id='xoff'>Quitar visibles</button></div>"
            f"<div class='xlist'>{devs or '<span class=muted>Todavía no hay equipos.</span>'}</div></div></section>"
            "<section class='panel'><div class='pb'>"
            f"<button class='btn' type='submit' formaction='/generate'>{ICON_DL} Generar PDF y Excel</button>"
            "<button class='btn sec' type='submit' formaction='/save'>Guardar como predeterminado</button>"
            "<button class='btn sec' type='button' id='reset'>Restaurar todo</button>"
            "<p class='hint'>Guardar deja estas opciones para los informes automáticos (08:00 y 20:00) y los de Telegram.</p>"
            "</div></section></form>"
            "<div><div class='ph' style='border:0;padding:0 0 10px'><span>Así queda el informe</span>"
            "<span id='busy' class='spin' style='display:none;border-color:#8886;border-top-color:var(--primary)'></span></div>"
            "<div id='pv'><div class='empty'>Cargando vista previa...</div></div></div>"
            f"</div></main><script>{ED_JS}</script></body></html>").encode("utf-8")


def dev_row(r):
    """Fila de un equipo dentro de una organización. Grabadores/decodificadores con canales se despliegan para verlos
    (solo informativo: no cambia las alertas). Los apagados por diseño (UMSAT) van en gris, no en rojo."""
    on = r["online"] == 1
    st = ("<span class='pill p-on'>Online</span>" if on else
          "<span class='pill p-sch' title='Unidad intermitente apagada: no es una falla'>Apagado por diseño</span>" if r.get("inter")
          else "<span class='pill p-off'>Offline</span>")
    typ = TYPE_ES.get(r.get("type"), "Otro")
    ident = r.get("ip") or r.get("sn") or "-"
    hay = " ".join([r["name"], r.get("ip") or "", r.get("sn") or "", typ, r.get("model") or ""])
    chs = r.get("ch") or []
    if not chs:
        return (f"<div class='dev' data-s='{qa(hay.lower())}'><span class='nm'>{escape(r['name'])}</span>"
                f"<span class='muted'>{escape(typ)}</span><span class='mono'>{escape(ident)}</span>{st}</div>")
    con = sum(1 for c in chs if c[1] == 1)
    chips = "".join(f"<span class='ch {'off' if c[1] != 1 else 'na' if not on else ''}'>{'●' if c[1] == 1 else '○'} "
                    f"{escape(c[0] or 'canal')}</span>" for c in chs[:150])
    if len(chs) > 150:
        chips += f"<span class='ch na'>... y {len(chs) - 150} más</span>"
    hay += " " + " ".join(c[0] or "" for c in chs)
    return (f"<details class='dev' data-s='{qa(hay.lower())}'><summary><span class='nm'>{escape(r['name'])} "
            f"<span class='cnt'>· canales {con}/{len(chs)}</span></span><span class='muted'>{escape(typ)}</span>"
            f"<span class='mono'>{escape(ident)}</span>{st}</summary><div class='chs'>{chips}</div></details>")


def org_tree_html(nodes):
    """Árbol desplegable de organizaciones (como el de DSS Pro): online/total por rama, equipos de cada una (los que
    tienen problemas primero) y, dentro de cada grabador/decodificador, sus canales. Abre solo lo que tiene fallas."""
    if not nodes:
        return ""
    kids = {n["code"]: [m for m in nodes if m["parent"] == n["code"]] for n in nodes}

    def node(n):
        pills = ""
        if n["off"]:
            pills += f"<span class='pill p-off'>{n['off']} offline</span>"
        if n["standby"]:
            pills += f"<span class='pill p-sch'>{n['standby']} apagado(s) por diseño</span>"
        if not pills:
            pills = "<span class='pill p-on'>todo online</span>" if n["total"] else "<span class='pill p-sch'>sin equipos</span>"
        own = "".join(dev_row(r) for r in sorted(n["own"], key=lambda r: (r["online"] == 1, r["name"].lower())))
        return (f"<details class='og'{' open' if n['level'] == 0 or n['off'] else ''} data-c='{qa(n['code'])}' "
                f"data-s='{qa((n['name'] + ' ' + n['code']).lower())}'><summary><span class='nm'>{escape(n['name'])}</span>"
                f"<span class='cnt'>({n['online']}/{n['total']})</span>{pills}<span class='code'>{escape(n['code'])}</span></summary>"
                + (f"<div class='devs'>{own}</div>" if own else "")
                + "".join(node(k) for k in kids[n["code"]]) + "</details>")
    return "".join(node(n) for n in nodes if n["level"] == 0)


def web_page(flash=None):
    now = int(time.time())
    snap, warn = load_snapshot(now)
    age = (now - int(snap["ts"])) if snap else None
    if not snap:
        chip = "<span class='chip'><span class='dot r'></span>Sin datos de DSS</span>"
    elif age > SNAPSHOT_MAX_AGE:
        chip = f"<span class='chip'><span class='dot o'></span>Datos desactualizados (hace {escape(fmt_dur(age))})</span>"
    else:
        chip = f"<span class='chip'><span class='dot'></span>En vivo · actualizado {escape(fmt_dt(snap['ts']))}</span>"
    h = [f"<!doctype html><html lang='es'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
         f"<title>Informes DSS Pro</title><style>{CSS}</style></head><body{' data-flash=1' if flash else ''}>"
         f"<header>{LOGO}<div class='t'>Informes de estado<small>DSS Pro</small></div><div class='sp'></div>"
         f"{chip}<span class='chip hide'>{escape(dt.datetime.now(TZ).strftime('%d/%m/%Y %H:%M'))}</span></header><main class='wrap'>"]
    if flash:
        kind, body = flash
        h.append(f"<div class='alert {'a-ok' if kind == 'ok' else 'a-warn'}'>{ICON_OK if kind == 'ok' else ICON_WARN}"
                 f"<div class='b'>{body}</div></div>")
    if warn and snap:
        h.append(f"<div class='alert a-warn'>{ICON_WARN}<div class='b'><b>Atención:</b> {escape(warn)}</div></div>")
    devs = [d for d in (snap["devices"] if snap else []) if not d.get("inter")]
    off = sorted((d for d in devs if d["online"] == 0), key=lambda x: x["name"].lower())
    rv = real_view(snap) if snap else None                       # total REAL de DSS, por tipo y organización
    on = rv["online"] if rv else 0
    offn = rv["offline_n"] if rv else 0
    pct = rv["pct"] if rv else None
    pathof = (lambda c: rv["org_path"].get(c or "", "-")) if rv else (lambda c: "-")
    pc = "var(--muted)" if pct is None else ("var(--green)" if pct >= 95 else "var(--orange)" if pct >= 80 else "var(--red)")
    stat = lambda label, val, color, sub="": (f"<div class='panel stat' style='--ac:{color}'><div class='l'>{label}</div>"
                                             f"<div class='v'>{val}</div><div class='s'>{sub}</div></div>")
    h.append("<div class='grid stats'>" +
             stat("Equipos en DSS", rv["total"] if rv else "-", "var(--blue)", "total real: cámaras, domos, NVR, XVR, NVD y otros") +
             stat("Online", on if snap else "-", "var(--green)", "responden en DSS") +
             stat("Offline", offn if snap else "-", "var(--red)" if offn else "var(--green)",
                  "requieren atención" if offn else "sin equipos caídos") +
             stat("% operativo", f"{pct}%" if pct is not None else "-", pc, "según el estado de DSS") + "</div>")

    # ---------- estado actual, en pestañas ----------
    onl = sorted((r for r in rv["real"] if r["online"] == 1), key=lambda r: r["name"].lower()) if rv else []
    default_tab = "off" if off else "org"
    tabs = [("off", f"Offline<span class='badge{' r' if off else ''}'>{len(off)}</span>"),
            ("org", "Organizaciones"), ("type", "Por tipo"), ("on", f"Online<span class='badge'>{len(onl)}</span>")]
    h.append("<div class='grid cols'><section class='panel'><div class='tabs'>" + "".join(
        f"<button type='button' class='tab{' on' if k == default_tab else ''}' data-tab='{k}'>{lbl}</button>" for k, lbl in tabs) + "</div>")

    def pane(k, body):
        h.append(f"<div class='tabpane{' on' if k == default_tab else ''}' data-pane='{k}'>{body}</div>")
    search = lambda i, ph="Buscar equipo...": f"<input id='{i}' class='search' placeholder='{ph}' autocomplete='off'>"

    if not snap:
        for k in ("off", "org", "type", "on"):
            pane(k, "<div class='empty'>Todavía no hay datos de DSS.</div>")
    else:
        # offline
        if off:
            rows = "".join(f"<tr><td>{escape(d['name'])}</td><td class='muted'>{escape(KIND_ES.get(d['kind'], d['kind']))}</td>"
                           f"<td class='muted'>{escape(pathof(d.get('org')))}</td><td class='mono'>{escape(d['ip'] or d['sn'] or '-')}</td>"
                           "<td><span class='pill p-off'>Offline</span></td></tr>" for d in off[:200])
            body = (f"<div class='tools'>{search('q')}</div><div class='scroll'><table id='off'><thead><tr><th>Equipo</th><th>Tipo</th>"
                    f"<th>Organización</th><th>IP / Serie</th><th>Estado</th></tr></thead><tbody>{rows}</tbody></table></div>"
                    + (f"<div class='pb muted'>... y {len(off) - 200} más (ver el informe completo)</div>" if len(off) > 200 else ""))
        else:
            body = f"<div class='empty'>{ICON_OK}<b>Todos los equipos están online</b>No hay nada que atender en este momento.</div>"
        if rv["offline_n"] != len(off):
            body += f"<p class='hint' style='padding:0 14px 12px'>{escape(group_note(rv))}</p>"
        pane("off", body)
        # organizaciones
        if rv["orgs"]:
            pane("org", f"<div class='tools'>{search('qt', 'Buscar organización, equipo o canal...')}"
                        "<button type='button' class='dl' id='exall'>Expandir todo</button>"
                        "<button type='button' class='dl' id='coall'>Contraer todo</button></div>"
                 "<div class='legend'>(online / total) por rama, incluyendo sus sub-organizaciones. Se abren solas las ramas con fallas; "
                 "los grabadores y decodificadores se despliegan para ver sus canales. Gris = apagado por diseño (unidad intermitente), no es falla.</div>"
                 f"<div class='og-tree'>{org_tree_html(rv['orgs'])}</div>")
        else:
            pane("org", "<div class='empty'>DSS no entregó el árbol de organizaciones.</div>")
        # por tipo
        pane("type", tbl_html(by_type_table(rv)) + (
            f"<p class='hint' style='padding:0 14px 12px'>Incluye {rv['standby_n']} unidad(es) intermitente(s) apagada(s) por diseño (unidades que se prenden y apagan, como UMSAT o DOTE): "
            "se cuentan en el total pero no son falla.</p>" if rv["standby_n"] else ""))
        # online
        if onl:
            rows = "".join(f"<tr><td>{escape(r['name'])}</td><td class='muted'>{escape(TYPE_ES.get(r.get('type'), 'Otro'))}</td>"
                           f"<td class='muted'>{escape(pathof(r.get('org')))}</td><td class='mono'>{escape(r['ip'] or r['sn'] or '-')}</td>"
                           f"<td class='mono'>{escape(r.get('model') or '-')}</td></tr>" for r in onl[:500])
            pane("on", f"<div class='tools'>{search('qo')}</div><div class='scroll'><table id='on'><thead><tr><th>Equipo</th><th>Tipo</th>"
                       f"<th>Organización</th><th>IP / Serie</th><th>Modelo</th></tr></thead><tbody>{rows}</tbody></table></div>"
                 + (f"<div class='pb muted'>... y {len(onl) - 500} más (lista completa en el Excel)</div>" if len(onl) > 500 else ""))
        else:
            pane("on", "<div class='empty'>No hay equipos online en este momento.</div>")
    h.append("</section>")

    # ---------- generar informe (siempre visible a la derecha) ----------
    opts = load_opts()
    n_off = sum(1 for k, v in opts["sections"].items() if bool(v) == (k in DEFAULT_OFF))
    custom = (f"Informe personalizado: {n_off} sección(es) cambiada(s), {len(opts['exclude'])} equipo(s) excluido(s)."
              if (n_off or opts["exclude"] or opts["note"]) else "Informe completo (sin personalizar).")
    h.append("<section class='panel gen'><div class='ph'><span>Generar informe</span></div><div class='pb'>"
             "<p class='hint' style='margin:0 0 10px'>Elegí el período, tocá <b>Generar</b> y descargalo abajo en PDF y Excel.</p>"
             "<form id='gen' method='post' action='/generate'><div class='seg'>"
             "<input type='radio' id='h12' name='hours' value='12' checked><label for='h12'>12 horas</label>"
             "<input type='radio' id='h24' name='hours' value='24'><label for='h24'>24 horas</label>"
             "<input type='radio' id='h72' name='hours' value='72'><label for='h72'>3 días</label></div>"
             f"<button id='go' class='btn' type='submit'>{ICON_DL} Generar informe</button></form>"
             "<a class='btn sec' href='/editor' style='text-decoration:none'>Personalizar qué lleva el informe</a>"
             f"<p class='hint'>{escape(custom)}</p></div></section></div>")

    # --- informes anteriores
    files = {}
    try:
        for n in os.listdir(OUT_DIR):
            if FILE_RE.match(n):
                base, ext = n.rsplit(".", 1)
                files.setdefault(base, {})[ext] = os.path.getmtime(os.path.join(OUT_DIR, n))
    except FileNotFoundError:
        pass
    h.append("<section class='panel'><form method='post' action='/delete' id='del' "
             "onsubmit=\"return confirm('¿Eliminar los informes seleccionados? No se puede deshacer.')\">"
             "<div class='ph'><span>Informes anteriores"
             f" <span class='sub'>· automáticos a las {escape(' y '.join(TIMES))}</span></span>"
             + ("<button class='dl danger' type='submit'>Eliminar seleccionados</button>" if files else "") + "</div>")
    if files:
        h.append("<div class='scroll'><table><thead><tr><th class='ck'><input type='checkbox' id='all' title='Seleccionar todos'></th>"
                 "<th>Fecha</th><th>Tipo</th><th>Descargar</th></tr></thead><tbody>")
        for base, ext in sorted(files.items(), key=lambda kv: file_ts(kv[0], max(kv[1].values())), reverse=True)[:100]:
            when = file_when(base, max(ext.values()))
            manual = "_manual_" in base
            h.append(f"<tr><td class='ck'><input type='checkbox' name='f' value='{qa(base)}'></td><td>{when}</td>"
                     f"<td><span class='pill {'p-man' if manual else 'p-sch'}'>{'A pedido' if manual else 'Programado'}</span></td>"
                     f"<td>{dl_buttons(base)}</td></tr>")
        h.append("</tbody></table></div>")
    else:
        h.append("<div class='empty'>Todavía no hay informes generados.</div>")
    h.append("</form>")
    h.append("</section></main>"
             f"<footer>Zona horaria {escape(TZ.key)} · los informes se conservan {KEEP_DAYS} días</footer>"
             f"<script>{JS}</script></body></html>")
    return "".join(h).encode("utf-8")


class WebHandler(BaseHTTPRequestHandler):
    server_version = "dss-report"

    def log_message(self, fmt, *args):
        log.debug("web: " + fmt, *args)

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
                         "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, kind, html):
        self._send(303, b"", extra={"Location": "/?m=" + put_flash(kind, html)})

    def _auth(self):
        h = self.headers.get("Authorization", "")
        user = pw = ""
        try:
            if h.startswith("Basic "):
                user, _, pw = base64.b64decode(h.split(" ", 1)[1]).decode().partition(":")
        except Exception:
            pass
        if hmac.compare_digest(user.encode(), WEB_USER.encode()) and hmac.compare_digest(pw.encode(), WEB_PASS.encode()):
            return True
        self._send(401, "Se necesita usuario y clave".encode(), "text/plain; charset=utf-8",
                   {"WWW-Authenticate": 'Basic realm="Informes DSS"'})
        return False

    def do_GET(self):
        if not self._auth():
            return
        u = urlparse(self.path)
        if u.path == "/":
            tok = parse_qs(u.query).get("m", [""])[0]
            return self._send(200, web_page(_flash.pop(tok, None)))
        if u.path == "/editor":
            snap, _ = load_snapshot(int(time.time()))
            opts = load_opts()
            names = sorted({d["name"] for d in (snap["devices"] if snap else [])} | set(opts["exclude"]), key=str.lower)
            return self._send(200, editor_page(opts, names))
        if u.path.startswith("/files/"):
            name = os.path.basename(u.path[len("/files/"):])
            full = os.path.join(OUT_DIR, name)
            if FILE_RE.match(name) and os.path.isfile(full):
                ctype = ("application/pdf" if name.endswith(".pdf")
                         else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                with open(full, "rb") as fh:
                    return self._send(200, fh.read(), ctype, {"Content-Disposition": f'attachment; filename="{name}"'})
        self._send(404, "No encontrado".encode(), "text/plain; charset=utf-8")

    def _same_origin(self):
        """Evita que otra página abierta en el navegador dispare acciones (CSRF)."""
        sf = self.headers.get("Sec-Fetch-Site")          # lo mandan los navegadores actuales: dato confiable
        if sf:
            return sf in ("same-origin", "none")
        host = self.headers.get("Host", "")
        for hdr in ("Origin", "Referer"):
            v = self.headers.get(hdr)
            if v:
                return urlparse(v).netloc == host
        return True

    def do_POST(self):
        if not self._auth():
            return
        if not self._same_origin():
            return self._send(403, "Origen no permitido".encode(), "text/plain; charset=utf-8")
        path = urlparse(self.path).path
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 262144)
        except ValueError:
            n = 0
        qs = parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True)
        try:
            hours = min(max(int((qs.get("hours") or ["12"])[0]), 1), 72)
        except ValueError:
            hours = 12
        if path == "/delete":
            removed = failed = 0
            for base in qs.get("f", [])[:500]:
                if not BASE_RE.match(base):
                    continue
                hit = False
                for ext in ("pdf", "xlsx"):
                    try:
                        os.remove(os.path.join(OUT_DIR, f"{base}.{ext}"))
                        hit = True
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        failed += 1
                        log.error("no se pudo borrar %s.%s: %s", base, ext, e)
                removed += hit
            log.info("informes borrados desde la web: %d (desde %s)", removed, self.client_address[0])
            msg = f"<b>{removed} informe(s) eliminado(s).</b>" if removed else "<b>No se eliminó ningún informe.</b>"
            return self._redirect("warn" if failed else "ok", msg + (f" {failed} archivo(s) no se pudieron borrar (permisos)." if failed else ""))
        if path == "/save":
            try:
                save_opts(opts_from_form(qs, load_opts()))
            except OSError as e:
                return self._redirect("warn", f"<b>No se pudieron guardar las opciones.</b> {escape(str(e)[:150])}")
            log.info("opciones del informe guardadas desde %s", self.client_address[0])
            return self._redirect("ok", "<b>Opciones guardadas.</b> Se usarán en los informes automáticos y de Telegram.")
        if path == "/fragment":
            opts = opts_from_form(qs, load_opts())
            if not _frag_sem.acquire(timeout=10):
                return self._send(503, b"<div class='alert a-warn'><div class='b'>Servidor ocupado, probando de nuevo...</div></div>")
            try:
                body = fragment_html(build_report(dt.datetime.now(TZ), hours, opts, cache=True)).encode("utf-8")
            except Exception as e:
                log.error("falló la vista previa: %s", redact(e))
                body = f"<div class='alert a-warn'><div class='b'><b>No se pudo armar la vista previa.</b> {escape(redact(e)[:200])}</div></div>".encode("utf-8")
            finally:
                _frag_sem.release()
            return self._send(200, body)
        if path != "/generate":
            return self._send(404, b"", "text/plain")
        opts = opts_from_form(qs, load_opts())
        if time.time() - _web_last["t"] < 20:
            return self._redirect("warn", "<b>Espere unos segundos</b> antes de pedir otro informe.")
        if not _gen_lock.acquire(blocking=False):
            return self._redirect("warn", "<b>Ya se está generando un informe.</b> Intente de nuevo en un momento.")
        try:
            _web_last["t"] = time.time()
            rep, files = make_files(dt.datetime.now(TZ), hours, tag="manual_", opts=opts)
        except Exception as e:
            log.error("falló el informe pedido por la web: %s", redact(e))
            return self._redirect("warn", f"<b>No se pudo generar el informe.</b> {escape(redact(e)[:200])}")
        finally:
            _gen_lock.release()
        base = os.path.basename(files[0]).rsplit(".", 1)[0]
        extra = ("<br><b>Atención:</b> el informe tiene datos incompletos (ver el aviso dentro del informe)."
                 if rep["warnings"] else "")
        log.info("informe pedido por la web (%s h) desde %s", hours, self.client_address[0])
        self._redirect("ok", f"<b>Informe listo</b> · últimas {hours} h<br><span class='muted'>"
                             f"{escape(summary_text(rep))}</span>{extra}<div class='act'>{dl_buttons(base)}</div>")


def start_web():
    if not WEB_PASS:
        log.error("REPORT_WEB_PORT está definido pero falta REPORT_WEB_PASSWORD: la página web NO se inicia")
        return
    srv = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), WebHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("página de informes en el puerto %s (usuario: %s)", WEB_PORT, WEB_USER)


def next_run(now):
    c = []
    for t in TIMES:
        h, m = map(int, t.split(":"))
        x = now.replace(hour=h, minute=m, second=0, microsecond=0)
        c.append(x if x > now else x + dt.timedelta(days=1))
    return min(c)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--now", action="store_true", help="generar y enviar ahora")
    ap.add_argument("--no-send", action="store_true", help="no enviar, solo generar los archivos")
    a = ap.parse_args()
    if a.now:
        run_job(dt.datetime.now(TZ), send=not a.no_send)
        return
    stop = {"v": False}
    for sg in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sg, lambda *_: stop.update(v=True))
    log.info("servicio de informes iniciado: horarios %s (%s), período de %s h",
             ", ".join(TIMES), TZ.key, PERIOD_H)
    if WEB_PORT:
        start_web()
    if TG_TOKEN and TG_ALLOWED_CHATS and TG_COMMANDS:
        threading.Thread(target=telegram_listener, args=(stop,), daemon=True).start()
    while not stop["v"]:
        target = next_run(dt.datetime.now(TZ))
        log.info("próximo informe: %s", target.strftime("%d/%m/%Y %H:%M"))
        while not stop["v"] and dt.datetime.now(TZ) < target:
            time.sleep(min(30, max(1.0, (target - dt.datetime.now(TZ)).total_seconds())))
        if stop["v"]:
            break
        try:
            run_job(target)
        except Exception as e:
            log.error("error generando el informe: %s", redact(e))
            notify_failure(redact(e))


if __name__ == "__main__":
    main()
