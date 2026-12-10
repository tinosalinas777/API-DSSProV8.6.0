#!/usr/bin/env python3
"""
sync_hosts.py - Crea en Zabbix los hosts que faltan según DSS.

Qué sincroniza:
  * equipos de DSS con IP (cámaras, domos, grabadores, decodificadores)
  * todos los grabadores XVR/NVR, aunque no tengan IP (alta por serie o virtuales)

Cómo detecta que un equipo YA existe en Zabbix (en este orden):
  1) inventario "Asset tag" = código DSS (ya vinculado antes)
  2) número de serie / MAC (inventario Serial number A o MAC address A)
  3) IP de la interfaz del host
IPs repetidas en DSS (ej. cámaras de escritorio) se omiten: hay que revisarlas a mano.

Por defecto NO modifica nada (solo muestra el plan). Con --apply:
  - crea los hosts que faltan (con ping ICMP si tienen IP, e inventario manual)
  - vincula los hosts existentes guardando el código DSS en "Asset tag"
    (sirve para cruzar luego el estado de DSS con el mapa de Grafana)
Las coordenadas NO se tocan: las cargás vos.

Uso (dentro del contenedor):
  docker compose run --rm dss-collector python sync_hosts.py            # plan
  docker compose run --rm dss-collector python sync_hosts.py --apply    # ejecutar
"""
import argparse, os, re, sys, unicodedata
from collections import Counter, defaultdict
import requests

LINK_FIELD = "asset_tag"      # campo de inventario donde se guarda el código DSS
SKIP_HOSTS = {"DSS Pro"}      # host del recolector: no se toca

def norm(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())

