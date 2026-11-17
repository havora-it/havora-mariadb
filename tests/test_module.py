"""Modul mariadb: Vertrag, Schema, Templates, Quadlet, Abgleich, Statusprüfung.

Rendert wie havora-core (Jinja2, StrictUndefined, gleiche Globals), aber
ohne dessen Paket: Die CI darf das private freehold-core nicht lesen. Der
Abgleich (scripts/accounts) gegen ein echtes MariaDB läuft im Image-Test
bzw. im E2E; hier Syntax und Regeln.
"""
import configparser
import json
import os
import re
import socket
import subprocess
import threading
from pathlib import Path

import jinja2
import jsonschema
import yaml

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
META = yaml.safe_load((MODULE / "module.yaml").read_text())
SCHEMA = json.loads((MODULE / "schema.json").read_text())
CONFIG = {"customer": {"timezone": "Europe/Berlin"},
          "mariadb": {"max_connections": 100, "innodb_buffer_pool_size": "128M"}}
DATABASES = [{"name": "piler", "module": "archive", "user": "piler", "secret": "db_piler", "engine": "mariadb",
              "host": "127.0.0.1", "port": 3306, "extensions": []},
             {"name": "egw", "module": "groupware", "user": "egw", "secret": "db_egw", "engine": "mariadb",
              "host": "127.0.0.1", "port": 3306, "extensions": []}]
RULES = ("Notify=healthy", "HealthOnFailure=kill", "Restart=on-failure", "RestartSec=10s", "MemoryHigh=",
         "MemoryMax=", "HealthCmd=")


def render(name, quadlet=False, config=CONFIG, mariadb_databases=DATABASES):
    e = jinja2.Environment(loader=jinja2.FileSystemLoader(str(MODULE / ("quadlet" if quadlet else "templates"))),
                           undefined=jinja2.StrictUndefined, keep_trailing_newline=True, autoescape=False)
    e.globals.update(config=config, module=META, home="/srv/hv/mariadb", secret=lambda n: f"geheim-{n}",
                     mariadb_databases=mariadb_databases)
    return e.get_template(name).render()


def parse(text):
    p = configparser.ConfigParser(strict=False, interpolation=None)
    p.optionxform = str
    p.read_string(text)
    return p


def test_module_contract():
    assert META["name"] == "mariadb" and META["package"] == "havora-mariadb" and META["tier"] == "standard"
    assert META["user"] == "hv-mariadb" and META["requires"] == ["host"]
    datasets = {d["name"]: d.get("properties", {}) for d in META["datasets"]}
    assert datasets == {"mariadb": {}, "mariadb/data": {"recordsize": "16K", "com.sun:auto-snapshot:frequent": "false"}}
    assert META["secrets"] == [{"name": "mariadb_root", "type": "password", "rotate": "hook"}]
    assert {e["template"] for e in META["files"]} == {p.name for p in (MODULE / "templates").iterdir()}
    assert {q["file"] for q in META["quadlets"]} == {p.name for p in (MODULE / "quadlet").iterdir()}
    files = {e["template"]: e for e in META["files"]}
    for entry in META["files"]:
        assert entry["mode"] == "0600" and entry["owner"] == "hv-mariadb"
        assert entry["reload"] == ["havora-mariadb.service"]
        # Nur, wenn ein aktives Modul eine Datenbank in MariaDB nennt
        assert entry["when"] == "mariadb_databases"
    assert META["quadlets"] == [{"file": "havora-mariadb.container", "when": "mariadb_databases"}]
    # Neue Liste: neu laden (Abgleich ohne Neustart); Umgebung: Neustart
    assert "restart" not in files["databases.j2"] and files["mariadb.env.j2"]["restart"] is True
    assert files["databases.j2"]["dest"] == "{{ home }}/accounts/databases"
    assert os.access(MODULE / "bin/status", os.X_OK) and os.access(MODULE / "scripts/accounts", os.X_OK)


