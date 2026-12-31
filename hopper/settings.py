"""Einstellungen aus config/settings.json, gleiches Format wie im alten Tool.

Unbekannte Schlüssel (z. B. auth für die Anmeldung über Active Directory) bleiben unbeachtet stehen,
damit die Datei des alten Tools unverändert übernommen werden kann.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .files import read_json

DEFAULTS: dict[str, Any] = {
    "server": {
        "address": "*",
        "port": 8080,
        "protocol": "http",
        "certificateSubject": "",
        "certificateThumbprint": "",
        "certificateStoreLocation": "LocalMachine",
        "httpRedirectPort": 0,
        "sessionHours": 8,
    },
    "baseUrl": "http://localhost:8080",  # für Links in Meldungen
    "timeZone": "Europe/Berlin",
    "dataFolder": "data",
    "jobsFolder": "jobs",
    "maxParallelRuns": 3,
    "retentionDays": 90,
    # Nächtliche Kopie der Datenbank. Die erste jedes Monats bleibt immer, die übrigen keepDays Tage
    "archive": {"enabled": True, "folder": "data/archiv", "keepDays": 14},
    # Laufzeit-Wächter: Standard für Jobs, die selbst nichts angeben (0 = aus)
    "limits": {
        "maxRunMinutes": 0,
        "maxWaitMinutes": 0,
        "unusualFactor": 2,
        "unusualMinExtraMinutes": 30,
        "unusualMinRuns": 5,
    },
    "hop": {"home": "%HOP_HOME%", "configFolder": "", "javaHome": "", "javaOptions": "", "runCommand": ""},
    # Netzlaufwerke, die der Dienst selbst verbindet, z. B. {"F:": "\\\\fileserver\\hop"}
    "driveMappings": {},
    # Morgen-Zusammenfassung der letzten 24 Stunden
    "summary": {
        "enabled": False,
        "time": "07:00",
        "days": [1, 2, 3, 4, 5],
        "channels": ["teams", "email"],
        "teamsChannel": "",
        "emailTo": [],
        "skipIfOk": False,
    },
    "ui": {"defaultTheme": "system"},  # system, light, dark
    "eventLog": {"enabled": True, "source": "Hop-Orchestrator"},
    "notify": {
        "teams": {"enabled": False},
        "email": {
            "enabled": False, "smtpHost": "", "smtpPort": 25, "useSsl": False, "from": "", "to": [], "user": "",
        },
    },
}  # fmt: skip


def merge(base: dict, override: dict | None) -> dict:
    result = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def expand_env(value: Any) -> Any:
    """Ersetzt %NAME% durch die Umgebungsvariable. Unbekannte bleiben stehen, damit der Fehler sichtbar wird."""
    if isinstance(value, str):
        return re.sub(r"%([^%]+)%", lambda m: os.environ.get(m[1], m[0]), value)
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


def settings_path(root: Path) -> Path:
    return root / "config" / "settings.json"


@dataclass(frozen=True)
class Settings:
    """root ist der Ordner mit config/, jobs/ und data/."""

    root: Path
    values: dict[str, Any]
    raw: dict[str, Any]  # wie values, aber %NAME% noch nicht ersetzt: zum Bearbeiten und Speichern

    @classmethod
    def load(cls, root: Path | str) -> Settings:
        root = Path(root).resolve()
        path = settings_path(root)
        raw = merge(DEFAULTS, read_json(path) if path.exists() else {})
        return cls(root, expand_env(raw), raw)

    def __getitem__(self, key: str) -> Any:
        return self.values[key]

    @property
    def data(self) -> Path:
        return self.root / self["dataFolder"]

    @property
    def database(self) -> Path:
        return self.data / "hopper.db"

    @property
    def archive_folder(self) -> Path:
        return self.root / self["archive"]["folder"]

    @property
    def jobs_folder(self) -> Path:
        return self.root / self["jobsFolder"]

    @property
    def hop_home(self) -> Path:
        return Path(self["hop"]["home"])

    @property
    def hop_config_folder(self) -> Path:
        """Gleiche Reihenfolge wie Hop selbst: HOP_CONFIG_FOLDER, sonst <Hop-Ordner>/config."""
        folder = self["hop"]["configFolder"] or os.environ.get("HOP_CONFIG_FOLDER")
        return Path(folder) if folder else self.hop_home / "config"
