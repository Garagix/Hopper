import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.request

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from hopper import runs
from hopper.clock import DAY, MINUTE, now_ms
from hopper.files import read_json
from hopper.planner import Planner
from hopper.server import Server
from hopper.store import SCHEMAS, Store
from hopper.users import Users
from hopper.vault import Vault, protect, unprotect
from hopper.web.app import STATIC, create_app

PASSWORD = "Ein-gutes-Passwort"
UI = {"X-Hop-UI": "1"}


@pytest.fixture
def web(env):
    env.job("a")
    env.job("b", after=["a"], owner="leser")
    users = Users(env.root)
    for name, role in (("chef", "admin"), ("bediener", "operator"), ("leser", "viewer")):
        users.save(name, role=role, password=PASSWORD)
    server = Server(env.settings)
    server.open()
    server.refresh_jobs()
    return create_app(server)


def login(app, name, password=PASSWORD):
    client = TestClient(app, headers=UI, follow_redirects=False)
    client.location = client.post("/login", data={"username": name, "password": password}).headers["location"]
    return client


@pytest.fixture
def chef(web):
    return login(web, "chef")


# --- Schutz -----------------------------------------------------------------------------------

PUBLIC = {"/api/health", "/api/ui"}


def api_routes(app):
    """Alle Routen, auch künftige: Eine neue Route ohne Anmeldung fällt hier auf."""

    def flat(routes):
        for route in routes:
            if isinstance(route, APIRoute):
                yield route
            elif inner := getattr(route, "original_router", None) or getattr(route, "router", None):
                yield from flat(inner.routes)

    found = [r for r in flat(app.routes) if r.path.startswith("/api/") and r.path not in PUBLIC]
    assert len(found) >= 50
    return [(m, r.path.replace("{", "").replace("}", "")) for r in found for m in r.methods]


def test_every_route_needs_login_and_header(web, chef):
    stranger = TestClient(web, headers=UI)
    for method, path in api_routes(web):
        assert stranger.request(method, path).status_code == 401, path
        if method != "GET":
            answer = chef.request(method, path, headers={"X-Hop-UI": ""})
            assert (answer.status_code, answer.json()["error"]) == (403, "Header X-Hop-UI fehlt."), path


def test_reader_cannot_change_anything(web):
    reader = login(web, "leser")
    allowed = {"/api/me/preferences", "/api/me/password", "/api/cron/preview"}
    for method, path in api_routes(web):
        if method != "GET" and path not in allowed:
            assert reader.request(method, path).status_code == 403, path
    for path in ("/api/settings", "/api/users", "/api/audit", "/api/connections/x", "/api/system/check"):
        assert reader.get(path).status_code == 403


def test_lockout_survives_correct_password(web):
    for _ in range(5):
        assert login(web, "leser", "falsch").location == "/login?fehler=1"
    assert login(web, "LESER").location == "/login?fehler=1"
    assert login(web, "chef").location == "/"


def test_session_ends_with_logout_password_change_and_deletion(web, env, chef):
    phone, desk = login(web, "leser"), login(web, "leser")
    body = {"current": PASSWORD, "new": "Noch-ein-Passwort"}
    assert desk.post("/api/me/password", json=body).status_code == 200
    assert (phone.get("/api/me").status_code, desk.get("/api/me").status_code) == (401, 200)

    stolen = desk.cookies["hopper_session"]
    desk.post("/logout")
    assert TestClient(web, cookies={"hopper_session": stolen}).get("/api/me").status_code == 401

    operator = login(web, "bediener")
    assert chef.delete("/api/users/bediener").status_code == 200
    assert operator.get("/api/me").status_code == 401
    # In der Datenbank steht nur der Hash des Cookies
    assert chef.cookies["hopper_session"] not in str([tuple(r) for r in env.store.db.execute("SELECT * FROM session")])


def test_new_name_shows_at_once_but_new_role_after_login(web, chef):
    reader = login(web, "leser")
    assert chef.put("/api/users/LESER", json={"name": "Lea", "role": "operator"}).status_code == 200
    user = reader.get("/api/me").json()["user"]
    assert (user["name"], user["role"]) == ("Lea", "viewer")
    assert login(web, "leser").get("/api/me").json()["user"]["role"] == "operator"


