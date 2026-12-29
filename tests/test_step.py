"""API- und DB-Schritte. PostgreSQL und MySQL laufen nur mit, wenn ihre Adresse in der Umgebung steht:

HOPPER_TEST_POSTGRESQL='{"server": "127.0.0.1", "user": "postgres", "password": "x", "database": "postgres"}'
HOPPER_TEST_MYSQL='{"server": "127.0.0.1", "user": "root", "password": "x", "database": "test"}'
"""

import contextlib
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from test_worker import log, start

from hopper import database
from hopper.connections import Connections
from hopper.errors import UserError
from hopper.step import expand, status_expected
from hopper.vault import CONNECTION_PREFIX, Vault


def connection(env, name, **data):
    connections = Connections(Vault(env.root))
    connections.save(name, data)
    return connections


# --- API --------------------------------------------------------------------------------------


@pytest.fixture
def api():
    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            server.calls.append((self.command, self.path, dict(self.headers), body))
            if self.path == "/langsam":
                time.sleep(5)
            if self.path == "/woanders":
                self.send_response(302)
                self.send_header("Location", "/ziel")
                self.end_headers()
                return
            self.send_response(500 if self.path == "/kaputt" else 200)
            self.end_headers()
            with contextlib.suppress(ConnectionError):  # wer nicht so viel lesen will, legt auf
                self.wfile.write(("ä" * 5000 if self.path == "/viel" else "fertig: 3 Sätze").encode())

        do_GET = do_POST = do_DELETE = answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.calls = []
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def run_http(env, api, path="/", job=None, start_with=None, **step):
    env.job(project="", steps=[{"type": "http", "url": api.url + path} | step], **(job or {}))
    assert env.jobs()[0].errors == []
    run_id = start(env, **(start_with or {}))
    return env.wait(run_id), log(env, run_id)


def test_api_call_with_variables_and_login(env, api):
    connection(env, "erp", kind="http", auth="basic", user="dienst", password="streng geheim")
    run, text = run_http(
        env, api, "/import?tag=${TAG}&ort=Köln Süd", {"parameters": {"TAG": "2026-01-01"}}, {"TAG": "2026-12-29"},
        method="post", body='{"tag": "${TAG}"}', connection="erp", headers={"X-Quelle": "hop"},
    )  # fmt: skip
    assert run["status"] == "success"
    [(method, path, headers, body)] = api.calls
    assert (method, path) == ("POST", "/import?tag=2026-12-29&ort=K%C3%B6ln%20S%C3%BCd")
    assert body == '{"tag": "2026-12-29"}' and headers["Content-Type"] == "application/json; charset=utf-8"
    assert headers["Authorization"] == "Basic ZGllbnN0OnN0cmVuZyBnZWhlaW0=" and headers["X-Quelle"] == "hop"
    assert "Antwort: HTTP 200" in text and "Inhalt: fertig: 3 Sätze" in text
    assert "geheim" not in text and "ZGllbnN0" not in text


def test_api_error_status(env, api):
    run, text = run_http(env, api, "/kaputt")
    assert run["status"] == "failed" and "FEHLER: HTTP 500, erwartet war 200-299." in run["error_lines"][0]
    run, _ = run_http(env, api, "/kaputt", expectStatus="200, 500-503")
    assert run["status"] == "success"


def test_api_redirect_does_not_leak_the_login(env, api):
    connection(env, "erp", kind="http", auth="bearer", token="abc")
    run, _ = run_http(env, api, "/woanders", connection="erp", headers={"X-A": "1"})
    first, second = (headers for _, _, headers, _ in api.calls)
    assert run["status"] == "success"
    assert first["Authorization"] == "Bearer abc" and "Authorization" not in second and second["X-A"] == "1"


def test_api_long_answer_and_no_server(env, api):
    _, text = run_http(env, api, "/viel")
    assert "ä … (gekürzt)" in text and "ä" * 4001 not in text
    api.url = "http://127.0.0.1:1"
    run, _ = run_http(env, api)
    assert run["status"] == "failed" and "Kein Aufruf möglich" in run["error_lines"][0]


def test_step_ends_with_the_time_limit(env, api):
    env.configure(limits={"maxRunMinutes": 0.02})
    run, _ = run_http(env, api, "/langsam")
    assert run["status"] == "failed" and run["ended_at"] - run["started_at"] < 4500


