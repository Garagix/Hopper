"""Einstellungen aus config/settings.json, gleiches Format wie im alten Tool.

Unbekannte Schlüssel (z. B. auth, notify, summary) bleiben unbeachtet stehen, damit die Datei
des alten Tools unverändert übernommen werden kann.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "timeZone": "Europe/Berlin",
    "dataFolder": "data",
    "jobsFolder": "jobs",
    "maxParallelRuns": 3,
    "retentionDays": 90,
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
}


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


def read_json(path: Path) -> Any:
    # utf-8-sig: Windows-Editoren schreiben gern ein BOM an den Anfang
    return json.loads(path.read_text(encoding="utf-8-sig"))


@dataclass(frozen=True)
class Settings:
    """root ist der Ordner mit config/, jobs/ und data/."""

    root: Path
    values: dict[str, Any]

    @classmethod
    def load(cls, root: Path | str) -> Settings:
        root = Path(root).resolve()
        path = root / "config" / "settings.json"
        raw = read_json(path) if path.exists() else {}
        return cls(root, expand_env(merge(DEFAULTS, raw)))

    def __getitem__(self, key: str) -> Any:
        return self.values[key]

    @property
    def data(self) -> Path:
        return self.root / self["dataFolder"]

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