def test_session_expires(web, env, chef):
    env.store.db.execute("UPDATE session SET expires_at = ?", (now_ms() - 1,))
    assert chef.get("/api/me").status_code == 401


def test_errors_do_not_leak_details(web, chef, monkeypatch):
    monkeypatch.setattr("hopper.stats.summary", lambda *_: 1 / 0)
    quiet = TestClient(web, headers=UI, cookies=chef.cookies, raise_server_exceptions=False)
    answer = quiet.get("/api/summary")
    assert answer.status_code == 500 and "ZeroDivision" not in answer.text
    assert answer.headers["X-Frame-Options"] == "DENY"
    assert chef.get("/api/runs?days=x").json() == {"error": "Ungültiger Wert für: days"}


# --- Jobs -------------------------------------------------------------------------------------


def test_change_job_keeps_unknown_fields_and_history(env, web, chef):
    env.job("alt", fileTrigger={"path": "D:\\import"}, notiz="bleibt")
    job = chef.app.state.server.folder.read()[0] and chef.get("/api/jobs/a").json()["job"]
    chef.app.state.server.refresh_jobs()
    answer = chef.put("/api/jobs/alt", json=job | {"name": "neu", "description": "Größe"})
    assert answer.status_code == 200, answer.text
    assert not (env.job_folder / "alt.json").exists()
    saved = read_json(env.job_folder / "neu.json")
    assert (saved["description"], saved["notiz"], saved["fileTrigger"]) == ("Größe", "bleibt", {"path": "D:\\import"})

    chef.post("/api/jobs/neu/enabled", json={"enabled": False})
    versions = chef.get("/api/jobs/neu/history").json()["items"]
    assert [json.loads(v["content"])["enabled"] for v in versions] == [False, True]
    assert {v["user"] for v in versions} == {"chef"}
    # eigene Änderungen gelten beim nächsten Lesen nicht als fremde
    chef.app.state.server.refresh_jobs()
    kinds = [e["kind"] for e in env.store.events()]
    assert kinds.count("job-datei-geaendert") == 1 and "job-datei-entfernt" not in kinds


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"name": "../boese"}, "Name:"),
        ({"name": "B"}, "existiert bereits"),
        ({"name": "c"}, "Umbenennen nicht möglich: b"),
        ({"cron": "99 * * * *"}, "Cron"),
        ({"parameters": [1]}, "ungültig"),
    ],
)
def test_invalid_change_leaves_files_alone(env, chef, change, expected):
    before = {p.name: p.read_text() for p in env.job_folder.iterdir()}
    job = chef.get("/api/jobs/a").json()["job"]
    answer = chef.put("/api/jobs/a", json=job | change)
    assert answer.status_code == 400 and expected in answer.json()["error"]
    assert {p.name: p.read_text() for p in env.job_folder.iterdir()} == before


def test_job_folder_unreachable(env, chef):
    job = chef.get("/api/jobs/a").json()["job"]
    shutil.move(env.job_folder, env.root / "weg")
    env.job_folder.write_text("kein Ordner")
    answer = chef.put("/api/jobs/a", json=job | {"description": "x"})
    assert answer.status_code == 400 and "lässt sich nicht speichern" in answer.json()["error"]
    assert len(chef.get("/api/jobs").json()["items"]) == 2  # die Liste bleibt sichtbar


def test_webhook_key_is_gone_with_the_job(env, chef):
    env.job("w", webhook=True)
    chef.app.state.server.refresh_jobs()
    token = chef.post("/api/jobs/w/webhook-token").json()["token"]
    outside = TestClient(chef.app)
    assert outside.post("/webhook/w", headers={"X-Hop-Token": token}, json={"X": 1}).status_code == 202
    job = chef.get("/api/jobs/w").json()["job"]
    assert chef.delete("/api/jobs/w").status_code == 200
    assert chef.post("/api/jobs", json=job).status_code == 200
    assert outside.post("/webhook/w", headers={"X-Hop-Token": token}).status_code == 401


# --- Läufe ------------------------------------------------------------------------------------