def test_schema_defaults():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    m = SCHEMA["properties"]["mariadb"]
    assert m["properties"]["max_connections"]["default"] == 100
    assert m["properties"]["innodb_buffer_pool_size"]["default"] == "128M"
    v = jsonschema.Draft202012Validator(m)
    assert not list(v.iter_errors({"innodb_buffer_pool_size": "1G", "max_connections": 50}))
    assert list(v.iter_errors({"innodb_buffer_pool_size": "128MB"})) and list(v.iter_errors({"foo": 1}))


def test_databases_file():
    lines = [line for line in render("databases.j2").splitlines() if line and not line.startswith("#")]
    assert lines == ["piler geheim-db_piler", "egw geheim-db_egw"]
    # Laufzeitkonto (havora-core >= 0.51.0); ältere Kerne liefern die Felder nicht
    runtime = [dict(DATABASES[0], runtime_user="piler_runtime", runtime_secret="db_piler_runtime"),
               dict(DATABASES[1], runtime_user=None, runtime_secret=None)]
    lines = [line for line in render("databases.j2", mariadb_databases=runtime).splitlines()
             if line and not line.startswith("#")]
    assert lines == ["piler geheim-db_piler piler_runtime geheim-db_piler_runtime", "egw geheim-db_egw"]
    assert [line for line in render("databases.j2", mariadb_databases=[]).splitlines()
            if not line.startswith("#")] == []
    env = render("mariadb.env.j2")
    assert "MARIADB_ROOT_PASSWORD=geheim-mariadb_root" in env


def test_quadlet():
    text = render("havora-mariadb.container", quadlet=True)
    q = parse(text)
    c, s = q["Container"], q["Service"]
    for rule in RULES:
        assert rule in text, rule
    assert c["Image"] == "registry.havora-it.de/havora-mariadb/mariadb:11.8"
    assert c["ContainerName"] == "havora-mariadb"
    assert re.findall(r"^PublishPort=(.*)$", text, re.M) == ["127.0.0.1:3306:3306/tcp"]
    assert c["User"] == "999:999" and c["ReadOnly"] == "true" and c["DropCapability"] == "all"
    assert "AddCapability" not in c and c["AutoUpdate"] == "registry"
    assert "--max-connections=100" in c["Exec"] and "--innodb-buffer-pool-size=128M" in c["Exec"]
    assert "--innodb-flush-log-at-trx-commit=1" in c["Exec"] and "--innodb-doublewrite=0" in c["Exec"]
    assert "Volume=%h/data/db:/var/lib/mysql" in text and "Volume=%h/accounts:/etc/havora:ro" in text
    assert q["Unit"]["ConditionPathIsMountPoint"] == "%h/data"
    sync = "podman exec -u 0 havora-mariadb sh /usr/local/sbin/havora-mariadb-accounts"
    assert s["ExecStartPost"] == sync and s["ExecReload"] == sync
    assert "install -d -o 999 -g 999 -m 0700 %h/data/db" in s["ExecStartPre"]
    assert "geheim-" not in text


def test_accounts_script_syntax_and_rules():
    script = MODULE / "scripts/accounts"
    subprocess.run(["sh", "-n", str(script)], check=True)
    text = script.read_text()
    # Passwort nie auf einer Kommandozeile, Rechte nur auf die eigene Datenbank
    assert "--defaults-extra-file" in text and not re.search(r"\bmariadb\b[^\n]* (-p|--password)", text)
    assert "GRANT ALL PRIVILEGES ON \\`$name\\`.* TO '$name'@'%'" in text
    # Laufzeitkonto: nur Daten, nichts am Schema; alles Übrige ausdrücklich entzogen
    granted = re.search(r'^RUNTIME_PRIVILEGES="(.*)"$', text, re.M).group(1).split(", ")
    revoked = re.search(r'^RUNTIME_REVOKED="(.*)"$', text, re.M).group(1).split(", ")
    assert granted == ["SELECT", "INSERT", "UPDATE", "DELETE", "CREATE TEMPORARY TABLES", "LOCK TABLES", "EXECUTE",
                       "SHOW VIEW"]
    for forbidden in ("DROP", "ALTER", "TRIGGER", "CREATE", "INDEX", "CREATE ROUTINE", "ALTER ROUTINE", "EVENT",
                      "DELETE HISTORY", "GRANT OPTION", "CREATE VIEW", "REFERENCES"):
        assert forbidden in revoked and forbidden not in granted
    assert "GRANT $RUNTIME_PRIVILEGES ON \\`$name\\`.* TO '$runtime'@'%'" in text
    assert text.index("GRANT $RUNTIME_PRIVILEGES") < text.index("REVOKE $RUNTIME_REVOKED")
    assert "ACCOUNT LOCK" in text and "ACCOUNT UNLOCK" in text
    for reserved in ("havora", "mysql", "information_schema", "performance_schema"):
        assert reserved in text


