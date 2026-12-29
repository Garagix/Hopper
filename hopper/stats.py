"""Kennzahlen: Übersicht, Job-Liste, Laufzeiten je Job, Zusammenfassung der letzten 24 Stunden."""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from typing import Any

from .clock import DAY, MINUTE, from_local, to_local, zone
from .jobs import Job, step_label
from .settings import Settings
from .store import ACTIVE, FINAL, Store

FAILED = ("failed", "lost")
WEEK = 7 * DAY
LONG_WAIT = 5 * MINUTE
MAX_PLANNED = 300  # Starts je Job im Tagesplan, reicht für „alle 5 Minuten“ über einen ganzen Tag

Run = dict[str, Any]


def _duration(run: Run) -> int:
    """Dauer in ms, 0 = noch nicht gestartet oder nicht beendet."""
    return run["ended_at"] - run["started_at"] if run["started_at"] and run["ended_at"] else 0


def _percent(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def _seconds(values: list[int]) -> int | None:
    return round(statistics.mean(values) / 1000) if values else None


def next_starts(job: Job, now: int, count: int) -> list[int]:
    if not job.enabled or job.errors or not job.timer:
        return []
    return job.timer.next_after(now, count)


def deadline_misses(store: Store, since: int, job: str = "") -> list[dict[str, Any]]:
    """Verpasste Fristen, älteste zuerst."""
    where, args = ("AND job = ?", [job]) if job else ("", [])
    rows = store.db.execute(
        f"SELECT at, job, run_id, text FROM event WHERE kind = 'frist-verpasst' AND at >= ? {where} ORDER BY at",
        [since, *args],
    )
    return [{"at": r["at"], "job": r["job"], "runId": r["run_id"], "reason": r["text"]} for r in rows]


class _Week:
    """Zähler für sieben Tage. Die Übersicht vergleicht zwei davon."""

    def __init__(self, runs: list[Run]) -> None:
        self.finished = [r for r in runs if r["status"] in FINAL and r["status"] != "skipped"]
        self.count = Counter(r["status"] for r in runs)
        self.failed = self.count["failed"] + self.count["lost"]
        self.durations = [_duration(r) for r in self.finished if r["status"] == "success" and _duration(r)]
        self.run_ms = sum(_duration(r) for r in self.finished)
        self.waits = [r["started_at"] - r["queued_at"] for r in runs if r["started_at"]]
        self.slow = [r for r in runs if r["warn_text"]]
        self.missed = [r for r in runs if r["status"] in ("skipped", "lost")]
        self.success_rate = _percent(self.count["success"], len(self.finished))
        self.wait_median = statistics.median_low(self.waits) if self.waits else None


def dashboard(store: Store, settings: Settings, jobs: list[Job], now: int, owner: str = "") -> dict[str, Any]:
    """owner gesetzt: nur Jobs, für die dieser Benutzer verantwortlich ist, und deren Läufe."""
    if owner:
        jobs = [j for j in jobs if j["owner"].lower() == owner.lower()]
    names = {j.name for j in jobs}
    tz = zone(settings["timeZone"])
    since = now - WEEK
    runs = [r for r in store.run_list("queued_at >= ?", [since - WEEK]) if not owner or r["job"] in names]
    this = _Week([r for r in runs if r["queued_at"] >= since])
    before = _Week([r for r in runs if r["queued_at"] < since])

    today = to_local(now, tz).date()
    per_day = {today - timedelta(days=i): Counter() for i in range(6, -1, -1)}
    for run in this.finished:
        day = to_local(run["queued_at"], tz).date()
        if day in per_day:
            per_day[day]["failed" if run["status"] in FAILED else run["status"]] += 1

    latest: dict[str, str] = {}  # Job -> Ergebnis des neuesten beendeten Laufs
    for run in runs:
        if run["status"] in ("success", *FAILED):
            latest.setdefault(run["job"], run["status"])

    today_start = from_local(datetime.combine(today, time()), tz)
    misses = [m for m in deadline_misses(store, since - WEEK) if m["job"] in names]
    missed_today = {m["job"] for m in misses if m["at"] >= today_start}
    deadlines = []
    for job in jobs:
        if not job.enabled or job.errors or not job["deadline"] or today.isoweekday() not in job["deadlineDays"]:
            continue
        at = from_local(datetime.combine(today, time.fromisoformat(job["deadline"])), tz)
        done = any(
            r["job"] == job.name and r["status"] == "success" and today_start <= r["ended_at"] <= at for r in runs
        )
        state = "ok" if done else ("missed" if job.name in missed_today or now > at else "open")
        deadlines.append({"job": job.name, "deadline": job["deadline"], "at": at, "state": state})

    red = [name for name, status in latest.items() if status in FAILED and name in names]
    following = [{"job": j.name, "at": t} for j in jobs for t in next_starts(j, now, 1)]
    return {
        "scope": "mine" if owner else "all",
        "serverTime": now,
        "timeZone": settings["timeZone"],
        "jobs": len(jobs),
        "jobsEnabled": sum(j.enabled for j in jobs),
        "jobsPaused": sum(not j.enabled for j in jobs),
        "jobsInvalid": sum(bool(j.errors) for j in jobs),
        # die letzten sieben Tage
        "runs7d": len(this.finished),
        "success7d": this.count["success"],
        "failed7d": this.failed,
        "aborted7d": this.count["aborted"],
        "lost7d": this.count["lost"],
        "skipped7d": this.count["skipped"],
        "retried7d": sum(r["status"] == "success" and r["attempt"] > 1 for r in this.finished),
        "successRate": this.success_rate,
        "failureRate": _percent(this.failed, len(this.finished)) or 0,
        "avgSeconds": _seconds(this.durations) or 0,
        "maxSeconds": round(max(this.durations, default=0) / 1000),
        "runSeconds7d": this.run_ms // 1000,
        "byTrigger": dict(Counter(r["trigger"] for r in this.finished)),
        "slow7d": len(this.slow),
        "slowRuns": [_reference(r) for r in this.slow[:5]],
        "missedStarts": [_reference(r) for r in this.missed[:5]],
        "waitMedianMs": this.wait_median,
        "waitMaxMs": max(this.waits, default=None),
        "waitedLong7d": sum(w > LONG_WAIT for w in this.waits),
        "deadlineMisses7d": sum(m["at"] >= since for m in misses),
        "perDay": [
            {"day": day.isoformat(), "success": c["success"], "failed": c["failed"], "aborted": c["aborted"]}
            for day, c in per_day.items()
        ],
        # die sieben Tage davor
        "prev": {
            "runs": len(before.finished),
            "failed": before.failed,
            "successRate": before.success_rate,
            "avgSeconds": _seconds(before.durations),
        },
        "prevRunSeconds": before.run_ms // 1000,
        "prevSlow": len(before.slow),
        "prevMissedStarts": len(before.missed),
        "prevWaitMedianMs": before.wait_median,
        "prevDeadlineMisses": sum(m["at"] < since for m in misses),
        # jetzt
        "maxParallelRuns": settings["maxParallelRuns"],
        "jobNames": sorted(names),
        "redJobs": red,
        "attention": [
            _attention(store, next(r for r in runs if r["job"] == name and r["status"] in FAILED), name in missed_today)
            for name in red
        ],
        "running": [run_json(r) for r in runs if r["status"] in ACTIVE],
        "queued": [run_json(r) for r in runs if r["status"] == "queued"],
        "lastFailed": [run_json(r) for r in this.finished if r["status"] in FAILED][:8],
        "next": sorted(following, key=lambda n: n["at"])[:8],
        "deadlineJobs": sum(bool(j["deadline"]) and j.enabled for j in jobs),
        "deadlinesToday": deadlines,
    }


def _attention(store: Store, run: Run, missed: bool) -> dict[str, Any]:
    """Was die Übersicht zu einem fehlgeschlagenen Job sagt: welcher Schritt und warum."""
    full = store.run(run["id"]) or run
    steps = store.steps(run["id"])
    failed = next((i for i, s in enumerate(steps) if s["status"] in FAILED), None)
    return {
        "job": run["job"],
        "id": run["id"],
        "status": run["status"],
        "endedAt": run["ended_at"],
        "failedStep": failed,
        "reason": next(iter(full.get("error_lines") or []), "") or run["message"],
        "deadlineMissed": missed,
    }


def _reference(run: Run) -> dict[str, str]:
    return {"id": run["id"], "job": run["job"], "status": run["status"]}


# --- Läufe als JSON ---------------------------------------------------------------------------


def run_json(run: Run, steps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Feldnamen des alten Tools. Mit Schritten für die Einzelansicht, ohne für Listen."""
    result = {
        "id": run["id"],
        "job": run["job"],
        "trigger": run["trigger"],
        "triggeredBy": run["triggered_by"],
        "status": run["status"],
        "queuedAt": run["queued_at"],
        "scheduledFor": run["scheduled_for"],
        "startedAt": run["started_at"],
        "endedAt": run["ended_at"],
        "exitCode": run["exit_code"],
        "attempt": run["attempt"],
        "maxAttempts": run["max_attempts"],
        "message": run["message"],
        "waitReason": run["wait_reason"],
        "waitFor": run["wait_for"],
        "expectedMs": run["expected_ms"],
        "warned": bool(run["warn_text"]),
    }
    if steps is None:
        return result
    return result | {
        "parameters": run["parameters"],
        "errorLines": run["error_lines"],
        "unusualAfterMs": run["unusual_after_ms"],
        "host": run["host"],
        "workerPid": run["worker_pid"],
        "hopPid": run["hop_pid"],
        "hopPidStart": round(run["hop_start"] * 1000),
        "steps": [
            {
                "file": s["label"],
                "type": s["type"],
                "onError": s["on_error"],
                "status": s["status"],
                "exitCode": s["exit_code"],
                "startedAt": s["started_at"],
                "endedAt": s["ended_at"],
                "attempts": s["attempts"],
            }
            for s in steps
        ],
    }


# --- Jobs -------------------------------------------------------------------------------------


def job_list(store: Store, settings: Settings, jobs: list[Job], now: int) -> list[dict[str, Any]]:
    tz = zone(settings["timeZone"])
    today_start = from_local(datetime.combine(to_local(now, tz).date(), time()), tz)
    missed_today = {m["job"] for m in deadline_misses(store, today_start)}
    runs = defaultdict(list)
    for run in store.run_list("queued_at >= ?", [now - 31 * DAY]):
        runs[run["job"]].append(run)
    steps = store.steps_of(own[0]["id"] for own in runs.values())
    result = []
    for job in jobs:
        own = runs[job.name]
        done = [r for r in own if r["status"] in ("success", *FAILED)][:20]
        last = own[0] if own else None
        keys = ("name", "description", "enabled", "owner", "cron", "schedule", "cronStartAt", "after", "webhook",
                "lockGroups", "deadline", "project", "environment")  # fmt: skip
        result.append(
            {k: job[k] for k in keys}
            | {
                "file": job.file,
                "steps": [step_label(s) for s in job["steps"]],
                "errors": job.errors,
                "warnings": job.warnings,
                "deadlineMissedToday": job.name in missed_today,
                "nextRuns": next_starts(job, now, 3),
                "active": sum(r["status"] not in FINAL for r in own),
                "lastRun": last and {
                    "id": last["id"], "status": last["status"],
                    "startedAt": last["started_at"], "endedAt": last["ended_at"],
                    "queuedAt": last["queued_at"], "trigger": last["trigger"], "triggeredBy": last["triggered_by"],
                    "stepStatus": [s["status"] for s in steps[last["id"]]],
                },
                "successRate": _percent(sum(r["status"] == "success" for r in done), len(done)),
                "history": [{"status": r["status"], "seconds": round(_duration(r) / 1000)} for r in done],
            }
        )  # fmt: skip
    return result


def day_plan(store: Store, settings: Settings, jobs: list[Job], start: int, end: int, now: int) -> list[dict[str, Any]]:
    """Tagesplan: je Job die Läufe und die geplanten Starts zwischen start und end."""
    usual: dict[str, list[int]] = defaultdict(list)
    shown: dict[str, list[Run]] = defaultdict(list)
    for run in store.run_list("queued_at >= ?", [min(start, now) - 31 * DAY]):
        if run["status"] == "success" and _duration(run) and len(usual[run["job"]]) < 20:
            usual[run["job"]].append(_duration(run))
        begin = run["started_at"] or (run["queued_at"] if run["status"] == "queued" else 0)
        if begin and begin < end and (run["ended_at"] or now) > start:
            shown[run["job"]].append(run)
    result = []
    for job in jobs:
        planned: list[int] = []
        after = max(start, now) - 1
        while job.enabled and not job.errors and job.timer and len(planned) < MAX_PLANNED:
            following = [t for t in job.timer.next_after(after, 20) if t < end]
            planned += following
            if len(following) < 20:
                break
            after = following[-1]
        result.append(
            {
                "job": job.name,
                "after": job["after"],
                "enabled": job.enabled,
                "usualMs": round(statistics.median(usual[job.name])) if usual[job.name] else 0,
                "next": next(iter(next_starts(job, now, 1)), 0),
                "planned": planned[:MAX_PLANNED],
                "runs": [
                    {
                        "id": r["id"], "status": r["status"], "startedAt": r["started_at"] or r["queued_at"],
                        "endedAt": r["ended_at"], "expectedMs": r["expected_ms"],
                    }
                    for r in reversed(shown[job.name])
                ],
            }
        )  # fmt: skip
    return result


def job_stats(store: Store, name: str, days: int, now: int, limit: int = 60) -> dict[str, Any]:
    """Laufzeiten für das Diagramm eines Jobs, älteste zuerst."""
    runs = store.run_list(
        "job = ? AND queued_at >= ? AND status IN ('success', 'failed', 'lost', 'aborted') AND started_at > 0",
        [name, now - days * DAY],
        limit,
    )[::-1]
    ok = [_duration(r) for r in runs if r["status"] == "success"]
    recent, before = ok[-10:], ok[-20:-10]
    trend = None
    if len(recent) >= 3 and len(before) >= 3 and (usual := statistics.median(before)):
        trend = round(100 * (statistics.median(recent) - usual) / usual)
    return {
        "job": name,
        "items": [
            {
                "id": r["id"],
                "status": r["status"],
                "startedAt": r["started_at"],
                "durationMs": _duration(r),
                "trigger": r["trigger"],
            }
            for r in runs
        ],
        "medianMs": statistics.median(ok) if ok else None,
        "p90Ms": sorted(ok)[-(-len(ok) * 9 // 10) - 1] if ok else None,
        "minMs": min(ok, default=None),
        "maxMs": max(ok, default=None),
        "successCount": len(ok),
        "trendPercent": trend,
    }


# --- Zusammenfassung --------------------------------------------------------------------------


def summary(store: Store, jobs: list[Job], now: int) -> dict[str, Any]:
    """Was ist in den letzten 24 Stunden passiert?"""
    since = now - DAY
    runs = store.run_list("queued_at >= ?", [now - 32 * DAY])
    ended = [r for r in runs if r["status"] in FINAL and since <= r["ended_at"] <= now]
    count = Counter(r["status"] for r in ended)

    earlier: dict[str, list[Run]] = defaultdict(list)
    for run in runs:
        if run["status"] == "success" and _duration(run):
            earlier[run["job"]].append(run)
    slow = []
    for run in ended:
        same = earlier[run["job"]]
        if run not in same:
            continue
        # Vergleich mit den 20 erfolgreichen Läufen davor: 50 % und mindestens eine Minute länger
        previous = [_duration(r) for r in same[same.index(run) + 1 :][:20]]
        if len(previous) < 5:
            continue
        usual, took = round(statistics.median(previous)), _duration(run)
        if took > 1.5 * usual and took - usual > MINUTE:
            percent = round(100 * (took - usual) / usual)
            slow.append({"job": run["job"], "id": run["id"], "durationMs": took, "medianMs": usual, "percent": percent})

    return {
        "since": since,
        "until": now,
        "total": len(ended),
        "success": count["success"],
        "failed": count["failed"] + count["lost"],
        "aborted": count["aborted"],
        "skipped": count["skipped"],
        "problems": [
            {"job": r["job"], "id": r["id"], "status": r["status"], "endedAt": r["ended_at"], "message": r["message"]}
            for r in ended
            if r["status"] in FAILED
        ][:15],
        "deadlineMisses": deadline_misses(store, since),
        "slow": sorted(slow, key=lambda s: -s["percent"])[:10],
        "running": [
            {"job": r["job"], "id": r["id"], "status": r["status"], "since": r["started_at"] or r["queued_at"]}
            for r in runs
            if r["status"] not in FINAL
        ],
        "invalidJobs": [j.name for j in jobs if j.errors],
        "pausedJobs": [j.name for j in jobs if not j.enabled],
    }
