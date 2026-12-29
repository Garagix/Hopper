"""Umzug vom alten Tool. Beide Ordner haben das gleiche Format, daher dient eine zweite Testumgebung als altes Tool."""

import hashlib
import json

import pytest
from conftest import Env

from hopper import cli
from hopper.clock import MINUTE, now_ms, to_local, zone
from hopper.errors import UserError
from hopper.migrate import MARK, Migration
from hopper.settings import Settings
from hopper.store import Store


@pytest.fixture
def old(tmp_path_factory):
    old = Env(tmp_path_factory.mktemp("alt"))
    yield old
    old.store.close()


@pytest.fixture
def migration(env, old):
    return Migration(env.settings, old.root)


def files(env):
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in env.job_folder.glob("*.json")}


def hopper(env, *args):
    return cli.main(["--root", str(env.root), "umzug", *map(str, args)])


def test_groups_stay_together(old, migration):
    old.job("laden", lockGroups=["dwh"])
    old.job("bericht", after=["laden"])
    old.job("sichern", lockGroups=["dwh"])
    old.job("allein", lockGroups=["nur-hier"])
    small, big = migration.groups()
    assert [j.name for j in small.jobs] == ["allein"] and not small.reasons
    assert {j.name for j in big.jobs} == {"laden", "bericht", "sichern"}
    assert set(big.reasons) == {"bericht startet nach laden", "Sperrgruppe dwh"}
    with pytest.raises(UserError, match="müssen mit umziehen: bericht, sichern"):
        migration.check_move(["laden"])
    assert not migration.check_move(["LADEN", "bericht", "sichern"])[1]


def test_there_and_back(env, old, capsys):
    before = old.job("a", description="Täglich", webhook=True)
    old.job("b")
    digest = hashlib.sha256(b"schluessel").hexdigest()
    (old.root / "data" / "state").mkdir()
    webhooks = {"a": {"hash": digest.upper(), "createdAt": 5}}
    (old.root / "data" / "state" / "webhooks.json").write_text(json.dumps(webhooks))

    assert hopper(env, old.root, "a", "--ja") == 0
    assert "brauchen die neue Adresse" in capsys.readouterr().out
    assert files(env) == {"a": before}
    assert files(old)["a"] == before | {"enabled": False, "description": f"{MARK} Täglich"}
    assert tuple(env.store.db.execute("SELECT * FROM webhook_token").fetchone()) == ("a", digest, 5)
    assert hopper(env, old.root) == 0
    assert "1 Jobs umgezogen, 1 noch im alten Tool" in capsys.readouterr().out

    changed = env.job("a", description="In Hopper geändert")
    assert hopper(env, old.root, "b", "--zurueck", "--ja") == 2  # b ist gar nicht hier
    assert hopper(env, old.root, "a", "--zurueck", "--ja") == 0
    assert files(env) == {}
    assert files(old)["a"] == changed


def test_question_can_be_declined(env, old, monkeypatch):
    before = old.job("a")
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert hopper(env, old.root, "a") == 0
    assert files(env) == {} and files(old) == {"a": before}


def test_refuses_when_it_would_hurt(env, old, migration):
    old.job("a")
    folder = old.root / "data" / "active"
    folder.mkdir()
    marker = folder / "20261229-210000-a-12ab.json"
    marker.write_text("{}")
    with pytest.raises(UserError, match="Läuft oder wartet gerade im alten Tool: a"):
        migration.check_move(["a"])
    marker.unlink()

    soon = to_local(now_ms() + 2 * MINUTE, zone("Europe/Berlin"))
    old.job("a", cron=f"{soon.minute} {soon.hour} * * *")
    with pytest.raises(UserError, match="weniger als 3 Minuten"):
        migration.check_move(["a"])

    old.job("a", project="nur-im-alten-tool")
    with pytest.raises(UserError, match="würden in Hopper nicht laufen"):
        migration.check_move(["a"])

    old.job("a")
    env.job("a")
    with pytest.raises(UserError, match="schon eine Datei a.json"):
        migration.check_move(["a"])
    assert migration.active_twice() == ["a"]

    with pytest.raises(UserError, match="getrennte Ordner"):
        Migration(env.settings, env.root)


def test_copy_settings(old, tmp_path, capsys):
    old.configure(
        server={"address": "127.0.0.1", "port": 8080, "protocol": "https", "certificateSubject": "hop01"},
        hop={"home": str(old.root / "hop")},
        jobsFolder=str(old.job_folder),
        summary={"enabled": True},
        eigenes={"bleibt": 1},
    )
    (old.root / "config" / "users.json").write_text('{"anna": {}}')
    new = tmp_path / "neu"
    assert cli.main(["--root", str(new), "umzug", str(old.root), "--einstellungen", "--port", "8080"]) == 2
    assert not new.exists()
    assert cli.main(["--root", str(new), "umzug", str(old.root), "--einstellungen"]) == 0
    assert "HTTPS ist zunächst aus" in capsys.readouterr().out
    settings = Settings.load(new)
    assert settings["server"]["port"] == 8081 and settings["server"]["protocol"] == "http"
    assert settings["server"]["certificateSubject"] == ""
    assert settings.jobs_folder == new / "jobs" and not settings["summary"]["enabled"]
    assert settings["eigenes"] == {"bleibt": 1} and settings["hop"]["home"] == str(old.root / "hop")
    assert json.loads((new / "config" / "users.json").read_text()) == {"anna": {}}
    # Ein zweites Mal würde Änderungen in Hopper überschreiben
    assert cli.main(["--root", str(new), "umzug", str(old.root), "--einstellungen"]) == 2

    old.job("a")
    assert cli.main(["--root", str(new), "umzug", str(old.root), "a", "--ja"]) == 0
    store = Store(settings.database)
    assert store.events()[0]["kind"] == "job-umgezogen"
    store.close()
