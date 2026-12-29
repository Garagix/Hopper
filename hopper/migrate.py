"""Umzug vom alten Tool (Hop-Orchestrator): Einstellungen übernehmen, Jobs in kleinen Gruppen umziehen.

Beide Tools laufen eine Zeit lang nebeneinander. Ein Job ist dabei immer nur an einer Stelle aktiv: Beim Umzug
wird er zuerst im alten Tool pausiert und dann in Hopper angelegt, auf dem Rückweg umgekehrt.

Folgejobs und Sperrgruppen wirken nur innerhalb eines Tools. Jobs, die darüber verbunden sind, ziehen gemeinsam um.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .clock import MINUTE, now_ms
from .errors import UserError
from .files import read_json, to_json, write_text
from .jobs import Job, parse_jobs
from .settings import Settings, settings_path
from .store import Store

MARK = "[umgezogen nach Hopper]"
SAFETY = 3 * MINUTE  # so kurz vor einem Start zieht kein Job um, sonst fällt der Termin aus
CONFIG_FILES = ("users.json", "secrets.json")


@dataclass
class Group:
    jobs: list[Job]
    reasons: list[str]  # warum die Jobs zusammengehören


class Migration:
    def __init__(self, settings: Settings, old_root: Path) -> None:
        self.settings = settings
        if not settings_path(old_root).exists():
            raise UserError(f"In {old_root} liegt kein altes Tool: config/settings.json fehlt.")
        self.old = Settings.load(old_root)
        if self.old.root == settings.root or self.old.jobs_folder.resolve() == settings.jobs_folder.resolve():
            raise UserError(
                "Altes Tool und Hopper brauchen getrennte Ordner, auch für die Jobs (jobsFolder)."
                " Sonst startet jeder Job doppelt."
            )

    # --- Einstellungen ---

    def copy_settings(self, port: int) -> list[str]:
        """Übernimmt Einstellungen, Benutzer, Passwörter und Verbindungen. Ergebnis: was zu beachten ist."""
        target = self.settings.root / "config"
        for name in ("settings.json", *CONFIG_FILES):
            if (target / name).exists():
                raise UserError(f"{target / name} gibt es schon. Vorhandene Dateien überschreibt der Umzug nicht.")
        if port == int(self.old["server"]["port"]):
            raise UserError(f"Port {port} nutzt das alte Tool. Bitte einen anderen wählen.")
        values = read_json(settings_path(self.old.root))
        hints = []
        server = values.get("server", {})
        if server.get("protocol") == "https":
            hints.append("HTTPS ist zunächst aus. Bitte mit 'hopper https' einrichten.")
        for key in ("certificateSubject", "certificateThumbprint", "certificateStoreLocation"):
            server.pop(key, None)
        values["server"] = server | {"port": port, "protocol": "http", "httpRedirectPort": 0}
        values["baseUrl"] = f"http://{socket.getfqdn().lower()}:{port}"
        # Eigene Ordner: Gemeinsam genutzte Jobs würden doppelt starten
        values.pop("jobsFolder", None)
        values.pop("dataFolder", None)
        if values.get("summary", {}).get("enabled"):
            values["summary"]["enabled"] = False
            hints.append("Die Morgen-Zusammenfassung ist aus, bis alle Jobs umgezogen sind. Sonst kommt sie doppelt.")
        if values.get("auth", {}).get("mode") == "ad":
            hints.append("Hopper kennt nur lokale Benutzer. Bitte anlegen: hopper benutzer <Name> --rolle admin")
        hints.append(
            f"Beide Tools zusammen starten bis zu {2 * int(self.old['maxParallelRuns'])} Läufe gleichzeitig."
            " Reicht der Arbeitsspeicher nicht, maxParallelRuns in beiden senken."
        )
        for name in CONFIG_FILES:
            if (source := self.old.root / "config" / name).exists():
                write_text(target / name, source.read_text(encoding="utf-8-sig"))
        write_text(target / "settings.json", to_json(values))
        self.settings = Settings.load(self.settings.root)
        self.settings.jobs_folder.mkdir(exist_ok=True)
        return hints

    # --- Überblick ---

    def old_jobs(self) -> list[Job]:
        return parse_jobs(_files(self.old.jobs_folder), self.old)

    def new_jobs(self) -> list[Job]:
        return parse_jobs(_files(self.settings.jobs_folder), self.settings)

    def groups(self) -> list[Group]:
        """Noch nicht umgezogene Jobs, kleine Gruppen zuerst."""
        return sorted(connected([j for j in self.old_jobs() if not is_moved(j)]), key=lambda g: len(g.jobs))

    def active_twice(self) -> list[str]:
        new = {j.name.lower() for j in self.new_jobs() if j.enabled}
        return [j.name for j in self.old_jobs() if j.enabled and j.name.lower() in new]

    # --- Umziehen ---

    def check_move(self, names: Iterable[str]) -> tuple[list[Job], list[str]]:
        """Prüft alles, bevor sich etwas ändert. Ergebnis: Jobs und Hinweise."""
        old = self.old_jobs()
        jobs = _pick([j for j in old if not is_moved(j)], names)
        self._check_complete(old, jobs, moving_back=False)
        _check_free(self.old_busy(), jobs, "im alten Tool")
        _check_time(jobs)
        files = _files(self.settings.jobs_folder)
        for job in jobs:
            if any(name.lower() == job.file.lower() for name in files):
                raise UserError(f"In Hopper gibt es schon eine Datei {job.file}.")
        # Mit den Einstellungen von Hopper prüfen: Projekte, Verbindungen, Kanäle
        moving = {j.file: _read(self.old.jobs_folder / j.file) for j in jobs}
        planned = [j for j in parse_jobs(files | moving, self.settings) if j.file in moving]
        if errors := [f"{j.name}: {text}" for j in planned for text in j.errors]:
            raise UserError("Diese Jobs würden in Hopper nicht laufen:\n  " + "\n  ".join(errors))
        hints = [f"{j.name}: {text}" for j in planned for text in j.warnings]
        hints += [f"{j.name}: Aufrufer des Webhooks brauchen die neue Adresse." for j in jobs if j["webhook"]]
        return jobs, hints

    def move(self, jobs: list[Job]) -> None:
        store = Store(self.settings.database)
        try:
            tokens = self._old_tokens()
            for job in jobs:
                source, target = self.old.jobs_folder / job.file, self.settings.jobs_folder / job.file
                content = _read(source)
                paused = json.loads(content)
                paused["enabled"] = False
                paused["description"] = f"{MARK} {paused.get('description') or ''}".strip()
                write_text(source, to_json(paused))  # zuerst pausieren, damit der Job nie an zwei Stellen aktiv ist
                try:
                    write_text(target, content)
                except OSError:
                    write_text(source, content)
                    raise
                if token := tokens.get(job.name.lower()):
                    store.db.execute(
                        "INSERT OR REPLACE INTO webhook_token VALUES (?, ?, ?)",
                        (job.name, token["hash"].lower(), int(token["createdAt"])),
                    )
                store.add_event(now_ms(), "job-umgezogen", job=job.name, text=f"Aus {self.old.root}")
        finally:
            store.close()

    # --- Zurück ---

    def check_back(self, names: Iterable[str]) -> list[Job]:
        new = self.new_jobs()
        jobs = _pick(new, names)
        moved = {j.name.lower() for j in self.old_jobs() if is_moved(j)}
        if foreign := [j.name for j in jobs if j.name.lower() not in moved]:
            raise UserError(f"Nicht aus dem alten Tool umgezogen: {', '.join(foreign)}")
        self._check_complete(new, jobs, moving_back=True)
        store = Store(self.settings.database)
        try:
            busy = {r["job"].lower() for r in [*store.active(), *store.queued()]}
        finally:
            store.close()
        _check_free(busy, jobs, "in Hopper")
        _check_time(jobs)
        return jobs

    def move_back(self, jobs: list[Job]) -> None:
        """Änderungen, die inzwischen in Hopper gemacht wurden, kommen mit."""
        old_files = {j.name.lower(): j.file for j in self.old_jobs()}
        store = Store(self.settings.database)
        try:
            for job in jobs:
                source = self.settings.jobs_folder / job.file
                content = _read(source)
                source.unlink()
                try:
                    write_text(self.old.jobs_folder / old_files[job.name.lower()], content)
                except OSError:
                    write_text(source, content)
                    raise
                store.add_event(now_ms(), "job-zurueckgezogen", job=job.name, text=f"Nach {self.old.root}")
        finally:
            store.close()

    # --- Prüfungen ---

    def _check_complete(self, everyone: list[Job], jobs: list[Job], moving_back: bool) -> None:
        chosen = {j.name for j in jobs}
        remaining = [j for j in everyone if moving_back or not is_moved(j)]
        for group in connected(remaining):
            names = {j.name for j in group.jobs}
            if chosen & names and (missing := sorted(names - chosen)):
                raise UserError(
                    f"Diese Jobs gehören dazu und müssen mit umziehen: {', '.join(missing)}"
                    f" ({'; '.join(group.reasons)})."
                )

    def old_busy(self) -> set[str]:
        """Jobs, die im alten Tool gerade laufen oder warten. Eine Lauf-ID ist JJJJMMTT-HHMMSS-Job-xxxx."""
        found = [f.stem for part in ("active", "queue") for f in (self.old.data / part).glob("*.json")]
        return {run_id[16:-5].lower() for run_id in found}

    def _old_tokens(self) -> dict[str, dict[str, Any]]:
        """Schlüssel der Webhooks liegen nur als Hash vor. So müssen Aufrufer nur die Adresse ändern."""
        path = self.old.data / "state" / "webhooks.json"
        return {k.lower(): v for k, v in read_json(path).items()} if path.exists() else {}


def is_moved(job: Job) -> bool:
    return not job.enabled and str(job["description"]).startswith(MARK)


def connected(jobs: list[Job]) -> list[Group]:
    """Teilt die Jobs so auf, dass Folgejobs und Sperrgruppen immer zusammenbleiben."""
    groups = [Group([j], []) for j in jobs]
    links: dict[str, set[str]] = {}
    known = {j.name for j in jobs}
    for job in jobs:
        for before in job["after"]:
            if before in known:
                links[f"{job.name} startet nach {before}"] = {job.name, before}
        for lock in job["lockGroups"]:
            links.setdefault(f"Sperrgruppe {lock}", set()).add(job.name)
    for reason, names in links.items():
        if len(names) < 2:
            continue
        touched = [g for g in groups if names & {j.name for j in g.jobs}]
        groups = [g for g in groups if g not in touched]
        groups.append(Group([j for g in touched for j in g.jobs], [r for g in touched for r in g.reasons] + [reason]))
    return groups


def _files(folder: Path) -> dict[str, str]:
    if not folder.exists():
        return {}
    return {p.name: _read(p) for p in sorted(folder.iterdir()) if p.suffix.lower() == ".json"}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _pick(jobs: list[Job], names: Iterable[str]) -> list[Job]:
    by_name = {j.name.lower(): j for j in jobs}
    if unknown := [n for n in names if n.lower() not in by_name]:
        raise UserError(f"Nicht gefunden oder schon umgezogen: {', '.join(unknown)}")
    return list({n.lower(): by_name[n.lower()] for n in names}.values())


def _check_free(busy: set[str], jobs: list[Job], where: str) -> None:
    if running := [j.name for j in jobs if j.name.lower() in busy]:
        raise UserError(f"Läuft oder wartet gerade {where}: {', '.join(running)}. Bitte danach noch einmal versuchen.")


def _check_time(jobs: list[Job]) -> None:
    now = now_ms()
    for job in jobs:
        if job.enabled and job.timer and (following := job.timer.next_after(now)) and following[0] < now + SAFETY:
            raise UserError(f"{job.name} startet in weniger als 3 Minuten. Bitte danach noch einmal versuchen.")
