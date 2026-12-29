"""SQLite-Ablage: Läufe, Schritte, Ereignisse, Zustand des Planers und zuletzt gelesene Job-Dateien.

Server und Worker sind eigene Prozesse und schreiben beide. Deshalb gilt:
  - Jede Änderung setzt nur die Spalten, die sie wirklich ändert (nie den ganzen Lauf zurückschreiben).
  - Statuswechsel prüfen den alten Status mit (siehe expect), sonst gewinnt der Falsche.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ACTIVE = ("starting", "running", "retrying")
FINAL = ("success", "failed", "aborted", "lost", "skipped")
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE run (
    id               TEXT PRIMARY KEY,
    job              TEXT NOT NULL,
    trigger          TEXT NOT NULL,               -- cron, after, manual, cli, webhook, test
    triggered_by     TEXT NOT NULL,
    status           TEXT NOT NULL,
    queued_at        INTEGER NOT NULL,            -- alle Zeiten: Unix-Millisekunden (UTC), 0 = noch nicht
    scheduled_for    INTEGER NOT NULL DEFAULT 0,
    launched_at      INTEGER NOT NULL DEFAULT 0,  -- Worker-Prozess gestartet
    started_at       INTEGER NOT NULL DEFAULT 0,
    ended_at         INTEGER NOT NULL DEFAULT 0,
    exit_code        INTEGER,
    attempt          INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 1,
    message          TEXT NOT NULL DEFAULT '',
    error_lines      TEXT NOT NULL DEFAULT '[]',
    parameters       TEXT NOT NULL DEFAULT '{}',
    job_snapshot     TEXT NOT NULL,               -- Job, wie er beim Einreihen war
    host             TEXT NOT NULL DEFAULT '',
    worker_pid       INTEGER NOT NULL DEFAULT 0,
    worker_start     REAL NOT NULL DEFAULT 0,     -- PIDs werden wiederverwendet: Startzeit gehört dazu
    hop_pid          INTEGER NOT NULL DEFAULT 0,
    hop_start        REAL NOT NULL DEFAULT 0,
    wait_reason      TEXT NOT NULL DEFAULT '',
    wait_for         TEXT NOT NULL DEFAULT '',
    expected_ms      INTEGER NOT NULL DEFAULT 0,
    unusual_after_ms INTEGER NOT NULL DEFAULT 0,
    warn_text        TEXT NOT NULL DEFAULT '',
    cancel_by        TEXT NOT NULL DEFAULT '',    -- gesetzt = Abbruch gewünscht
    follow_ups_done  INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX run_job ON run (job, queued_at);
CREATE INDEX run_queued ON run (queued_at);
CREATE INDEX run_open ON run (status) WHERE status IN ('queued', 'starting', 'running', 'retrying');
CREATE INDEX run_follow_up ON run (id) WHERE status = 'success' AND follow_ups_done = 0;

CREATE TABLE step (
    run_id     TEXT NOT NULL REFERENCES run (id) ON DELETE CASCADE,
    idx        INTEGER NOT NULL,
    label      TEXT NOT NULL,
    type       TEXT NOT NULL,
    on_error   TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    exit_code  INTEGER,
    started_at INTEGER NOT NULL DEFAULT 0,
    ended_at   INTEGER NOT NULL DEFAULT 0,
    attempts   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, idx)
) STRICT, WITHOUT ROWID;

-- Protokoll. Meldungen an Teams und E-Mail werden später aus diesen Ereignissen erzeugt.
CREATE TABLE event (
    id     INTEGER PRIMARY KEY,
    at     INTEGER NOT NULL,
    kind   TEXT NOT NULL,
    job    TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    text   TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX event_at ON event (at);

CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT, WITHOUT ROWID;

-- Zuletzt gelesener Stand der Job-Dateien, falls das Netzlaufwerk nicht erreichbar ist
CREATE TABLE job_file (file TEXT PRIMARY KEY, content TEXT NOT NULL, read_at INTEGER NOT NULL) STRICT, WITHOUT ROWID;
"""

RUN_JSON = ("error_lines", "parameters", "job_snapshot")


