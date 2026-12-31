"""Archiv der Datenbank: Kopie im Betrieb, Aufräumen, Zurückholen."""

import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from hopper import archive, checks, cli, runs
from hopper.server import Server, single_instance
from hopper.store import Store


def hopper(env, *args):
    return cli.main(["--root", str(env.root), "archiv", *map(str, args)])


def add(env, name="a"):
    env.job(name)
    return runs.enqueue(env.store, env.settings, next(j for j in env.jobs() if j.name == name), "manual", "test")


def test_copy_while_database_is_in_use(env):
    run_id = add(env)
    env.store.db.execute("INSERT INTO session VALUES ('x', 'anna', 'Anna', 'admin', 1)")
    # Alles steht noch in der Nebendatei (WAL), und ein anderer Prozess schreibt gerade
    with env.store.transaction():
        env.store.update_run(run_id, message="noch nicht fertig")
        path = archive.create_now(env.settings)
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id, message FROM run").fetchall() == [(run_id, "")]
        assert db.execute("SELECT count(*) FROM session").fetchone() == (0,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert not list(env.settings.data.glob("*.tmp"))


def test_first_copy_of_each_month_stays(env):
    env.configure(archive={"keepDays": 3})
    env.job()
    folder = env.settings.archive_folder
    folder.mkdir(parents=True)
    day = date(2026, 11, 28)
    by_hand = folder / "hopper-2026-11-29-101500.db"
    by_hand.touch()
    while day <= date(2027, 1, 5):
        archive.create_nightly(env.settings, day)
        day += timedelta(days=1)
    assert sorted(p.name[7:17] for p in folder.iterdir() if p != by_hand) == [
        "2026-11-28", "2026-12-01", "2027-01-01", "2027-01-03", "2027-01-04", "2027-01-05",
    ]  # fmt: skip
    assert by_hand.exists()


def test_server_archives_once_a_day_and_reports_errors(env, monkeypatch):
    monkeypatch.setattr("hopper.server.ARCHIVE_TIME", "00:00")
    server = Server(env.settings)
    server._archive_if_due(env.store)
    first = list(env.settings.archive_folder.iterdir())
    assert len(first) == 1
    first[0].unlink()
    server._archive_if_due(env.store)
    assert not list(env.settings.archive_folder.iterdir())

    env.store.set_state("archived", "")
    blocked = env.root / "datei"
    blocked.touch()
    env.configure(archive={"folder": str(blocked)})
    server.settings = env.settings
    monkeypatch.setattr(server.stopping, "wait", lambda _: server.stopping.set())
    for _ in range(2):
        server.stopping.clear()
        server._archive_nightly()
    assert [e["kind"] for e in env.store.events()].count("archiv-fehler") == 1


def test_check(env):
    def status():
        items = checks.system_check(env.settings, [], "", [])
        return next(i["status"] for i in items if i["title"] == "Archiv der Datenbank")

    assert status() == "info"
    today = date.today()
    archive.create_nightly(env.settings, today - timedelta(days=5))
    assert status() == "error"
    archive.create_nightly(env.settings, today)
    assert status() == "ok"
    env.configure(retentionDays=20)
    assert status() == "warn"


def test_restore_starts_nothing_again(env, capsys):
    waiting, running, done = add(env, "a"), add(env, "b"), add(env, "c")
    env.store.update_run(running, status="running")
    env.store.update_run(done, status="success")
    assert hopper(env, "jetzt") == 0
    copy = next(env.settings.archive_folder.iterdir())
    for run_id in (waiting, running):
        env.store.update_run(run_id, status="success")
    later = add(env, "d")

    with single_instance(env.settings.data):
        assert hopper(env, "zurueckholen", copy, "--ja") == 5
    env.store.update_run(later, status="running")
    env.store.close()
    assert hopper(env, "zurueckholen", copy, "--ja") == 2
    assert "laufen noch Workflows" in capsys.readouterr().err
    env.store = Store(env.settings.database)
    env.store.update_run(later, status="success")
    env.store.close()
    assert hopper(env, "zurueckholen", copy, "--ja") == 0

    env.store = Store(env.settings.database)
    assert {r["id"]: r["status"] for r in env.store.runs()} == {waiting: "skipped", running: "lost", done: "success"}
    assert not env.store.runs("follow_ups_done = 0")
    replaced = Store(next(env.settings.data.glob("hopper-ersetzt-*.db")))
    assert replaced.run(later)
    replaced.close()


def test_restore_refuses_other_files(env, tmp_path):
    other = tmp_path / "x.db"
    other.write_text("keine Datenbank, nur ein Text")
    before = env.settings.database.read_bytes()
    for path in (other, Path("gibt-es-nicht.db")):
        with pytest.raises(ValueError):
            archive.restore(env.settings, path)
    assert env.settings.database.read_bytes() == before


def test_settings(env):
    from hopper.settings_edit import update

    assert update(env.settings, {"archive": {"keepDays": "7"}}, [])["archive"]["keepDays"] == 7
    for wrong in ({"keepDays": 0}, {"folder": " "}):
        with pytest.raises(ValueError, match="Archiv"):
            update(env.settings, {"archive": wrong}, [])
