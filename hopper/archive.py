"""Archiv: jede Nacht eine vollständige, geprüfte Kopie der Datenbank, ohne den Betrieb anzuhalten.

Tageskopien bleiben einige Tage, die erste Kopie jedes Monats bleibt für immer. Läufe stehen 90 Tage in der
Datenbank (retentionDays), deshalb steckt jeder Lauf in mindestens einer Monatskopie.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from .clock import now_ms, to_local, zone
from .errors import UserError
from .settings import Settings
from .store import SCHEMAS, Store

NIGHTLY = re.compile(r"hopper-(\d{4}-\d{2}-\d{2})\.db")  # Kopien von Hand tragen auch die Uhrzeit und bleiben
MIN_RETENTION = 32  # Tage. Darunter kann ein Lauf zwischen zwei Monatskopien gelöscht werden


def create(settings: Settings, name: str, folder: Path | None = None) -> Path:
    """Kopiert über die Backup-Schnittstelle von SQLite. Eine einfache Dateikopie wäre unvollständig (WAL)."""
    if not settings.database.exists():
        raise UserError(f"Noch keine Datenbank in {settings.data}.")
    folder = folder or settings.archive_folder
    folder.mkdir(parents=True, exist_ok=True)
    # Erst lokal fertigstellen: SQLite-Dateien auf Netzlaufwerken sind unzuverlässig
    local = settings.data / f"archiv-{os.getpid()}.tmp"
    target = folder / name
    partial = folder / f"{name}.tmp"
    try:
        local.unlink(missing_ok=True)
        with closing(sqlite3.connect(settings.database, timeout=30)) as source, closing(sqlite3.connect(local)) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")  # eine einzige Datei, ohne Nebendateien
            copy.execute("DELETE FROM session")  # Anmeldungen gehören nicht ins Archiv
            copy.commit()
            if (result := copy.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
                raise RuntimeError(f"Die Kopie der Datenbank ist beschädigt: {result}")
        shutil.copyfile(local, partial)
        os.replace(partial, target)
    finally:
        local.unlink(missing_ok=True)
        if partial.exists():
            partial.unlink()
    return target


def create_nightly(settings: Settings, today: date) -> Path:
    target = create(settings, f"hopper-{today}.db")
    for path in outdated(_nightly(settings.archive_folder), today, int(settings["archive"]["keepDays"])):
        path.unlink()
    return target


def create_now(settings: Settings, folder: Path | None = None) -> Path:
    local = to_local(now_ms(), zone(settings["timeZone"]))
    return create(settings, f"hopper-{local:%Y-%m-%d-%H%M%S}.db", folder)


def _nightly(folder: Path) -> dict[date, Path]:
    if not folder.is_dir():
        return {}
    return {date.fromisoformat(m[1]): p for p in folder.iterdir() if (m := NIGHTLY.fullmatch(p.name))}


def outdated(copies: dict[date, Path], today: date, keep_days: int) -> list[Path]:
    monthly = {min(d for d in copies if (d.year, d.month) == month) for month in {(d.year, d.month) for d in copies}}
    return [p for d, p in copies.items() if d not in monthly and d <= today - timedelta(days=keep_days)]


def check(settings: Settings) -> tuple[str, str]:
    """Für die Selbstprüfung: Status und Text."""
    if not settings["archive"]["enabled"]:
        return "info", "Ausgeschaltet. Es gibt keine nächtliche Kopie der Datenbank."
    folder = settings.archive_folder
    try:
        copies = _nightly(folder)
    except OSError as e:
        return "error", f"{folder} ist nicht lesbar: {e}"
    if not copies:
        return (
            "info",
            f"Noch keine Kopie in {folder}. Die erste entsteht heute Nacht oder wenige Minuten nach dem Start.",
        )
    newest = max(copies)
    text = f"Letzte Kopie vom {newest:%d.%m.%Y}, insgesamt {len(copies)} in {folder}"
    if newest < to_local(now_ms(), zone(settings["timeZone"])).date() - timedelta(days=1):
        return "error", f"{text}. Seitdem ist keine gelungen, der Grund steht im Protokoll."
    if 0 < int(settings["retentionDays"]) < MIN_RETENTION:
        return "warn", (
            f"{text}. Läufe werden schon nach {settings['retentionDays']} Tagen gelöscht, "
            f"dem Archiv fehlen deshalb welche. Bitte mindestens {MIN_RETENTION} Tage aufbewahren."
        )
    return "ok", text


def restore(settings: Settings, source: Path) -> Path | None:
    """Ersetzt die Datenbank durch eine Kopie. Nur bei gestopptem Server aufrufen.

    Was damals wartete oder lief, startet nicht noch einmal. Ergebnis: Ort der bisherigen Datenbank.
    """
    _check_copy(source)
    replaced = None
    fresh = settings.data / "hopper.db.neu"
    settings.data.mkdir(parents=True, exist_ok=True)
    fresh.unlink(missing_ok=True)
    try:
        shutil.copyfile(source, fresh)
        _calm(fresh)
        if settings.database.exists():
            store = Store(settings.database)
            try:
                if store.active():
                    raise UserError("Es laufen noch Workflows. Bitte warten, bis sie fertig sind.")
            finally:
                store.close()  # schreibt die Nebendateien in die Hauptdatei zurück
            local = to_local(now_ms(), zone(settings["timeZone"]))
            replaced = settings.data / f"hopper-ersetzt-{local:%Y-%m-%d-%H%M%S}.db"
            if any(settings.database.with_name(f"hopper.db{end}").exists() for end in ("-wal", "-shm")):
                raise UserError("Ein anderes Programm hat die Datenbank noch geöffnet. Bitte zuerst schließen.")
            os.replace(settings.database, replaced)
        os.replace(fresh, settings.database)
    finally:
        fresh.unlink(missing_ok=True)
    return replaced


def _check_copy(source: Path) -> None:
    if not source.is_file():
        raise UserError(f"{source} gibt es nicht.")
    try:
        with closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            db.execute("SELECT id FROM run LIMIT 1")
            intact = db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.Error as e:
        raise UserError(f"{source} ist keine Kopie der Hopper-Datenbank: {e}") from None
    if not intact:
        raise UserError(f"{source} ist beschädigt.")
    if version > len(SCHEMAS):
        raise UserError(f"{source} stammt von einer neueren Hopper-Version. Bitte zuerst Hopper aktualisieren.")


def _calm(path: Path) -> None:
    store = Store(path)
    try:
        now, text = now_ms(), "Datenbank aus dem Archiv wiederhergestellt."
        with store.transaction():
            for run in store.active():
                store.update_run(run["id"], status="lost", ended_at=now, message=text)
                store.close_open_steps(run["id"], "lost")
            for run in store.queued():
                store.update_run(run["id"], status="skipped", ended_at=now, message=text)
            store.db.execute("UPDATE run SET follow_ups_done = 1")
            store.add_event(now, "archiv-wiederhergestellt", text=text)
            # Alte Ereignisse sind längst gemeldet
            store.set_state("notify_queue", [])
            for key in ("eventlog_event", "notify_event"):
                if store.get_state(key) is not None:
                    store.set_state(key, store.last_event_id())
    finally:
        store.close()
