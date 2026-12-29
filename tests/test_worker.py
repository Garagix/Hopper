"""Echte Prozesse mit der Hop-Attrappe."""

import os
import re
import sqlite3
import subprocess
import sys
import time

import psutil
import pytest

from hopper import cli, proc, runs, worker
from hopper.planner import Planner
from hopper.server import AlreadyRunning, server_running, single_instance


def start(env, name="a", **parameters):
    """Reiht einen Lauf ein und lässt den Planer einen echten Worker-Prozess starten."""
    job = next(j for j in env.jobs() if j.name == name)
    run_id = runs.enqueue(env.store, env.settings, job, "manual", "test", parameters=parameters)
    Planner(env.settings, env.store).start_queued(env.jobs(), run_time())
    return run_id


def run_time():
    return time.time_ns() // 1_000_000


def log(env, run_id):
    return runs.log_path(env.settings, run_id).read_text(encoding="utf-8", errors="replace")


def child_pid(env, run_id):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        path = runs.log_path(env.settings, run_id)
        if path.exists() and (found := re.search(r"KIND (\d+)", log(env, run_id))):
            return int(found[1])
        time.sleep(0.05)
    raise AssertionError("Attrappe ist nicht gestartet")


def gone(pid):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            return True
        time.sleep(0.05)
    return False


def test_success_with_parameters(env):
    env.job(
        environment="test-dev", parameters={"A": "job", "B": "job", "C": 1},
        steps=[{"file": "ok.hwf", "parameters": {"B": "schritt"}, "runConfig": "local"}, "zwei.hwf"],
    )  # fmt: skip
    run_id = start(env, A="Müller GmbH")
    run = env.wait(run_id)
    assert (run["status"], run["exit_code"], run["error_lines"]) == ("success", 0, [])
    text = log(env, run_id)
    assert "--project=test | --environment=test-dev" in text
    assert "--runconfig=local | --level=Basic" in text
    assert "--parameters=A=Müller GmbH | --parameters=B=schritt | --parameters=C=1" in text
    assert [s["status"] for s in env.store.steps(run_id)] == ["success", "success"]
    assert "Lauf beendet: erfolgreich" in text


def test_retry_continues_at_failed_step(env):
    env.job(steps=["ok.hwf", "wackelig.hwf", "zwei.hwf"], retries=2)
    run_id = start(env)
    run = env.wait(run_id)
    assert (run["status"], run["attempt"]) == ("success", 2)
    assert [s["attempts"] for s in env.store.steps(run_id)] == [1, 2, 1]


def test_failure_after_all_attempts(env):
    env.job(steps=["fehler.hwf", "ok.hwf"], retries=1)
    run_id = start(env)
    run = env.wait(run_id)
    assert (run["status"], run["exit_code"], run["attempt"]) == ("failed", 1, 2)
    assert run["message"] == "Fehlgeschlagen nach 2 Versuchen."
    assert "Tabelle fehlt" in run["error_lines"][0]
    assert [s["status"] for s in env.store.steps(run_id)] == ["failed", "skipped"]
    assert env.store.events()[0]["kind"] == "lauf-fehler"


def test_on_error_modes(env):
    env.job("weiter", steps=[{"file": "fehler.hwf", "onError": "continue"}, "ok.hwf"])
    env.job("egal", steps=[{"file": "fehler.hwf", "onError": "ignore"}, "ok.hwf"])
    cont, ignore = start(env, "weiter"), start(env, "egal")
    assert env.wait(cont)["status"] == "failed"
    assert [s["status"] for s in env.store.steps(cont)] == ["failed", "success"]
    run = env.wait(ignore)
    assert run["status"] == "success" and "Fehler ignoriert in Schritt 1" in run["message"]


def test_cancel_kills_whole_tree(env):
    env.job(file="lang.hwf")
    run_id = start(env)
    child = child_pid(env, run_id)
    runs.stop(env.store, run_id, "justus")
    run = env.wait(run_id)
    assert run["status"] == "aborted" and run["message"] == "Abgebrochen von justus."
    assert gone(child)
    with pytest.raises(runs.RunError):
        runs.stop(env.store, run_id, "justus")


def test_cancel_in_queue(env):
    env.job()
    run_id = runs.enqueue(env.store, env.settings, env.jobs()[0], "manual", "test")
    runs.stop(env.store, run_id, "x")
    Planner(env.settings, env.store).start_queued(env.jobs(), run_time())
    assert env.store.run(run_id)["status"] == "aborted"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"timeoutMinutes": 1, "retries": 1}, "Fehlgeschlagen nach 2 Versuchen."),
        ({"maxRunMinutes": 1, "retries": 1}, "Abgebrochen: höchste Laufzeit von 1 Minute überschritten (Versuch 1)."),
    ],
)
def test_time_limits(env, monkeypatch, fields, expected):
    monkeypatch.setattr(worker, "MINUTE", 1000)  # eine "Minute" dauert hier eine Sekunde
    env.job(file="lang.hwf", **fields)
    run_id = runs.enqueue(env.store, env.settings, env.jobs()[0], "manual", "test")
    env.store.update_run(run_id, status="starting")
    worker.main(str(env.root), run_id)
    run = env.store.run(run_id)
    assert (run["status"], run["exit_code"], run["message"]) == ("failed", 124, expected)
    assert gone(child_pid(env, run_id))


