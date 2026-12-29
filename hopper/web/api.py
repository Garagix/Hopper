"""API für alle Angemeldeten: Übersicht, Jobs, Läufe, eigenes Konto. Dazu der Start von außen (Webhook).

Pfade, Feldnamen und Fehlertexte stammen aus dem alten Tool, seine Vertragstests prüfen sie.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import platform
import secrets
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from .. import runs, stats
from ..clock import DAY, now_ms, zone
from ..errors import NotFoundError, UserError
from ..jobs import normalize_job
from ..logs import read_chunk
from ..runs import RunError
from ..schedule import check_schedule, job_timer, parse_start_at
from ..settings_edit import THEMES
from ..store import FINAL
from ..users import check_password
from .auth import COOKIE, Admin, Operator, Sessions, Viewer
from .context import Body, Context, Ctx

router = APIRouter()

MAX_RUNS = 2000


# --- Allgemein --------------------------------------------------------------------------------


def _default_theme(ctx: Context) -> str:
    theme = ctx.settings["ui"]["defaultTheme"]
    return theme if theme in THEMES else "system"


def _theme_key(username: str) -> str:
    return f"theme:{username.lower()}"


@router.get("/api/health")
def health(ctx: Ctx) -> Response:
    """Für die Überwachung, ohne Anmeldung: 200, solange der Planer arbeitet."""
    last = ctx.store.get_state("last_tick_minute")
    age = round((now_ms() - last) / 1000) if last else -1
    ok = 0 <= age < 180
    return JSONResponse({"ok": ok, "schedulerAgeSeconds": age}, 200 if ok else 503)


@router.get("/api/ui")
def ui(ctx: Ctx) -> dict[str, str]:
    """Ohne Anmeldung, damit schon die Anmeldeseite hell oder dunkel ist."""
    return {"defaultTheme": _default_theme(ctx)}


@router.get("/api/me")
def me(user: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {
        "user": {"username": user.username, "name": user.name, "role": user.role, "source": "local"},
        "authMode": "local",
        "timeZone": ctx.settings["timeZone"],
        "host": platform.node(),
        "theme": ctx.store.get_state(_theme_key(user.username), ""),
        "defaultTheme": _default_theme(ctx),
    }


@router.put("/api/me/preferences")
def save_preferences(user: Viewer, ctx: Ctx, body: Body) -> dict[str, str]:
    theme = str(body.get("theme") or "")
    if theme and theme not in THEMES:
        raise UserError(f"Darstellung '{theme}' unbekannt (system, light, dark oder leer).")
    ctx.store.set_state(_theme_key(user.username), theme)
    return {"theme": theme, "defaultTheme": _default_theme(ctx)}


@router.post("/api/me/password")
def change_password(request: Request, user: Viewer, ctx: Ctx, body: Body) -> dict[str, bool]:
    stored = ctx.users.find(user.username)
    if not stored or not check_password(stored["password"], str(body.get("current") or "")):
        raise UserError("Aktuelles Passwort ist falsch.")
    new = str(body.get("new") or "")
    if not new:
        raise UserError("Neues Passwort fehlt.")
    ctx.users.save(user.username, name=stored.get("name") or "", role=stored["role"], password=new)
    # Wer das alte Passwort kannte und noch angemeldet ist, fliegt raus
    Sessions(ctx.store, 0).end_all(user.username, keep=request.cookies[COOKIE])
    ctx.audit(user, "passwort-geaendert", target=user.username)
    return {"ok": True}


@router.get("/api/dashboard")
def dashboard(user: Viewer, ctx: Ctx, scope: str = "") -> dict[str, Any]:
    """Admins sehen alle Jobs, andere nur ihre eigenen. ?scope=all|mine ändert das."""
    mine = scope == "mine" if scope in ("all", "mine") else not user.may("admin")
    data = stats.dashboard(ctx.store, ctx.settings, ctx.jobs, now_ms(), user.username if mine else "")
    return data | {"problem": ctx.server.folder.problem}


@router.get("/api/plan")
def plan(user: Viewer, ctx: Ctx, start: int, end: int) -> dict[str, Any]:
    """Tagesplan zwischen zwei Zeitpunkten (ms), höchstens zwei Tage."""
    if not 0 < end - start <= 2 * DAY:
        raise UserError("Der Zeitraum muss zwischen einer Millisekunde und zwei Tagen liegen.")
    now = now_ms()
    return {"now": now, "items": stats.day_plan(ctx.store, ctx.settings, ctx.jobs, start, end, now)}


@router.get("/api/summary")
def summary(user: Viewer, ctx: Ctx) -> dict[str, Any]:
    return stats.summary(ctx.store, ctx.jobs, now_ms())


@router.get("/api/owners")
def owners(user: Viewer, ctx: Ctx) -> dict[str, Any]:
    """Auswahl für „Verantwortlich“."""
    items = [{"username": u["username"], "name": u.get("name") or ""} for u in ctx.users.all() if not u.get("disabled")]
    return {"items": sorted(items, key=lambda u: (u["name"] or u["username"]).lower())}


@router.get("/api/notify/options")
def notify_options(user: Viewer, ctx: Ctx) -> dict[str, Any]:
    """Auswahl für den Job-Editor, nur Namen."""
    notify = ctx.settings["notify"]
    return {
        "teamsEnabled": bool(notify["teams"]["enabled"]),
        "teamsChannels": ctx.vault.teams_channels(),
        "emailEnabled": bool(notify["email"]["enabled"]),
        "defaultEmailTo": [t for t in notify["email"]["to"] if t],
    }


# --- Jobs -------------------------------------------------------------------------------------


@router.post("/api/cron/preview")
def preview(user: Viewer, ctx: Ctx, body: Body) -> dict[str, list[int]]:
    """Die nächsten fünf Starts eines Zeitplans, noch bevor er gespeichert ist."""
    plan = {"cron": body.get("cron"), "schedule": body.get("schedule"), "cronStartAt": body.get("startAt")}
    job = normalize_job(plan, "")
    tz = zone(ctx.settings["timeZone"])
    if job["cronStartAt"] and not parse_start_at(job["cronStartAt"], tz):
        raise UserError(f"Zeitplan gilt ab: '{job['cronStartAt']}' ist kein gültiger Zeitpunkt.")
    if errors := check_schedule(job["schedule"], job["cronStartAt"]):
        raise UserError(" ".join(errors))
    timer = job_timer(job, tz)
    return {"next": timer.next_after(now_ms(), 5) if timer else []}


@router.get("/api/jobs")
def list_jobs(user: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"items": stats.job_list(ctx.store, ctx.settings, ctx.jobs, now_ms())}


@router.post("/api/jobs")
def create_job(user: Admin, ctx: Ctx, body: Body) -> dict[str, Any]:
    job = ctx.server.folder.save(body, user.username)
    ctx.server.refresh_jobs()
    ctx.audit(user, "job-angelegt", job=job.name)
    return {"job": job.data}


@router.get("/api/jobs/{name}")
def get_job(name: str, user: Viewer, ctx: Ctx) -> dict[str, Any]:
    job = ctx.job(name)
    token = ctx.store.db.execute("SELECT created_at FROM webhook_token WHERE job = ?", (job.name,)).fetchone()
    return {
        "job": job.data,
        "errors": job.errors,
        "warnings": job.warnings,
        "file": job.file,
        "triggers": {
            "webhook": {"tokenSet": bool(token), "createdAt": token["created_at"] if token else 0},
            "deadlineMisses": stats.deadline_misses(ctx.store, now_ms() - 31 * DAY, job.name)[-10:],
        },
    }


@router.put("/api/jobs/{name}")
def change_job(name: str, user: Admin, ctx: Ctx, body: Body) -> dict[str, Any]:
    old = ctx.job(name).name
    job = ctx.server.folder.save(body, user.username, original=old)
    ctx.server.refresh_jobs()
    if job.name != old:
        ctx.store.db.execute("UPDATE OR REPLACE webhook_token SET job = ? WHERE job = ?", (job.name, old))
    ctx.audit(user, "job-geaendert", job=job.name, text=f"umbenannt von {old}" if job.name != old else "")
    return {"job": job.data}


@router.delete("/api/jobs/{name}")
def delete_job(name: str, user: Admin, ctx: Ctx) -> dict[str, bool]:
    ctx.server.folder.remove(name, user.username)
    ctx.server.refresh_jobs()
    # Ein neuer Job mit demselben Namen soll nicht mit dem alten Schlüssel startbar sein
    ctx.store.db.execute("DELETE FROM webhook_token WHERE job = ?", (name,))
    ctx.audit(user, "job-geloescht", job=name)
    return {"ok": True}


@router.post("/api/jobs/{name}/enabled")
def enable_job(name: str, user: Operator, ctx: Ctx, body: Body) -> dict[str, bool]:
    enabled = bool(body.get("enabled"))
    job = ctx.job(name)
    ctx.server.folder.set_enabled(job.name, enabled, user.username)
    ctx.server.refresh_jobs()
    ctx.audit(user, "job-aktiviert" if enabled else "job-pausiert", job=job.name)
    return {"ok": True}


@router.get("/api/jobs/{name}/stats")
def job_stats(name: str, user: Viewer, ctx: Ctx, days: int = 90) -> dict[str, Any]:
    return stats.job_stats(ctx.store, ctx.job(name).name, min(max(days, 1), 400), now_ms())


@router.get("/api/jobs/{name}/history")
def job_history(name: str, user: Viewer, ctx: Ctx) -> dict[str, Any]:
    """Frühere Stände der Job-Datei, neueste zuerst."""
    return {"items": ctx.store.job_versions(ctx.job(name).file)}


@router.post("/api/jobs/{name}/run")
def start_job(name: str, user: Operator, ctx: Ctx, body: Body) -> dict[str, Any]:
    job = ctx.job(name)
    run_id = runs.enqueue(ctx.store, ctx.settings, job, "manual", user.username, parameters=_parameters(body))
    ctx.audit(user, "lauf-gestartet", job=job.name, run_id=run_id)
    return {"run": _run(ctx, run_id)}


def _parameters(body: dict[str, Any]) -> dict[str, Any]:
    parameters = body.get("parameters") or {}
    if not isinstance(parameters, dict):
        raise UserError("parameters muss ein Objekt mit Name und Wert sein.")
    return parameters


# --- Webhook ----------------------------------------------------------------------------------


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@router.post("/api/jobs/{name}/webhook-token")
def create_token(name: str, user: Admin, ctx: Ctx) -> dict[str, Any]:
    """Der Schlüssel ist nur in dieser Antwort zu sehen, gespeichert wird sein Hash."""
    job = ctx.job(name)
    token = secrets.token_urlsafe(24)
    ctx.store.db.execute(
        "INSERT OR REPLACE INTO webhook_token VALUES (?, ?, ?)", (job.name, _token_hash(token), now_ms())
    )
    ctx.audit(user, "webhook-schluessel-neu", job=job.name)
    return {"token": token, "url": f"{_base_url(ctx)}/webhook/{quote(job.name)}", "enabled": job["webhook"]}


@router.delete("/api/jobs/{name}/webhook-token")
def delete_token(name: str, user: Admin, ctx: Ctx) -> dict[str, bool]:
    ctx.store.db.execute("DELETE FROM webhook_token WHERE job = ?", (name,))
    ctx.audit(user, "webhook-schluessel-entfernt", job=name)
    return {"ok": True}


def _base_url(ctx: Context) -> str:
    return ctx.settings["baseUrl"].rstrip("/")


@router.post("/webhook/{name}")
async def webhook(name: str, request: Request, ctx: Ctx, body: Body) -> Response:
    """Start von außen mit Schlüssel statt Anmeldung."""
    scheme, _, bearer = request.headers.get("Authorization", "").partition(" ")
    token = request.headers.get("X-Hop-Token") or (bearer.strip() if scheme.lower() == "bearer" else "")
    caller = request.client.host if request.client else ""
    status, answer = await run_in_threadpool(_start_from_outside, ctx, name, token, body, caller)
    if status == 401:
        await asyncio.sleep(0.5)  # bremst das Durchprobieren
    return JSONResponse(answer, status)


def _start_from_outside(
    ctx: Context, name: str, token: str, body: dict[str, Any], caller: str
) -> tuple[int, dict[str, str]]:
    row = ctx.store.db.execute("SELECT hash FROM webhook_token WHERE job = ?", (name,)).fetchone()
    job = next((j for j in ctx.jobs if j.name.lower() == name.lower()), None)
    if not row or not hmac.compare_digest(row["hash"], _token_hash(token)) or not job or not job["webhook"]:
        return 401, {"error": "Unbekannter Job, Webhook nicht erlaubt oder falscher Schlüssel."}
    if not job.enabled:
        return 409, {"error": "Der Job ist pausiert."}
    parameters = _parameters(body) if "parameters" in body else body
    for key, value in parameters.items():
        if isinstance(value, dict | list):
            raise UserError(f"Parameter '{key}': nur einfache Werte (Text, Zahl) erlaubt.")
    run_id = runs.enqueue(ctx.store, ctx.settings, job, "webhook", caller, parameters=parameters)
    ctx.audit("webhook", "lauf-gestartet", job=job.name, run_id=run_id, text=caller)
    base = _base_url(ctx)
    return 202, {
        "runId": run_id,
        "status": "queued",
        "url": f"{base}/#/runs/{run_id}",
        "statusUrl": f"{base}/api/runs/{run_id}",
    }


# --- Läufe ------------------------------------------------------------------------------------


def _find_run(ctx: Context, run_id: str) -> dict[str, Any]:
    runs.run_dir(ctx.settings, run_id)  # prüft die Form der ID
    run = ctx.store.run(run_id)
    if not run:
        raise NotFoundError("Lauf nicht gefunden.")
    return run


def _run(ctx: Context, run_id: str) -> dict[str, Any]:
    run = _find_run(ctx, run_id)
    return stats.run_json(run, ctx.store.steps(run_id)) | {"jobSnapshot": run["job_snapshot"]}


@router.get("/api/runs")
def list_runs(
    user: Viewer, ctx: Ctx, job: str = "", status: str = "", days: int = 7, limit: int = 300, steps: bool = False
) -> dict[str, Any]:
    """Mit steps=1 stehen die Ergebnisse der Schritte dabei (höchstens 100 Läufe)."""
    where, args = ["queued_at >= ?"], [now_ms() - max(days, 1) * DAY]
    for column, value in (("job", job), ("status", status)):
        if value:
            where.append(f"{column} = ?")
            args.append(value)
    found = ctx.store.run_list(" AND ".join(where), args, min(max(limit, 1), MAX_RUNS))
    items = [stats.run_json(r) for r in found]
    if steps:
        own = ctx.store.steps_of(r["id"] for r in found[:100])
        for item in items[:100]:
            item["steps"] = [{"label": s["label"], "status": s["status"]} for s in own[item["id"]]]
    return {"items": items}


@router.get("/api/runs/{run_id}")
def get_run(run_id: str, user: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"run": _run(ctx, run_id)}


@router.get("/api/runs/{run_id}/log")
def get_log(run_id: str, user: Viewer, ctx: Ctx, offset: int = -1) -> dict[str, Any]:
    _find_run(ctx, run_id)
    return read_chunk(runs.log_path(ctx.settings, run_id), offset)


@router.get("/api/runs/{run_id}/log/download")
def download_log(run_id: str, user: Viewer, ctx: Ctx) -> Response:
    try:
        content = runs.log_path(ctx.settings, run_id).read_bytes()
    except RunError, OSError:
        raise NotFoundError("Kein Log zu diesem Lauf.") from None
    return Response(
        content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{run_id}.log"'},
    )


@router.post("/api/runs/{run_id}/stop")
def stop_run(run_id: str, user: Operator, ctx: Ctx) -> dict[str, Any]:
    runs.stop(ctx.store, run_id, user.username)
    return {"run": _run(ctx, run_id)}


@router.post("/api/runs/{run_id}/rerun")
def repeat_run(run_id: str, user: Operator, ctx: Ctx, body: Body) -> dict[str, Any]:
    """Noch einmal mit denselben Parametern, mit fromStep (ab 0) erst ab diesem Schritt."""
    old = _find_run(ctx, run_id)
    first = body.get("fromStep") or 0
    if not isinstance(first, int):
        raise UserError("fromStep muss eine Zahl sein.")
    new = runs.repeat(ctx.store, ctx.settings, ctx.job(old["job"]), old, user.username, first)
    text = f"von {run_id}" + (f" ab Schritt {first + 1}" if first else "")
    ctx.audit(user, "lauf-wiederholt", job=old["job"], run_id=new, text=text)
    return {"run": _run(ctx, new)}


@router.delete("/api/runs/{run_id}")
def delete_run(run_id: str, user: Admin, ctx: Ctx) -> dict[str, list[str]]:
    run = runs.delete(ctx.store, ctx.settings, run_id)
    ctx.audit(user, "lauf-geloescht", job=run["job"], run_id=run_id, text=run["status"])
    return {"deleted": [run_id]}


@router.post("/api/runs/delete")
def delete_runs(user: Admin, ctx: Ctx, body: Body) -> dict[str, list]:
    """Mehrere Läufe: entweder ids oder ein Filter aus status, job und days."""
    ids = [str(i) for i in body.get("ids") or []]
    statuses = [str(s) for s in body.get("status") or []]
    if ids:
        text = "Auswahl"
    else:
        if not statuses:
            raise UserError("Bitte Läufe auswählen oder einen Status angeben.")
        for status in statuses:
            if status not in FINAL:
                raise UserError(f"Status '{status}' kann nicht gelöscht werden (nur beendete Läufe).")
        job, days = str(body.get("job") or ""), body.get("days") or 0
        if not isinstance(days, int):
            raise UserError("days muss eine Zahl sein.")
        where, args = f"status IN ({', '.join('?' * len(statuses))})", list(statuses)
        if job:
            where, args = f"{where} AND job = ?", [*args, job]
        if days > 0:
            where, args = f"{where} AND queued_at >= ?", [*args, now_ms() - days * DAY]
        ids = [r["id"] for r in ctx.store.run_list(where, args)]
        text = f"Status {', '.join(statuses)}" + (f", Job {job}" if job else "") + (f", {days} Tage" if days else "")
    deleted, skipped = [], []
    for run_id in ids:
        try:
            runs.delete(ctx.store, ctx.settings, run_id)
            deleted.append(run_id)
        except RunError as e:
            skipped.append({"id": run_id, "reason": str(e)})
    ctx.audit(user, "laeufe-geloescht", target=f"{len(deleted)} Läufe", text=text)
    return {"deleted": deleted, "skipped": skipped}
