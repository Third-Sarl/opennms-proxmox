#!/usr/bin/env python3
"""
proxmox2opennms - Import des VM (QEMU), conteneurs (LXC) et hyperviseurs Proxmox VE dans OpenNMS.

Equivalent pour Proxmox du handler vmware:// d'OpenNMS :
  1. interroge l'API Proxmox VE avec un token en lecture seule ;
  2. recupere les IP via le QEMU Guest Agent / les interfaces LXC (repli : cloud-init / netX,
     puis derniere IP connue) ;
  3. construit une requisition OpenNMS (model-import XML) ;
  4. la pousse via l'API REST d'OpenNMS et lance l'import (mode "rest", par defaut),
     ou l'ecrit dans un fichier (mode "file").

Garde-fous : aucune requisition vide n'est poussee, une chute brutale du nombre de noeuds
bloque le push (max_removal_pct) et une VM qui perd temporairement son IP garde la derniere connue.

Python 3.10+ - bibliotheque standard uniquement.

  proxmox2opennms.py -c /opt/opennms/etc/proxmox2opennms.ini     # synchronise tous les clusters
  proxmox2opennms.py -c ... --dry-run -v                         # affiche le XML, ne pousse rien
  proxmox2opennms.py -c ... --only DLA                           # une seule section [cluster:DLA]
  proxmox2opennms.py -c ... --init-foreign-source                # cree/maj les foreign sources
"""

import argparse
import base64
import configparser
import datetime
import fnmatch
import ipaddress
import json
import logging
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from xml.dom import minidom
from xml.etree import ElementTree as ET

__version__ = "1.0.0"
NS = "http://xmlns.opennms.org/xsd/config/model-import"
FS_NS = "http://xmlns.opennms.org/xsd/config/foreign-source"
log = logging.getLogger("proxmox2opennms")


# --------------------------------------------------------------------------- utilitaires
def as_bool(value, default=False):
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "oui", "on")


def as_list(value):
    if not value:
        return []
    return [v.strip() for v in str(value).split(",") if v.strip()]


def ssl_context(verify, cafile=None):
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return ssl.create_default_context(cafile=cafile or None)


# --------------------------------------------------------------------------- client Proxmox
class ProxmoxAPI:
    def __init__(self, host, port, token_id, token_secret, verify=True, cafile=None, timeout=15):
        self.base = f"https://{host}:{port}/api2/json"
        self.headers = {"Authorization": f"PVEAPIToken={token_id}={token_secret}"}
        self.ctx = ssl_context(verify, cafile)
        self.timeout = timeout

    def get(self, path, params=None, quiet=False):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self.headers)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as r:
                return json.load(r).get("data")
        except urllib.error.HTTPError as e:
            # Ex. : 500 "QEMU guest agent is not running" -> pas bloquant
            if quiet:
                log.debug("GET %s -> HTTP %s", path, e.code)
                return None
            raise


# --------------------------------------------------------------------------- extraction des IP
def _cidr_ip(value):
    """'10.1.2.3/24' -> '10.1.2.3' ; 'dhcp' / 'manual' -> None"""
    if not value or value in ("dhcp", "manual", "auto"):
        return None
    return value.split("/")[0]


