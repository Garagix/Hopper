"""Startet den Webserver in einem eigenen Thread, der Planer bleibt im Hauptthread."""

from __future__ import annotations

import logging
import socket
import threading
from typing import TYPE_CHECKING

import uvicorn

from .. import https
from .app import create_app

if TYPE_CHECKING:
    from ..server import Server

log = logging.getLogger("hopper")
STOP_SECONDS = 5


class WebServer:
    def __init__(self, server: Server) -> None:
        self._server = server
        config = server.settings["server"]
        address, port = config["address"], int(config["port"])
        secure = config["protocol"] == "https"
        tls = https.server_options(server.settings) if secure else {}
        host = "0.0.0.0" if address in ("", "*") else address
        self._redirect: https.Redirect | None = None
        setting = "port"
        try:
            self._socket = socket.create_server((host, port), backlog=128)
            if secure and (old := int(config["httpRedirectPort"])):
                port, setting = old, "httpRedirectPort"
                self._redirect = https.Redirect(host, port, server.settings["baseUrl"])
        except OSError as e:
            raise RuntimeError(
                f"Port {port} auf {address} lässt sich nicht öffnen: {e.strerror or e} (Einstellung server.{setting})"
            ) from e
        shown = "localhost" if host == "0.0.0.0" else host
        self.url = server.settings["baseUrl"] if secure else f"http://{shown}:{port}"
        self._uvicorn = uvicorn.Server(
            uvicorn.Config(
                create_app(server),
                log_config=None,
                log_level="warning",
                access_log=False,
                server_header=False,
                proxy_headers=False,  # kein Proxy davor: Absender aus Headern wäre fälschbar
                timeout_graceful_shutdown=STOP_SECONDS,
                **tls,
            )
        )
        self._thread = threading.Thread(target=self._run, name="web", daemon=True)

    def _run(self) -> None:
        try:
            self._uvicorn.run(sockets=[self._socket])
        except Exception:
            log.exception("Webserver abgestürzt")
        if not self._uvicorn.should_exit:
            # Der Planer läuft ohne Weboberfläche weiter, das soll aber nicht unbemerkt bleiben
            log.error("Die Weboberfläche ist beendet. Der Planer läuft weiter.")

    def start(self) -> None:
        self._thread.start()
        if self._redirect:
            self._redirect.start()

    def stop(self) -> None:
        self._uvicorn.should_exit = True
        if self._redirect:
            self._redirect.stop()
        self._thread.join(STOP_SECONDS * 2)
