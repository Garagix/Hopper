"""Jobs: eine JSON-Datei je Job, gleiches Format wie im alten Tool."""

from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import hop
from .clock import zone
from .connections import Connections
from .schedule import (
    HHMM,
    ScheduleError,
    Timer,
    check_schedule,
    int_list,
    job_timer,
    normalize_schedule,
    parse_start_at,
    schedule_defaults,
)
from .settings import Settings
from .settings_edit import is_mail_address
from .vault import Vault

# Groß- und Kleinschreibung zählt nirgends: das alte Tool (PowerShell, Windows) hat sie auch nicht unterschieden.
JOB_NAME = re.compile(r"[a-z0-9][a-z0-9_\-]{0,63}", re.IGNORECASE)
LOCK_GROUP = re.compile(r"[a-z0-9][a-z0-9_\-]{0,39}")
PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")
STEP_PARAMETER = re.compile(r"[A-Za-z_@][A-Za-z0-9_.\-]*")  # @ nur für Prozedur-Parameter
STEP_TYPES = ("hop", "http", "sql")
HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
EXPECT_STATUS = re.compile(r"\s*\d{3}(\s*-\s*\d{3})?(\s*,\s*\d{3}(\s*-\s*\d{3})?)*\s*")
HEADER = re.compile(r"[A-Za-z0-9\-]+")
PROCEDURE = re.compile(r"[A-Za-z_\[][A-Za-z0-9_$#\[\].]{0,200}")
COUNTERS = ("retries", "retryDelayMinutes", "timeoutMinutes", "warnAfterMinutes", "maxRunMinutes", "maxWaitMinutes")


def job_defaults() -> dict[str, Any]:
    return {
        "name": "", "description": "", "enabled": True, "owner": "",
        # Auslöser
        "cron": "", "schedule": schedule_defaults(), "cronStartAt": "", "after": [], "webhook": False,
        # Was läuft
        "project": "", "environment": "", "logLevel": "Basic", "steps": [], "parameters": {},
        # Wiederholung und Grenzen (0 = Standard aus den Einstellungen bzw. aus)
        "retries": 0, "retryDelayMinutes": 5, "timeoutMinutes": 0, "warnAfterMinutes": 0,
        "maxRunMinutes": 0, "maxWaitMinutes": 0, "unusualAlarm": True, "allowParallel": False, "lockGroups": [],
        # Meldungen
        "alarm": ["teams", "email"], "alarmTeamsChannel": "", "alarmEmailTo": [], "alarmOnSuccess": False,
        "deadline": "", "deadlineDays": [1, 2, 3, 4, 5],
    }  # fmt: skip


STEP_DEFAULTS: dict[str, dict[str, Any]] = {
    "hop": {"file": "", "runConfig": "", "project": "", "environment": ""},
    "http": {"method": "GET", "url": "", "headers": {}, "body": "", "connection": "", "expectStatus": "200-299"},
    "sql": {"connection": "", "procedure": ""},
}


@dataclass
class Job:
    file: str
    data: dict[str, Any]
    errors: list[str] = field(default_factory=list)  # Job läuft nicht, bis sie behoben sind
    warnings: list[str] = field(default_factory=list)  # Job läuft trotzdem
    timer: Timer | None = None

    @property
    def name(self) -> str:
        return self.data["name"]

    @property
    def enabled(self) -> bool:
        return self.data["enabled"]

    def __getitem__(self, key: str) -> Any:
        return self.data[key]


