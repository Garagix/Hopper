"""Was jede Route braucht: Server, Datenbank, Jobs und der JSON-Body."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Request

from ..clock import now_ms
from ..connections import Connections
from ..errors import NotFoundError
from ..jobs import Job
from ..settings import Settings
from ..store import Store
from ..users import User, Users
from ..vault import Vault

if TYPE_CHECKING:
    from ..server import Server

MAX_BODY = 2 * 1024 * 1024


class ApiError(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(text)
        self.status = status


def server_of(request: Request) -> Server:
    return request.app.state.server


class Context:
    def __init__(self, server: Server, store: Store) -> None:
        self.server = server
        self.store = store
        self.settings: Settings = server.settings
        self.users = Users(self.settings.root)
        self.vault = Vault(self.settings.root)
        self.connections = Connections(self.vault)

    @property
    def jobs(self) -> list[Job]:
        if self.server.jobs is None:
            raise ApiError(503, "Hopper startet gerade und liest die Jobs. Bitte gleich noch einmal versuchen.")
        return self.server.jobs

    def job(self, name: str) -> Job:
        for job in self.jobs:
            if job.name.lower() == name.lower():
                return job
        raise NotFoundError(f"Job '{name}' nicht gefunden.")

    def audit(
        self, user: User | str, action: str, *, job: str = "", run_id: str = "", target: str = "", text: str = ""
    ) -> None:
        name = user if isinstance(user, str) else user.username
        self.store.add_event(now_ms(), action, user=name, job=job, run_id=run_id, target=target, text=text)


def _context(request: Request) -> Iterator[Context]:
    server = server_of(request)
    with closing(Store(server.settings.database)) as store:
        yield Context(server, store)


async def _json_body(request: Request) -> dict[str, Any]:
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        raise ApiError(413, "Die Anfrage ist zu groß.")
    data = await request.body()
    if not data.strip():
        return {}
    try:
        body = json.loads(data)
    except ValueError:
        raise ApiError(400, "Ungültiges JSON in der Anfrage.") from None
    if not isinstance(body, dict):
        raise ApiError(400, "Die Anfrage muss ein JSON-Objekt enthalten.")
    return body


Ctx = Annotated[Context, Depends(_context)]
Body = Annotated[dict[str, Any], Depends(_json_body)]