def _parse_kv(s):
    """'name=eth0,bridge=vmbr0,ip=10.0.0.5/24,gw=10.0.0.1' -> dict"""
    out = {}
    for part in (s or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def qemu_ips(api, node, vmid):
    """Liste de (interface, ip) pour une VM QEMU."""
    ips = []
    data = api.get(f"/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces", quiet=True)
    if data and isinstance(data, dict):
        for iface in data.get("result", []):
            for a in iface.get("ip-addresses", []) or []:
                if a.get("ip-address-type") == "ipv4":
                    ips.append((iface.get("name", "?"), a.get("ip-address")))
    if ips:
        return ips, "guest-agent"
    # Repli : configuration cloud-init (ipconfigN)
    cfg = api.get(f"/nodes/{node}/qemu/{vmid}/config", quiet=True) or {}
    for k in sorted(cfg):
        if k.startswith("ipconfig"):
            ip = _cidr_ip(_parse_kv(cfg[k]).get("ip"))
            if ip:
                ips.append((k.replace("ipconfig", "net"), ip))
    return ips, "cloud-init" if ips else "none"


def lxc_ips(api, node, vmid):
    """Liste de (interface, ip) pour un conteneur LXC."""
    ips = []
    data = api.get(f"/nodes/{node}/lxc/{vmid}/interfaces", quiet=True)
    if data and isinstance(data, list):
        for iface in data:
            ip = _cidr_ip(iface.get("inet"))
            if ip:
                ips.append((iface.get("name", "?"), ip))
    if ips:
        return ips, "lxc-interfaces"
    cfg = api.get(f"/nodes/{node}/lxc/{vmid}/config", quiet=True) or {}
    for k in sorted(cfg):
        if k.startswith("net") and k[3:].isdigit():
            kv = _parse_kv(cfg[k])
            ip = _cidr_ip(kv.get("ip"))
            if ip:
                ips.append((kv.get("name", k), ip))
    return ips, "lxc-config" if ips else "none"


def select_ips(candidates, networks, exclude_ifaces, all_ips):
    """Filtre les IP candidates ; la 1re retenue devient l'interface primaire."""
    nets = [ipaddress.ip_network(n, strict=False) for n in networks]
    kept, seen = [], set()
    for iface, ip in candidates:
        if any(fnmatch.fnmatch(iface, pat) for pat in exclude_ifaces):
            continue
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified or ip in seen:
            continue
        if nets and not any(addr in n for n in nets):
            continue
        seen.add(ip)
        kept.append((iface, ip))
    return kept if all_ips else kept[:1]


# --------------------------------------------------------------------------- construction requisition
def build_requisition(api, cfg, name, state=None):
    """state : {foreign_id: [[iface, ip], ...]} - dernieres IP connues, mis a jour en place."""
    state = state if state is not None else {}
    networks = as_list(cfg.get("networks"))
    exclude = as_list(cfg.get("exclude_ifaces", "lo,docker*,veth*,br-*,cni*,flannel*,cali*,virbr*,tun*,tap*"))
    all_ips = as_bool(cfg.get("all_ips"), False)
    require_tag = (cfg.get("require_tag") or "").strip().lower()
    only_running = as_bool(cfg.get("only_running"), True)
    include_lxc = as_bool(cfg.get("include_lxc"), True)
    include_hosts = as_bool(cfg.get("include_hosts"), False)
    keep_without_ip = as_bool(cfg.get("keep_without_ip"), False)
    tags_as_cat = as_bool(cfg.get("tags_as_categories"), True)
    static_cats = as_list(cfg.get("categories"))
    location = (cfg.get("location") or "").strip()
    label_suffix = cfg.get("label_suffix", "")

    nodes = []  # dicts prets a serialiser

    # --- hyperviseurs Proxmox eux-memes
    if include_hosts:
        status = api.get("/cluster/status") or []
        for item in status:
            if item.get("type") == "node" and item.get("ip"):
                nodes.append({
                    "foreign_id": f"host-{item['name']}",
                    "label": item["name"] + label_suffix,
                    "ips": [("mgmt", item["ip"])],
                    "categories": static_cats + ["Proxmox-Host"],
                    "assets": {"description": "Hyperviseur Proxmox VE", "vendor": "Proxmox"},
                    "meta": {"pve-type": "host", "pve-online": str(item.get("online", ""))},
                })

    # --- VM et conteneurs
    resources = api.get("/cluster/resources", {"type": "vm"}) or []
    stats = {"total": 0, "skipped_tag": 0, "skipped_state": 0, "no_ip": 0, "kept": 0}
    for r in sorted(resources, key=lambda x: x.get("vmid", 0)):
        stats["total"] += 1
        vtype, vmid, node, vname = r.get("type"), r.get("vmid"), r.get("node"), r.get("name") or f"vm{r.get('vmid')}"
        tags = [t for t in (r.get("tags") or "").replace(",", ";").split(";") if t]

        if r.get("template"):
            continue
        if vtype == "lxc" and not include_lxc:
            continue
        if require_tag and require_tag not in [t.lower() for t in tags]:
            stats["skipped_tag"] += 1
            continue
        if only_running and r.get("status") != "running":
            stats["skipped_state"] += 1
            continue

        if vtype == "qemu":
            cand, src = qemu_ips(api, node, vmid)
        else:
            cand, src = lxc_ips(api, node, vmid)
        ips = select_ips(cand, networks, exclude, all_ips)
        fid = f"{vtype}-{vmid}"
        if ips:
            state[fid] = [list(x) for x in ips]
        elif fid in state:
            # VM toujours presente mais IP momentanement introuvable (agent pas pret, reboot...) :
            # on garde la derniere IP connue pour ne PAS supprimer le noeud dans OpenNMS
            ips = [tuple(x) for x in state[fid]]
            log.warning("%s %s (%s) : pas d'IP actuellement (source=%s, candidates=%s) -> derniere IP connue %s conservee",
                        vtype, vmid, vname, src, cand, ips[0][1])
            src = "cache"
        else:
            stats["no_ip"] += 1
            log.warning("%s %s (%s) : aucune IP exploitable (source=%s, candidates=%s)",
                        vtype, vmid, vname, src, cand)
            if not keep_without_ip:
                continue

        cats = list(static_cats) + ["Proxmox-VM" if vtype == "qemu" else "Proxmox-LXC"]
        if tags_as_cat:
            cats += [t for t in tags if t.lower() != require_tag]

        nodes.append({
            "foreign_id": fid,
            "label": vname + label_suffix,
            "ips": ips,
            "categories": cats,
            "assets": {
                "description": f"Proxmox {vtype.upper()} {vmid} sur {node}",
                "cpu": str(r.get("maxcpu", "")),
                "ram": f"{int(r.get('maxmem', 0)) // (1024 * 1024)} MB" if r.get("maxmem") else "",
                "comment": ";".join(tags),
                "vendor": "Proxmox",
            },
            "meta": {
                "pve-vmid": str(vmid), "pve-node": node, "pve-type": vtype,
                "pve-pool": r.get("pool", ""), "pve-tags": ";".join(tags), "pve-ip-source": src,
            },
        })
        stats["kept"] += 1

    log.info("[%s] VM/CT vues=%d retenues=%d ignorees(tag)=%d ignorees(etat)=%d sans IP=%d | hotes=%d",
             name, stats["total"], stats["kept"], stats["skipped_tag"], stats["skipped_state"],
             stats["no_ip"], len(nodes) - stats["kept"])

    # --- serialisation XML (ordre XSD : interface, category, asset, meta-data)
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
    root = ET.Element("model-import", {"xmlns": NS, "foreign-source": name, "date-stamp": stamp})
    for n in nodes:
        attrs = {"foreign-id": n["foreign_id"], "node-label": n["label"]}
        if location:
            attrs["location"] = location
        el = ET.SubElement(root, "node", attrs)
        for i, (iface, ip) in enumerate(n["ips"]):
            ET.SubElement(el, "interface", {"ip-addr": ip, "descr": iface,
                                            "snmp-primary": "P" if i == 0 else "N", "status": "1"})
        for c in dict.fromkeys(n["categories"]):  # dedoublonnage, ordre conserve
            ET.SubElement(el, "category", {"name": c})
        for k, v in n["assets"].items():
            if v:
                ET.SubElement(el, "asset", {"name": k, "value": v[:255]})
        for k, v in n["meta"].items():
            if v:
                ET.SubElement(el, "meta-data", {"context": "requisition", "key": k, "value": v})
    raw = ET.tostring(root, encoding="unicode")
    return minidom.parseString(raw).toprettyxml(indent="  ", encoding="UTF-8").decode("utf-8"), len(nodes)


DEFAULT_DETECTORS = [
    ("ICMP", "org.opennms.netmgt.provision.detector.icmp.IcmpDetector", {}),
    ("SNMP", "org.opennms.netmgt.provision.detector.snmp.SnmpDetector", {}),
    ("SSH", "org.opennms.netmgt.provision.detector.ssh.SshDetector", {}),
    ("HTTP", "org.opennms.netmgt.provision.detector.simple.HttpDetector", {}),
    ("HTTPS", "org.opennms.netmgt.provision.detector.simple.HttpsDetector", {}),
    ("MS-RDP", "org.opennms.netmgt.provision.detector.simple.TcpDetector", {"port": "3389"}),
    ("Proxmox-API", "org.opennms.netmgt.provision.detector.simple.TcpDetector", {"port": "8006"}),
]


def build_foreign_source(name, template=None, scan_interval="1d"):
    """Foreign source : depuis un modele XML ({name} remplace) ou les detecteurs par defaut."""
    if template:
        with open(template, encoding="utf-8") as f:
            return f.read().replace("{name}", name)
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
    root = ET.Element("foreign-source", {"xmlns": FS_NS, "name": name, "date-stamp": stamp})
    ET.SubElement(root, "scan-interval").text = scan_interval
    dets = ET.SubElement(root, "detectors")
    for dname, cls, params in DEFAULT_DETECTORS:
        d = ET.SubElement(dets, "detector", {"name": dname, "class": cls})
        for k, v in params.items():
            ET.SubElement(d, "parameter", {"key": k, "value": v})
    pols = ET.SubElement(root, "policies")
    # Seules les IP de la requisition sont gardees (pas docker0, veth... decouverts par SNMP)
    pol = ET.SubElement(pols, "policy", {"name": "Pas-IP-decouvertes",
                                         "class": "org.opennms.netmgt.provision.persist.policies.MatchingIpInterfacePolicy"})
    ET.SubElement(pol, "parameter", {"key": "action", "value": "DO_NOT_PERSIST"})
    ET.SubElement(pol, "parameter", {"key": "matchBehavior", "value": "NO_PARAMETERS"})
    raw = ET.tostring(root, encoding="unicode")
    return minidom.parseString(raw).toprettyxml(indent="  ", encoding="UTF-8").decode("utf-8")


def removal_blocked(previous, current, max_pct):
    """True si le nombre de noeuds chute de plus de max_pct % par rapport au dernier push."""
    if not previous or max_pct <= 0 or current >= previous:
        return False
    return (previous - current) * 100.0 / previous > max_pct


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- client OpenNMS
class OpenNMS:
    def __init__(self, url, user, password, verify=True, cafile=None, timeout=30):
        self.base = url.rstrip("/") + "/rest"
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.auth = {"Authorization": f"Basic {token}"}
        self.ctx = ssl_context(verify, cafile) if url.startswith("https") else None
        self.timeout = timeout

    def _call(self, method, path, body=None, ctype="application/xml"):
        headers = dict(self.auth)
        data = None
        if body is not None:
            data = body.encode("utf-8")
            headers["Content-Type"] = ctype
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(req, context=self.ctx, timeout=self.timeout) as r:
            return r.status

    def push_requisition(self, xml):
        return self._call("POST", "/requisitions", xml)

    def push_foreign_source(self, xml):
        return self._call("POST", "/foreignSources", xml)

    def import_requisition(self, name, rescan="dbonly"):
        q = urllib.parse.urlencode({"rescanExisting": rescan})
        return self._call("PUT", f"/requisitions/{urllib.parse.quote(name)}/import?{q}", "")


# --------------------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description="Import Proxmox VE -> requisition OpenNMS")
    p.add_argument("-c", "--config", default="/opt/opennms/etc/proxmox2opennms.ini")
    p.add_argument("--only", help="ne traiter que la section [cluster:<nom>]")
    p.add_argument("--dry-run", action="store_true", help="affiche le XML sans pousser ni importer")
    p.add_argument("--no-import", action="store_true", help="pousse la requisition sans lancer l'import")
    p.add_argument("--force", action="store_true", help="ignore le garde-fou max_removal_pct pour ce lancement")
    p.add_argument("--init-foreign-source", action="store_true",
                   help="cree/met a jour la foreign source de chaque requisition puis quitte")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    a = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    if not os.path.exists(a.config):
        log.error("Fichier de configuration introuvable : %s", a.config)
        return 2
    ini = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
    ini.read(a.config, encoding="utf-8")

    onms = None
    ocfg = ini["opennms"] if ini.has_section("opennms") else {}
    mode = ocfg.get("mode", "rest").strip().lower() if ocfg else "file"
    if mode not in ("rest", "file"):
        log.error("[opennms] mode doit valoir 'rest' ou 'file'")
        return 2
    if not a.dry_run and mode == "rest":
        o = ocfg
        onms = OpenNMS(o["url"], o["username"], o["password"],
                       verify=as_bool(o.get("verify_tls"), True), cafile=o.get("ca_file"))
        rescan = o.get("rescan_existing", "dbonly")

    rc = 0
    for section in ini.sections():
        if not section.startswith("cluster:"):
            continue
        cname = section.split(":", 1)[1]
        if a.only and a.only != cname:
            continue
        c = ini[section]
        req_name = c.get("requisition", f"Proxmox-{cname}")
        if a.init_foreign_source:
            fs = build_foreign_source(req_name, c.get("foreign_source_template") or ocfg.get("foreign_source_template"))
            if a.dry_run or mode != "rest":
                print(fs)
            else:
                try:
                    onms.push_foreign_source(fs)
                    log.info("[%s] foreign source creee/mise a jour", req_name)
                except Exception as e:  # noqa: BLE001
                    log.error("[%s] foreign source : %s", req_name, e)
                    rc = 1
            continue
        try:
            api = ProxmoxAPI(c["host"], c.get("port", "8006"), c["token_id"], c["token_secret"],
                             verify=as_bool(c.get("verify_tls"), True), cafile=c.get("ca_file"))
            state_file = c.get("state_file") or os.path.join(
                os.path.dirname(os.path.abspath(a.config)), f".proxmox2opennms-{req_name}.state.json")
            try:
                with open(state_file, encoding="utf-8") as f:
                    state = json.load(f)
            except (FileNotFoundError, ValueError):
                state = {}
            xml, count = build_requisition(api, c, req_name, state)

            if a.dry_run:
                print(xml)
                continue
            if count == 0 and not as_bool(c.get("allow_empty"), False):
                # Securite : une requisition vide supprimerait tous les noeuds a l'import
                log.error("[%s] 0 noeud : rien n'est ecrit ni pousse (allow_empty=true pour forcer)", req_name)
                rc = 1
                continue

            meta = state.setdefault("__meta__", {})
            max_pct = float(c.get("max_removal_pct", "50"))
            if removal_blocked(meta.get("last_count"), count, max_pct) and not a.force:
                log.error("[%s] %d noeuds au lieu de %d au dernier passage (> %.0f %% de baisse) : push bloque. "
                          "Verifiez Proxmox puis relancez avec --force si c'est voulu.",
                          req_name, count, meta["last_count"], max_pct)
                rc = 1
                continue
            meta["last_count"] = count
            meta["last_run"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")

            out_dir = c.get("output_dir") or (ocfg.get("output_dir") if mode == "file" else None)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
                path = os.path.join(out_dir, f"{req_name}.xml")
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(xml)
                os.replace(tmp, path)  # ecriture atomique : Provisiond ne lit jamais un fichier partiel
                log.info("[%s] requisition ecrite : %s (%d noeuds)", req_name, path, count)

            if mode == "file":
                save_state(state_file, state)
                continue  # Provisiond importe le fichier selon son cron (provisiond-configuration.xml)
            onms.push_requisition(xml)
            save_state(state_file, state)  # etat enregistre seulement si OpenNMS a accepte la requisition
            log.info("[%s] requisition poussee (%d noeuds)", req_name, count)
            if not a.no_import:
                onms.import_requisition(req_name, rescan)
                log.info("[%s] import lance (rescanExisting=%s)", req_name, rescan)
        except urllib.error.HTTPError as e:
            log.error("[%s] HTTP %s sur %s : %s", req_name, e.code, e.url, e.read()[:300])
            rc = 1
        except Exception as e:  # noqa: BLE001
            log.error("[%s] echec : %s", req_name, e)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
