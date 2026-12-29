"""Anmeldung: Sitzungen, Sperre nach Fehlversuchen und Rollen."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import Callable
from contextlib import closing
from typing import Annotated
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response

from ..clock import MINUTE, now_ms
from ..store import Store
from ..users import User, Users
from .context import ApiError, server_of

COOKIE = "hopper_session"
MAX_FAILURES = 5
LOCK_MS = 15 * MINUTE
LOGIN_FAILED = "/login?fehler=1"


class Sessions:
    """Sitzungen in der Datenbank: Ein Neustart des Servers meldet niemanden ab.

    Name und Rolle sind eine Kopie von der Anmeldung. Ein neuer Name gilt sofort, eine neue Rolle wie im alten
    Tool erst nach neuer Anmeldung.
    """

    def __init__(self, store: Store, hours: float) -> None:
        self.store = store
        self.lifetime = int(hours * 60 * MINUTE)

    def create(self, user: User) -> str:
        token = secrets.token_urlsafe(32)
        self.store.db.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?)",
            (_key(token), user.username, user.name, user.role, now_ms() + self.lifetime),
        )
        return token

    def find(self, token: str) -> User | None:
        now = now_ms()
        row = self.store.db.execute(
            "SELECT * FROM session WHERE id = ? AND expires_at > ?", (_key(token), now)
        ).fetchone()
        if not row:
            return None
        # Mit jeder Nutzung verlängern, aber nicht bei jedem Aufruf in die Datenbank schreiben
        if row["expires_at"] < now + self.lifetime - 5 * MINUTE:
            self.store.db.execute("UPDATE session SET expires_at = ? WHERE id = ?", (now + self.lifetime, row["id"]))
        return User(row["username"], row["name"], row["role"])

    def end(self, token: str) -> None:
        self.store.db.execute("DELETE FROM session WHERE id = ?", (_key(token),))

    def end_all(self, username: str, keep: str = "") -> None:
        self.store.db.execute(
            "DELETE FROM session WHERE username = ? COLLATE NOCASE AND id <> ?", (username, _key(keep))
        )

    def rename(self, username: str, name: str) -> None:
        self.store.db.execute("UPDATE session SET name = ? WHERE username = ? COLLATE NOCASE", (name, username))


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class LoginGuard:
    """Nach 5 Fehlversuchen in 15 Minuten ist der Name so lange gesperrt, auch mit richtigem Passwort."""

    def __init__(self) -> None:
        self._failures: dict[str, list[int]] = {}

    def locked(self, username: str) -> bool:
        return len(self._recent(username)) >= MAX_FAILURES

    def _recent(self, username: str) -> list[int]:
        return [t for t in self._failures.get(username.lower(), []) if t > now_ms() - LOCK_MS]

    def failed(self, username: str) -> None:
        self._failures[username.lower()] = [*self._recent(username), now_ms()]
        if len(self._failures) > 1000:  # erfundene Namen sollen den Speicher nicht füllen
            self._failures = {name: times for name in self._failures if (times := self._recent(name))}

    def succeeded(self, username: str) -> None:
        self._failures.pop(username.lower(), None)


def session_user(request: Request) -> User | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    settings = server_of(request).settings
    with closing(Store(settings.database)) as store:
        return Sessions(store, settings["server"]["sessionHours"]).find(token)


def _require(role: str) -> Callable[[Request], User]:
    def check(request: Request) -> User:
        user = session_user(request)
        if not user:
            raise ApiError(401, "Nicht angemeldet.")
        # Andere Webseiten können diesen Header nicht mitschicken (Schutz vor CSRF)
        if request.method != "GET" and request.headers.get("X-Hop-UI") != "1":
            raise ApiError(403, "Header X-Hop-UI fehlt.")
        if not user.may(role):
            raise ApiError(403, f"Keine Berechtigung: Rolle '{role}' nötig.")
        return user

    return check


# Als Typ eines Parameters: prüft Anmeldung und Rolle, bevor die Route läuft
Viewer = Annotated[User, Depends(_require("viewer"))]
Operator = Annotated[User, Depends(_require("operator"))]
Admin = Annotated[User, Depends(_require("admin"))]


router = APIRouter()


@router.post("/login")
async def login(request: Request) -> Response:
    form = parse_qs((await request.body()).decode(errors="replace"))
    username, password = (form.get(k, [""])[0] for k in ("username", "password"))
    token = await run_in_threadpool(_login, request, username, password)
    if not token:
        await asyncio.sleep(0.5)  # bremst das Durchprobieren
        return RedirectResponse(LOGIN_FAILED, 302)
    response = RedirectResponse("/", 302)
    secure = server_of(request).settings["server"]["protocol"] == "https"
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=secure)
    return response


def _login(request: Request, username: str, password: str) -> str:
    settings = server_of(request).settings
    guard: LoginGuard = request.app.state.login_guard
    shown = username[:40]
    with closing(Store(settings.database)) as store:
        if guard.locked(username):
            store.add_event(now_ms(), "login-gesperrt", user=shown, text="5 Fehlversuche in 15 Minuten")
            return ""
        user = Users(settings.root).login(username, password)
        if not user:
            guard.failed(username)
            store.add_event(now_ms(), "login-fehlgeschlagen", user=shown)
            return ""
        guard.succeeded(username)
        store.add_event(now_ms(), "login", user=user.username, text=user.role)
        return Sessions(store, settings["server"]["sessionHours"]).create(user)


@router.post("/logout")
def logout(request: Request) -> Response:
    if token := request.cookies.get(COOKIE):
        with closing(Store(server_of(request).settings.database)) as store:
            Sessions(store, 0).end(token)
    response = RedirectResponse("/login", 302)
    response.delete_cookie(COOKIE)
    return response
