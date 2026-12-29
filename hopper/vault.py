"""Geheimnisse in config/secrets.json, gleiches Format wie im alten Tool.

Unter Windows verschlüsselt mit DPAPI: lesbar nur auf diesem Rechner. Eine kopierte Datei nützt anderswo nichts.
Unter Linux (nur Entwicklung) steht dort Klartext in Base64.
"""

from __future__ import annotations

import base64
import os
import re
import threading
from pathlib import Path
from typing import Any

from .files import read_json, to_json, write_text
from .hop import WINDOWS

ENTROPY = b"hop-orchestrator"
LOCAL_MACHINE = 4  # CRYPTPROTECT_LOCAL_MACHINE
TEAMS_DEFAULT = "teamsWebhookUrl"
TEAMS_PREFIX = "teamsWebhook."
SMTP_PASSWORD = "smtpPassword"
CONNECTION_PREFIX = "conn."
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _\-]{0,39}")  # Teams-Kanäle und Verbindungen


def protect(text: str) -> dict[str, str]:
    data = text.encode()
    if not WINDOWS:
        return {"kind": "plain", "value": base64.b64encode(data).decode()}
    import win32crypt

    encrypted = win32crypt.CryptProtectData(data, None, ENTROPY, None, None, LOCAL_MACHINE)
    return {"kind": "dpapi", "value": base64.b64encode(encrypted).decode()}


def unprotect(entry: dict[str, str]) -> str:
    data = base64.b64decode(entry["value"])
    if entry["kind"] == "dpapi":
        import win32crypt

        data = win32crypt.CryptUnprotectData(data, ENTROPY, None, None, LOCAL_MACHINE)[1]
    return data.decode()


class Vault:
    def __init__(self, root: Path) -> None:
        self.path = root / "config" / "secrets.json"
        self._lock = threading.Lock()

    def _all(self) -> dict[str, dict[str, str]]:
        return read_json(self.path) if self.path.exists() else {}

    def get(self, name: str) -> str:
        """Leer, wenn es das Geheimnis nicht gibt."""
        if from_env := _from_env(name):
            return from_env
        entry = self._all().get(name)
        return unprotect(entry) if entry else ""

    def set(self, name: str, value: str) -> None:
        """Ein leerer Wert löscht."""
        with self._lock:
            entries = self._all()
            if value:
                entries[name] = protect(value)
            else:
                entries.pop(name, None)
            write_text(self.path, to_json(entries))

    def names(self, prefix: str) -> list[str]:
        return sorted(k[len(prefix) :] for k in self._all() if k.startswith(prefix))

    def status(self, name: str) -> dict[str, bool]:
        entry = self._all().get(name)
        return {
            "set": bool(entry or _from_env(name)),
            "protected": bool(entry and entry["kind"] == "dpapi"),
        }

    def teams_channels(self) -> list[str]:
        return self.names(TEAMS_PREFIX)


def _from_env(name: str) -> str:
    return os.environ.get(f"HOP_ORCH_SECRET_{name.upper()}", "")


def is_known_name(name: str) -> bool:
    if name in (TEAMS_DEFAULT, SMTP_PASSWORD):
        return True
    return name.startswith(TEAMS_PREFIX) and bool(NAME.fullmatch(name.removeprefix(TEAMS_PREFIX)))


def overview(vault: Vault, jobs: list[Any]) -> dict[str, Any]:
    """Was hinterlegt ist, ohne die Werte."""
    return {name: vault.status(name) for name in (TEAMS_DEFAULT, SMTP_PASSWORD)} | {
        "teamsChannels": [
            {
                "name": channel,
                "protected": vault.status(TEAMS_PREFIX + channel)["protected"],
                "jobs": [j.name for j in jobs if j["alarmTeamsChannel"] == channel],
            }
            for channel in vault.teams_channels()
        ]
    }
