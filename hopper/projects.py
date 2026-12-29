"""Hop-Projekte für die Weboberfläche: Dateien ansehen, anlegen und ändern über hop-conf, git pull."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from . import proc
from .errors import UserError
from .hop import WINDOWS, HopConfig, Project, folder_problem, forbidden_text, hop_command
from .jobs import Job
from .settings import Settings

PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}")
CONF_SECONDS = 120
GIT_SECONDS = 180


def files(settings: Settings, project: str) -> list[str]:
    """Workflows und Pipelines im Projektordner, relativ mit /."""
    home = HopConfig.load(settings).project(project).home
    if problem := folder_problem(home):
        raise UserError(f"Projektordner {problem}")
    found = []
    for folder, folders, names in os.walk(home):
        if ".git" in folders:
            folders.remove(".git")
        found += [
            (Path(folder) / n).relative_to(home).as_posix() for n in names if n.lower().endswith((".hwf", ".hpl"))
        ]
    return sorted(found, key=str.lower)


def file_info(settings: Settings, project: str, relative: str) -> dict[str, Any]:
    """Art, Name und Parameter einer Hop-Datei."""
    path = HopConfig.load(settings).resolve_file(relative, project)
    try:
        root = ElementTree.parse(path).getroot()
    except ElementTree.ParseError as e:
        raise UserError(f"Hop-Datei '{relative}' ist kein gültiges XML: {e}") from e
    # Workflows haben <name> und <parameters> oben, Pipelines teils unter <info>
    parameters = root.findall("parameters/parameter") or root.findall("info/parameters/parameter")
    return {
        "file": relative,
        "type": "workflow" if relative.lower().endswith(".hwf") else "pipeline",
        "name": root.findtext("name") or root.findtext("info/name") or "",
        "parameters": [
            {
                "name": p.findtext("name") or "",
                "default": p.findtext("default_value") or "",
                "description": p.findtext("description") or "",
            }
            for p in parameters
        ],
    }


def _hop_conf(settings: Settings, args: list[str]) -> dict[str, Any]:
    """Hop schreibt seine hop-config.json selbst, damit es die einzige Quelle bleibt."""
    command = hop_command(settings, "hop-conf", args)
    process = command.start()
    try:
        output = process.communicate(timeout=CONF_SECONDS)[0].decode(errors="replace")
    except subprocess.TimeoutExpired:
        proc.kill_tree(process.pid)
        raise UserError("hop-conf hat nach 2 Minuten nicht geantwortet.") from None
    lines = [t for t in output.splitlines() if t and not t.startswith("Picked up JAVA_TOOL_OPTIONS")]
    text = "\n".join(lines).strip()
    if process.returncode:
        raise UserError(f"hop-conf ist fehlgeschlagen (Exit-Code {process.returncode}):\n{text}")
    return {"ok": True, "exitCode": 0, "output": text, "command": command.display}


def save(settings: Settings, name: str, home: str, *, create: bool) -> dict[str, Any]:
    if not PROJECT_NAME.fullmatch(name):
        raise UserError("Projektname: Buchstaben, Ziffern, _ . und -, höchstens 64 Zeichen.")
    if not Path(home).is_absolute():
        raise UserError("Projektordner bitte als vollständigen Pfad angeben, z. B. D:\\hop-projekte\\dwh.")
    if error := forbidden_text(home, "Projektordner"):
        raise UserError(error)
    if not Path(home).is_dir():
        raise UserError(f"Ordner nicht gefunden: {home}")
    exists = name.lower() in HopConfig.load(settings).projects
    if create and exists:
        raise UserError(f"Projekt '{name}' gibt es in Hop schon.")
    if not create and not exists:
        raise UserError(f"Projekt '{name}' ist in Hop nicht registriert.")
    action = "--project-create" if create else "--project-modify"
    output = _hop_conf(settings, [action, f"--project={name}", f"--project-home={home}"])["output"]
    project = HopConfig.load(settings).projects.get(name.lower())
    if not project:
        raise UserError(f"hop-conf meldete Erfolg, aber das Projekt fehlt in der hop-config.json:\n{output}")
    return {"project": project_json(project), "output": output}


def used_projects(job: Job) -> set[str]:
    """Namen in Kleinbuchstaben."""
    return {p.lower() for p in (job["project"], *(s.get("project") for s in job["steps"])) if p}


def project_json(project: Project) -> dict[str, str]:
    return {"name": project.name, "home": str(project.home)}


def remove(settings: Settings, name: str, jobs: list[Job]) -> dict[str, Any]:
    """Nimmt das Projekt aus der hop-config.json. Die Dateien bleiben."""
    if name.lower() == "default":
        raise UserError(f"Das Projekt '{name}' braucht Hop selbst.")
    project = HopConfig.load(settings).project(name)
    if users := [j.name for j in jobs if project.name.lower() in used_projects(j)]:
        raise UserError(f"Projekt wird noch von diesen Jobs genutzt: {', '.join(users)}")
    return _hop_conf(settings, ["--project-delete", f"--project={project.name}"])


def git_pull(settings: Settings, project: str) -> dict[str, Any]:
    home = HopConfig.load(settings).project(project).home
    if not (home / ".git").exists():
        raise UserError(f"Der Projektordner {home} ist kein Git-Repository.")
    git = shutil.which("git")
    if not git:
        raise UserError("git ist auf dem Server nicht installiert.")
    try:
        result = subprocess.run(
            [git, "-C", str(home), "pull", "--ff-only"],
            env=os.environ | {"GIT_TERMINAL_PROMPT": "0"},  # nie auf eine Passwort-Eingabe warten
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0,
        )
    except subprocess.TimeoutExpired:
        raise UserError("git pull hat nach 3 Minuten nicht geantwortet.") from None
    return {"ok": result.returncode == 0, "output": result.stdout.strip()}
