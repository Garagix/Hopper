"""Hauptprozess: liest die Job-Dateien, taktet den Planer, bedient die Weboberfläche, meldet und räumt auf."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from . import archive, checks, drives, eventlog, https, runs
from .clock import now_ms, to_local, zone
from .job_folder import JobFolder
from .jobs import Job
from .notify import Notifier
from .planner import Planner
from .settings import Settings, settings_path
from .store import Store
from .web.server import WebServer

TICK_SECONDS = 2
READ_SECONDS = 10
ARCHIVE_TIME = "03:00"  # vor dem Aufräumen
CLEANUP_TIME = "03:15"
ARCHIVE_RETRY_SECONDS = 3600

log = logging.getLogger("hopper")


class AlreadyRunning(RuntimeError):
    pass


@contextmanager
def single_instance(data: Path) -> Iterator[None]:
    """Genau ein Server je Datenordner. Ein zweiter würde Zeitpläne doppelt auslösen."""
    data.mkdir(parents=True, exist_ok=True)
    with (data / "server.lock").open("a+b") as file:
        try:
            _lock(file)
        except OSError as e:
            raise AlreadyRunning(f"Für {data} läuft schon ein Hopper-Server.") from e
        yield  # das Betriebssystem löst die Sperre mit dem Ende des Prozesses, auch nach einem Absturz


def _lock(file: IO[bytes]) -> None:
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def server_running(data: Path) -> bool:
    if not (data / "server.lock").exists():
        return False
    try:
        with single_instance(data):
            return False
    except AlreadyRunning:
        return True


class Server:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.stopping = threading.Event()
        self.jobs: list[Job] | None = None  # None = noch nicht gelesen
        self.drive_problems: list[str] = []
        self.folder: JobFolder
        self._settings_stamp = self._read_settings_stamp()

    def open(self) -> None:
        """Legt die Datenbank an oder bringt sie auf den neuen Stand."""
        self.folder = JobFolder(self.settings, Store(self.settings.database))

    def run(self) -> None:
        data = self.settings.data
        if drives.is_network_path(data):
            raise RuntimeError(
                f"Der Datenordner {data} liegt auf einem Netzlaufwerk. SQLite braucht eine lokale Platte."
            )
        with single_instance(data):
            self.open()
            web = WebServer(self)  # belegt den Port: Ist er schon vergeben, endet der Start hier
            store = Store(self.settings.database)
            store.add_event(now_ms(), "server-start")
            threading.Thread(target=self._watch_files, name="jobs", daemon=True).start()
            threading.Thread(target=self._send_messages, name="meldungen", daemon=True).start()
            threading.Thread(target=self._archive_nightly, name="archiv", daemon=True).start()
            web.start()
            log.info("Hopper läuft auf %s. Ordner: %s", web.url, self.settings.root)
            try:
                self._tick_until_stopped(store)
            finally:
                web.stop()
                store.add_event(now_ms(), "server-stopp")
                store.close()
                log.info("Hopper beendet. Laufende Hop-Läufe laufen weiter.")

    def refresh_jobs(self) -> None:
        self.jobs = self.folder.read()

    def use_settings(self, settings: Settings) -> None:
        """Neue Einstellungen gelten ab dem nächsten Takt. Port und Ordner erst nach einem Neustart."""
        self.settings = settings
        self.folder.settings = settings
        self._settings_stamp = self._read_settings_stamp()

    def _read_settings_stamp(self) -> int:
        try:
            return settings_path(self.settings.root).stat().st_mtime_ns
        except OSError:
            return 0

    def _reload_settings(self, store: Store) -> None:
        """Von Hand geänderte settings.json übernehmen."""
        stamp = self._read_settings_stamp()
        if stamp == self._settings_stamp:
            return
        try:
            self.use_settings(Settings.load(self.settings.root))
            store.add_event(now_ms(), "einstellungen-geladen", target="settings.json")
        except (OSError, ValueError) as e:
            self._settings_stamp = stamp  # erst nach der nächsten Änderung wieder versuchen
            store.add_event(now_ms(), "einstellungen-fehler", target="settings.json", text=f"Nicht lesbar: {e}")
            log.warning("settings.json ist nicht lesbar, es gelten die bisherigen Einstellungen: %s", e)

    def _watch_files(self) -> None:
        """Eigener Thread: Ein hängendes Netzlaufwerk darf den Planer nicht aufhalten."""
        store = Store(self.settings.database)
        first = True
        while not self.stopping.is_set():
            try:
                self._reload_settings(store)
                before = self.folder.problem
                if first or before:
                    self._connect_drives(store)
                self.refresh_jobs()
                if self.folder.problem and self.folder.problem != before:
                    log.warning("%s Es gilt der zuletzt gelesene Stand.", self.folder.problem)
                if first:
                    jobs = self.jobs or []
                    log.info("%d Jobs gelesen, davon %d fehlerhaft.", len(jobs), sum(bool(j.errors) for j in jobs))
                first = False
            except Exception:
                log.exception("Fehler beim Lesen der Jobs")
            self.stopping.wait(READ_SECONDS)
        store.close()

    def _send_messages(self) -> None:
        """Eigener Thread: Ein hängender Mailserver darf den Planer nicht aufhalten."""
        store = Store(self.settings.database)
        notifier = Notifier(store)
        checked = False
        while not self.stopping.is_set():
            if self.jobs is not None:
                try:
                    if not checked:
                        checked = True
                        self._check_system(store)
                    eventlog.transfer(store, self.settings, now_ms())
                    notifier.tick(self.settings, self.jobs, now_ms())
                except Exception as e:
                    log.exception("Fehler bei den Meldungen")
                    self._report(store, "meldungen-fehler", f"{type(e).__name__}: {e}")
            self.stopping.wait(TICK_SECONDS)
        store.close()

    def _check_system(self, store: Store) -> None:
        """Einmal nach dem Start: Laufen die Jobs auch, wenn niemand angemeldet ist?"""
        items = checks.system_check(self.settings, self.jobs or [], self.folder.problem, self.drive_problems)
        if bad := [f"{i['title']}: {i['detail']}" for i in items if i["status"] == "error"]:
            store.add_event(now_ms(), "selbstpruefung", text="\n".join(bad))
            log.warning("Selbstprüfung: %s", " ".join(bad))

    def _connect_drives(self, store: Store) -> None:
        problems = drives.connect(self.settings["driveMappings"])
        if problems != self.drive_problems:
            for text in problems:
                store.add_event(now_ms(), "laufwerk-fehler", text=text)
                log.warning(text)
            self.drive_problems = problems

    def _tick_until_stopped(self, store: Store) -> None:
        planner = Planner(self.settings, store)
        while not self.stopping.is_set():
            started = time.monotonic()
            if self.jobs is not None:
                try:
                    planner.settings = self.settings
                    planner.tick(self.jobs)
                    self._clean_up_daily(store)
                except Exception as e:
                    # Der Planer darf nie stehen bleiben. Ein Fehler wird gemeldet, der nächste Takt versucht es neu.
                    log.exception("Fehler im Planer")
                    self._report(store, "planer-fehler", f"{type(e).__name__}: {e}")
            self.stopping.wait(max(0.1, TICK_SECONDS - (time.monotonic() - started)))

    def _report(self, store: Store, kind: str, text: str) -> None:
        try:
            # derselbe Fehler bei jedem Takt soll das Protokoll nicht füllen
            last = store.db.execute("SELECT text FROM event ORDER BY id DESC LIMIT 1").fetchone()
            if not last or last[0] != text:
                store.add_event(now_ms(), kind, text=text)
        except Exception:
            log.exception("Der Fehler ließ sich nicht ins Protokoll schreiben")

    def _archive_nightly(self) -> None:
        """Eigener Thread: Ein hängendes Netzlaufwerk darf den Planer nicht aufhalten."""
        store = Store(self.settings.database)
        while not self.stopping.is_set():
            pause = 30
            try:
                self._archive_if_due(store)
            except Exception as e:
                log.exception("Fehler beim Archivieren")
                text = f"Die Datenbank ließ sich nicht archivieren: {e}"
                if store.get_state("archive_error") != text:  # bei jedem Versuch derselbe Fehler: einmal genügt
                    store.set_state("archive_error", text)
                    store.add_event(now_ms(), "archiv-fehler", text=text)
                pause = ARCHIVE_RETRY_SECONDS
            self.stopping.wait(pause)
        store.close()

    def _archive_if_due(self, store: Store) -> None:
        local = to_local(now_ms(), zone(self.settings["timeZone"]))
        today = local.date().isoformat()
        if (
            not self.settings["archive"]["enabled"]
            or f"{local:%H:%M}" < ARCHIVE_TIME
            or store.get_state("archived") == today
        ):
            return
        target = archive.create_nightly(self.settings, local.date())
        store.set_state("archived", today)
        store.set_state("archive_error", "")
        log.info("Datenbank archiviert: %s", target)

    def _clean_up_daily(self, store: Store) -> None:
        local = to_local(now_ms(), zone(self.settings["timeZone"]))
        today = local.date().isoformat()
        if f"{local:%H:%M}" < CLEANUP_TIME or store.get_state("cleaned_up") == today:
            return
        store.set_state("cleaned_up", today)
        if text := https.expiry_warning(self.settings):
            store.add_event(now_ms(), "zertifikat", text=text)
        if removed := runs.delete_old(store, self.settings, now_ms()):
            store.add_event(now_ms(), "aufgeraeumt", text=f"{removed} alte Läufe gelöscht.")