def test_small_helpers():
    assert expand("${A}-${B}", {"A": "1"}) == "1-${B}"
    assert [status_expected("200-204,302", s) for s in (200, 204, 205, 302)] == [True, True, False, True]


# --- Datenbanken ------------------------------------------------------------------------------


def server(kind):
    return json.loads(os.environ.get(f"HOPPER_TEST_{kind.upper()}", "null"))


SETUP = {
    "postgresql": """
        CREATE TABLE IF NOT EXISTS hopper_log (text text);
        CREATE OR REPLACE PROCEDURE hopper_ok(tag date, anzahl int DEFAULT 1) LANGUAGE plpgsql AS $$
          BEGIN RAISE NOTICE 'Tag % mal %', tag, anzahl; INSERT INTO hopper_log VALUES ('x'); COMMIT; END $$;
        CREATE OR REPLACE FUNCTION hopper_liste(n int) RETURNS TABLE (nr int, name text) LANGUAGE sql AS $$
          SELECT i, CASE WHEN i > 1 THEN 'Größe ' || i END FROM generate_series(1, n) i $$;
        CREATE OR REPLACE PROCEDURE hopper_fehler() LANGUAGE plpgsql AS $$
          BEGIN RAISE EXCEPTION 'Tabelle leer' USING DETAIL = 'STG_KUNDE'; END $$;
        CREATE OR REPLACE PROCEDURE hopper_lang() LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_sleep(20); END $$
    """,
    "mysql": """
        CREATE TABLE IF NOT EXISTS hopper_log (text varchar(20));
        CREATE PROCEDURE IF NOT EXISTS hopper_ok(tag date, anzahl int) INSERT INTO hopper_log VALUES (concat(tag, anzahl));
        CREATE PROCEDURE IF NOT EXISTS hopper_liste(n int)
          WITH RECURSIVE z AS (SELECT 1 nr UNION ALL SELECT nr + 1 FROM z WHERE nr < n)
          SELECT nr, IF(nr > 1, concat('Größe ', nr), NULL) name FROM z;
        CREATE PROCEDURE IF NOT EXISTS hopper_fehler() SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'Tabelle leer';
        CREATE PROCEDURE IF NOT EXISTS hopper_lang() SELECT sleep(20)
    """,
}


@pytest.fixture(params=["postgresql", "mysql"])
def db(request, env):
    data = server(request.param)
    if not data:
        pytest.skip(f"HOPPER_TEST_{request.param.upper()} ist nicht gesetzt")
    connections = connection(env, "dwh", kind=request.param, **data)
    opened = database.connect(connections.find("dwh"))
    # Die Tests laufen gleichzeitig und legen alle dasselbe an
    lock = {"postgresql": "SELECT pg_advisory_lock(1)", "mysql": "SELECT get_lock('hopper', 30)"}[request.param]
    opened.db.cursor().execute(lock)
    for statement in re.split(r";\n(?=        [A-Z])", SETUP[request.param]):
        opened.db.cursor().execute(statement)
    opened.close()
    return SimpleNamespace(kind=request.param, connections=connections)


def run_sql(env, procedure, **step):
    env.job(project="", steps=[{"type": "sql", "connection": "dwh", "procedure": procedure} | step])
    assert env.jobs()[0].errors == []
    run_id = start(env, TAG="2026-12-29")
    return env.wait(run_id), log(env, run_id)


def test_procedure(env, db):
    run, text = run_sql(env, "hopper_ok", parameters={"tag": "${TAG}", "anzahl": "3"})
    assert run["status"] == "success", text
    assert "Verbunden mit dwh" in text and "Starte Prozedur hopper_ok mit tag=2026-12-29, anzahl=3" in text
    assert ("Meldung: Tag 2026-12-29 mal 3" in text) == (db.kind == "postgresql")


def test_result_rows(env, db):
    run, text = run_sql(env, "hopper_liste", parameters={"n": "25"})
    assert run["status"] == "success", text
    assert "Ergebnis 1, Zeile 1: nr=1, name=NULL" in text and "Zeile 20: nr=20, name=Größe 20" in text
    assert "Zeile 21" not in text and "Ergebnis 1: 25 Zeilen (erste 20 gezeigt)" in text


def test_procedure_fails(env, db):
    run, _ = run_sql(env, "hopper_fehler")
    assert run["status"] == "failed" and "FEHLER: Tabelle leer" in run["error_lines"][0]
    run, _ = run_sql(env, "gibt_es_nicht")
    assert run["status"] == "failed" and "gibt_es_nicht" in run["error_lines"][0]


