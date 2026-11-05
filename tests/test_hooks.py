"""bin/hooks: rotate (mariadb_root) und release (module purge), Client ersetzt."""
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def hooks(monkeypatch, tmp_path):
    loader = importlib.machinery.SourceFileLoader("hooks", str(ROOT / "module/bin/hooks"))
    spec = importlib.util.spec_from_loader("hooks", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    calls, answers = [], {}

    def sql(password, text):
        calls.append((password, text))
        for key, value in answers.items():
            if key in text:
                return value
        return 0, ""
    monkeypatch.setattr(module, "sql", sql)
    monkeypatch.setattr(module, "running", lambda: True)
    (tmp_path / "mariadb.env").write_text("MARIADB_ROOT_PASSWORD=alt\n")
    monkeypatch.setenv("HAVORA_HOME", str(tmp_path))
    return module, calls, answers


def run(module, monkeypatch, hook, data, phase=None):
    monkeypatch.setenv("HAVORA_HOOK", hook)
    if phase:
        monkeypatch.setenv("HAVORA_PHASE", phase)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data) + "\n"))
    module.main()


def test_rotate_all_root_hosts(hooks, monkeypatch):
    module, calls, answers = hooks
    answers["SELECT Host"] = (0, "localhost\n%")
    run(module, monkeypatch, "rotate", {"secret": "mariadb_root", "old": "alt", "new": "ne'u"}, "prepare")
    assert calls[1] == ("alt", "ALTER USER 'root'@'localhost' IDENTIFIED BY 'ne''u';\n"
                               "ALTER USER 'root'@'%' IDENTIFIED BY 'ne''u';\n")


def test_rotate_refused_when_stopped(hooks, monkeypatch):
    module, calls, _ = hooks
    monkeypatch.setattr(module, "running", lambda: False)
    with pytest.raises(SystemExit, match="läuft nicht"):
        run(module, monkeypatch, "rotate", {"secret": "mariadb_root", "old": "a", "new": "b"}, "prepare")
    run(module, monkeypatch, "rotate", {"secret": "mariadb_root", "old": "a", "new": "b"}, "rollback")
    assert calls == []


def test_release_only_havora_accounts(hooks, monkeypatch, capsys):
    module, calls, answers = hooks
    answers["name = 'piler'"] = (0, "1")
    answers["processlist"] = (0, "KILL CONNECTION 7;")
    run(module, monkeypatch, "release", {"module": "archive", "databases": [
        {"name": "piler", "engine": "mariadb"}, {"name": "fremd", "engine": "mariadb"},
        {"name": "synapse", "engine": "postgres"}]})
    texts = [t for _, t in calls]
    drop = next(t for t in texts if "DROP DATABASE" in t)
    assert drop.startswith("KILL CONNECTION 7;\n")
    assert "DROP DATABASE IF EXISTS `piler`;" in drop and "DROP USER IF EXISTS 'piler'@'%';" in drop
    assert not any("DROP" in t and "fremd" in t for t in texts)
    assert not any("synapse" in t for t in texts)
    assert "Nutzer fremd: nicht von havora angelegt, bleibt" in capsys.readouterr().out


def test_release_runtime_account(hooks, monkeypatch, capsys):
    """Laufzeitkonto (havora-core >= 0.51.0) mit löschen, wenn vermerkt."""
    module, calls, answers = hooks
    answers["name = 'piler_runtime'"] = (0, "1")
    answers["name = 'piler'"] = (0, "1")
    run(module, monkeypatch, "release", {"module": "archive", "databases": [
        {"name": "piler", "engine": "mariadb", "runtime_user": "piler_runtime"}]})
    texts = [t for _, t in calls]
    kill = next(t for t in texts if "processlist" in t)
    assert "user = 'piler'" in kill and "user = 'piler_runtime'" in kill
    drop = next(t for t in texts if "DROP DATABASE" in t)
    assert "DROP USER IF EXISTS 'piler'@'%';" in drop and "DROP USER IF EXISTS 'piler_runtime'@'%';" in drop
    assert "DELETE FROM havora.accounts WHERE name = 'piler_runtime';" in drop
    assert "Datenbank und Nutzer piler, piler_runtime gelöscht (Modul archive)" in capsys.readouterr().out


def test_release_runtime_account_not_registered_or_invalid(hooks, monkeypatch):
    module, calls, answers = hooks
    answers["name = 'piler_runtime'"] = (0, "")
    answers["name = 'piler'"] = (0, "1")
    run(module, monkeypatch, "release", {"module": "archive", "databases": [
        {"name": "piler", "engine": "mariadb", "runtime_user": "piler_runtime"}]})
    drop = next(t for _, t in calls if "DROP DATABASE" in t)
    assert "piler_runtime" not in drop
    with pytest.raises(SystemExit, match="ungültiges Laufzeitkonto"):
        run(module, monkeypatch, "release", {"module": "archive", "databases": [
            {"name": "piler", "engine": "mariadb", "runtime_user": "root"}]})


def test_release_later_when_stopped(hooks, monkeypatch):
    module, calls, _ = hooks
    monkeypatch.setattr(module, "running", lambda: False)
    with pytest.raises(SystemExit) as e:
        run(module, monkeypatch, "release", {"module": "archive", "databases": [{"name": "piler", "engine": "mariadb"}]})
    assert e.value.code == 75 and calls == []
