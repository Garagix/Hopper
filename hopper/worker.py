"""Führt genau einen Lauf aus: Schritte, Wiederholungen, Zeitlimits, Abbruch.

Der Planer startet je Lauf einen eigenen Prozess (python -m hopper.worker <Ordner> <Lauf-ID>).
Ein Absturz hier trifft nie den Server, und ein Neustart des Servers trifft nie einen laufenden Lauf.

Exit-Codes von hop-run: 0 = ok, 1 = Fehler im Lauf, 2 = Hop-Fehler (z. B. Datei fehlt),
9 = Parameterfehler. Von Hopper: 124 = Zeitlimit, -1 = abgebrochen.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import hop, proc, runs
from .clock import MINUTE, count_text, duration_text, now_ms, zone
from .logs import RunLog, error_lines
from .settings import Settings
from .step import step_command
from .store import Store

POLL_SECONDS = 0.5


class Worker:
    def __init__(self, settings: Settings, store: Store, run: dict[str, Any]) -> None:
        self.settings = settings
        self.store = store
        self.run = run
        self.id: str = run["id"]
        self.job: dict[str, Any] = run["job_snapshot"]
        self.log = RunLog(runs.log_path(settings, self.id), zone(settings["timeZone"]))
        self.started = now_ms()
        self.max_run = (self.job["maxRunMinutes"] or settings["limits"]["maxRunMinutes"]) * MINUTE
        self.warned = False
        self.max_run_hit = False

    # --- Grenzen ---

    def cancel_by(self) -> str:
        return self.store.db.execute("SELECT cancel_by FROM run WHERE id = ?", (self.id,)).fetchone()[0]

    def over_max_run(self) -> bool:
        return self.max_run > 0 and now_ms() > self.started + self.max_run

    def warn_if_long(self) -> None:
        """Höchstens eine Warnung je Lauf: feste Grenze oder deutlich länger als üblich."""
        if self.warned:
            return
        elapsed = now_ms() - self.started
        fixed = self.job["warnAfterMinutes"]
        unusual = self.run["unusual_after_ms"]
        if fixed > 0 and elapsed > fixed * MINUTE:
            text = f"Lauf dauert länger als {count_text(fixed, 'Minute', 'Minuten')}."
        elif 0 < unusual < elapsed:
            usual = duration_text(self.run["expected_ms"])
            text = f"Lauf dauert deutlich länger als üblich (sonst etwa {usual}, jetzt {duration_text(elapsed)})."
        else:
            return
        self.warned = True
        self.run["warn_text"] = text
        self.store.update_run(self.id, warn_text=text, message=text)
        self.store.add_event(now_ms(), "lauf-lange", job=self.run["job"], run_id=self.id, text=text)
        self.log.line(f"WARNUNG: {text}")

    # --- Schritte ---

    def run_step(self, idx: int, attempt: int) -> str:
        """Ergebnis: success, failed oder cancel."""
        step = self.job["steps"][idx]
        info = self.store.steps(self.id)[idx]
        started = now_ms()
        self.store.update_step(
            self.id,
            idx,
            status="running",
            started_at=started,
            ended_at=0,
            exit_code=None,
            attempts=info["attempts"] + 1,
        )
        total = len(self.job["steps"])
        self.log.line(
            f"=== Schritt {idx + 1}/{total}: {info['label']} (Versuch {attempt}/{self.run['max_attempts']}) ==="
        )
        reason = ""
        try:
            if step["type"] == "hop":
                command = hop.hop_run_command(self.settings, self.job, step, self.run["parameters"])
            else:
                command = step_command(self.settings, self.id, idx, self._seconds_left())
        except hop.HopError as e:
            self.log.line(f"FEHLER: {e}")
            exit_code = 9
        else:
            if command.display:
                self.log.line(f"Befehl: {command.display}")
            try:
                exit_code, reason = self._execute(command)
            except OSError as e:
                self.log.line(f"FEHLER: Schritt konnte nicht gestartet werden: {e}")
                exit_code = 2

        took = f"Dauer {duration_text(now_ms() - started)}"
        if reason == "cancel":
            result, status = "cancel", "aborted"
            self.log.line(f"Schritt {idx + 1} abgebrochen von {self.cancel_by()}.")
        elif reason == "timeout":
            result = status = "failed"
            limit = count_text(self.job["timeoutMinutes"], "Minute", "Minuten")
            self.log.line(f"FEHLER: Zeitlimit von {limit} überschritten, Schritt beendet ({took}).")
        elif reason == "maxrun":
            result = status = "failed"
            self.log.line(
                f"FEHLER: Höchste Laufzeit von {self._max_run_text()} überschritten, Schritt beendet ({took})."
            )
        elif exit_code == 0:
            result = status = "success"
            self.log.line(f"Schritt {idx + 1} erfolgreich (Exit-Code 0, {took}).")
        else:
            result = status = "failed"
            self.log.line(f"FEHLER: Schritt {idx + 1} fehlgeschlagen mit Exit-Code {exit_code} ({took}).")
        self.store.update_step(self.id, idx, status=status, exit_code=exit_code, ended_at=now_ms())
        return result

    def _seconds_left(self) -> int:
        """Was dem nächsten Schritt bleibt: Zeitlimit des Schritts oder Rest der höchsten Laufzeit, 0 = ohne Limit."""
        limits = []
        if self.job["timeoutMinutes"]:
            limits.append(self.job["timeoutMinutes"] * MINUTE)
        if self.max_run:
            limits.append(self.started + self.max_run - now_ms())
        return max(1, round(min(limits) / 1000)) if limits else 0

    def _max_run_text(self) -> str:
        return count_text(self.max_run / MINUTE, "Minute", "Minuten")

    def _execute(self, command: hop.Command) -> tuple[int, str]:
        """Startet hop-run und überwacht es. Rückgabe: Exit-Code und Grund, falls Hopper den Schritt beendet hat."""
        process = command.start()
        # Merken, damit der Planer Hop beenden kann, falls dieser Worker abstürzt
        self.store.update_run(self.id, hop_pid=process.pid, hop_start=proc.start_time(process.pid))
        reader = threading.Thread(target=self._copy_output, args=(process,), daemon=True)
        reader.start()
        timeout = self.job["timeoutMinutes"] * MINUTE
        deadline = now_ms() + timeout if timeout > 0 else None
        reason = ""
        try:
            while not reason:
                try:
                    process.wait(POLL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self.cancel_by():
                    reason = "cancel"
                elif deadline and now_ms() > deadline:
                    reason = "timeout"
                elif self.over_max_run():
                    reason = "maxrun"
                else:
                    self.warn_if_long()
        finally:
            # auch bei einem Fehler hier drin darf Hop nicht unbeobachtet weiterlaufen
            if process.poll() is None:
                proc.kill_tree(process.pid)
                process.wait(15)
        reader.join(10)  # hält ein Kindprozess die Ausgabe offen, nicht ewig warten
        self.store.update_run(self.id, hop_pid=0, hop_start=0)
        return {"cancel": -1, "timeout": 124, "maxrun": 124}.get(reason, process.returncode), reason

    def _copy_output(self, process: subprocess.Popen[bytes]) -> None:
        while data := process.stdout.read1(65536):  # type: ignore[union-attr]
            self.log.raw(data)

    # --- Lauf ---

    def run_attempt(self, attempt: int) -> str:
        """Ein Versuch ab dem ersten noch nicht erfolgreichen Schritt. Ergebnis: success, failed oder cancel."""
        outcome = "success"
        for info in self.store.steps(self.id):
            idx, mode = info["idx"], info["on_error"]
            # Ignorierte Fehler werden bei einer Wiederholung nicht noch einmal ausgeführt.
            # skipped: Der Lauf beginnt erst bei einem späteren Schritt
            if info["status"] in ("success", "skipped") or (mode == "ignore" and info["status"] == "failed"):
                continue
            result = self.run_step(idx, attempt)
            if result == "success":
                continue
            if result == "cancel":
                return "cancel"
            if self.over_max_run():  # gilt auch bei 'continue' oder 'ignore'
                self.max_run_hit = True
                return "failed"
            if mode == "ignore":
                self.log.line(f"Schritt {idx + 1}: Fehler wird ignoriert, weiter mit dem nächsten Schritt.")
                continue
            outcome = "failed"
            if mode == "continue":
                self.log.line(f"Schritt {idx + 1}: weiter trotz Fehler, der Lauf gilt am Ende als fehlgeschlagen.")
                continue
            break
        return outcome

    def wait_for_retry(self, attempt: int) -> str:
        """Pause vor der nächsten Wiederholung. Ergebnis: retry, cancel oder maxrun."""
        delay = self.job["retryDelayMinutes"]
        text = (
            f"Versuch {attempt + 1} von {self.run['max_attempts']} startet in {count_text(delay, 'Minute', 'Minuten')}."
        )
        self.store.update_run(self.id, status="retrying", message=text)
        self.log.line(f"Versuch {attempt} fehlgeschlagen. {text}")
        until = now_ms() + delay * MINUTE
        while True:
            if self.cancel_by():
                self.log.line("Lauf während der Wartezeit abgebrochen.")
                return "cancel"
            if self.over_max_run():
                self.max_run_hit = True
                self.log.line(
                    f"FEHLER: Höchste Laufzeit von {self._max_run_text()} erreicht, keine weitere Wiederholung."
                )
                return "maxrun"
            if now_ms() >= until:
                return "retry"
            self.warn_if_long()
            time.sleep(POLL_SECONDS)

    def execute(self) -> None:
        run = self.run
        self.log.line(
            f"Lauf {self.id} gestartet: Job {run['job']}, Auslöser {run['trigger']} ({run['triggered_by']}), "
            f"Server {platform.node()}, Worker-PID {os.getpid()}"
        )
        if run["parameters"]:
            self.log.line("Laufparameter: " + ", ".join(f"{k}={v}" for k, v in run["parameters"].items()))
        attempt, attempt_offset, outcome = 0, 0, "failed"
        for attempt in range(1, run["max_attempts"] + 1):
            self.store.update_run(self.id, status="running", attempt=attempt, message=run["warn_text"])
            attempt_offset = self.log.size()
            outcome = self.run_attempt(attempt)
            if outcome != "failed" or self.max_run_hit or attempt == run["max_attempts"]:
                break
            waited = self.wait_for_retry(attempt)
            if waited == "cancel":
                outcome = "cancel"
            if waited != "retry":
                break
        self.finish({"cancel": "aborted"}.get(outcome, outcome), attempt, attempt_offset)

    def finish(self, status: str, attempt: int, attempt_offset: int) -> None:
        steps = self.store.steps(self.id)
        failed = [s for s in steps if s["status"] == "failed"]
        counted = [s for s in failed if s["on_error"] != "ignore"]
        ignored = [str(s["idx"] + 1) for s in failed if s["on_error"] == "ignore"]
        exit_code = 0 if status == "success" else (counted[0]["exit_code"] if counted else None)
        if status == "aborted":
            message = f"Abgebrochen von {self.cancel_by()}."
        elif self.max_run_hit:
            message = f"Abgebrochen: höchste Laufzeit von {self._max_run_text()} überschritten (Versuch {attempt})."
            exit_code = 124
        elif status == "failed":
            message = f"Fehlgeschlagen nach {count_text(attempt, 'Versuch', 'Versuchen')}."
        else:
            message = self.run["warn_text"]  # der Hinweis auf lange Laufzeit bleibt in der Liste sichtbar
        if ignored:
            message = f"{message} Fehler ignoriert in Schritt {', '.join(ignored)}.".strip()
        ended = now_ms()
        word = {"success": "erfolgreich", "failed": "fehlgeschlagen", "aborted": "abgebrochen"}[status]
        self.log.line(f"Lauf beendet: {word}, Dauer {duration_text(ended - self.started)}.")
        lines = [] if status == "success" else error_lines(self.log.path, attempt_offset)
        with self.store.transaction():
            self.store.close_open_steps(self.id, "skipped")
            self.store.update_run(
                self.id, status=status, ended_at=ended, exit_code=exit_code, message=message, error_lines=lines
            )
            kind = {"success": "lauf-ok", "failed": "lauf-fehler", "aborted": "lauf-abgebrochen"}[status]
            self.store.add_event(ended, kind, job=self.run["job"], run_id=self.id, text=message)


def main(root: str, run_id: str) -> int:
    settings = Settings.load(root)
    store = Store(settings.database)
    pid = os.getpid()
    # Genau ein Worker je Lauf: Nur wer den Status 'starting' wegnimmt, darf arbeiten
    claimed = store.update_run(
        run_id,
        expect=["starting"],
        status="running",
        started_at=now_ms(),
        worker_pid=pid,
        worker_start=proc.start_time(pid),
    )
    run = store.run(run_id)
    if not claimed or not run:
        print(f"Lauf {run_id} ist nicht zum Start vorgesehen.", file=sys.stderr)
        return 2
    worker = Worker(settings, store, run)
    try:
        worker.execute()
    except Exception as e:
        message = f"Interner Fehler im Worker: {type(e).__name__}: {e}"
        worker.log.line(f"FEHLER: {message}")
        with store.transaction():
            store.close_open_steps(run_id, "skipped")
            store.update_run(run_id, status="failed", ended_at=now_ms(), message=message)
            store.add_event(now_ms(), "lauf-fehler", job=run["job"], run_id=run_id, text=message)
        raise
    finally:
        worker.log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(str(Path(sys.argv[1])), sys.argv[2]))