def test_repeat_from_step(env, chef):
    env.job("s", steps=[{"file": "ok.hwf"}, {"file": "fehler.hwf"}, {"file": "zwei.hwf"}])
    server = chef.app.state.server
    server.refresh_jobs()
    first = chef.post("/api/jobs/s/run", json={"parameters": {"X": "1"}}).json()["run"]["id"]
    planner = Planner(env.settings, env.store)
    planner.start_queued(server.jobs, now_ms())
    assert env.wait(first)["status"] == "failed"

    again = chef.post(f"/api/runs/{first}/rerun", json={"fromStep": 2}).json()["run"]
    planner.start_queued(server.jobs, now_ms())
    run = env.wait(again["id"])
    assert run["status"] == "success" and run["parameters"] == {"X": "1"}
    assert [s["status"] for s in env.store.steps(run["id"])] == ["skipped", "skipped", "success"]

    assert "gibt es nicht" in chef.post(f"/api/runs/{first}/rerun", json={"fromStep": 3}).json()["error"]
    env.job("s", steps=["ok.hwf"])
    server.refresh_jobs()
    assert "geändert" in chef.post(f"/api/runs/{first}/rerun", json={"fromStep": 1}).json()["error"]


def test_log_chunks_end_with_whole_lines(env, chef):
    run_id = runs.enqueue(env.store, env.settings, env.jobs()[0], "manual", "x")
    path = runs.log_path(env.settings, run_id)
    path.parent.mkdir(parents=True)
    path.write_bytes("eins\nzwei ü\nhal".encode())
    first = chef.get(f"/api/runs/{run_id}/log").json()
    assert first["text"] == "eins\nzwei ü\n"
    with path.open("ab") as f:
        f.write(b"b\n")
    following = chef.get(f"/api/runs/{run_id}/log?offset={first['offset']}").json()
    assert following["text"] == "halb\n" and following["offset"] == following["size"]


def add_run(env, job, status, days_ago, minutes=1, **columns):
    run_id = runs.enqueue(env.store, env.settings, job, "cron", "Zeitplan", now=now_ms() - int(days_ago * DAY))
    start = env.store.run(run_id)["queued_at"] + 1000
    end = start + minutes * MINUTE
    env.store.update_run(run_id, status=status, started_at=start, ended_at=end, attempt=1, **columns)
    return run_id


def test_dashboard_compares_two_weeks(env, chef):
    a, b = env.jobs()
    for days in (1, 2, 3):
        add_run(env, a, "success", days, minutes=2)
    add_run(env, a, "failed", 0.5)
    add_run(env, b, "lost", 4)
    add_run(env, a, "success", 9, minutes=1)
    data = chef.get("/api/dashboard").json()
    assert (data["runs7d"], data["success7d"], data["failed7d"], data["successRate"]) == (5, 3, 2, 60.0)
    assert data["avgSeconds"] == 120 and data["prev"] == {
        "runs": 1, "failed": 0, "successRate": 100.0, "avgSeconds": 60,
    }  # fmt: skip
    assert sorted(data["redJobs"]) == ["a", "b"]
    assert data["perDay"][-1]["day"] > data["perDay"][0]["day"]

    mine = login(chef.app, "leser").get("/api/dashboard").json()
    assert (mine["scope"], mine["jobs"], mine["runs7d"], mine["redJobs"]) == ("mine", 1, 1, ["b"])


def test_summary_finds_slow_runs(env, chef):
    a = env.jobs()[0]
    for days in range(2, 9):
        add_run(env, a, "success", days, minutes=10)
    slow = add_run(env, a, "success", 0.5, minutes=25)
    data = chef.get("/api/summary").json()
    assert data["total"] == 1
    assert [(s["id"], s["percent"]) for s in data["slow"]] == [(slow, 150)]
    stats = chef.get("/api/jobs/a/stats").json()
    assert (stats["medianMs"], stats["maxMs"], stats["successCount"]) == (10 * MINUTE, 25 * MINUTE, 8)


