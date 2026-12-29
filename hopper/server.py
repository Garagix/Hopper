"""Hauptprozess: liest die Job-Dateien, taktet den Planer und räumt nachts auf."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from . import drives, runs
from .clock import now_ms, to_local, zone
from .jobs import Job, JobFolder
from .planner import Planner
from .settings import Settings
from .store import Store

TICK_SECONDS = 2
READ_SECONDS = 10
CLEANUP_TIME = "03:15"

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

    def run(self) -> None:
        data = self.settings.data
        if drives.is_network_path(data):
            raise RuntimeError(
                f"Der Datenordner {data} liegt auf einem Netzlaufwerk. SQLite braucht eine lokale Platte."
            )
        with single_instance(data):
            store = Store(data / "hopper.db")
            store.add_event(now_ms(), "server-start")
            reader = threading.Thread(target=self._read_jobs, name="jobs", daemon=True)
            reader.start()
            log.info("Hopper läuft. Ordner: %s", self.settings.root)
            try:
                self._tick_until_stopped(store)
            finally:
                store.add_event(now_ms(), "server-stopp")
                store.close()
                log.info("Hopper beendet. Laufende Hop-Läufe laufen weiter.")

    def _read_jobs(self) -> None:
        """Eigener Thread: Ein hängendes Netzlaufwerk darf den Planer nicht aufhalten."""
        store = Store(self.settings.data / "hopper.db")
        folder = JobFolder(self.settings, store)
        drive_problems: list[str] = []
        first = True
        while not self.stopping.is_set():
            try:
                if first or folder.problem:
                    problems = drives.connect(self.settings["driveMappings"])
                    if problems != drive_problems:
                        for text in problems:
                            store.add_event(now_ms(), "laufwerk-fehler", text=text)
                            log.warning(text)
                        drive_problems = problems
                before = folder.problem
                jobs = folder.read()
                folder.report(jobs)
                if folder.problem and folder.problem != before:
                    log.warning("%s Es gilt der zuletzt gelesene Stand.", folder.problem)
                if first:
                    log.info("%d Jobs gelesen, davon %d fehlerhaft.", len(jobs), sum(bool(j.errors) for j in jobs))
                self.jobs = jobs
                first = False
            except Exception:
                log.exception("Fehler beim Lesen der Jobs")
            self.stopping.wait(READ_SECONDS)
        store.close()

    def _tick_until_stopped(self, store: Store) -> None:
        planner = Planner(self.settings, store)
        while not self.stopping.is_set():
            started = time.monotonic()
            if self.jobs is not None:
                try:
                    planner.tick(self.jobs)
                    self._clean_up_daily(store)
                except Exception as e:
                    # Der Planer darf nie stehen bleiben. Ein Fehler wird gemeldet, der nächste Takt versucht es neu.
                    log.exception("Fehler im Planer")
                    self._report(store, f"{type(e).__name__}: {e}")
            self.stopping.wait(max(0.1, TICK_SECONDS - (time.monotonic() - started)))

    def _report(self, store: Store, text: str) -> None:
        try:
            # derselbe Fehler bei jedem Takt soll das Protokoll nicht füllen
            last = store.db.execute("SELECT text FROM event ORDER BY id DESC LIMIT 1").fetchone()
            if not last or last[0] != text:
                store.add_event(now_ms(), "planer-fehler", text=text)
        except Exception:
            log.exception("Der Fehler ließ sich nicht ins Protokoll schreiben")

    def _clean_up_daily(self, store: Store) -> None:
        local = to_local(now_ms(), zone(self.settings["timeZone"]))
        today = local.date().isoformat()
        if f"{local:%H:%M}" < CLEANUP_TIME or store.get_state("cleaned_up") == today:
            return
        store.set_state("cleaned_up", today)
        if removed := runs.delete_old(store, self.settings, now_ms()):
            store.add_event(now_ms(), "aufgeraeumt", text=f"{removed} alte Läufe gelöscht.")
