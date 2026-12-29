"""Läufe anlegen, abbrechen, löschen und ihre übliche Dauer bestimmen."""

from __future__ import annotations

import contextlib
import platform
import re
import secrets
import shutil
import statistics
from pathlib import Path
from typing import Any

from . import hop
from .clock import DAY, MINUTE, now_ms, to_local, zone
from .jobs import PARAMETER, Job, step_label
from .settings import Settings
from .store import FINAL, Store

RUN_ID = re.compile(r"(\d{4})(\d{2})(\d{2})-\d{6}-[a-z0-9_\-]+-[0-9a-f]{4}", re.IGNORECASE)


class RunError(ValueError):
    pass


def run_dir(settings: Settings, run_id: str) -> Path:
    match = RUN_ID.fullmatch(run_id)
    if not match:
        raise RunError(f"Ungültige Lauf-ID: {run_id}")
    return settings.data / "runs" / "-".join(match.groups()) / run_id


def log_path(settings: Settings, run_id: str) -> Path:
    return run_dir(settings, run_id) / "run.log"


def check_start_parameters(parameters: dict[str, Any]) -> None:
    for key, value in parameters.items():
        if not PARAMETER.fullmatch(key):
            raise RunError(f"Parametername '{key}' ist ungültig.")
        if error := hop.forbidden_text(f"{key}={value}", f"Parameter {key}"):
            raise RunError(error)


def enqueue(
    store: Store,
    settings: Settings,
    job: Job,
    trigger: str,
    triggered_by: str,
    *,
    parameters: dict[str, Any] | None = None,
    scheduled_for: int = 0,
    now: int | None = None,
) -> str:
    """Stellt einen Lauf in die Warteschlange. Der Planer startet ihn beim nächsten Takt."""
    if job.errors:
        raise RunError(f"Job '{job.name}' ist fehlerhaft: {' '.join(job.errors)}")
    check_start_parameters(parameters or {})
    now = now or now_ms()
    stamp = to_local(now, zone(settings["timeZone"])).strftime("%Y%m%d-%H%M%S")
    run_id = f"{stamp}-{job.name}-{secrets.token_hex(2)}"
    store.add_run(
        {
            "id": run_id,
            "job": job.name,
            "trigger": trigger,
            "triggered_by": triggered_by,
            "status": "queued",
            "queued_at": now,
            "scheduled_for": scheduled_for,
            "max_attempts": job["retries"] + 1,
            "parameters": parameters or {},
            "job_snapshot": job.data,
            "host": platform.node(),
        },
        ({"label": step_label(s), "type": s["type"], "on_error": s["onError"]} for s in job["steps"]),
    )
    return run_id


def stop(store: Store, run_id: str, user: str) -> None:
    """Wartende Läufe enden sofort, laufende beendet ihr Worker innerhalb etwa einer Sekunde."""
    with store.transaction():
        run = store.run(run_id)
        if not run:
            raise RunError("Lauf nicht gefunden.")
        if run["status"] in FINAL:
            raise RunError("Der Lauf ist bereits beendet.")
        if run["status"] == "queued":
            store.update_run(
                run_id, status="aborted", ended_at=now_ms(), message=f"Vor dem Start abgebrochen von {user}."
            )
            store.close_open_steps(run_id, "skipped")
        else:
            store.update_run(run_id, cancel_by=user)


def expectation(store: Store, settings: Settings, job: str, now: int) -> tuple[int, int]:
    """Übliche Dauer (Median der letzten 20 erfolgreichen Läufe) und ab wann ein Lauf auffällig lange dauert."""
    limits = settings["limits"]
    rows = store.db.execute(
        "SELECT ended_at - started_at FROM run WHERE job = ? AND status = 'success' AND queued_at >= ?"
        " AND started_at > 0 AND ended_at > started_at ORDER BY queued_at DESC LIMIT 20",
        (job, now - 60 * DAY),
    ).fetchall()
    if not rows:
        return 0, 0
    median = int(statistics.median(r[0] for r in rows))
    factor = float(limits["unusualFactor"])
    if factor <= 0 or len(rows) < max(1, limits["unusualMinRuns"]):
        return median, 0
    return median, int(max(median * factor, median + limits["unusualMinExtraMinutes"] * MINUTE))


def delete_old(store: Store, settings: Settings, now: int) -> int:
    """Aufbewahrung: löscht beendete Läufe (Datenbank und Log) nach retentionDays."""
    days = int(settings["retentionDays"])
    if days < 1:
        return 0
    limit = now - days * DAY
    old = store.runs(f"queued_at < ? AND status IN ({', '.join('?' * len(FINAL))})", [limit, *FINAL])
    for run in old:
        folder = run_dir(settings, run["id"])
        shutil.rmtree(folder, ignore_errors=True)
        store.db.execute("DELETE FROM run WHERE id = ?", (run["id"],))
        with contextlib.suppress(OSError):
            folder.parent.rmdir()  # Tagesordner, klappt nur wenn er leer ist
    store.db.execute("DELETE FROM event WHERE at < ?", (limit,))
    return len(old)