def _encode(columns: dict[str, Any]) -> dict[str, Any]:
    return {k: json.dumps(v, ensure_ascii=False) if k in RUN_JSON else v for k, v in columns.items()}


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    return {k: json.loads(v) if k in RUN_JSON else v for k, v in dict(row).items()}


class Store:
    """Eine Verbindung. Jeder Thread und jeder Prozess öffnet seine eigene."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # autocommit: Transaktionen beginnen nur ausdrücklich über transaction()
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self._create_schema()

    def _create_schema(self) -> None:
        with self.transaction():
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(f"{self.path} stammt von einer neueren Hopper-Version (Schema {version}).")
            if version == 0:
                # nicht executescript: das würde die offene Transaktion vorher abschließen
                for statement in _statements(SCHEMA):
                    self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Alles oder nichts. Darf verschachtelt werden, dann zählt die äußere."""
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # --- Läufe ---

    def add_run(self, columns: dict[str, Any], steps: Iterable[dict[str, Any]]) -> None:
        with self.transaction():
            self._insert("run", _encode(columns))
            for idx, step in enumerate(steps):
                self._insert("step", {"run_id": columns["id"], "idx": idx, **step})

    def _insert(self, table: str, columns: dict[str, Any]) -> None:
        names = ", ".join(columns)
        marks = ", ".join(f":{k}" for k in columns)
        self.db.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", columns)

    def update_run(self, run_id: str, *, expect: Iterable[str] = (), **columns: Any) -> bool:
        """Setzt einzelne Spalten. Mit expect nur, wenn der Status noch einer von diesen ist."""
        expected = list(expect)
        sql = f"UPDATE run SET {', '.join(f'{k} = ?' for k in columns)} WHERE id = ?"
        if expected:
            sql += f" AND status IN ({', '.join('?' * len(expected))})"
        return self.db.execute(sql, [*_encode(columns).values(), run_id, *expected]).rowcount == 1

    def update_step(self, run_id: str, idx: int, **columns: Any) -> None:
        sets = ", ".join(f"{k} = ?" for k in columns)
        self.db.execute(f"UPDATE step SET {sets} WHERE run_id = ? AND idx = ?", [*columns.values(), run_id, idx])

    def close_open_steps(self, run_id: str, status: str) -> None:
        self.db.execute(
            "UPDATE step SET status = ? WHERE run_id = ? AND status IN ('pending', 'running')", (status, run_id)
        )

    def run(self, run_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        return _decode(row) if row else None

    def steps(self, run_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM step WHERE run_id = ? ORDER BY idx", (run_id,))]

    def runs(self, where: str = "1", args: Iterable[Any] = (), limit: int = -1) -> list[dict[str, Any]]:
        """Läufe, neueste zuerst. where ist fester SQL-Text aus dem Code, Werte immer über args."""
        sql = f"SELECT * FROM run WHERE {where} ORDER BY queued_at DESC, rowid DESC LIMIT ?"
        return [_decode(r) for r in self.db.execute(sql, [*args, limit])]

    def queued(self) -> list[dict[str, Any]]:
        return self.runs("status = 'queued'")[::-1]  # älteste zuerst

    def active(self) -> list[dict[str, Any]]:
        return self.runs("status IN ('starting', 'running', 'retrying')")

    # --- Ereignisse und Zustand ---

    def add_event(self, at: int, kind: str, *, job: str = "", run_id: str = "", text: str = "") -> None:
        self._insert("event", {"at": at, "kind": kind, "job": job, "run_id": run_id, "text": text})

    def events(self, limit: int = 300) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM event ORDER BY id DESC LIMIT ?", (limit,))]

    def get_state(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, key: str, value: Any) -> None:
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))

    # --- Job-Dateien ---

    def job_files(self) -> dict[str, str]:
        return {r["file"]: r["content"] for r in self.db.execute("SELECT file, content FROM job_file")}

    def save_job_files(self, files: dict[str, str], at: int) -> None:
        with self.transaction():
            self.db.execute("DELETE FROM job_file")
            self.db.executemany("INSERT INTO job_file VALUES (?, ?, ?)", [(f, c, at) for f, c in files.items()])


def _statements(script: str) -> Iterator[str]:
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""
