"""Testumgebung: ein Hopper-Ordner mit Hop-Attrappe. Java und Hop sind nicht nötig."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hopper.jobs import Job, parse_jobs
from hopper.settings import Settings
from hopper.store import FINAL, Store

FAKE_HOP = Path(__file__).with_name("fake_hop.py")


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


class Env:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "projekt"
        self.job_folder = root / "jobs"
        hop = root / "hop"
        for folder in (self.project, self.job_folder, root / "config", hop / "config"):
            folder.mkdir(parents=True)
        for name in ("ok", "zwei", "fehler", "lang", "mittel", "wackelig", "umlaut"):
            (self.project / f"{name}.hwf").write_text("<workflow/>")
        config = {
            "projectsConfig": {
                "projectConfigurations": [{"projectName": "test", "projectHome": str(self.project)}],
                "lifecycleEnvironments": [
                    {"name": "test-dev", "projectName": "test"},
                    {"name": "fremd", "projectName": "anderes"},
                ],
            }
        }
        (hop / "config" / "hop-config.json").write_text(json.dumps(config))
        if os.name == "nt":
            (hop / "hop-run.bat").write_text(f'@"{sys.executable}" "{FAKE_HOP}" %*\r\n')
        else:
            script = hop / "hop-run.sh"
            script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_HOP}" "$@"\n')
            script.chmod(0o755)
        self.port = free_port()
        self.configure()

    def configure(self, **values: Any) -> None:
        values = {
            "hop": {"home": str(self.root / "hop")},
            "server": {"address": "127.0.0.1", "port": self.port},
        } | values
        (self.root / "config" / "settings.json").write_text(json.dumps(values))
        self.settings = Settings.load(self.root)
        self.store = Store(self.settings.database)

    def job(self, name: str = "a", file: str = "ok.hwf", **fields: Any) -> dict[str, Any]:
        """Beschreibung eines Jobs und zugleich seine Datei im Job-Ordner."""
        data = {"name": name, "project": "test", "steps": [{"file": file}], "retryDelayMinutes": 0} | fields
        (self.job_folder / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        return data

    def jobs(self) -> list[Job]:
        return parse_jobs(
            {p.name: p.read_text(encoding="utf-8") for p in self.job_folder.glob("*.json")}, self.settings
        )

    def statuses(self) -> dict[str, str]:
        """Status je Lauf in der Reihenfolge der Läufe, Schlüssel "job#1"."""
        result: dict[str, str] = {}
        for run in self.store.runs()[::-1]:
            number = sum(k.split("#")[0] == run["job"] for k in result) + 1
            result[f"{run['job']}#{number}"] = run["status"]
        return result

    def wait(self, run_id: str, *statuses: str, seconds: float = 20) -> dict[str, Any]:
        """Wartet auf einen Status (Standard: Lauf beendet)."""
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            run = self.store.run(run_id)
            assert run
            if run["status"] in (statuses or FINAL):
                return run
            time.sleep(0.05)
        raise AssertionError(f"{run_id} blieb auf {run['status']}")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.delenv("HOP_CONFIG_FOLDER", raising=False)
    # Leerzeichen und Umlaut im Pfad: kommt auf echten Servern vor
    return Env(tmp_path / "Hopper Prüfung")