def _texts(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [t for t in (str(v).strip() for v in items if v is not None) if t]


def _with_defaults(defaults: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    """null in der Datei bedeutet wie im alten Tool: nichts angegeben."""
    return defaults | {k: v for k, v in raw.items() if v is not None}


def _parameters(value: Any) -> dict[str, Any]:
    if value and not isinstance(value, dict):
        raise ValueError("parameters muss aus NAME: WERT bestehen.")
    return value or {}


def normalize_step(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = {"file": raw}
    kind = str(raw.get("type") or "hop").lower()
    step = _with_defaults({"name": "", "parameters": {}, "onError": "stop"} | STEP_DEFAULTS.get(kind, {}), raw)
    step["type"] = kind
    step["parameters"] = _parameters(step["parameters"])
    step["onError"] = str(step["onError"] or "stop").lower()
    if not isinstance(step.get("headers", {}), dict):
        raise ValueError("headers muss aus Name: Wert bestehen.")
    if "method" in step:
        step["method"] = str(step["method"]).upper()
    return step


def normalize_job(raw: dict[str, Any], file: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Die Datei muss ein JSON-Objekt enthalten.")
    # Datei-Auslöser gibt es in Hopper nicht mehr. Unbekannte Felder werden wie bisher überlesen.
    job = {k: v for k, v in _with_defaults(job_defaults(), raw).items() if k in job_defaults()}
    job["name"] = str(job["name"]) or Path(file).stem
    job["parameters"] = _parameters(job["parameters"])
    job["after"] = _texts(job["after"])
    job["alarm"] = _texts(job["alarm"])
    job["alarmEmailTo"] = _texts(job["alarmEmailTo"])
    job["lockGroups"] = list(dict.fromkeys(g.lower() for g in _texts(job["lockGroups"])))
    job["steps"] = [
        normalize_step(s) for s in (job["steps"] if isinstance(job["steps"], list) else [job["steps"]]) if s
    ]
    job["schedule"] = normalize_schedule(job["schedule"])
    job["cron"] = str(job["cron"]).strip()
    job["cronStartAt"] = str(job["cronStartAt"]).strip().replace(" ", "T")
    job["deadline"] = str(job["deadline"]).strip()
    job["deadlineDays"] = int_list(job["deadlineDays"], 1, 7)
    for key in ("enabled", "unusualAlarm", "allowParallel", "alarmOnSuccess", "webhook"):
        job[key] = bool(job[key])
    for key in COUNTERS:
        if re.fullmatch(r"[0-9]+", str(job[key])):
            job[key] = int(str(job[key]))
    return job


def step_label(step: dict[str, Any]) -> str:
    """Kurzer Text für Log und Laufansicht."""
    if step["name"]:
        return step["name"]
    match step["type"]:
        case "http":
            return f"API {step['method']} {step['url']}"
        case "sql":
            return f"DB {step['connection']}: {step['procedure']}"
        case _:
            return f"{step['project']}: {step['file']}" if step.get("project") else step.get("file", "")


# --- Prüfung ----------------------------------------------------------------------------------


def _check_call(step: dict[str, Any], connections: dict[str, str] | None) -> list[str]:
    """API- und DB-Schritte. connections: Name und Art, None = gerade nicht lesbar."""
    errors = []
    name, api = step["connection"], step["type"] == "http"
    if api:
        if step["method"] not in HTTP_METHODS:
            errors.append(f"Methode '{step['method']}' unbekannt ({', '.join(HTTP_METHODS)}).")
        if not re.match(r"https?://|\$\{", str(step["url"])):
            errors.append("Die URL muss mit http:// oder https:// beginnen.")
        if step["expectStatus"] and not EXPECT_STATUS.fullmatch(str(step["expectStatus"])):
            errors.append("Erwarteter Status z. B. 200-299 oder 200,202.")
        errors += [f"Header-Name '{h}' ist ungültig." for h in step["headers"] if not HEADER.fullmatch(h)]
    else:
        if not name:
            errors.append("Datenbank-Verbindung fehlt.")
        if not PROCEDURE.fullmatch(str(step["procedure"])):
            errors.append("Prozedurname ungültig (z. B. dbo.usp_Tagesladung oder DWH.PKG_LADEN.TAGESLADUNG).")
    if name and connections is not None:
        if name not in connections:
            errors.append(f"Verbindung '{name}' gibt es nicht (Administration > Verbindungen).")
        elif not connections[name]:
            errors.append(f"Verbindung '{name}' ist nicht lesbar. Bitte unter Administration neu erfassen.")
        elif (connections[name] == "http") != api:
            errors.append(f"Verbindung '{name}' ist keine {'API' if api else 'Datenbank'}-Verbindung.")
    return errors


def _check_step(
    step: dict[str, Any],
    label: str,
    job: dict[str, Any],
    config: hop.HopConfig | None,
    connections: dict[str, str] | None,
    found: Job,
) -> None:
    errors = found.errors
    if step["type"] not in STEP_TYPES:
        errors.append(f"{label}: Typ '{step['type']}' unbekannt (hop, http, sql).")
        return
    if step["onError"] not in ("stop", "continue", "ignore"):
        errors.append(f"{label}: onError '{step['onError']}' unbekannt (stop, continue, ignore).")
    for key in step["parameters"]:
        if not STEP_PARAMETER.fullmatch(key):
            errors.append(f"{label}: Parametername '{key}' ist ungültig.")
    if step["type"] != "hop":
        errors += [f"{label}: {e}" for e in _check_call(step, connections)]
        return
    for key, value in step["parameters"].items():
        if error := hop.forbidden_text(f"{key}={value}", f"{label}, Parameter {key}"):
            errors.append(error)
    if error := hop.forbidden_text(step["runConfig"], f"{label}, Run-Configuration"):
        errors.append(error)
    if config is None:
        return
    project, environment = hop.step_project(job, step)
    try:
        config.check_environment(project, environment)
        config.resolve_file(step["file"], project)
    except hop.HopUnavailable as e:
        found.warnings.append(f"{label}: {e}")
    except hop.HopError as e:
        errors.append(f"{label}: {e}")


def _in_cycle(name: str, after: dict[str, list[str]]) -> bool:
    seen: set[str] = set()
    todo = list(after[name])
    while todo:
        current = todo.pop()
        if current == name:
            return True
        if current not in seen:
            seen.add(current)
            todo += after.get(current, [])
    return False


def check_jobs(jobs: list[Job], settings: Settings, tz: ZoneInfo) -> None:
    """Füllt errors, warnings und timer aller Jobs."""
    config, config_problem = None, ""
    try:
        config = hop.HopConfig.load(settings)
    except hop.HopUnavailable as e:
        config_problem = str(e)
    teams_channels: list[str] | None = None
    connections: dict[str, str] | None = None
    with contextlib.suppress(OSError, ValueError):  # secrets.json gerade nicht lesbar: dann ohne diese Prüfungen
        teams_channels = Vault(settings.root).teams_channels()
        if any(s["type"] in ("http", "sql") for j in jobs if not j.errors for s in j["steps"]):
            connections = Connections(Vault(settings.root)).kinds()
    by_name: dict[str, Job] = {}
    for job in jobs:
        by_name.setdefault(job.name.lower(), job)
    for job in jobs:
        # Schreibweise des Vorgängers angleichen, damit danach überall einfach verglichen werden kann
        job.data["after"] = [by_name[a.lower()].name if a.lower() in by_name else a for a in job["after"]]
    after = {j.name: j["after"] for j in by_name.values()}

    for job in jobs:
        if job.errors:  # Datei nicht lesbar
            continue
        errors, d = job.errors, job.data
        if not JOB_NAME.fullmatch(job.name):
            errors.append("Name: nur Buchstaben ohne Umlaute, Ziffern, _ und -, höchstens 64 Zeichen.")
        if by_name[job.name.lower()] is not job:
            errors.append(f"Der Name '{job.name}' ist doppelt vergeben ({by_name[job.name.lower()].file}).")
        if d["cronStartAt"] and not parse_start_at(d["cronStartAt"], tz):
            errors.append(
                f"Zeitplan gilt ab: '{d['cronStartAt']}' ist kein gültiger Zeitpunkt (z. B. 2026-10-21T00:00)."
            )
        if schedule_errors := check_schedule(d["schedule"], d["cronStartAt"]):
            errors += schedule_errors
        else:
            try:
                job.timer = job_timer(d, tz)
            except ScheduleError as e:
                errors.append(str(e))
        if str(d["logLevel"]).lower() not in [level.lower() for level in hop.LOG_LEVELS]:
            errors.append(f"Log-Level '{d['logLevel']}' unbekannt ({', '.join(hop.LOG_LEVELS)}).")
        if not d["steps"]:
            errors.append("Mindestens ein Schritt ist nötig.")
        for number, step in enumerate(d["steps"], 1):
            _check_step(step, f"Schritt {number}", d, config, connections, job)
        for key, value in d["parameters"].items():
            if not PARAMETER.fullmatch(key):
                errors.append(f"Parametername '{key}' ist ungültig.")
            if error := hop.forbidden_text(f"{key}={value}", f"Parameter {key}"):
                errors.append(error)
        for group in d["lockGroups"]:
            if not LOCK_GROUP.fullmatch(group):
                errors.append(f"Sperrgruppe '{group}': nur Kleinbuchstaben, Ziffern, _ und - (höchstens 40 Zeichen).")
        for key in COUNTERS:
            if not isinstance(d[key], int):
                errors.append(f"{key} muss eine ganze Zahl ≥ 0 sein.")
        if isinstance(d["retries"], int) and d["retries"] > 10:
            errors.append("retries: höchstens 10.")
        if d["deadline"]:
            if not HHMM.fullmatch(d["deadline"]):
                errors.append(f"Frist '{d['deadline']}': bitte als HH:mm angeben, z. B. 06:30.")
            if not d["deadlineDays"]:
                errors.append("Frist: mindestens einen Wochentag wählen.")
        for name in d["after"]:
            if name == job.name:
                errors.append("Ein Job kann nicht nach sich selbst starten.")
            elif name not in after:
                errors.append(f"Vorgänger '{name}' existiert nicht.")
        if job.name not in d["after"] and _in_cycle(job.name, after | {job.name: d["after"]}):
            errors.append("Die Abhängigkeiten (after) bilden einen Kreis.")
        for channel in d["alarm"]:
            if channel not in ("teams", "email"):
                errors.append(f"Alarmkanal '{channel}' unbekannt (teams, email).")
        for address in d["alarmEmailTo"]:
            if not is_mail_address(address):
                errors.append(f"E-Mail-Adresse '{address}' ist ungültig.")
        if (channel := d["alarmTeamsChannel"]) and teams_channels is not None and channel not in teams_channels:
            job.warnings.append(f"Teams-Kanal '{channel}' ist nicht eingerichtet. Meldungen dorthin kommen nicht an.")
        if config_problem:
            job.warnings.append(config_problem)


def parse_jobs(files: dict[str, str], settings: Settings) -> list[Job]:
    """Aus Dateiname -> Inhalt werden geprüfte Jobs."""
    jobs = []
    for file, content in sorted(files.items()):
        try:
            raw = json.loads(content)
            job = Job(file, normalize_job(raw, file))
            if (raw.get("fileTrigger") or {}).get("path"):
                job.warnings.append(
                    "Datei-Auslöser gibt es in Hopper nicht: Der Job startet nicht von selbst bei neuen Dateien."
                )
            jobs.append(job)
        except (ValueError, TypeError, AttributeError) as e:
            data = job_defaults() | {"name": Path(file).stem, "enabled": False}
            jobs.append(Job(file, data, errors=[f"Datei nicht lesbar: {e}"]))
    check_jobs(jobs, settings, zone(settings["timeZone"]))
    return jobs
