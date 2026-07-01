#!/usr/bin/env python3
"""
=============================================================
  MIGRAÇÃO COMPLETA ZABBIX (ANTIGO -> NOVO), EM UM PASSO SÓ
  Roda no servidor NOVO. Conecta na API do Zabbix ANTIGO,
  puxa tudo, e já importa direto no Zabbix NOVO (local).

  Uso:
    pip install requests --break-system-packages
    python3 migrate_zabbix_full.py            # migração completa
    python3 migrate_zabbix_full.py --check     # só testa a comunicação (não migra nada)

  unificados para rodar em um único fluxo (sem passo manual de
  Baseado nos scripts zabbix_export_64.py + zabbix_import_74.py,
  copiar arquivos entre servidores). Uma cópia de backup de tudo
  que foi puxado do antigo é salva localmente antes de importar.
=============================================================
ORDEM DE MIGRAÇÃO (respeita dependências):
  1. Global Regular Expressions
  2. Host Groups
  3. Template Groups
  4. Value Maps (globais)
  5. Proxies
  6. Templates (XML — via configuration.export/import)
  7. Hosts (XML — via configuration.export/import)
  8. Media Types
  9. User Groups
 10. Usuários (senha temporária — API não exporta senha)
 11. Global Scripts
 12. Auto-discovery Rules
 13. Actions (alertas/notificações)
 14. Manutenções
 15. Network Maps (XML)
 16. Event Correlations
 17. SLA / SLM
 18. Dashboards (apenas relatório — revisão manual recomendada)
=============================================================
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    print("Faltou instalar a lib 'requests'. Rode:")
    print("  pip install requests --break-system-packages")
    sys.exit(1)

# ============================================================
# CONFIGURAÇÕES — ajuste antes de rodar
# ============================================================

# Zabbix ANTIGO (origem)
OLD_URL  = "http://192.168.6.246/zabbix/api_jsonrpc.php"
OLD_USER = "Admin"
OLD_PASS = "ALTERAR"

# Zabbix NOVO (destino — normalmente localhost/IP da máquina onde este script roda)
NEW_URL  = "http://localhost/api_jsonrpc.php"
NEW_USER = "Admin"
NEW_PASS = "ALTERAR"

VERIFY_SSL = False   # True se os certificados forem válidos

# Senha temporária para os usuários recriados no novo Zabbix
DEFAULT_USER_PASS = "Zabbix@Migrate2026!"

# Se True, pula objetos que já existem no destino (não sobrescreve)
SKIP_EXISTING = True

# Pasta local de backup de tudo que for puxado do Zabbix antigo
BACKUP_DIR = f"zabbix_migration_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

# ============================================================


class ZabbixAPI:
    def __init__(self, url, user, password, verify_ssl=False, label=""):
        self.url = url
        self.verify_ssl = verify_ssl
        self.auth_token = None
        self.label = label
        self._id = 1
        self._login(user, password)

    # Métodos que a API do Zabbix exige serem chamados SEM o parâmetro "auth"
    NO_AUTH_METHODS = {"apiinfo.version", "user.login"}

    def _call(self, method, params=None):
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": self._id}
        if self.auth_token and method not in self.NO_AUTH_METHODS:
            payload["auth"] = self.auth_token
        self._id += 1
        resp = requests.post(self.url, json=payload, verify=self.verify_ssl, timeout=120,
                              headers={"Content-Type": "application/json"})
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"API Error [{method}]: {data['error']}")
        return data.get("result")

    def _login(self, user, password):
        result = self._call("user.login", {"username": user, "password": password})
        self.auth_token = result
        print(f"[OK] Login em {self.label} realizado.")

    def logout(self):
        try:
            self._call("user.logout")
        except Exception:
            pass

    def get_version(self):
        return self._call("apiinfo.version")

    def export_config(self, obj_type, ids, fmt="xml"):
        return self._call("configuration.export", {"options": {obj_type: ids}, "format": fmt, "prettyprint": True})

    def import_xml(self, xml_content, rules=None):
        if rules is None:
            rules = {
                "discoveryRules":   {"createMissing": True, "updateExisting": True, "deleteMissing": False},
                "graphs":           {"createMissing": True, "updateExisting": True, "deleteMissing": False},
                "groups":           {"createMissing": True},
                "hosts":            {"createMissing": True, "updateExisting": True},
                "httptests":        {"createMissing": True, "updateExisting": True, "deleteMissing": False},
                "images":           {"createMissing": True, "updateExisting": True},
                "items":            {"createMissing": True, "updateExisting": True, "deleteMissing": False},
                "maps":             {"createMissing": True, "updateExisting": True},
                "templateDashboards": {"createMissing": True, "updateExisting": True, "deleteMissing": False},
                "templateLinkage":  {"createMissing": True},
                "templates":        {"createMissing": True, "updateExisting": True},
                "triggers":         {"createMissing": True, "updateExisting": True, "deleteMissing": False},
                "valueMaps":        {"createMissing": True, "updateExisting": True},
            }
        return self._call("configuration.import", {"format": "xml", "rules": rules, "source": xml_content})

    # ── finders (destino) ──
    def find(self, method, filt, out):
        r = self._call(method, {"filter": filt, "output": out})
        return r[0] if r else None


# ── util ──
def ok(msg): print(f"    [OK] {msg}")
def skip(msg): print(f"    [--] {msg} (já existe, pulando)")
def warn(msg): print(f"    [!!] {msg}")
def section(title):
    print(f"\n{'─'*60}\n  {title}\n{'─'*60}")

def save_backup(obj, filename):
    path = Path(BACKUP_DIR) / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if isinstance(obj, str):
            f.write(obj)
        else:
            json.dump(obj, f, ensure_ascii=False, indent=2)


def check_connection():
    """Só testa login + versão nas duas APIs. Não migra nada."""
    print("="*60)
    print("  CHECAGEM DE COMUNICAÇÃO — ZABBIX ANTIGO <-> NOVO")
    print("="*60)

    ok_old = ok_new = False

    print(f"\n>> Testando Zabbix ANTIGO: {OLD_URL}")
    try:
        old = ZabbixAPI(OLD_URL, OLD_USER, OLD_PASS, VERIFY_SSL, label="Zabbix ANTIGO")
        version_old = old.get_version()
        hosts_old = old._call("host.get", {"output": ["hostid"], "countOutput": True})
        print(f"   [OK] Login bem-sucedido. Versão da API: {version_old}")
        print(f"   [OK] {hosts_old} host(s) visível(is) nessa instância.")
        old.logout()
        ok_old = True
    except Exception as e:
        print(f"   [FALHOU] {e}")

    print(f"\n>> Testando Zabbix NOVO: {NEW_URL}")
    try:
        new = ZabbixAPI(NEW_URL, NEW_USER, NEW_PASS, VERIFY_SSL, label="Zabbix NOVO")
        version_new = new.get_version()
        hosts_new = new._call("host.get", {"output": ["hostid"], "countOutput": True})
        print(f"   [OK] Login bem-sucedido. Versão da API: {version_new}")
        print(f"   [OK] {hosts_new} host(s) visível(is) nessa instância.")
        new.logout()
        ok_new = True
    except Exception as e:
        print(f"   [FALHOU] {e}")

    print("\n" + "="*60)
    if ok_old and ok_new:
        print("  RESULTADO: comunicação OK nas duas pontas.")
        print("  Pode rodar a migração completa: python3 migrate_zabbix_full.py")
    else:
        print("  RESULTADO: há falha em pelo menos uma conexão.")
        print("  Verifique URL, usuário, senha, rede/firewall e certificado SSL")
        print("  (se VERIFY_SSL=True e o certificado for autoassinado, a conexão falha).")
    print("="*60)

    return ok_old and ok_new


def migrate():
    print("="*60)
    print("  MIGRAÇÃO ZABBIX — ANTIGO -> NOVO")
    print("="*60)

    old = ZabbixAPI(OLD_URL, OLD_USER, OLD_PASS, VERIFY_SSL, label="Zabbix ANTIGO")
    new = ZabbixAPI(NEW_URL, NEW_USER, NEW_PASS, VERIFY_SSL, label="Zabbix NOVO")
    print(f"[INFO] Origem : {old.get_version()} ({OLD_URL})")
    print(f"[INFO] Destino: {new.get_version()} ({NEW_URL})")
    print(f"[INFO] Backup local: {BACKUP_DIR}/")

    # ── 1. Regexps globais ──────────────────────────────────
    section("1. Global Regular Expressions")
    try:
        regexps = old._call("regexp.get", {"output": "extend", "selectExpressions": "extend"})
    except Exception:
        regexps = []
    save_backup(regexps, "regexp/global_regexps.json")
    for rx in regexps:
        name = rx["name"]
        if SKIP_EXISTING and new.find("regexp.get", {"name": [name]}, ["regexpid", "name"]):
            skip(name); continue
        try:
            new._call("regexp.create", {"name": rx["name"], "test_string": rx.get("test_string", ""),
                                         "expressions": rx.get("expressions", [])})
            ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 2. Host Groups ───────────────────────────────────────
    section("2. Host Groups")
    hgs = old._call("hostgroup.get", {"output": "extend", "sortfield": "name"})
    save_backup(hgs, "groups/host_groups.json")
    for g in hgs:
        name = g["name"]
        if SKIP_EXISTING and new.find("hostgroup.get", {"name": [name]}, ["groupid", "name"]):
            skip(name); continue
        try:
            new._call("hostgroup.create", {"name": name}); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 3. Template Groups ───────────────────────────────────
    section("3. Template Groups")
    try:
        tgs = old._call("templategroup.get", {"output": "extend", "sortfield": "name"})
    except Exception:
        tgs = []
    save_backup(tgs, "groups/template_groups.json")
    for g in tgs:
        name = g["name"]
        if SKIP_EXISTING and new.find("templategroup.get", {"name": [name]}, ["groupid", "name"]):
            skip(name); continue
        try:
            new._call("templategroup.create", {"name": name}); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 4. Value Maps globais ────────────────────────────────
    section("4. Value Maps")
    try:
        vms = old._call("valuemap.get", {"output": "extend", "selectMappings": "extend"})
    except Exception:
        vms = []
    save_backup(vms, "valuemaps/valuemaps.json")
    for vm in vms:
        name = vm["name"]
        try:
            data = {k: v for k, v in vm.items() if k not in ("valuemapid",)}
            new._call("valuemap.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 5. Proxies ────────────────────────────────────────────
    section("5. Proxies")
    proxies = old._call("proxy.get", {"output": "extend", "selectHosts": "extend"})
    save_backup(proxies, "proxies/proxies.json")
    for p in proxies:
        name = p["host"]
        if SKIP_EXISTING and new.find("proxy.get", {"host": [name]}, ["proxyid", "host"]):
            skip(name); continue
        try:
            proxy_data = {
                "name": p["host"],
                "operating_mode": 0 if p.get("status", 5) == 5 else 1,
                "description": p.get("description", ""),
            }
            if p.get("tls_connect"): proxy_data["tls_connect"] = p["tls_connect"]
            if p.get("tls_accept"):  proxy_data["tls_accept"] = p["tls_accept"]
            new._call("proxy.create", proxy_data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 6. Templates (XML) ───────────────────────────────────
    section("6. Templates (XML)")
    templates = old._call("template.get", {"output": "extend", "sortfield": "host"})
    save_backup(templates, "templates/templates_metadata.json")
    tids = [t["templateid"] for t in templates]
    batch = 50
    for i in range(0, len(tids), batch):
        chunk = tids[i:i+batch]
        try:
            xml = old.export_config("templates", chunk, fmt="xml")
            save_backup(xml, f"templates/templates_batch_{i//batch+1}.xml")
            new.import_xml(xml)
            ok(f"Lote {i//batch+1}: {len(chunk)} templates")
            time.sleep(0.5)
        except Exception as e:
            warn(f"Lote {i//batch+1}: {e}")

    # ── 7. Hosts (XML) ───────────────────────────────────────
    section("7. Hosts (XML)")
    hosts = old._call("host.get", {"output": "extend", "selectInterfaces": "extend", "selectGroups": "extend",
                                    "selectParentTemplates": "extend", "sortfield": "host"})
    save_backup(hosts, "hosts/hosts_metadata.json")
    hids = [h["hostid"] for h in hosts]
    for i in range(0, len(hids), batch):
        chunk = hids[i:i+batch]
        try:
            xml = old.export_config("hosts", chunk, fmt="xml")
            save_backup(xml, f"hosts/hosts_batch_{i//batch+1}.xml")
            new.import_xml(xml)
            ok(f"Lote {i//batch+1}: {len(chunk)} hosts")
            time.sleep(0.5)
        except Exception as e:
            warn(f"Lote {i//batch+1}: {e}")

    # ── 8. Media Types ───────────────────────────────────────
    section("8. Media Types")
    mts = old._call("mediatype.get", {"output": "extend"})
    save_backup(mts, "media/mediatypes.json")
    for mt in mts:
        name = mt["name"]
        if SKIP_EXISTING and new.find("mediatype.get", {"name": [name]}, ["mediatypeid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in mt.items() if k not in ("mediatypeid", "status")}
            if "exec_path" in data:
                data["script"] = data.pop("exec_path")
            new._call("mediatype.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 9. User Groups ────────────────────────────────────────
    section("9. User Groups")
    ugs = old._call("usergroup.get", {"output": "extend", "selectTagFilters": "extend"})
    save_backup(ugs, "users/usergroups.json")
    for ug in ugs:
        name = ug["name"]
        if SKIP_EXISTING and new.find("usergroup.get", {"name": [name]}, ["usrgrpid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in ug.items() if k not in ("usrgrpid", "users")}
            new._call("usergroup.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 10. Usuários ──────────────────────────────────────────
    section("10. Usuários")
    users = old._call("user.get", {"output": "extend", "selectUsrgrps": "extend"})
    save_backup(users, "users/users.json")
    for u in users:
        username = u["username"]
        if username in ("Admin", "guest"):
            skip(f"{username} (usuário padrão)"); continue
        if SKIP_EXISTING and new.find("user.get", {"username": [username]}, ["userid", "username"]):
            skip(username); continue
        try:
            data = {k: v for k, v in u.items() if k not in ("userid", "attempt_clock", "attempt_failed", "attempt_ip")}
            data["passwd"] = DEFAULT_USER_PASS
            if "usrgrps" in data:
                # Precisa remapear para os usrgrpid do NOVO Zabbix
                new_groups = []
                for g in data["usrgrps"]:
                    found = new.find("usergroup.get", {"name": [g.get("name", "")]}, ["usrgrpid", "name"])
                    if found:
                        new_groups.append({"usrgrpid": found["usrgrpid"]})
                data["usrgrps"] = new_groups
            new._call("user.create", data); ok(f"{username} (senha temporária definida)")
        except Exception as e:
            warn(f"{username}: {e}")
    print(f"\n    *** Senha temporária para usuários migrados: {DEFAULT_USER_PASS} ***")
    print(  "    *** Solicite a redefinição de senhas após a migração! ***")

    # ── 11. Global Scripts ────────────────────────────────────
    section("11. Global Scripts")
    scripts = old._call("script.get", {"output": "extend"})
    save_backup(scripts, "scripts/scripts.json")
    BUILTIN = {"Ping", "Traceroute", "Detect operating system"}
    for s in scripts:
        name = s["name"]
        if name in BUILTIN:
            skip(f"{name} (padrão)"); continue
        if SKIP_EXISTING and new.find("script.get", {"name": [name]}, ["scriptid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in s.items() if k != "scriptid"}
            new._call("script.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 12. Auto-discovery Rules ──────────────────────────────
    section("12. Auto-Discovery Rules")
    drules = old._call("drule.get", {"output": "extend", "selectDchecks": "extend"})
    save_backup(drules, "autodisc/discovery_rules.json")
    for dr in drules:
        name = dr["name"]
        if SKIP_EXISTING and new.find("drule.get", {"name": [name]}, ["druleid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in dr.items() if k != "druleid"}
            new._call("drule.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 13. Actions ────────────────────────────────────────────
    section("13. Actions (Alertas/Notificações)")
    actions_all = []
    for eventsource in [0, 1, 2, 3, 4, 5]:
        try:
            r = old._call("action.get", {"output": "extend", "selectFilter": "extend",
                                          "selectOperations": "extend", "selectRecoveryOperations": "extend",
                                          "selectUpdateOperations": "extend", "eventsource": eventsource})
            actions_all.extend(r)
        except Exception:
            pass
    save_backup(actions_all, "actions/actions.json")
    for a in actions_all:
        name = a["name"]
        if SKIP_EXISTING and new.find("action.get", {"name": [name]}, ["actionid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in a.items() if k != "actionid"}
            new._call("action.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 14. Manutenções ────────────────────────────────────────
    section("14. Manutenções")
    maints = old._call("maintenance.get", {"output": "extend", "selectGroups": "extend",
                                            "selectHosts": "extend", "selectTimeperiods": "extend"})
    save_backup(maints, "maintenance/maintenances.json")
    for m in maints:
        name = m["name"]
        if SKIP_EXISTING and new.find("maintenance.get", {"name": [name]}, ["maintenanceid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in m.items() if k != "maintenanceid"}
            new._call("maintenance.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 15. Network Maps (XML) ─────────────────────────────────
    section("15. Network Maps (XML)")
    maps = old._call("map.get", {"output": "extend"})
    mids = [m["sysmapid"] for m in maps]
    save_backup(maps, "maps/maps_metadata.json")
    if mids:
        try:
            xml = old.export_config("maps", mids, fmt="xml")
            save_backup(xml, "maps/maps.xml")
            new.import_xml(xml, rules={
                "images": {"createMissing": True, "updateExisting": True},
                "maps":   {"createMissing": True, "updateExisting": True},
            })
            ok(f"{len(mids)} maps importados")
        except Exception as e:
            warn(f"Maps: {e}")
    else:
        warn("Nenhum map encontrado.")

    # ── 16. Correlations ───────────────────────────────────────
    section("16. Event Correlations")
    try:
        corrs = old._call("correlation.get", {"output": "extend", "selectFilter": "extend", "selectOperations": "extend"})
    except Exception:
        corrs = []
    save_backup(corrs, "correlation/correlations.json")
    for c in corrs:
        name = c["name"]
        if SKIP_EXISTING and new.find("correlation.get", {"name": [name]}, ["correlationid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in c.items() if k != "correlationid"}
            new._call("correlation.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 17. SLA / SLM ───────────────────────────────────────────
    section("17. SLA / SLM")
    try:
        slas = old._call("sla.get", {"output": "extend", "selectSchedule": "extend", "selectServiceTags": "extend"})
    except Exception:
        slas = []
    save_backup(slas, "slm/slas.json")
    for s in slas:
        name = s["name"]
        if SKIP_EXISTING and new.find("sla.get", {"name": [name]}, ["slaid", "name"]):
            skip(name); continue
        try:
            data = {k: v for k, v in s.items() if k != "slaid"}
            new._call("sla.create", data); ok(name)
        except Exception as e:
            warn(f"{name}: {e}")

    # ── 18. Dashboards — só relatório ────────────────────────────
    section("18. Dashboards (revisão manual)")
    try:
        dashboards = old._call("dashboard.get", {"output": "extend", "selectPages": "extend"})
    except Exception:
        dashboards = []
    save_backup(dashboards, "dashboards/dashboards.json")
    if dashboards:
        warn(f"{len(dashboards)} dashboards exportados em JSON (backup).")
        warn("Dashboards usam IDs internos de hosts/itens — recrie manualmente")
        warn("no Zabbix novo, ou ajuste os IDs no JSON antes de importar via API.")
        for d in dashboards:
            print(f"      - {d.get('name', '?')}")
    else:
        ok("Nenhum dashboard global para migrar.")

    old.logout()
    new.logout()

    print("\n" + "="*60)
    print("  MIGRAÇÃO CONCLUÍDA")
    print("="*60)
    print(f"  Backup completo salvo em: {BACKUP_DIR}/")
    print("""
  PÓS-MIGRAÇÃO — checklist:
  ─────────────────────────────────────────────────
  [ ] Verificar templates linkados nos hosts
  [ ] Testar coleta de dados (Latest data)
  [ ] Redefinir senhas dos usuários migrados
  [ ] Validar actions / alertas com teste de trigger
  [ ] Verificar permissões dos user groups
  [ ] Checar proxies (conectividade ativa/passiva)
  [ ] Revisar dashboards manualmente
  [ ] Validar integrações de media type (e-mail, etc.)
  ─────────────────────────────────────────────────
""")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migração completa Zabbix (antigo -> novo)")
    parser.add_argument("--check", action="store_true",
                         help="Só testa a comunicação/login nas duas APIs, sem migrar nada")
    args = parser.parse_args()

    if args.check:
        success = check_connection()
        sys.exit(0 if success else 1)
    else:
        migrate()
