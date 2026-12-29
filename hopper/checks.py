"""Selbstprüfung für die Administration: Laufen Jobs auch, wenn niemand angemeldet ist?

Alles wird aus Sicht des laufenden Servers geprüft, also mit seinem Konto und seinen Umgebungsvariablen.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from . import service
from .hop import WINDOWS, HopConfig, HopError, account, folder_problem
from .jobs import Job
from .projects import used_projects
from .settings import Settings

MIN_FREE_GB = 5


def system_check(
    settings: Settings, jobs: list[Job], folder_error: str, drive_errors: list[str]
) -> list[dict[str, Any]]:
    """Liste von {title, status, detail}, status ist ok, warn, error oder info."""
    items: list[dict[str, Any]] = []

    def add(title: str, status: str, detail: str) -> None:
        items.append({"title": title, "status": status, "detail": detail})

    add("Läuft ohne Anmeldung", *_session())
    if found := service.query(os.environ.get(service.ENV_NAME, "")):
        if found["automatic"]:
            add("Startet mit dem Server", "ok", "Starttyp Automatisch")
        else:
            add("Startet mit dem Server", "error", "Nein. Bitte den Starttyp des Dienstes auf „Automatisch“ stellen.")
        add("Dienstkonto", *_service_account(found["account"]))

    tool = settings.hop_home / f"hop-run.{'bat' if WINDOWS else 'sh'}"
    if tool.is_file():
        add("Hop-Ordner", "ok", str(tool))
    else:
        add("Hop-Ordner", "error", f"{tool} gibt es für das Konto {account()} nicht (Einstellung hop.home prüfen).")
    if java := _java(settings):
        add("Java", "ok", java)
    else:
        add("Java", "error", f"Für das Konto {account()} ist kein Java zu finden (hop.javaHome, JAVA_HOME, PATH).")

    try:
        config = HopConfig.load(settings)
    except HopError as e:
        add("Hop-Konfiguration", "error", str(e))
    else:
        add("Hop-Konfiguration", "ok", str(config.path))
        used = set().union(*(used_projects(j) for j in jobs if j.enabled))
        for key in sorted(used & config.projects.keys()):
            project = config.projects[key]
            problem = folder_problem(project.home)
            add(f"Projekt {project.name}", "error" if problem else "ok", problem or str(project.home))

    for text in drive_errors:
        add("Laufwerke", "error", text)
    add("Job-Ordner", "error" if folder_error else "ok", folder_error or str(settings.jobs_folder))

    free = shutil.disk_usage(settings.data).free / 1024**3
    add("Speicherplatz", "ok" if free > MIN_FREE_GB else "warn", f"{free:.0f} GB frei auf {settings.data}")

    notify = settings["notify"]
    channels = [label for key, label in (("teams", "Teams"), ("email", "E-Mail")) if notify[key]["enabled"]]
    if channels:
        add("Meldungen", "ok", ", ".join(channels))
    else:
        add("Meldungen", "warn", "Weder Teams noch E-Mail sind eingeschaltet. Ein Fehler in der Nacht fällt nicht auf.")
    if settings["server"]["protocol"] != "https":
        add("HTTPS", "warn", "Aus: Passwörter gehen unverschlüsselt durchs Netz.")
    return items


def _session() -> tuple[str, str]:
    if not WINDOWS:
        return "info", "Kein Windows: Prüfung der Sitzung entfällt."
    import ctypes

    session = ctypes.c_ulong()
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))  # type: ignore[attr-defined]
    if session.value == 0:  # Dienste laufen in Sitzung 0
        return "ok", f"Hopper läuft als Dienst unter {account()}."
    return "error", (
        f"Hopper läuft in der Anmeldung von {account()} und endet beim Abmelden. Als Dienst einrichten: hopper dienst einrichten"
    )


def _service_account(name: str) -> tuple[str, str]:
    if name.endswith("$"):
        return "ok", f"{name}, Windows wechselt das Passwort selbst."
    if name.upper().startswith(("NT ", "LOCALSYSTEM")):
        return "warn", (
            f"{name} meldet sich im Netz als dieser Rechner an. Für Freigaben und Datenbanken mit Windows-Anmeldung"
            " ist ein eigenes Dienstkonto nötig."
        )
    return "info", f"{name}. Bei einem persönlichen Konto endet der Dienst, sobald sich dessen Passwort ändert."


def _java(settings: Settings) -> str:
    program = "java.exe" if WINDOWS else "java"
    for home in (settings["hop"]["javaHome"], os.environ.get("HOP_JAVA_HOME"), os.environ.get("JAVA_HOME")):
        if home and (path := Path(home) / "bin" / program).is_file():
            return str(path)
    return shutil.which("java") or ""
