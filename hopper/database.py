"""Datenbanken: verbinden und eine Prozedur aufrufen.

Die Treiber unterscheiden sich in Kleinigkeiten, die hier verschwinden sollen: wie Parameter heißen,
wie Meldungen der Prozedur ankommen und woran man ein Zeitlimit erkennt. Jeder Treiber wird erst
geladen, wenn er gebraucht wird, damit der Server ohne sie startet.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from .connections import parse_options
from .errors import UserError

LOGIN_SECONDS = 15
SHOWN_ROWS = 20
Log = Callable[[str], None]


class QueryTimeout(Exception):
    """Die Datenbank hat die Prozedur wegen des Zeitlimits abgebrochen."""


class Failed(Exception):
    """Fehler mit lesbarem Text, zum Beispiel aus der Datenbank."""


class Database:
    """Eine offene Verbindung. Unterklassen setzen self.db und passen die Besonderheiten an."""

    db: Any
    timed_out = False

    def __init__(self, c: dict[str, Any], log: Log) -> None:
        self.c = c
        self.log = log
        self.options = parse_options(c.get("options") or "")
        self.connect()

    # --- je Datenbank ---

    def connect(self) -> None:
        raise NotImplementedError

    def execute(self, procedure: str, parameters: dict[str, str], timeout: int) -> Iterable[Any]:
        """Startet die Prozedur und liefert nacheinander die Cursor mit Ergebnissen."""
        raise NotImplementedError

    def describe(self) -> str:
        return f"{self.c['server']}, {self.c.get('database')}"

    def is_timeout(self, error: Exception) -> bool:
        return False

    def text(self, error: Exception) -> str:
        return str(error)

    # --- gemeinsam ---

    def close(self) -> None:
        self.db.close()

    def call(self, procedure: str, parameters: dict[str, str], timeout: int) -> int | None:
        """timeout in Sekunden, 0 = keins. Ergebnis: Rückgabewert der Prozedur, falls es einen gibt."""
        self.returned: int | None = None
        try:
            for number, cursor in enumerate(self.execute(procedure, parameters, timeout), 1):
                self._show(cursor, number)
        except Exception as e:
            if isinstance(e, QueryTimeout) or self.timed_out or self.is_timeout(e):
                raise QueryTimeout from e
            raise Failed(self.text(e)) from e
        return self.returned

    @contextmanager
    def _time_limit(self, seconds: int, cancel: Callable[[], None]) -> Iterator[None]:
        """Für Datenbanken und Treiber ohne eigenes Zeitlimit: cancel läuft nach Ablauf in einem anderen Thread."""

        def expired() -> None:
            self.timed_out = True
            cancel()

        timer = threading.Timer(seconds, expired)
        if seconds:
            timer.daemon = True
            timer.start()
        try:
            yield
        finally:
            timer.cancel()
        if self.timed_out:  # manche Anweisungen enden nach dem Abbruch ohne Fehler, zum Beispiel SLEEP in MySQL
            raise QueryTimeout

    def _show(self, cursor: Any, number: int) -> None:
        names = [column[0] for column in cursor.description]
        count = 0
        for row in cursor:
            count += 1
            if count <= SHOWN_ROWS:
                values = ", ".join(f"{n}={'NULL' if v is None else v}" for n, v in zip(names, row, strict=True))
                self.log(f"Ergebnis {number}, Zeile {count}: {values[:2000]}")
        more = f" (erste {SHOWN_ROWS} gezeigt)" if count > SHOWN_ROWS else ""
        self.log(f"Ergebnis {number}: {count} {'Zeile' if count == 1 else 'Zeilen'}{more}")


def _result_sets(cursor: Any, after_each: Callable[[], None] = lambda: None) -> Iterator[Any]:
    """Alle Ergebnisse eines DB-API-Cursors. Anweisungen ohne Ergebnis (INSERT) werden übergangen."""
    while True:
        after_each()
        if cursor.description:
            yield cursor
        if not cursor.nextset():
            after_each()
            return


def _keywords(options: dict[str, str]) -> dict[str, Any]:
    """Optionen als Argumente für den Treiber: "ssl_verify_cert=true;connect_timeout=5"."""
    words = {"true": True, "yes": True, "false": False, "no": False}
    return {k: int(v) if re.fullmatch(r"[0-9]+", v) else words.get(v.lower(), v) for k, v in options.items()}


def _odbc_value(value: str) -> str:
    """Klammert nur, wo es sein muss: Manche ODBC-Treiber lesen {wert} als Wert mit Klammern."""
    if ";" in value or value[:1] in "{ " or value[-1:] == " ":
        return "{" + value.replace("}", "}}") + "}"
    return value


def _connection_string(parts: dict[str, str]) -> str:
    return ";".join(f"{k}={v}" for k, v in parts.items())


class _Odbc(Database):
    """Gemeinsames von ODBC und SQL Server: Meldungen, Zeitlimit und Fehlertexte."""

    def is_timeout(self, error: Exception) -> bool:
        return bool(re.search(r"HYT0[01]|timeout expired", str(error), re.IGNORECASE))

    def text(self, error: Exception) -> str:
        """Aus "[42000] [Microsoft][ODBC Driver][SQL Server]Text (50000) (SQLExecDirectW)" wird "Text"."""
        text = str(error.args[1]) if len(error.args) > 1 else str(error)
        text = re.sub(r"^\[\w{5}\]\s*", "", text)
        text = re.sub(r"\[(Microsoft|unixODBC|IBM|ODBC[^\]]*|SQL Server|CLI Driver|Driver Manager)\]\s*", "", text)
        return re.sub(r"\s*\(-?\d+\) \(SQL\w+\)", "", text).strip()

    def _show_messages(self, cursor: Any) -> None:
        for _, text in cursor.messages:
            if shown := self.text(Exception(text)):
                self.log(f"Meldung: {shown}")
        cursor.messages.clear()


class SqlServer(_Odbc):
    def connect(self) -> None:
        import mssql_python

        c = self.c
        names = {k.lower().replace(" ", "") for k in self.options}
        parts = {
            "Server": _odbc_value(f"{c['server']}{',' if c.get('port') else ''}{c.get('port') or ''}"),
        }
        if c.get("database"):
            parts["Database"] = _odbc_value(c["database"])
        if c["auth"] == "windows":
            parts["Trusted_Connection"] = "yes"
        else:
            parts |= {"UID": _odbc_value(c["user"]), "PWD": _odbc_value(c["password"])}
        if c.get("trustServerCertificate"):
            parts["TrustServerCertificate"] = "yes"
        if "encrypt" not in names:
            # Der neue Treiber verlangt sonst ein geprüftes Zertifikat. Das alte Tool verschlüsselte nur auf Wunsch,
            # bestehende Verbindungen sollen weiter funktionieren. Die Anmeldung ist immer verschlüsselt.
            parts["Encrypt"] = "yes" if c.get("trustServerCertificate") else "no"
        yes_no = {"true": "yes", "false": "no"}
        parts |= {k: yes_no.get(v.lower(), v) for k, v in self.options.items()}
        self.db = mssql_python.connect(_connection_string(parts), autocommit=True, timeout=LOGIN_SECONDS)

    def execute(self, procedure: str, parameters: dict[str, str], timeout: int) -> Iterator[Any]:
        self.db.timeout = timeout
        cursor = self.db.cursor()
        named = ", ".join(f"{k if k.startswith('@') else '@' + k} = ?" for k in parameters)
        # Den Rückgabewert einer Prozedur gibt es nur über eine Variable. Er kommt als letztes Ergebnis.
        sql = f"DECLARE @hopper_rc int; EXEC @hopper_rc = {procedure} {named}; SELECT @hopper_rc AS hopper_rc;"
        cursor.execute(sql, tuple(parameters.values()))
        for result in _result_sets(cursor, lambda: self._show_messages(cursor)):
            if [column[0] for column in result.description] == ["hopper_rc"]:
                self.returned = result.fetchone()[0]
            else:
                yield result


class OdbcSource(_Odbc):
    def connect(self) -> None:
        import pyodbc

        parts = {"DSN": self.c["server"]}
        if self.c["auth"] == "password":
            parts |= {"UID": _odbc_value(self.c["user"]), "PWD": _odbc_value(self.c["password"])}
        self.db = pyodbc.connect(_connection_string(parts | self.options), autocommit=True, timeout=LOGIN_SECONDS)

    def execute(self, procedure: str, parameters: dict[str, str], timeout: int) -> Iterator[Any]:
        cursor = self.db.cursor()
        marks = ", ".join("?" * len(parameters))  # ODBC kennt nur die Reihenfolge
        with self._time_limit(timeout, cursor.cancel):  # Connection.timeout kennt nicht jeder Treiber
            cursor.execute(f"{{CALL {procedure}({marks})}}", tuple(parameters.values()))
            yield from _result_sets(cursor, lambda: self._show_messages(cursor))

    def describe(self) -> str:
        return f"DSN {self.c['server']}"


class Oracle(Database):
    def connect(self) -> None:
        import oracledb

        c = self.c
        # Ohne Server ist database ein Alias aus der tnsnames.ora im Ordner TNS_ADMIN
        dsn = f"{c['server']}:{c.get('port') or 1521}/{c['database']}" if c.get("server") else c["database"]
        if c["auth"] == "os":
            try:
                oracledb.init_oracle_client()
            except oracledb.Error as e:
                raise UserError(
                    f"Die Anmeldung mit dem Windows-Konto braucht einen installierten Oracle Client: {self.text(e)}"
                ) from None
            login: dict[str, Any] = {"externalauth": True}
        else:
            login = {"user": c["user"], "password": c["password"]}
        defaults = {"tcp_connect_timeout": LOGIN_SECONDS} if c["auth"] != "os" and c.get("server") else {}
        self.db = oracledb.connect(dsn=dsn, **login, **(defaults | _keywords(self.options)))

    def execute(self, procedure: str, parameters: dict[str, str], timeout: int) -> Iterator[Any]:
        cursor = self.db.cursor()
        cursor.callproc("dbms_output.enable", [None])
        self.db.call_timeout = timeout * 1000
        try:
            cursor.callproc(procedure, keyword_parameters={k.lstrip("@:"): v for k, v in parameters.items()})
        except Exception:
            self._show_output(quiet=True)  # was die Prozedur bis zum Fehler geschrieben hat
            raise
        self.db.call_timeout = 0
        self._show_output()
        yield from cursor.getimplicitresults()
        self.db.commit()

    def _show_output(self, quiet: bool = False) -> None:
        """Oracle kennt kein PRINT, Prozeduren schreiben mit DBMS_OUTPUT.PUT_LINE."""
        try:
            self.db.call_timeout = 10_000
            with self.db.cursor() as cursor:
                line, status = cursor.var(str, 32767), cursor.var(int)
                for _ in range(1000):
                    cursor.callproc("dbms_output.get_line", [line, status])
                    if status.getvalue():
                        break
                    self.log(f"Meldung: {line.getvalue() or ''}")
        except Exception:
            if not quiet:
                raise
        finally:
            if not quiet:
                self.db.call_timeout = 0

    def is_timeout(self, error: Exception) -> bool:
        return bool(re.search(r"DPY-4024|DPI-1067|ORA-01013|ORA-03156", str(error)))

    def text(self, error: Exception) -> str:
        return "\n".join(t for t in str(error).splitlines() if t and "docs.oracle.com" not in t)

    def describe(self) -> str:
        where = self.c.get("server") or "TNS"
        return f"{where}, {self.c['database']}, Version {self.db.version}"


class PostgreSql(Database):
    def connect(self) -> None:
        import psycopg

        c = self.c
        arguments = {
            "host": c["server"], "port": c.get("port") or 5432, "dbname": c.get("database") or c["user"],
            "user": c["user"], "password": c["password"], "connect_timeout": LOGIN_SECONDS,
            "application_name": "Hopper",
        }  # fmt: skip
        self.db = psycopg.connect(
            **(arguments | self.options), autocommit=True
        )  # die Prozedur darf selbst COMMIT nutzen
        self.db.add_notice_handler(lambda d: self.log(f"Meldung: {d.message_primary}"))

    def execute(self, procedure: str, parameters: dict[str, str], timeout: int) -> Iterator[Any]:
        from psycopg import errors

        cursor = self.db.cursor()
        cursor.execute(f"SET statement_timeout = {int(timeout) * 1000}")
        named = ", ".join(f"{k.lstrip('@')} => %s" for k in parameters)
        # Bis PostgreSQL 10 gab es nur Funktionen, viele „Prozeduren“ sind bis heute welche
        try:
            cursor.execute(f"CALL {procedure}({named})", tuple(parameters.values()))
        except (errors.WrongObjectType, errors.UndefinedFunction) as e:
            try:
                cursor.execute(f"SELECT * FROM {procedure}({named})", tuple(parameters.values()))
            except errors.UndefinedFunction:
                raise e from None  # gibt es weder als Prozedur noch als Funktion
        yield from _result_sets(cursor)

    def is_timeout(self, error: Exception) -> bool:
        return getattr(error, "sqlstate", None) == "57014"

    def text(self, error: Exception) -> str:
        diagnostic = getattr(error, "diag", None)
        parts = [diagnostic.message_primary, diagnostic.message_detail] if diagnostic else []
        return ". ".join(p for p in parts if p) or str(error)


class MySql(Database):
    def connect(self) -> None:
        self.db = self._open()

    def _open(self) -> Any:
        import pymysql

        c = self.c
        arguments = {
            "host": c["server"], "port": int(c.get("port") or 3306), "database": c.get("database") or None,
            "user": c["user"], "password": c["password"], "connect_timeout": LOGIN_SECONDS,
        }  # fmt: skip
        return pymysql.connect(**(arguments | _keywords(self.options)), autocommit=True)

    def execute(self, procedure: str, parameters: dict[str, str], timeout: int) -> Iterator[Any]:
        cursor = self.db.cursor()
        marks = ", ".join(["%s"] * len(parameters))  # MySQL kennt nur die Reihenfolge
        with self._time_limit(timeout, self._kill):
            cursor.execute(f"CALL {procedure}({marks})", tuple(parameters.values()))
            yield from _result_sets(cursor)

    def _kill(self) -> None:
        """MySQL hat kein Zeitlimit für Prozeduren. Nur eine zweite Verbindung kann sie beenden."""
        other = self._open()
        try:
            other.cursor().execute(f"KILL QUERY {self.db.thread_id()}")
        finally:
            other.close()

    def text(self, error: Exception) -> str:
        return f"{error.args[1]} ({error.args[0]})" if len(error.args) > 1 else str(error)


DATABASES: dict[str, type[Database]] = {
    "sqlserver": SqlServer,
    "oracle": Oracle,
    "postgresql": PostgreSql,
    "mysql": MySql,
    "odbc": OdbcSource,
}


def connect(c: dict[str, Any], log: Log = lambda text: None) -> Database:
    if c.get("value"):
        raise UserError("Die Verbindung hat noch die alte Form. Bitte unter Administration neu erfassen.")
    kind = DATABASES[c["kind"]]
    try:
        return kind(c, log)
    except UserError:
        raise
    except TypeError as e:  # der Treiber kennt ein Argument nicht
        raise UserError(f"Weitere Optionen: {e}") from None
    except Exception as e:
        text = kind.text(object.__new__(kind), e)
        raise Failed(f"Keine Verbindung: {text or type(e).__name__}") from e