def test_day_plan_shows_runs_and_starts(env, chef):
    env.job("a", cron="0 * * * *")
    env.job("b", cron="0 * * * *", enabled=False)
    chef.app.state.server.refresh_jobs()
    a = env.jobs()[0]
    add_run(env, a, "success", 3, minutes=10)
    shown = add_run(env, a, "success", 0.1, minutes=20)
    now = now_ms()
    data = chef.get(f"/api/plan?start={now - DAY}&end={now + DAY}").json()
    plan, paused = data["items"]
    assert [r["id"] for r in plan["runs"]] == [shown]
    assert plan["usualMs"] == 15 * MINUTE
    assert len(plan["planned"]) == 24 and plan["planned"][0] == plan["next"] > now
    assert paused["planned"] == []
    assert chef.get(f"/api/plan?start={now}&end={now + 3 * DAY}").status_code == 400


def test_overview_names_the_failed_step(env, chef):
    a = env.jobs()[0]
    run_id = add_run(env, a, "failed", 0.1, error_lines=["ORA-12170: Timeout"])
    env.store.update_step(run_id, 0, status="failed")
    data = chef.get("/api/dashboard").json()
    [item] = data["attention"]
    assert (item["job"], item["failedStep"], item["reason"]) == ("a", 0, "ORA-12170: Timeout")
    assert data["problem"] == ""
    job = next(j for j in chef.get("/api/jobs").json()["items"] if j["name"] == "a")
    assert job["project"] == "test" and job["lastRun"]["stepStatus"] == ["failed"]
    assert chef.get("/api/runs?steps=1").json()["items"][0]["steps"][0]["status"] == "failed"
    assert "steps" not in chef.get("/api/runs").json()["items"][0]


def test_pages_work_with_strict_csp(chef):
    """Skripte und Stile im HTML würde der Browser wegen der CSP nicht ausführen."""
    pages = [chef.get("/").text, chef.get("/login").text]
    for page in pages:
        assert not re.search(r"<style|<script(?![^>]*\bsrc=)|\s(style|on\w+)=", page)
    links = {link for page in pages for link in re.findall(r'(?:src|href)="(/assets/[^"]+)"', page)}
    scripts = {f"/assets/js/{p.name}" for p in (STATIC / "assets" / "js").iterdir()}
    kinds = {"js": "text/javascript", "css": "text/css", "svg": "image/svg+xml"}
    assert len(scripts) > 10
    for path in links | scripts:
        answer = chef.get(path)
        assert answer.status_code == 200, path
        assert answer.headers["content-type"].split(";")[0] == kinds[path.rsplit(".", 1)[1]]
        assert answer.headers["cache-control"] == "no-cache"
        for name in re.findall(r"'\./([^']+\.js)'", answer.text):
            assert path.rsplit("/", 1)[0] + "/" + name in scripts, f"{path} lädt {name}"


# --- Administration ---------------------------------------------------------------------------


def test_settings_apply_without_restart_and_keep_variables(env, chef, monkeypatch):
    monkeypatch.setenv("HOP_TEST", str(env.root / "hop"))
    answer = chef.put(
        "/api/settings", json={"maxParallelRuns": 7, "hop": {"home": "%HOP_TEST%"}, "server": {"port": 1}}
    )
    assert answer.status_code == 200, answer.text
    server = chef.app.state.server
    assert server.settings["maxParallelRuns"] == 7 and server.settings.hop_home == env.root / "hop"
    saved = read_json(env.root / "config" / "settings.json")
    assert saved["hop"]["home"] == "%HOP_TEST%" and saved["server"]["port"] == env.port
    assert chef.put("/api/settings", json={"notify": {"email": "x"}}).status_code == 400


def test_settings_file_edited_by_hand(env, chef):
    server = chef.app.state.server
    path = env.root / "config" / "settings.json"
    path.write_text("{kaputt")
    server._reload_settings(env.store)
    server._reload_settings(env.store)
    assert server.settings["maxParallelRuns"] == 3
    path.write_text(json.dumps({"maxParallelRuns": 5}))
    os.utime(path, (time.time() + 5, time.time() + 5))
    server._reload_settings(env.store)
    assert server.settings["maxParallelRuns"] == 5
    assert [e["kind"] for e in env.store.events(2)] == ["einstellungen-geladen", "einstellungen-fehler"]