def ascii_name(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return (re.sub(r"[^A-Za-z0-9 _.\-]", "_", s).strip() or "dss")[:120]


class Zabbix:
    def __init__(self, url, token):
        self.url, self.token, self.n = url, token, 0
    def call(self, method, params):
        self.n += 1
        r = requests.post(self.url, json={"jsonrpc": "2.0", "method": method,
                          "params": params, "id": self.n}, timeout=60,
                          headers={"Content-Type": "application/json-rpc",
                                   "Authorization": f"Bearer {self.token}"})
        d = r.json()
        if "error" in d:
            raise RuntimeError(f"{method}: {d['error'].get('data') or d['error']}")
        return d["result"]


def load_hosts(z):
    res = z.call("host.get", {"output": ["hostid", "host", "name"],
                              "selectInterfaces": ["ip"],
                              "selectInventory": ["serialno_a", "macaddress_a", LINK_FIELD],
                              "selectHostGroups": ["name"]})
    hosts = []
    for h in res:
        if h["host"] in SKIP_HOSTS or h["name"] in SKIP_HOSTS:
            continue
        inv = h.get("inventory") or {}
        if isinstance(inv, list):
            inv = {}
        hosts.append({"id": h["hostid"], "host": h["host"], "name": h["name"],
                      "ips": {i["ip"] for i in h.get("interfaces", []) if i.get("ip")},
                      "serials": {norm(inv.get("serialno_a")), norm(inv.get("macaddress_a"))} - {""},
                      "link": (inv.get(LINK_FIELD) or "").strip(),
                      "inv_enabled": bool(inv)})
    return hosts


def wanted(d, include_virtual=False):
    if d["ident"] == "virtual":      # sin IP ni serie: no son equipos físicos (ej. 'Canal 41')
        return include_virtual and d["kind"] == "recorder"
    return (d["ident"] == "ip") or d["kind"] == "recorder"


def plan(devs, hosts, include_virtual=False):
    by_link = {h["link"]: h for h in hosts if h["link"]}
    by_serial, by_ip = defaultdict(list), defaultdict(list)
    for h in hosts:
        for s in h["serials"]:
            by_serial[s].append(h)
        for ip in h["ips"]:
            by_ip[ip].append(h)
    dss_ip_count = Counter(d["ip"] for d in devs if d["ip"])
    taken = {h["host"].lower() for h in hosts} | {h["name"].lower() for h in hosts}
    names = {h["name"].lower(): h for h in hosts}
    out = {"create": [], "link": [], "ok": [], "review": [], "skip": []}

    for d in devs:
        if d["ident"] == "virtual" and not include_virtual:
            out["skip"].append((d, "virtual (sin IP ni serie): se monitorea en el host DSS Pro"))
    for d in sorted((x for x in devs if wanted(x, include_virtual)), key=lambda x: x["name"].lower()):
        host, how = None, ""
        if d["code"] in by_link:
            host, how = by_link[d["code"]], "ya vinculado"
        if not host and len(norm(d["sn"])) >= 6 and len(by_serial.get(norm(d["sn"]), [])) == 1:
            host, how = by_serial[norm(d["sn"])][0], "serie"
        if not host and d["ip"] and dss_ip_count[d["ip"]] == 1 and len(by_ip.get(d["ip"], [])) == 1:
            host, how = by_ip[d["ip"]][0], "IP"
        if not host and d["ip"] and dss_ip_count[d["ip"]] > 1:
            out["skip"].append((d, f"IP {d['ip']} repetida en DSS ({dss_ip_count[d['ip']]} equipos)"))
            continue
        if not host and (len(by_serial.get(norm(d["sn"]), [])) > 1 or len(by_ip.get(d["ip"], [])) > 1):
            out["review"].append((d, "coincide con varios hosts de Zabbix"))
            continue
        if host and how == "serie" and d["ip"] and host["ips"] and d["ip"] not in host["ips"]:
            out["review"].append((d, f"coincide por serie con '{host['name']}' pero la IP difiere "
                                     f"(DSS {d['ip']} vs Zabbix {', '.join(sorted(host['ips']))})"))
            continue
        if host and how == "IP" and host["serials"] and len(norm(d["sn"])) >= 6 \
                and norm(d["sn"]) not in host["serials"]:
            out["review"].append((d, f"coincide por IP con '{host['name']}' pero la serie difiere "
                                     f"(DSS {d['sn']})"))
            continue
        if host:
            if host["link"] and host["link"] != d["code"]:
                out["review"].append((d, f"host '{host['name']}' ya está vinculado a otro código DSS ({host['link']})"))
            elif host["link"] == d["code"]:
                out["ok"].append((d, host, how))
            else:
                out["link"].append((d, host, how))
            continue
        if d["name"].lower() in names:
            out["review"].append((d, f"existe un host llamado igual ('{names[d['name'].lower()]['name']}') pero con otra IP/serie"))
            continue
        base_host, base_name = ascii_name(d["name"]), d["name"]
        host_tech = base_host if base_host.lower() not in taken else f"{base_host} {d['code']}"
        vis = base_name if base_name.lower() not in taken else f"{base_name} {d['code']}"
        taken |= {host_tech.lower(), vis.lower()}
        out["create"].append((d, host_tech, vis))
    return out


def report(p):
    print(f"\n=== A CREAR: {len(p['create'])} hosts ===")
    for d, ht, vis in p["create"]:
        print(f"  [{d['kind']:8}] {vis[:38]:38} ip={d['ip'] or '-':15} serie={d['sn'] or '-'}")
    print(f"\n=== A VINCULAR (host existente <- código DSS): {len(p['link'])} ===")
    for d, h, how in p["link"]:
        print(f"  '{h['name'][:30]}' <- '{d['name'][:30]}' (por {how}) DSS={d['ip'] or '-'} Zbx={','.join(sorted(h['ips'])) or '-'}")
    print(f"\n=== YA VINCULADOS: {len(p['ok'])} ===")
    print(f"\n=== REVISAR A MANO: {len(p['review'])} ===")
    for d, why in p["review"]:
        print(f"  {d['name'][:38]:38} -> {why}")
    print(f"\n=== OMITIDOS: {len(p['skip'])} ===")
    for d, why in p["skip"]:
        print(f"  {d['name'][:38]:38} -> {why}")


KIND_LABEL = {"camera": "Camara", "recorder": "XVR/NVR", "decoder": "Decodificador"}

def apply(z, p, a):
    if a.only == "link":
        p = dict(p, create=[])
    elif a.only == "create":
        p = dict(p, link=[])
    group_ids = {}
    def gid(name):
        if name not in group_ids:
            r = z.call("hostgroup.get", {"filter": {"name": [name]}, "output": ["groupid"]})
            group_ids[name] = r[0]["groupid"] if r else z.call("hostgroup.create", {"name": name})["groupids"][0]
        return group_ids[name]
    tpl = z.call("template.get", {"filter": {"host": [a.template]}, "output": ["templateid"]})
    if not tpl:
        sys.exit(f"No existe el template '{a.template}'")
    tpl_id = tpl[0]["templateid"]
    dss_tpl = z.call("template.get", {"filter": {"host": [a.dss_template]}, "output": ["templateid"]})
    if not dss_tpl:
        print(f"AVISO: no existe la plantilla '{a.dss_template}': los hosts nuevos no la reciben "
              "(importar zabbix/template_dss_device.yaml y luego usar --attach-dss-template)")
    group_of = {"camera": a.group_cameras, "recorder": a.group_recorders, "decoder": a.group_decoders}
    ok = fail = 0
    for d, ht, vis in p["create"]:
        params = {
            "host": ht, "name": vis,
            "groups": [{"groupid": gid(group_of[d["kind"]])}],
            "tags": [{"tag": "source", "value": "dss"}, {"tag": "dss_kind", "value": d["kind"]}],
            "inventory_mode": 0,
            "inventory": {"serialno_a": d["sn"], "type": KIND_LABEL[d["kind"]],
                          "name": d["name"], LINK_FIELD: d["code"]},
        }
        params["templates"] = [{"templateid": dss_tpl[0]["templateid"]}] if dss_tpl else []
        if d["ip"]:
            params["interfaces"] = [{"type": 1, "main": 1, "useip": 1, "ip": d["ip"],
                                     "dns": "", "port": "10050"}]
            params["templates"].append({"templateid": tpl_id})
        try:
            z.call("host.create", params); ok += 1
            print(f"  OK     creado: {vis}")
        except RuntimeError as e:
            fail += 1; print(f"  ERROR  {vis}: {e}")
    for d, h, how in p["link"]:
        params = {"hostid": h["id"], "inventory": {LINK_FIELD: d["code"]}}
        if not h["inv_enabled"]:
            params["inventory_mode"] = 0
        try:
            z.call("host.update", params); ok += 1
            print(f"  OK     vinculado: {h['name']}")
        except RuntimeError as e:
            fail += 1; print(f"  ERROR  {h['name']}: {e}")
    print(f"\nListo: {ok} operaciones OK, {fail} con error.")


def fix_noip(z, a):
    """Quita la plantilla de ping de los hosts vinculados a DSS que NO tienen IP real.
    Sin IP el ping siempre falla (falsos positivos); su estado sale de DSS."""
    res = z.call("host.get", {"output": ["hostid", "name"],
                              "selectParentTemplates": ["templateid", "name"],
                              "selectInterfaces": ["ip", "dns", "useip"],
                              "selectInventory": [LINK_FIELD]})
    cands = []
    for h in res:
        inv = h.get("inventory") or {}
        if isinstance(inv, list) or not (inv.get(LINK_FIELD) or "").strip():
            continue                                   # no vinculado a DSS: no se toca
        real = [i for i in h.get("interfaces", [])
                if (i.get("useip") == "1" and i.get("ip") not in ("", "127.0.0.1", "0.0.0.0", None))
                or (i.get("useip") == "0" and i.get("dns"))]
        if real:
            continue                                   # tiene IP/DNS real: el ping es válido
        tp = [t for t in h.get("parentTemplates", []) if t["name"] == a.template]
        if tp:
            cands.append((h, tp[0]))
    print(f"\n=== HOSTS DSS SIN IP CON '{a.template}': {len(cands)} ===")
    for h, _ in cands:
        print(f"  {h['name']}")
    if not a.apply:
        print("\n(Modo prueba: no se modificó nada. Agregá --apply para quitarles la plantilla.)")
        return
    ok = fail = 0
    for h, t in cands:
        try:
            z.call("host.update", {"hostid": h["hostid"], "templates_clear": [{"templateid": t["templateid"]}]})
            ok += 1; print(f"  OK     plantilla quitada: {h['name']}")
        except RuntimeError as e:
            fail += 1; print(f"  ERROR  {h['name']}: {e}")
    print(f"\nListo: {ok} OK, {fail} con error.")


def attach_dss_template(z, a):
    """Agrega la plantilla DSS Device a todos los hosts vinculados a DSS (Asset tag cargado)."""
    tpl = z.call("template.get", {"filter": {"host": [a.dss_template]}, "output": ["templateid"]})
    if not tpl:
        sys.exit(f"No existe la plantilla '{a.dss_template}'. Importar zabbix/template_dss_device.yaml primero.")
    tid = tpl[0]["templateid"]
    res = z.call("host.get", {"output": ["hostid", "name"],
                              "selectParentTemplates": ["templateid", "name"],
                              "selectInventory": [LINK_FIELD],
                              "filter": {"flags": "0"}})
    cands = []
    for h in res:
        inv = h.get("inventory") or {}
        if isinstance(inv, list) or not (inv.get(LINK_FIELD) or "").strip():
            continue
        cur = h.get("parentTemplates", [])
        if any(t["templateid"] == tid for t in cur):
            continue
        cands.append((h, [t["templateid"] for t in cur]))
    print(f"\n=== HOSTS VINCULADOS A DSS SIN LA PLANTILLA '{a.dss_template}': {len(cands)} ===")
    for h, _ in cands:
        print(f"  {h['name']}")
    if not a.apply:
        print("\n(Modo prueba: no se modificó nada. Agregá --apply para vincular la plantilla.)")
        return
    ok = fail = 0
    for h, cur in cands:
        try:
            z.call("host.update", {"hostid": h["hostid"],
                                   "templates": [{"templateid": t} for t in cur + [tid]]})
            ok += 1; print(f"  OK     {h['name']}")
        except RuntimeError as e:
            fail += 1; print(f"  ERROR  {h['name']}: {e}")
    print(f"\nListo: {ok} OK, {fail} con error.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="ejecutar (por defecto solo muestra el plan)")
    ap.add_argument("--fix-noip", action="store_true",
                    help="quitar la plantilla de ping a hosts DSS sin IP (con --apply ejecuta)")
    ap.add_argument("--attach-dss-template", action="store_true",
                    help="vincular la plantilla DSS Device a los hosts ya vinculados a DSS")
    ap.add_argument("--dss-template", default="DSS Device")
    ap.add_argument("--only", choices=["create", "link"], help="con --apply: ejecutar solo una parte")
    ap.add_argument("--include-virtual", action="store_true", help="también crear grabadores virtuales")
    ap.add_argument("--template", default="ICMP Ping")
    ap.add_argument("--group-cameras", default="Domos")
    ap.add_argument("--group-recorders", default="Grabadores")
    ap.add_argument("--group-decoders", default="Decodificadores")
    a = ap.parse_args()
    url = os.getenv("ZBX_API_URL", "http://zabbix-web:8080/api_jsonrpc.php")
    token = os.getenv("ZBX_API_TOKEN") or sys.exit("Falta ZBX_API_TOKEN en el .env")
    z = Zabbix(url, token)
    if a.fix_noip:
        return fix_noip(z, a)
    if a.attach_dss_template:
        return attach_dss_template(z, a)
    from collector import (DSS, normalize, load_groups, apply_groups, load_intermittent, mark_intermittent,
                           org_tree, org_ancestors, load_org_names)   # reutiliza el login de DSS, los grupos y el árbol de organizaciones
    dss = DSS(); dss.login()
    units = load_intermittent()
    anc = org_ancestors(org_tree(dss), load_org_names())          # para 'match_org' (p. ej. todo lo que cuelga de DOTE)
    raw = mark_intermittent([normalize(d) for d in dss.devices()], units, anc)
    devs = apply_groups(raw, load_groups())
    devs = [d for d in mark_intermittent(devs, units, anc) if not d.get("inter_unit")]   # unidades intermitentes (UMSAT, DOTE...): sin host en Zabbix
    p = plan(devs, load_hosts(z), a.include_virtual)
    report(p)
    if a.apply:
        print("\n--- APLICANDO ---")
        apply(z, p, a)
    else:
        print("\n(Modo prueba: no se modificó nada. Agregá --apply para ejecutar.)")

if __name__ == "__main__":
    main()
