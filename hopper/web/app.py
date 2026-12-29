"""Setzt die Web-Anwendung zusammen: Seiten, API, Sicherheits-Header und Fehlerantworten."""

from __future__ import annotations

import logging
import mimetypes
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..errors import NotFoundError, UserError
from . import admin, api, auth, live
from .context import ApiError

if TYPE_CHECKING:
    from ..server import Server

# Unter Windows entscheidet sonst die Registry, und mit text/plain startet der Browser keine Skripte
for suffix, kind in ((".js", "text/javascript"), (".css", "text/css"), (".svg", "image/svg+xml")):
    mimetypes.add_type(kind, suffix)

STATIC = Path(__file__).with_name("static")
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
    ),
}
log = logging.getLogger("hopper")


class HeaderMiddleware:
    """Eigene Klasse statt app.middleware: Das würde den endlosen Datenstrom von /api/live puffern."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(SECURITY_HEADERS)
                # no-cache: Der Browser fragt nach, ob sich die Datei geändert hat, und hat so nie eine alte Oberfläche
                headers.setdefault("Cache-Control", "no-cache" if scope["path"].startswith("/assets/") else "no-store")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _error(status: int, text: str) -> JSONResponse:
    return JSONResponse({"error": text}, status)


def _api_error(_: Request, e: Exception) -> Response:
    assert isinstance(e, ApiError)
    return _error(e.status, str(e))


def _user_error(_: Request, e: Exception) -> Response:
    return _error(404 if isinstance(e, NotFoundError) else 400, str(e))


def _http_error(_: Request, e: Exception) -> Response:
    assert isinstance(e, HTTPException)
    return _error(e.status_code, {404: "Nicht gefunden.", 405: "Methode nicht erlaubt."}.get(e.status_code, e.detail))


def _invalid_value(_: Request, e: Exception) -> Response:
    assert isinstance(e, RequestValidationError)
    names = ", ".join(str(problem["loc"][-1]) for problem in e.errors())
    return _error(400, f"Ungültiger Wert für: {names}")


async def _unexpected(request: Request, e: Exception) -> Response:
    log.error("Fehler bei %s %s", request.method, request.url.path, exc_info=e)
    answer = _error(500, "Interner Fehler. Einzelheiten stehen im Server-Log.")
    answer.headers.update(SECURITY_HEADERS)  # diese Antwort entsteht außerhalb der HeaderMiddleware
    return answer


def create_app(server: Server) -> FastAPI:
    feed = live.LiveFeed(server)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with feed.running():
            yield

    # Die eingebaute API-Dokumentation lädt Skripte aus dem Internet und bleibt deshalb aus
    app = FastAPI(title="Hopper", openapi_url=None, lifespan=lifespan)
    app.state.server = server
    app.state.login_guard = auth.LoginGuard()
    app.state.feed = feed
    app.add_middleware(HeaderMiddleware)
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(UserError, _user_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_value)
    app.add_exception_handler(Exception, _unexpected)

    for router in (auth.router, live.router, api.router, admin.router):
        app.include_router(router)
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"))

    @app.get("/login")
    def login_page() -> Response:
        return FileResponse(STATIC / "login.html")

    @app.get("/")
    def start_page(request: Request) -> Response:
        if not auth.session_user(request):
            # Die Seite zeigt den Fehler nur, wenn sie von der Anmeldung selbst kommt
            return RedirectResponse(auth.LOGIN_FAILED, 302)
        return FileResponse(STATIC / "index.html")

    return app
