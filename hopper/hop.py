"""Alles, was Hopper über Apache Hop weiß: Projekte, Dateien und der Aufruf von hop-run."""

from __future__ import annotations

import getpass
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from .errors import UserError
from .files import read_json
from .settings import Settings, expand_env

WINDOWS = os.name == "nt"
LOG_LEVELS = ("Nothing", "Error", "Minimal", "Basic", "Detailed", "Debug", "Rowlevel")
# Diese Zeichen würden die Kommandozeile von hop-run.bat (cmd.exe) verändern.
FORBIDDEN = re.compile(r'["%^&|<>!\r\n]')
UTF8_OPTIONS = (
    "-Dfile.encoding=UTF-8 -Dstdout.encoding=UTF-8 -Dstderr.encoding=UTF-8 "
    "-Dsun.stdout.encoding=UTF-8 -Dsun.stderr.encoding=UTF-8"
)


class HopError(UserError):
    """Der Job ist falsch beschrieben (z. B. Projekt unbekannt)."""


class HopUnavailable(HopError):
    """Der Job kann richtig sein, aber der Ordner ist gerade nicht lesbar (z. B. Netzlaufwerk weg)."""


def forbidden_text(text: str, what: str) -> str | None:
    if FORBIDDEN.search(text):
        return f'{what} enthält ein nicht erlaubtes Zeichen (" % ^ & | < > ! oder Zeilenumbruch).'
    return None


@dataclass(frozen=True)
class Project:
    name: str
    home: Path


@dataclass(frozen=True)
class Environment:
    name: str
    project: str  # leer = keinem zugeordnet
    purpose: str


@dataclass(frozen=True)
class HopConfig:
    # Schlüssel ist der Name in Kleinbuchstaben: das alte Tool hat Groß- und Kleinschreibung nicht unterschieden
    path: Path
    projects: dict[str, Project]
    environments: dict[str, Environment]
    default_project: str = ""
    default_environment: str = ""

    @classmethod
    def load(cls, settings: Settings) -> HopConfig:
        """Liest die hop-config.json, die auch Hop GUI und hop-run nutzen."""
        path = settings.hop_config_folder / "hop-config.json"
        try:
            section = read_json(path).get("projectsConfig") or {}
        except FileNotFoundError:
            raise HopUnavailable(
                f"Hop-Konfiguration nicht gefunden: {path} (Einstellung hop.home bzw. hop.configFolder prüfen)"
            ) from None
        except (OSError, ValueError) as e:
            raise HopUnavailable(f"Hop-Konfiguration nicht lesbar: {path} ({e})") from e
        return cls(
            path,
            {
                p["projectName"].lower(): Project(
                    p["projectName"], _expand_hop_path(p.get("projectHome") or "", settings)
                )
                for p in section.get("projectConfigurations") or []
                if p and p.get("projectName")
            },
            {
                e["name"].lower(): Environment(e["name"], e.get("projectName") or "", e.get("purpose") or "")
                for e in section.get("lifecycleEnvironments") or []
                if e and e.get("name")
            },
            section.get("defaultProject") or "",
            section.get("defaultEnvironment") or "",
        )

    def project(self, name: str) -> Project:
        if not name:
            raise HopError("Projekt fehlt: Bitte im Job ein Hop-Projekt wählen.")
        if name.lower() not in self.projects:
            raise HopError(f"Projekt '{name}' ist in Hop nicht registriert (hop-conf --project-create oder Hop GUI).")
        return self.projects[name.lower()]

    def check_environment(self, project: str, environment: str) -> None:
        self.project(project)
        if not environment:
            return
        if environment.lower() not in self.environments:
            raise HopError(f"Environment '{environment}' ist in Hop nicht angelegt.")
        owner = self.environments[environment.lower()].project
        if owner and owner.lower() != project.lower():
            raise HopError(f"Environment '{environment}' gehört zu Projekt '{owner}', nicht zu '{project}'.")

    def resolve_file(self, relative: str, project: str) -> Path:
        """Voller Pfad einer Hop-Datei. Sie muss im Projektordner liegen und existieren."""
        if not relative.strip():
            raise HopError("Hop-Datei fehlt.")
        if not relative.lower().endswith((".hwf", ".hpl")):
            raise HopError(f"Hop-Datei '{relative}' muss auf .hwf (Workflow) oder .hpl (Pipeline) enden.")
        if PureWindowsPath(relative).anchor or relative.startswith("/"):
            raise HopError(f"Hop-Datei '{relative}' bitte relativ zum Projektordner angeben.")
        parts = re.split(r"[\\/]+", relative)
        if ".." in parts:
            raise HopError(f"Hop-Datei '{relative}' liegt außerhalb des Projektordners.")
        if error := forbidden_text(relative, "Dateiname"):
            raise HopError(error)
        home = self.project(project).home
        full = home.joinpath(*parts)
        if not full.is_file():
            if problem := folder_problem(home):
                raise HopUnavailable(f"Projektordner {problem}")
            raise HopError(f"Hop-Datei '{relative}' gibt es im Projektordner {home} nicht.")
        return full


def account() -> str:
    """Konto, unter dem dieser Prozess läuft. Beim Dienst ist das nicht der angemeldete Benutzer."""
    domain = os.environ.get("USERDOMAIN") if WINDOWS else ""
    return f"{domain}\\{getpass.getuser()}" if domain else getpass.getuser()