def test_long_run_warns_once(env, monkeypatch):
    monkeypatch.setattr(worker, "MINUTE", 1000)
    env.job(file="lang.hwf", warnAfterMinutes=1, timeoutMinutes=3)
    run_id = runs.enqueue(env.store, env.settings, env.jobs()[0], "manual", "test")
    env.store.update_run(run_id, status="starting")
    worker.main(str(env.root), run_id)
    assert [e["kind"] for e in env.store.events()].count("lauf-lange") == 1


def test_missing_project_folder_fails_visibly(env):
    env.job()
    run_id = runs.enqueue(env.store, env.settings, env.jobs()[0], "manual", "test")
    env.project.rename(env.root / "weg")
    Planner(env.settings, env.store).start_queued(env.jobs(), run_time())
    run = env.wait(run_id)
    assert (run["status"], run["exit_code"]) == ("failed", 9)
    assert "Projektordner" in run["error_lines"][0]


def test_killed_worker_is_lost_and_hop_stops(env):
    env.job(file="lang.hwf")
    run_id = start(env)
    child = child_pid(env, run_id)
    psutil.Process(env.store.run(run_id)["worker_pid"]).kill()
    planner = Planner(env.settings, env.store)
    until = time.monotonic() + 5
    while env.store.run(run_id)["status"] != "lost" and time.monotonic() < until:
        planner.tick(env.jobs())
        time.sleep(0.1)
    assert env.store.run(run_id)["status"] == "lost"
    assert gone(child)


def test_run_starts_only_once(env):
    env.job()
    run_id = start(env)
    env.wait(run_id)
    assert worker.main(str(env.root), run_id) == 2


def test_mixed_encodings_in_log(env, capsys):
    env.job(file="umlaut.hwf")
    env.wait(start(env))
    assert cli.main(["--root", str(env.root), "log", "a"]) == 0
    out = capsys.readouterr().out
    assert "Größe geprüft" in out and "Größe ANSI" in out


def test_transaction_rolls_back(env):
    with pytest.raises(sqlite3.IntegrityError), env.store.transaction():
        env.store.set_state("x", 1)
        env.store.db.execute("INSERT INTO step (run_id, idx, label, type, on_error) VALUES ('fehlt', 0, '', '', '')")
    assert env.store.get_state("x") is None


# --- Server ---


def serve(env):
    process = subprocess.Popen(
        [sys.executable, "-m", "hopper", "--root", str(env.root), "server"], stderr=subprocess.PIPE, text=True
    )
    until = time.monotonic() + 10
    while not server_running(env.settings.data):
        assert time.monotonic() < until and process.poll() is None
        time.sleep(0.1)
    return process


def test_server_end_to_end(env, capsys):
    env.job("a")
    env.job("b", after=["a"])
    process = serve(env)
    try:
        assert cli.main(["--root", str(env.root), "server"]) == 5  # ein zweiter Server darf nicht starten
        assert cli.main(["--root", str(env.root), "start", "a", "X=1", "--warten"]) == 0
        assert "--parameters=X=1" in capsys.readouterr().out
        until = time.monotonic() + 10
        while env.statuses() != {"a#1": "success", "b#1": "success"}:
            assert time.monotonic() < until, env.statuses()
            time.sleep(0.2)
    finally:
        process.terminate()
        process.wait(10)


def test_run_survives_server_restart(env):
    env.job(file="lang.hwf")
    process = serve(env)
    cli.main(["--root", str(env.root), "start", "a"])
    run_id = env.store.runs()[0]["id"]
    child_pid(env, run_id)
    process.terminate()
    assert process.wait(10) == 0 or os.name == "nt"  # Windows kennt hier nur das harte Ende
    run = env.store.run(run_id)
    assert run["status"] == "running" and proc.alive(run["worker_pid"], run["worker_start"])
    process = serve(env)
    try:
        time.sleep(3)
        assert env.store.run(run_id)["status"] == "running"  # wieder erfasst, nicht verloren
        runs.stop(env.store, run_id, "test")
        assert env.wait(run_id)["status"] == "aborted"
    finally:
        process.terminate()
        process.wait(10)


def test_start_needs_server(env):
    env.job()
    assert cli.main(["--root", str(env.root), "start", "a"]) == 5
    assert cli.main(["--root", str(env.root), "start", "fehlt"]) == 2


def test_single_instance(env):
    with single_instance(env.settings.data):
        assert server_running(env.settings.data)
        with pytest.raises(AlreadyRunning), single_instance(env.settings.data):
            pass
    assert not server_running(env.settings.data)
