"""API für die Administration: Hop-Projekte, Verbindungen, Einstellungen, Geheimnisse, Benutzer, Protokoll."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from .. import messages, notify, projects, settings_edit, vault
from ..checks import system_check
from ..clock import now_ms
from ..errors import UserError
from ..hop import WINDOWS, HopConfig, account, folder_problem
from .auth import Admin, Sessions, Viewer
from .context import Body, Ctx

router = APIRouter()


# --- Hop-Projekte -----------------------------------------------------------------------------


@router.get("/api/hop/config")
def hop_config(user: Viewer, ctx: Ctx) -> dict[str, Any]:
    config = HopConfig.load(ctx.settings)
    return {
        "path": str(config.path),
        "account": account(),
        "projects": [
            projects.project_json(p) | {"problem": folder_problem(p.home) or None} for p in config.projects.values()
        ],
        "environments": [
            {"name": e.name, "project": e.project, "purpose": e.purpose} for e in config.environments.values()
        ],
        "defaultProject": config.default_project,
        "defaultEnvironment": config.default_environment,
    }


@router.get("/api/hop/files")
def hop_files(user: Viewer, ctx: Ctx, project: str = "") -> dict[str, Any]:
    items = projects.files(ctx.settings, project)
    return {"project": project, "projectHome": str(HopConfig.load(ctx.settings).project(project).home), "items": items}


@router.get("/api/hop/file")
def hop_file(user: Viewer, ctx: Ctx, project: str = "", path: str = "") -> dict[str, Any]:
    return projects.file_info(ctx.settings, project, path)


@router.post("/api/hop/projects")
def create_project(user: Admin, ctx: Ctx, body: Body) -> dict[str, Any]:
    name, home = str(body.get("name") or ""), str(body.get("home") or "")
    result = projects.save(ctx.settings, name, home, create=True)
    ctx.server.refresh_jobs()
    ctx.audit(user, "projekt-angelegt", target=name, text=home)
    return result


@router.put("/api/hop/projects/{name}")
def change_project(name: str, user: Admin, ctx: Ctx, body: Body) -> dict[str, Any]:
    old = HopConfig.load(ctx.settings).project(name).home
    home = str(body.get("home") or "")
    result = projects.save(ctx.settings, name, home, create=False)
    ctx.server.refresh_jobs()
    ctx.audit(user, "projekt-ordner-geaendert", target=name, text=f"{old} -> {home}")
    return result


@router.delete("/api/hop/projects/{name}")
def delete_project(name: str, user: Admin, ctx: Ctx) -> dict[str, Any]:
    result = projects.remove(ctx.settings, name, ctx.jobs)
    ctx.audit(user, "projekt-entfernt", target=name, text="nur aus der hop-config.json, die Dateien bleiben")
    return result


@router.post("/api/hop/git-pull")
def git_pull(user: Admin, ctx: Ctx, body: Body) -> dict[str, Any]:
    project = str(body.get("project") or "")
    result = projects.git_pull(ctx.settings, project)
    ctx.server.refresh_jobs()
    ctx.audit(user, "git-pull", target=project, text="ok" if result["ok"] else "fehlgeschlagen")
    return result


# --- Verbindungen -----------------------------------------------------------------------------


@router.get("/api/connections")
def list_connections(user: Viewer, ctx: Ctx) -> dict[str, Any]:
    return {"items": ctx.connections.all(ctx.jobs), "oracleDriver": True}


@router.get("/api/connections/{name}")
def get_connection(name: str, user: Admin, ctx: Ctx) -> dict[str, Any]:
    return ctx.connections.public(name)


@router.put("/api/connections/{name}")
def save_connection(name: str, user: Admin, ctx: Ctx, body: Body) -> dict[str, bool]:
    ctx.connections.save(name, body)
    ctx.audit(user, "verbindung-gespeichert", target=name, text=str(body["kind"]))
    return {"ok": True}


@router.delete("/api/connections/{name}")
def delete_connection(name: str, user: Admin, ctx: Ctx) -> dict[str, bool]:
    ctx.connections.remove(name, ctx.jobs)
    ctx.audit(user, "verbindung-entfernt", target=name)
    return {"ok": True}


@router.post("/api/connections/{name}/test")
def test_connection(name: str, user: Admin, ctx: Ctx) -> dict[str, str]:
    return {"message": ctx.connections.test(name)}


# --- Einstellungen und Geheimnisse ------------------------------------------------------------


@router.get("/api/settings")
def get_settings(user: Admin, ctx: Ctx) -> dict[str, Any]:
    """settings: wie in der Datei. resolved: mit aufgelösten %VARIABLEN%."""
    return {
        "settings": ctx.settings.raw,
        "resolved": ctx.settings.values,
        "secrets": vault.overview(ctx.vault, ctx.jobs),
        "isWindows": WINDOWS,
    }


@router.put("/api/settings")
def save_settings(user: Admin, ctx: Ctx, body: Body) -> dict[str, Any]:
    new = settings_edit.update(ctx.settings, body, ctx.vault.teams_channels())
    ctx.server.use_settings(new)
    ctx.server.refresh_jobs()
    ctx.audit(user, "einstellungen-geaendert", target="settings.json")
    return {"settings": new.raw, "resolved": new.values}


@router.put("/api/secrets/{name}")
def save_secret(name: str, user: Admin, ctx: Ctx, body: Body) -> dict[str, Any]:
    if not vault.is_known_name(name):
        raise UserError(
            "Unbekanntes Geheimnis oder ungültiger Kanalname"
            " (Buchstaben, Ziffern, Leerzeichen, _ und -, höchstens 40 Zeichen)."
        )
    value = str(body.get("value") or "")
    if name != vault.SMTP_PASSWORD and value and not value.startswith("https://"):
        raise UserError("Die Webhook-URL muss mit https:// beginnen.")
    if name.startswith(vault.TEAMS_PREFIX) and not value:
        channel = name.removeprefix(vault.TEAMS_PREFIX)
        if users := [j.name for j in ctx.jobs if j["alarmTeamsChannel"] == channel]:
            raise UserError(f"Der Kanal wird noch von diesen Jobs benutzt: {', '.join(users)}")
    ctx.vault.set(name, value)
    ctx.audit(user, "geheimnis-gesetzt" if value else "geheimnis-geloescht", target=name)
    return {"secrets": vault.overview(ctx.vault, ctx.jobs)}


# --- Meldungen --------------------------------------------------------------------------------


@router.post("/api/notify/test")
def notify_test(user: Admin, ctx: Ctx, body: Body) -> dict[str, bool]:
    """Sendet auch, wenn der Kanal noch ausgeschaltet ist."""
    message = messages.test_message(ctx.settings)
    match body.get("channel"):
        case "teams":
            target = str(body.get("teamsChannel") or "")
            notify.send_teams(ctx.vault, message, target)
        case "email":
            to = body.get("to") or []
            for address in to if isinstance(to, list) else [to]:
                if not settings_edit.is_mail_address(str(address)):
                    raise UserError(f"E-Mail-Adresse '{address}' ist ungültig.")
            target = ", ".join(notify.send_mail(ctx.settings, ctx.vault, message, to))
        case _:
            raise UserError("Kanal muss teams oder email sein.")
    ctx.audit(user, "testnachricht", target=target or "teams")
    return {"ok": True}


@router.post("/api/notify/summary")
def notify_summary(user: Admin, ctx: Ctx) -> dict[str, list[str]]:
    sent = notify.send_summary_now(ctx.settings, ctx.vault, ctx.store, ctx.jobs, now_ms())
    ctx.audit(user, "zusammenfassung-gesendet", text=", ".join(sent))
    return {"sent": sent}


# --- Benutzer, Protokoll, Selbstprüfung -------------------------------------------------------


@router.get("/api/users")
def list_users(user: Admin, ctx: Ctx) -> dict[str, Any]:
    items = [
        {
            "username": u["username"],
            "name": u.get("name") or "",
            "role": u["role"],
            "disabled": bool(u.get("disabled")),
        }
        for u in ctx.users.all()
    ]
    return {"items": items}


@router.put("/api/users/{username}")
def save_user(username: str, user: Admin, ctx: Ctx, body: Body) -> dict[str, bool]:
    disabled, password = bool(body.get("disabled")), str(body.get("password") or "")
    ctx.users.save(
        username,
        name=str(body.get("name") or ""),
        role=str(body.get("role") or ""),
        password=password,
        disabled=disabled,
    )
    if (disabled or password) and username.lower() != user.username.lower():
        Sessions(ctx.store, 0).end_all(username)
    else:
        Sessions(ctx.store, 0).rename(username, str(body.get("name") or "") or username)
    ctx.audit(user, "benutzer-gespeichert", target=username, text=str(body.get("role")))
    return {"ok": True}


@router.delete("/api/users/{username}")
def delete_user(username: str, user: Admin, ctx: Ctx) -> dict[str, bool]:
    if username.lower() == user.username.lower():
        raise UserError("Du kannst dich nicht selbst löschen.")
    ctx.users.remove(username)
    Sessions(ctx.store, 0).end_all(username)
    ctx.audit(user, "benutzer-geloescht", target=username)
    return {"ok": True}


@router.get("/api/audit")
def audit(user: Admin, ctx: Ctx) -> dict[str, Any]:
    """Protokoll: Aktionen von Benutzern und Ereignisse von Hopper selbst, neueste zuerst."""
    return {
        "items": [
            {
                "at": e["at"],
                "user": e["user"] or "system",
                "action": e["kind"],
                "target": e["target"] or e["run_id"] or e["job"],
                "details": e["text"],
            }
            for e in ctx.store.events()
        ]
    }


@router.get("/api/system/check")
def check(user: Admin, ctx: Ctx) -> dict[str, Any]:
    items = system_check(ctx.settings, ctx.jobs, ctx.server.folder.problem, ctx.server.drive_problems)
    return {"items": items, "account": account(), "checkedAt": now_ms()}
