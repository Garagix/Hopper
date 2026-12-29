"""Live-Anzeige über Server-Sent Events.

Wie eine Türklingel: Der Server meldet nur, dass sich Läufe oder Jobs geändert haben. Die Seite holt
die Daten dann selbst über die normale API.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from typing import TYPE_CHECKING

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from .. import runs
from ..store import Store
from .auth import Viewer, session_user

if TYPE_CHECKING:
    from ..server import Server

INTERVAL = 1.0
HEARTBEAT = 15.0
log = logging.getLogger("hopper")


class LiveFeed:
    """Vergleicht einmal je Sekunde den Stand und klingelt bei allen offenen Seiten."""

    def __init__(self, server: Server) -> None:
        self.server = server
        self._clients: set[asyncio.Queue[str]] = set()
        self._runs: dict[str, tuple] | None = None
        self._jobs = 0

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        task = asyncio.create_task(self._watch())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _watch(self) -> None:
        while True:
            try:
                for message in await run_in_threadpool(self._changes):
                    for queue in self._clients:
                        queue.put_nowait(message)
            except Exception:
                log.exception("Fehler in der Live-Anzeige")
            await asyncio.sleep(INTERVAL)

    def _changes(self) -> list[str]:
        messages = []
        before, self._runs = self._runs, self._snapshot()
        if before is not None:
            changed = [k for k, v in self._runs.items() if before.get(k) != v]
            gone = [k for k in before if k not in self._runs]
            if changed or gone:
                messages.append(_event("runs", {"changed": changed, "gone": gone}))
        jobs, self._jobs = self._jobs, self.server.folder.revision
        if before is not None and jobs != self._jobs:
            messages.append(_event("jobs", {}))
        return messages

    def _snapshot(self) -> dict[str, tuple]:
        """Fingerabdruck aller offenen Läufe: Status, Schritte und Größe des Logs."""
        settings = self.server.settings
        with closing(Store(settings.database)) as store:
            rows = store.db.execute(
                "SELECT id, status, attempt, message, wait_reason,"
                " (SELECT group_concat(s.status) FROM step s WHERE s.run_id = run.id) FROM run"
                " WHERE status IN ('queued', 'starting', 'running', 'retrying')"
            ).fetchall()
        snapshot = {}
        for row in rows:
            size = 0
            with contextlib.suppress(OSError):
                size = runs.log_path(settings, row["id"]).stat().st_size
            snapshot[row["id"]] = (*row, size)
        return snapshot

    async def stream(self, request: Request) -> AsyncIterator[str]:
        queue: asyncio.Queue[str] = asyncio.Queue()
        self._clients.add(queue)
        try:
            yield "retry: 3000\n" + _event("pode.open", {})  # Name aus dem alten Tool
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), HEARTBEAT)
                except TimeoutError:
                    # Abgemeldet oder abgelaufen: Verbindung schließen, die Seite landet dann bei der Anmeldung
                    if not await run_in_threadpool(session_user, request):
                        return
                    yield ": noch da\n\n"
        finally:
            self._clients.discard(queue)


def _event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


router = APIRouter()


@router.get("/api/live")
async def live(request: Request, user: Viewer) -> StreamingResponse:
    feed: LiveFeed = request.app.state.feed
    return StreamingResponse(feed.stream(request), media_type="text/event-stream")