def test_time_limit_ends_the_work_in_the_database(db):
    opened = database.connect(db.connections.find("dwh"))
    started = time.monotonic()
    with pytest.raises(database.QueryTimeout):
        opened.call("hopper_lang", {}, 1)
    assert time.monotonic() - started < 5
    query = {
        "postgresql": "SELECT count(*) FROM pg_stat_activity WHERE query LIKE 'CALL hopper_lang%' AND state = 'active'",
        "mysql": "SELECT count(*) FROM information_schema.processlist WHERE info LIKE 'CALL hopper_lang%'"
        " AND command = 'Query' AND id <> connection_id()",
    }[db.kind]
    other = database.connect(db.connections.find("dwh")).db.cursor()
    other.execute(query)
    assert other.fetchone()[0] == 0


def test_connection_test(env, db):
    assert re.fullmatch(r"Verbindung steht \(.+, \d+ ms\)\.", db.connections.test("dwh"))
    connection(env, "dwh", kind=db.kind, **server(db.kind) | {"password": "falsch"})
    with pytest.raises(UserError, match="Keine Verbindung: .*password"):
        db.connections.test("dwh")


@pytest.mark.parametrize("kind", ["postgresql", "mysql", "oracle", "sqlserver"])
def test_unreachable_server_is_a_readable_error(env, kind, monkeypatch):
    monkeypatch.setattr(database, "LOGIN_SECONDS", 1)
    data = {"kind": kind, "server": "127.0.0.1", "port": "1", "database": "x", "auth": "password"}
    connections = connection(env, "weg", **data, user="u", password="streng geheim")
    with pytest.raises(UserError, match="Keine Verbindung: ") as error:
        connections.test("weg")
    assert "geheim" not in str(error.value)


def test_unknown_option(env):
    data = {"kind": "mysql", "server": "127.0.0.1", "user": "u", "password": "p", "options": "gibtsnicht=1"}
    with pytest.raises(UserError, match="Weitere Optionen"):
        connection(env, "x", **data).test("x")


def test_old_connection_string_must_be_entered_again(env):
    Vault(env.root).set(CONNECTION_PREFIX + "alt", json.dumps({"kind": "sqlserver", "value": "Server=x"}))
    with pytest.raises(UserError, match="neu erfassen"):
        Connections(Vault(env.root)).test("alt")


class FakeSqlServer:
    """Steht für mssql_python: Meldungen und Ergebnisse, wie der Treiber sie liefert."""

    def __init__(self, returned=0):
        self.returned = returned

    def connect(self, text, **options):
        self.text = text
        return self

    def cursor(self):
        self.messages = [("[01000] (0)", "[Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Hallo")]
        self.sets = [(None, []), ([("nr",)], [(1,), (2,)]), ([("hopper_rc",)], [(self.returned,)])]
        return self

    def execute(self, sql, values):
        self.sql, self.values = sql, values

    @property
    def description(self):
        return self.sets[0][0]

    def __iter__(self):
        return iter(self.sets[0][1])

    def fetchone(self):
        return self.sets[0][1][0]

    def nextset(self):
        self.sets.pop(0)
        return bool(self.sets)


def test_sql_server(monkeypatch):
    fake = FakeSqlServer(returned=7)
    monkeypatch.setitem(sys.modules, "mssql_python", fake)
    c = {"kind": "sqlserver", "auth": "password", "server": "sql01", "port": "1444", "database": "dwh"}
    lines = []
    db = database.connect(c | {"user": "etl", "password": "a;b}=c", "options": "Application Name=Hopper"}, lines.append)
    assert "Server=sql01,1444;Database=dwh;UID=etl;PWD={a;b}}=c};Encrypt=no" in fake.text
    assert db.call("dbo.usp_Laden", {"@Tag": "1", "Ort": "x"}, 30) == 7
    assert "EXEC @hopper_rc = dbo.usp_Laden @Tag = ?, @Ort = ?;" in fake.sql and fake.values == ("1", "x")
    assert lines == ["Meldung: Hallo", "Ergebnis 1, Zeile 1: nr=1", "Ergebnis 1, Zeile 2: nr=2", "Ergebnis 1: 2 Zeilen"]
    assert fake.timeout == 30

    database.connect({"kind": "sqlserver", "auth": "windows", "server": "s", "trustServerCertificate": True})
    assert "Trusted_Connection=yes" in fake.text and "Encrypt=yes" in fake.text and "UID" not in fake.text