def test_connection_keeps_password_but_never_shows_it(env, chef):
    data = {"kind": "postgresql", "server": "db1", "database": "dwh", "user": "etl", "password": "geheim;=1"}
    assert chef.put("/api/connections/DWH", json=data).status_code == 200
    assert chef.put("/api/connections/DWH", json=data | {"password": "", "port": "5433"}).status_code == 200
    shown = chef.get("/api/connections/DWH").text + chef.get("/api/connections").text
    assert "geheim" not in shown and "db1:5433 / dwh" in shown
    assert chef.app.state.server and json.loads(Vault(env.root).get("conn.DWH"))["password"] == "geheim;=1"
    # Andere Anmeldung: das alte Passwort darf nicht stillschweigend weiterverwendet werden
    other = {"kind": "mysql", "server": "db1", "user": "etl"}
    assert chef.put("/api/connections/DWH", json=other).json()["error"] == "Passwort fehlt."


@pytest.mark.skipif(os.name != "nt", reason="DPAPI gibt es nur unter Windows")
def test_secrets_are_compatible_with_old_tool():
    script = (
        "Add-Type -AssemblyName System.Security.Cryptography.ProtectedData;"
        "$e=[Text.Encoding]::UTF8.GetBytes('hop-orchestrator');"
        "[Convert]::ToBase64String([Security.Cryptography.ProtectedData]::Protect("
        "[Text.Encoding]::UTF8.GetBytes('Schlüssel'.Replace('ü',[string][char]252)),$e,'LocalMachine'))"
    )
    encrypted = subprocess.check_output(["pwsh", "-NoProfile", "-Command", script], text=True).strip()
    assert unprotect({"kind": "dpapi", "value": encrypted}) == "Schlüssel"
    assert protect("x")["kind"] == "dpapi" and unprotect(protect("Schlüssel")) == "Schlüssel"


def test_password_hash_of_old_tool_works(env):
    # erzeugt mit New-HoPasswordHash des alten Tools; PowerShell schreibt eine Liste mit einem Eintrag als Objekt
    user = json.loads(
        '{"username": "Anna", "password": {"algo": "pbkdf2-sha256", "iterations": 210000, "salt": "3FAP2Khu31BShSFL9S8T2Q==",'
        ' "hash": "iL6iaHbjO8E00T9cTsMFTgx3TxImqEloxPcfvgIjCpA="}, "name": "Anna", "role": "admin", "disabled": false}'
    )
    (env.root / "config" / "users.json").write_text(json.dumps(user))
    assert Users(env.root).login("anna", "Vertragstest-2026!").role == "admin"
    assert not Users(env.root).login("anna", "vertragstest-2026!")


def test_database_of_first_version_is_upgraded(tmp_path):
    path = tmp_path / "alt.db"
    db = sqlite3.connect(path)
    db.executescript(SCHEMAS[0] + "PRAGMA user_version = 1;")
    db.execute("INSERT INTO event (at, kind) VALUES (1, 'server-start')")
    db.execute("INSERT INTO job_file VALUES ('a.json', '{}', 5)")
    db.commit()
    db.close()
    store = Store(path)
    assert store.events()[0]["user"] == ""
    assert store.job_versions("A.json")[0]["content"] == "{}"


# --- Mit echtem Server ------------------------------------------------------------------------


def test_live_stream_and_health(env, web):
    """Der ganze Weg: Webserver, Planer und Worker laufen, die Seite wird über Änderungen benachrichtigt."""
    from test_worker import serve

    process = serve(env)
    base = f"http://127.0.0.1:{env.port}"
    try:
        client = login(web, "chef")  # gleiche Datenbank, also gilt die Sitzung auch am echten Server
        cookie = {"Cookie": f"hopper_session={client.cookies['hopper_session']}"} | UI
        stream = urllib.request.urlopen(urllib.request.Request(f"{base}/api/live", headers=cookie), timeout=20)
        assert stream.headers["Content-Type"].startswith("text/event-stream")
        assert stream.headers["X-Frame-Options"] == "DENY"
        start = urllib.request.Request(f"{base}/api/jobs/a/run", b"{}", cookie, method="POST")
        run_id = json.load(urllib.request.urlopen(start))["run"]["id"]
        text = ""
        while "event: runs" not in text or run_id not in text:
            text += stream.readline().decode()
        assert "pode.open" in text
        assert env.wait(run_id)["status"] == "success"
        assert json.load(urllib.request.urlopen(f"{base}/api/health"))["ok"]
        stream.close()
    finally:
        process.terminate()
        process.wait(15)
