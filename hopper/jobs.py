"""Jobs: eine JSON-Datei je Job, gleiches Format wie im alten Tool."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import hop
from .clock import now_ms, zone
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
from .store import Store

# Groß- und Kleinschreibung zählt nirgends: das alte Tool (PowerShell, Windows) hat sie auch nicht unterschieden.
JOB_NAME = re.compile(r"[a-z0-9][a-z0-9_\-]{0,63}", re.IGNORECASE)
LOCK_GROUP = re.compile(r"[a-z0-9][a-z0-9_\-]{0,39}")
PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")
STEP_PARAMETER = re.compile(r"[A-Za-z_@][A-Za-z0-9_.\-]*")  # @ nur für Prozedur-Parameter
STEP_TYPES = ("hop", "http", "sql")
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


def normalize_step(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        raw = {"file": raw}
    kind = str(raw.get("type") or "hop").lower()
    step = _with_defaults({"name": "", "parameters": {}, "onError": "stop"} | STEP_DEFAULTS.get(kind, {}), raw)
    step["type"] = kind
    step["onError"] = str(step["onError"] or "stop").lower()
    if "method" in step:
        step["method"] = str(step["method"]).upper()
    return step


def normalize_job(raw: dict[str, Any], file: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Die Datei muss ein JSON-Objekt enthalten.")
    # Datei-Auslöser gibt es in Hopper nicht mehr. Unbekannte Felder werden wie bisher überlesen.
    job = {k: v for k, v in _with_defaults(job_defaults(), raw).items() if k in job_defaults()}
    job["name"] = str(job["name"]) or Path(file).stem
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


def _check_step(
    step: dict[str, Any], label: str, job: dict[str, Any], config: hop.HopConfig | None, found: Job
) -> None:
    errors = found.errors
    if step["type"] not in STEP_TYPES:
        errors.append(f"{label}: Typ '{step['type']}' unbekannt (hop, http, sql).")
        return
    if step["type"] != "hop":
        errors.append(f"{label}: Schritte vom Typ '{step['type']}' kann Hopper noch nicht ausführen.")
        return
    if step["onError"] not in ("stop", "continue", "ignore"):
        errors.append(f"{label}: onError '{step['onError']}' unbekannt (stop, continue, ignore).")
    for key, value in step["parameters"].items():
        if not STEP_PARAMETER.fullmatch(key):
            errors.append(f"{label}: Parametername '{key}' ist ungültig.")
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
            _check_step(step, f"Schritt {number}", d, config, job)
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


# --- Ordner lesen -----------------------------------------------------------------------------


@dataclass
class JobFolder:
    """Liest den Job-Ordner. Ist er nicht erreichbar, gilt der zuletzt gelesene Stand aus der Datenbank."""

    settings: Settings
    store: Store
    problem: str = ""  # leer = Ordner ist erreichbar
    _files: dict[str, str] | None = None
    _stamps: dict[str, tuple[int, int]] = field(default_factory=dict)
    _reported_problem: bool = False
    _reported_errors: dict[str, list[str]] = field(default_factory=dict)

    def read(self) -> list[Job]:
        if self._files is None:
            self._files = self.store.job_files()
        try:
            problem = self._refresh(self._files)
        except OSError as e:
            problem = f"Job-Ordner {self.settings.jobs_folder} ist nicht erreichbar: {e.strerror or e}"
        self.problem = problem
        return parse_jobs(self._files, self.settings)

    def report(self, jobs: list[Job]) -> None:
        """Schreibt nur Änderungen ins Protokoll: Ordner weg oder wieder da, Job ungültig oder wieder gültig."""
        if bool(self.problem) != self._reported_problem:
            self._reported_problem = bool(self.problem)
            if self.problem:
                text = f"{self.problem} Es gilt der zuletzt gelesene Stand."
                self.store.add_event(now_ms(), "jobordner-weg", text=text)
            else:
                self.store.add_event(now_ms(), "jobordner-da", text="Job-Ordner ist wieder lesbar.")
        current = {j.name: j.errors for j in jobs if j.errors}
        for name, errors in current.items():
            if self._reported_errors.get(name) != errors:
                self.store.add_event(now_ms(), "job-ungueltig", job=name, text=" ".join(errors))
        for name in self._reported_errors.keys() - current.keys():
            self.store.add_event(now_ms(), "job-gueltig", job=name)
        self._reported_errors = current

    def _refresh(self, files: dict[str, str]) -> str:
        """Liest geänderte Dateien nach. Rückgabe: Fehlertext, falls einzelne Dateien nicht lesbar sind."""
        # is_dir() würde einen Zugriffsfehler verschlucken, iterdir() meldet ihn
        found = {p.name: p for p in self.settings.jobs_folder.iterdir() if p.suffix.lower() == ".json"}
        changed = False
        problem = ""
        for name, path in found.items():
            try:
                info = path.stat()
                stamp = (info.st_mtime_ns, info.st_size)
                if self._stamps.get(name) == stamp:
                    continue
                content = path.read_text(encoding="utf-8-sig", errors="replace")
            except FileNotFoundError:
                continue  # gerade gelöscht oder umbenannt, beim nächsten Lesen klar
            except OSError as e:
                # eine gesperrte Datei darf die anderen nicht aufhalten
                problem = f"Job-Datei {name} ist nicht lesbar: {e.strerror or e}"
                continue
            self._stamps[name] = stamp
            if files.get(name) != content:
                files[name] = content
                changed = True
        for name in files.keys() - found.keys():
            del files[name]
            self._stamps.pop(name, None)
            changed = True
        if changed:
            self.store.save_job_files(files, now_ms())
        return problem