def run_accounts_rejects(tmp_path, content):
    """Prüft die Liste vor jedem SQL: Ein Platzhalter-Client nimmt alles an."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "mariadb").write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n")
    (bin_dir / "mariadb").chmod(0o755)
    (tmp_path / "databases").write_text(content)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", HAVORA_DATABASES=str(tmp_path / "databases"),
               MARIADB_ROOT_PASSWORD="x", TMPDIR=str(tmp_path))
    return subprocess.run(["sh", str(MODULE / "scripts/accounts")], capture_output=True, text=True, env=env)


def test_accounts_rejects_bad_lines(tmp_path):
    ok = run_accounts_rejects(tmp_path, "# Kommentar\npiler geheim\negw geheim egw_runtime lauf\n")
    assert ok.returncode == 0 and "Datenbank piler: bereit" in ok.stdout
    assert "Datenbank egw: Laufzeitkonto egw_runtime bereit" in ok.stdout
    assert "piler_runtime" not in ok.stdout
    for bad, text in (("Piler x\n", "ungültiger Name"), ("mysql x\n", "reservierter Name"),
                      ("piler\n", "Passwort fehlt"), ("piler a b c d\n", "Passwort fehlt"),
                      ("piler a b\n", "Laufzeitkonto muss piler_runtime heißen"),
                      ("piler a root x\n", "Laufzeitkonto muss piler_runtime heißen"),
                      ("piler a piler_runtime\n", "Laufzeitkonto muss piler_runtime heißen")):
        result = run_accounts_rejects(tmp_path, bad)
        assert result.returncode != 0 and text in result.stderr, (bad, result.stderr)
    # Optionsdatei mit dem Passwort ist danach weg
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("tmp.")]


def fake_server(answer):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def serve():
        conn, _ = srv.accept()
        conn.sendall(answer)
        conn.close()
    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1]


def run_status(tmp_path, port, state="active", names="piler x\negw y\n"):
    if names is not None:
        (tmp_path / "accounts").mkdir(exist_ok=True)
        (tmp_path / "accounts" / "databases").write_text("# Kommentar\n" + names)
    env = dict(os.environ, HAVORA_HOME=str(tmp_path), HAVORA_MARIADB_PORT=str(port),
               HAVORA_MARIADB_UNIT_STATE=state)
    return subprocess.run([str(MODULE / "bin/status")], capture_output=True, text=True, env=env).stdout


GREETING = b"Z\0\0\0\x0a11.8.9-MariaDB-ubu2404\0rest"


def test_status_ok(tmp_path):
    out = run_status(tmp_path, fake_server(GREETING))
    assert out.startswith('0 "MariaDB" databases=2 MariaDB 11.8.9-MariaDB-ubu2404 bereit') and "piler, egw" in out


def test_status_without_databases(tmp_path):
    assert run_status(tmp_path, 1, names=None) == ""


def test_status_unit_inactive_and_errors(tmp_path):
    assert run_status(tmp_path, fake_server(GREETING), state="failed").startswith('2 "MariaDB"')
    out = run_status(tmp_path, fake_server(b"\x20\0\0\0\xff\x6a\x04Host is blocked"))
    assert out.startswith('2 "MariaDB"') and "Host is blocked" in out
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert "nicht erreichbar" in run_status(tmp_path, port)
