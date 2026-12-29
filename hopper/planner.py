"""Planer: entscheidet bei jedem Takt, was eingereiht und was gestartet wird.

Ablauf eines Takts:
  1. fällige Zeitpläne einreihen und Fristen prüfen (einmal je Minute)
  2. Läufe abschließen, deren Worker nicht mehr lebt
  3. Folgejobs erfolgreicher Läufe einreihen
  4. Warteschlange abarbeiten, älteste zuerst
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import proc, runs
from .clock import MINUTE, count_text, from_local, now_ms, to_local, zone
from .hop import WINDOWS
from .jobs import Job
from .logs import error_lines
from .settings import Settings
from .store import FINAL, Store

CATCH_UP_MINUTES = 10  # nach einer Pause höchstens so weit nachholen, ältere Termine verfallen bewusst
WORKER_GRACE_MS = 30_000  # so lange darf ein Worker brauchen, bis er sich meldet
DEADLINE_WINDOW = timedelta(hours=3)  # war der Server länger aus, wird eine alte Frist nicht mehr gemeldet
MANUAL = ("manual", "cli")  # von Hand gestartet: läuft auch bei pausiertem Job


def start_worker(settings: Settings, run_id: str) -> subprocess.Popen[bytes]:
    """Eigener Prozess, der den Server überlebt."""
    folder = runs.run_dir(settings, run_id)
    folder.mkdir(parents=True, exist_ok=True)
    package_parent = str(Path(__file__).resolve().parent.parent)
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
    with (folder / "worker.err").open("wb") as errors:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "hopper.worker", str(settings.root), run_id],
            cwd=settings.root,
            env=os.environ | {"PYTHONPATH": package_parent, "PYTHONUTF8": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            creationflags=flags,
            start_new_session=not WINDOWS,
        )


class Planner:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        launch: Callable[[Settings, str], subprocess.Popen[bytes]] = start_worker,
    ) -> None:
        self.settings = settings
        self.store = store
        self.launch = launch
        self._children: list[subprocess.Popen[bytes]] = []

    @property
    def tz(self) -> ZoneInfo:
        return zone(self.settings["timeZone"])

    def tick(self, jobs: list[Job], now: int | None = None) -> None:
        now = now or now_ms()
        self._children = [c for c in self._children if c.poll() is None]
        self.fire_schedules(jobs, now)
        self.close_lost_runs(now)
        self.start_follow_ups(jobs, now)
        self.start_queued(jobs, now)

    # --- 1. Zeitpläne und Fristen ---

    def fire_schedules(self, jobs: list[Job], now: int) -> None:
        minute = now // MINUTE * MINUTE
        last = self.store.get_state("last_tick_minute", minute - MINUTE)
        first = max(last + MINUTE, minute - (CATCH_UP_MINUTES - 1) * MINUTE)
        if first > minute:
            return
        # Eine Transaktion: Nach einem Absturz startet kein Termin doppelt und keiner geht verloren.
        with self.store.transaction():
            fired: dict[str, str] = self.store.get_state("last_fired", {})
            for job in jobs:
                if not job.enabled or job.errors or not job.timer:
                    continue
                for at in range(max(first, -(-job.timer.start_ms // MINUTE) * MINUTE), minute + 1, MINUTE):
                    local = to_local(at, self.tz)
                    if not job.timer.matches(local):
                        continue
                    key = local.strftime("%Y-%m-%d %H:%M")
                    if fired.get(job.name) == key:
                        continue  # Zeitumstellung im Herbst: 02:30 gibt es zweimal
                    fired[job.name] = key
                    runs.enqueue(self.store, self.settings, job, "cron", "Zeitplan", scheduled_for=at, now=now)
            self.store.set_state("last_fired", fired)
            self.store.set_state("last_tick_minute", minute)
            self.check_deadlines(jobs, now)

    def check_deadlines(self, jobs: list[Job], now: int) -> None:
        """Meldet einmal je Job und Tag, wenn bis zur Frist kein Lauf erfolgreich fertig war."""
        local = to_local(now, self.tz)
        today = local.date().isoformat()
        checked: dict[str, str] = self.store.get_state("deadline_checked", {})
        for job in jobs:
            if not job.enabled or job.errors or not job["deadline"]:
                continue
            if local.isoweekday() not in job["deadlineDays"] or checked.get(job.name) == today:
                continue
            due = datetime.combine(local.date(), time.fromisoformat(job["deadline"]))
            if local < due:
                continue
            checked[job.name] = today
            if local > due + DEADLINE_WINDOW:
                continue
            day_start = from_local(datetime.combine(local.date(), time()), self.tz)
            todays = self.store.runs("job = ? AND queued_at >= ?", [job.name, day_start])
            due_ms = from_local(due, self.tz)
            if any(r["status"] == "success" and r["ended_at"] <= due_ms for r in todays):
                continue
            text = f"Frist {job['deadline']} Uhr verpasst. {self._deadline_reason(todays)}"
            run_id = todays[0]["id"] if todays else ""
            self.store.add_event(now, "frist-verpasst", job=job.name, run_id=run_id, text=text)
        self.store.set_state("deadline_checked", checked)

    def _deadline_reason(self, todays: list[dict[str, Any]]) -> str:
        for run in todays:
            if run["status"] not in FINAL:
                queued = to_local(run["queued_at"], self.tz)
                return f"Der Lauf von {queued:%H:%M} Uhr ist noch nicht fertig."
        if not todays:
            return "Heute ist noch kein Lauf gestartet."
        last = todays[0]
        if last["status"] == "success":
            return "Der Lauf wurde erst nach der Frist fertig."
        word = {
            "failed": "fehlgeschlagen",
            "lost": "verloren",
            "aborted": "abgebrochen",
            "skipped": "übersprungen worden",
        }[last["status"]]
        return f"Der letzte Lauf ist {word}. {last['message']}".strip()

    # --- 2. Verlorene Läufe ---

    def close_lost_runs(self, now: int) -> None:
        for run in self.store.active():
            if run["worker_pid"] == 0:
                if now - run["launched_at"] < WORKER_GRACE_MS:
                    continue
            elif proc.alive(run["worker_pid"], run["worker_start"]):
                continue
            # Zwischen Lesen und Prüfen kann der Worker regulär fertig geworden sein
            run = self.store.run(run["id"])
            if not run or run["status"] in FINAL:
                continue
            # Verwaistes Hop beenden, sonst läuft es unbeobachtet weiter
            if proc.alive(run["hop_pid"], run["hop_start"]):
                proc.kill_tree(run["hop_pid"])
            message = "Der Worker-Prozess wurde unerwartet beendet. Hop wurde gestoppt, das Ergebnis ist unbekannt."
            errors = runs.run_dir(self.settings, run["id"]) / "worker.err"
            if errors.exists() and (text := errors.read_text(encoding="utf-8", errors="replace").strip()):
                message += f" Worker meldet: {text.splitlines()[-1]}"
            with self.store.transaction():
                closed = self.store.update_run(
                    run["id"],
                    expect=[run["status"]],
                    status="lost",
                    ended_at=now,
                    message=message,
                    error_lines=error_lines(runs.log_path(self.settings, run["id"])),
                )
                if closed:
                    self.store.close_open_steps(run["id"], "lost")
                    self.store.add_event(now, "lauf-verloren", job=run["job"], run_id=run["id"], text=message)

    # --- 3. Folgejobs ---

    def start_follow_ups(self, jobs: list[Job], now: int) -> None:
        """Nach jedem erfolgreichen Lauf startet jeder Job, der ihn in „after“ nennt."""
        for run in self.store.runs("status = 'success' AND follow_ups_done = 0")[::-1]:
            with self.store.transaction():
                for job in jobs:
                    if run["job"] in job["after"] and job.enabled and not job.errors:
                        runs.enqueue(self.store, self.settings, job, "after", run["job"], now=now)
                self.store.update_run(run["id"], follow_ups_done=1)

    # --- 4. Warteschlange ---

    def start_queued(self, jobs: list[Job], now: int) -> None:
        """Ein Lauf startet erst, wenn ein Platz frei ist, kein Lauf desselben Jobs läuft
        und kein laufender Job eine seiner Sperrgruppen belegt. Sonst wartet er."""
        active = self.store.active()
        slots = int(self.settings["maxParallelRuns"])
        free = slots - len(active)
        running = {r["job"]: r["id"] for r in active}
        held = {g: r for r in active for g in r["job_snapshot"]["lockGroups"]}
        by_name = {j.name: j for j in jobs}

        for run in self.store.queued():
            snapshot = run["job_snapshot"]
            job = by_name.get(run["job"])
            skip = wait = wait_for = ""
            kind = "lauf-uebersprungen"
            if not job:
                skip = "Job existiert nicht mehr."
            elif not job.enabled and run["trigger"] not in MANUAL:
                skip = "Job ist pausiert."
            elif run["job"] in running and not snapshot["allowParallel"]:
                if run["trigger"] == "cron":
                    skip = "Vorheriger Lauf dieses Jobs läuft noch."
                else:
                    wait, wait_for = "Wartet auf den laufenden Lauf desselben Jobs.", running[run["job"]]
            elif blocked := [g for g in snapshot["lockGroups"] if g in held]:
                holder = held[blocked[0]]
                wait = f"Wartet auf Sperrgruppe '{blocked[0]}' (belegt von Job {holder['job']})."
                wait_for = holder["id"]
            elif free <= 0:
                wait = f"Wartet auf einen freien Platz (alle {slots} belegt)."

            if wait:
                limit = snapshot["maxWaitMinutes"] or self.settings["limits"]["maxWaitMinutes"]
                if limit > 0 and now - run["queued_at"] > limit * MINUTE:
                    text = count_text(limit, "Minute", "Minuten")
                    kind = "wartezeit-ueberschritten"
                    skip = f"Höchste Wartezeit von {text} überschritten. {wait}"
                elif (wait, wait_for) != (run["wait_reason"], run["wait_for"]):
                    self.store.update_run(run["id"], expect=["queued"], wait_reason=wait, wait_for=wait_for)
            if skip:
                self._skip(run, kind, f"Übersprungen: {skip}", now)
            elif not wait and self._launch(run, now):
                free -= 1
                running[run["job"]] = run["id"]
                held |= {g: run for g in snapshot["lockGroups"]}

    def _skip(self, run: dict[str, Any], kind: str, message: str, now: int) -> None:
        with self.store.transaction():
            if self.store.update_run(run["id"], expect=["queued"], status="skipped", ended_at=now, message=message):
                self.store.close_open_steps(run["id"], "skipped")
                self.store.add_event(now, kind, job=run["job"], run_id=run["id"], text=message)

    def _launch(self, run: dict[str, Any], now: int) -> bool:
        expected, unusual = runs.expectation(self.store, self.settings, run["job"], now)
        # Erst den Status setzen, dann starten: Ein gleichzeitiger Abbruch gewinnt so entweder ganz oder gar nicht.
        if not self.store.update_run(
            run["id"],
            expect=["queued"],
            status="starting",
            launched_at=now,
            wait_reason="",
            wait_for="",
            expected_ms=expected,
            unusual_after_ms=unusual if run["job_snapshot"]["unusualAlarm"] else 0,
        ):
            return False
        try:
            self._children.append(self.launch(self.settings, run["id"]))
        except OSError as e:
            message = f"Worker konnte nicht gestartet werden: {e}"
            with self.store.transaction():
                self.store.close_open_steps(run["id"], "skipped")
                self.store.update_run(run["id"], status="failed", ended_at=now, message=message)
                self.store.add_event(now, "lauf-fehler", job=run["job"], run_id=run["id"], text=message)
            return False
        return True
