"""Der Job-Ordner: lesen, Änderungen festhalten, Jobs anlegen, ändern und löschen."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .clock import now_ms
from .errors import NotFoundError, UserError
from .files import to_json, write_text
from .jobs import Job, normalize_job, parse_jobs
from .settings import Settings
from .store import Store

LOCK_SECONDS = 20


@dataclass
class JobFolder:
    """Ist der Ordner nicht erreichbar, gilt der zuletzt gelesene Stand aus der Datenbank.

    Leser-Thread und Weboberfläche teilen sich ein Objekt, darum läuft alles unter einer Sperre.
    """

    settings: Settings
    store: Store
    readonly: bool = False  # für die Kommandozeile: nichts protokollieren, das macht der Server
    problem: str = ""  # leer = Ordner ist erreichbar
    revision: int = 0  # zählt mit jeder Änderung einer Datei hoch
    _files: dict[str, str] | None = None
    _stamps: dict[str, tuple[int, int]] = field(default_factory=dict)
    _reported_problem: bool = False
    _reported_errors: dict[str, list[str]] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def read(self) -> list[Job]:
        with self._lock:
            files = self._known_files()
            try:
                self.problem = self._refresh(files)
            except OSError as e:
                self.problem = f"Job-Ordner {self.settings.jobs_folder} ist nicht erreichbar: {e.strerror or e}"
            jobs = parse_jobs(files, self.settings)
            if not self.readonly:
                self._report(jobs)
            return jobs

    def _known_files(self) -> dict[str, str]:
        if self._files is None:
            self._files = self.store.job_files()
        return self._files

    def _refresh(self, files: dict[str, str]) -> str:
        """Liest geänderte Dateien nach. Rückgabe: Fehlertext, falls einzelne Dateien nicht lesbar sind."""
        first_time = not files
        # is_dir() würde einen Zugriffsfehler verschlucken, iterdir() meldet ihn
        found = {p.name: p for p in self.settings.jobs_folder.iterdir() if p.suffix.lower() == ".json"}
        changes: dict[str, str | None] = {}
        problem = ""
        for name, path in found.items():
            try:
                stamp = _stamp(path)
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
                changes[name] = content
        for name in files.keys() - found.keys():
            changes[name] = None
        if changes:
            self._apply(changes, user="", announce=not first_time)
        return problem

    def _apply(self, changes: dict[str, str | None], user: str, announce: bool) -> None:
        """Neuer Stand von Dateien (None = gelöscht) in Speicher, Datenbank und Verlauf."""
        files = self._known_files()
        for name, content in changes.items():
            if content is None:
                files.pop(name, None)
                self._stamps.pop(name, None)
            else:
                files[name] = content
        self.revision += 1
        if self.readonly:
            return
        now = now_ms()
        with self.store.transaction():
            for name, content in changes.items():
                self.store.add_job_version(name, content, now, user)
                if announce:
                    kind = "job-datei-entfernt" if content is None else "job-datei-geaendert"
                    self.store.add_event(now, kind, target=name, text="außerhalb der Weboberfläche")
            self.store.save_job_files(files, now)

    def _report(self, jobs: list[Job]) -> None:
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

    # --- Ändern über die Weboberfläche ---

    def save(self, new: dict[str, Any], user: str, original: str = "") -> Job:
        """Legt einen Job an oder ersetzt den Job original. Gespeichert wird nur, was die Prüfung besteht."""
        with self._locked():
            jobs = self.read()
            old = _find(jobs, original) if original else None
            try:
                data = normalize_job(new, "")
            except (ValueError, TypeError, AttributeError) as e:
                raise UserError(f"Job-Beschreibung ungültig: {e}") from e
            name = data["name"]
            file = f"{name}.json"
            taken = [
                j for j in jobs if j is not old and (j.name.lower() == name.lower() or j.file.lower() == file.lower())
            ]
            if taken:
                raise UserError(f"Ein Job '{name}' existiert bereits.")
            files = dict(self._known_files())
            kept: dict[str, Any] = {}
            if old:
                # Felder, die Hopper nicht kennt, bleiben in der Datei stehen
                kept = {k: v for k, v in _parse(files.pop(old.file)).items() if k not in data}
            content = to_json(data | kept)
            saved = _find(parse_jobs(files | {file: content}, self.settings), name)
            if saved.errors:
                raise UserError("\n".join(saved.errors))
            if old and old.name != name and (users := [j.name for j in jobs if old.name in j["after"]]):
                raise UserError(f"Umbenennen nicht möglich: {', '.join(users)} hängt von '{old.name}' ab.")
            self._write(file, content)
            changes: dict[str, str | None] = {file: content}
            if old and old.file != file:
                if old.file.lower() != file.lower():  # sonst ist es unter Windows dieselbe Datei
                    self._delete(old.file)
                changes[old.file] = None
            self._apply(changes, user, announce=False)
            return saved

    def set_enabled(self, name: str, enabled: bool, user: str) -> None:
        with self._locked():
            job = _find(self.read(), name)
            raw = _parse(self._known_files()[job.file])
            if not raw:
                raise UserError(f"Die Job-Datei {job.file} ist nicht lesbar und muss erst korrigiert werden.")
            content = to_json(raw | {"enabled": enabled})
            self._write(job.file, content)
            self._apply({job.file: content}, user, announce=False)

    def remove(self, name: str, user: str) -> None:
        with self._locked():
            jobs = self.read()
            job = next((j for j in jobs if j.name.lower() == name.lower()), None)
            if not job:
                raise UserError(f"Job '{name}' nicht gefunden.")
            if users := [j.name for j in jobs if job.name in j["after"]]:
                raise UserError(f"Löschen nicht möglich: {', '.join(users)} hängt von '{job.name}' ab.")
            self._delete(job.file)
            self._apply({job.file: None}, user, announce=False)

    def _locked(self) -> _TimedLock:
        return _TimedLock(self._lock)

    def _write(self, file: str, content: str) -> None:
        path = self.settings.jobs_folder / file
        try:
            write_text(path, content)
            self._stamps[file] = _stamp(path)
        except OSError as e:
            raise UserError(f"{path} lässt sich nicht speichern: {e.strerror or e}") from e

    def _delete(self, file: str) -> None:
        path: Path = self.settings.jobs_folder / file
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            raise UserError(f"{path} lässt sich nicht löschen: {e.strerror or e}") from e


class _TimedLock:
    """Hängt der Leser an einem toten Netzlaufwerk, soll die Weboberfläche nicht ewig warten."""

    def __init__(self, lock: threading.RLock) -> None:
        self._lock = lock

    def __enter__(self) -> None:
        if not self._lock.acquire(timeout=LOCK_SECONDS):
            raise UserError("Der Job-Ordner antwortet nicht. Bitte später noch einmal versuchen.")

    def __exit__(self, *_: object) -> None:
        self._lock.release()


def _find(jobs: list[Job], name: str) -> Job:
    for job in jobs:
        if job.name.lower() == name.lower():
            return job
    raise NotFoundError(f"Job '{name}' nicht gefunden.")


def _stamp(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_mtime_ns, info.st_size


def _parse(content: str) -> dict[str, Any]:
    try:
        raw = json.loads(content)
    except ValueError:
        return {}  # kaputte Datei: der neue Stand ersetzt sie ganz
    return raw if isinstance(raw, dict) else {}