def folder_problem(path: Path) -> str:
    """Warum ein Ordner nicht lesbar ist, leer = alles gut. Beginnt mit dem Pfad."""
    if unknown := re.search(r"\$\{([^}]+)\}|%([^%]+)%", str(path)):
        name = unknown[1] or unknown[2]
        return (
            f"{path}: Die Variable '{name}' ist für das Konto {account()} unbekannt. Bitte als Systemvariable setzen."
        )
    try:
        os.scandir(path).close()
        return ""
    except PermissionError:
        return f"{path}: kein Lesezugriff für das Konto {account()}."
    except OSError as e:
        drive = path.drive
        if WINDOWS and re.fullmatch(r"[A-Za-z]:", drive) and not Path(f"{drive}\\").exists():
            return (
                f"{path}: Das Laufwerk {drive} gibt es für das Konto {account()} nicht. Netzlaufwerke gelten nur in"
                " der eigenen Anmeldung. Bitte in config/settings.json unter driveMappings eintragen."
            )
        if isinstance(e, FileNotFoundError):
            return f"{path} gibt es nicht."
        return f"{path} ist nicht lesbar: {e.strerror or e}"


def _expand_hop_path(path: str, settings: Settings) -> Path:
    """Hop schreibt Variablen als ${NAME}, Windows als %NAME%. Relative Pfade gelten ab dem Hop-Ordner."""

    def value(m: re.Match[str]) -> str:
        if m[1] == "HOP_CONFIG_FOLDER":
            return str(settings.hop_config_folder)
        return os.environ.get(m[1], m[0])

    expanded = expand_env(re.sub(r"\$\{([A-Za-z0-9_.]+)\}", value, path))
    return Path(os.path.normpath(settings.hop_home / expanded))


def step_project(job: dict[str, Any], step: dict[str, Any]) -> tuple[str, str]:
    """Projekt und Environment eines Schritts. Ein eigenes Projekt bringt sein eigenes Environment mit."""
    if step["project"]:
        return step["project"], step["environment"]
    return job["project"], step["environment"] or job["environment"]


def step_parameters(job: dict[str, Any], step: dict[str, Any], start: dict[str, Any]) -> dict[str, str]:
    """Reihenfolge: Job, Schritt, Start. Der spätere Wert gewinnt."""
    merged = job["parameters"] | step["parameters"] | start
    return {k: "" if v is None else str(v) for k, v in merged.items()}


@dataclass(frozen=True)
class Command:
    args: list[str] | str
    env: dict[str, str]
    cwd: Path
    display: str

    def start(self) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            self.args,
            env=os.environ | self.env,
            cwd=self.cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0,
        )


def hop_run_command(settings: Settings, job: dict[str, Any], step: dict[str, Any], start: dict[str, Any]) -> Command:
    project, environment = step_project(job, step)
    file = HopConfig.load(settings).resolve_file(step["file"], project)
    args = [f"--project={project}"]
    if environment:
        args.append(f"--environment={environment}")
    args.append(f"--file={file}")
    # Ohne Run-Config nimmt Hop die im Projekt als Standard markierte
    if step["runConfig"]:
        args.append(f"--runconfig={step['runConfig']}")
    args.append(f"--level={job['logLevel'] or 'Basic'}")
    args += [f"--parameters={k}={v}" for k, v in step_parameters(job, step, start).items()]
    return hop_command(settings, "hop-run", args)


def hop_command(settings: Settings, tool: str, args: list[str]) -> Command:
    """Aufruf eines Hop-Werkzeugs (hop-run, hop-conf)."""
    for arg in args:
        if error := forbidden_text(arg, "Argument"):
            raise HopError(f"{error} ({arg})")

    hop = settings["hop"]
    program = settings.hop_home / f"{tool}.{'bat' if WINDOWS else 'sh'}"
    if tool == "hop-run" and hop["runCommand"]:
        program = Path(hop["runCommand"])
    if not program.is_file():
        raise HopError(f"{tool} nicht gefunden: {program} (Einstellung hop.home prüfen)")
    env = {
        "HOP_OPTIONS": f"{hop['javaOptions']} {UTF8_OPTIONS}".strip(),
        "HOP_WINDOWS_SHELL_ENCODING": "65001",
        "HOP_CONFIG_FOLDER": str(settings.hop_config_folder),
        # Hop schreibt sonst in seinen eigenen Ordner, und dort darf das Dienstkonto meist nicht schreiben
        "HOP_AUDIT_FOLDER": os.environ.get("HOP_AUDIT_FOLDER") or str(settings.data / "hop-audit"),
    }
    if hop["javaHome"]:
        env["HOP_JAVA_HOME"] = hop["javaHome"]
    if WINDOWS:
        # Eine .bat läuft nur über cmd.exe. Die äußeren Anführungszeichen entfernt cmd wegen /s wieder.
        quoted = " ".join(f'"{a}"' for a in args)
        line: list[str] | str = f'"{os.environ["COMSPEC"]}" /d /s /c ""{program}" {quoted}"'
    else:
        line = [str(program), *args]
        # Java liest die Kommandozeile im Zeichensatz der Locale
        env |= {"LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}
    return Command(line, env, program.parent, f"{program.stem} {' '.join(args)}")
