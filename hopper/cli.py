"""Kommandozeile: hopper <Befehl>.

Exit-Codes wie bei hop-cli: 0 erfolgreich, 1 fehlgeschlagen, 2 Aufruf oder Konfiguration falsch,
3 abgebrochen, 4 übersprungen oder verloren, 5 Server läuft nicht (oder läuft schon), 124 Zeitlimit.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__, runs
from .clock import duration_text, now_ms, to_local, zone
from .job_folder import JobFolder
from .jobs import Job
from .logs import decode
from .server import AlreadyRunning, Server, server_running
from .settings import Settings
from .store import FINAL, Store
from .users import Users

EXIT_USAGE = 2
EXIT_BLOCKED = 5
STATUS_EXIT = {"success": 0, "failed": 1, "aborted": 3, "skipped": 4, "lost": 4}
STATUS_TEXT = {
    "queued": "wartet",
    "starting": "startet",
    "running": "läuft",
    "retrying": "wartet auf Wiederholung",
    "success": "erfolgreich",
    "failed": "fehlgeschlagen",
    "aborted": "abgebrochen",
    "lost": "verloren",
    "skipped": "übersprungen",
}
ROLE_NAMES = {"leser": "viewer", "bediener": "operator", "admin": "admin"}


class CliError(Exception):
    def __init__(self, text: str, code: int = EXIT_USAGE) -> None:
        super().__init__(text)
        self.code = code


class Cli:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.settings = Settings.load(args.root)
        self.tz = zone(self.settings["timeZone"])

    def store(self) -> Store:
        return Store(self.settings.database)

    def clock(self, ms: int) -> str:
        return f"{to_local(ms, self.tz):%d.%m.%Y %H:%M}" if ms else "-"

    def jobs(self, store: Store) -> list[Job]:
        folder = JobFolder(self.settings, store, readonly=True)
        jobs = folder.read()
        if folder.problem:
            print(f"Warnung: {folder.problem} Es gilt der zuletzt gelesene Stand.", file=sys.stderr)
        return jobs

    def find_job(self, store: Store, name: str) -> Job:
        for job in self.jobs(store):
            if job.name.lower() == name.lower():
                return job
        raise CliError(f"Job '{name}' gibt es nicht.")

    def find_run(self, store: Store, target: str) -> dict[str, Any]:
        """Lauf-ID oder Jobname (dann der letzte Lauf)."""
        found = store.runs("id = ? OR job = ? COLLATE NOCASE", [target, target], limit=1)
        if not found:
            raise CliError(f"Kein Lauf zu '{target}' gefunden.")
        return found[0]

    # --- Befehle ---

    def server(self) -> int:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        if not Users(self.settings.root).all():
            print(
                "Hinweis: Es gibt noch keinen Benutzer. Anlegen: hopper benutzer <Name> --rolle admin", file=sys.stderr
            )
        server = Server(self.settings)
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):  # SIGBREAK: Strg+Pause und Dienst-Stopp unter Windows
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), lambda *_: server.stopping.set())
        server.run()
        return 0

    def user(self) -> int:
        password = getpass.getpass("Passwort: ")
        if password != getpass.getpass("Passwort wiederholen: "):
            raise CliError("Die Passwörter sind verschieden.")
        name = self.args.name
        role = ROLE_NAMES[self.args.rolle]
        Users(self.settings.root).save(name, name=self.args.anzeigename, role=role, password=password)
        print(f"Benutzer {name} gespeichert ({self.args.rolle}).")
        return 0

    def jobs_list(self) -> int:
        jobs = self.jobs(self.store())
        for job in jobs:
            following = job.timer.next_after(now_ms())[:1] if job.timer and job.enabled and not job.errors else []
            state = "fehlerhaft" if job.errors else ("aktiv" if job.enabled else "pausiert")
            start = (
                self.clock(following[0]) if following else (f"nach {', '.join(job['after'])}" if job["after"] else "-")
            )
            print(f"{job.name:<40} {state:<11} {start}")
            for text in job.errors:
                print(f"    Fehler: {text}")
            for text in job.warnings:
                print(f"    Warnung: {text}")
        return 1 if any(j.errors for j in jobs) else 0

    def next(self) -> int:
        store = self.store()
        jobs = [self.find_job(store, self.args.job)] if self.args.job else self.jobs(store)
        for job in jobs:
            if job.timer:
                times = job.timer.next_after(now_ms(), self.args.anzahl)
                print(f"{job.name:<40} {', '.join(self.clock(t) for t in times) or 'kein weiterer Termin'}")
        return 0

    def start(self) -> int:
        parameters = {}
        for item in self.args.parameter:
            key, equals, value = item.partition("=")
            if not equals:
                raise CliError(f"Parameter bitte als NAME=WERT angeben, nicht '{item}'.")
            parameters[key] = value
        store = self.store()
        job = self.find_job(store, self.args.job)
        if not server_running(self.settings.data):
            raise CliError("Der Hopper-Server läuft nicht. Bitte zuerst 'hopper server' starten.", EXIT_BLOCKED)
        run_id = runs.enqueue(store, self.settings, job, "cli", getpass.getuser(), parameters=parameters)
        print(run_id)
        return self._follow(store, run_id) if self.args.warten else 0

    def _follow(self, store: Store, run_id: str) -> int:
        """Zeigt das Log fortlaufend und endet mit dem Lauf."""
        path = runs.log_path(self.settings, run_id)
        offset, shown = 0, ""
        while True:
            run = store.run(run_id)
            if not run:
                raise CliError("Lauf wurde gelöscht.")
            if run["wait_reason"] and run["wait_reason"] != shown:
                shown = run["wait_reason"]
                print(shown)
            if path.exists():
                with path.open("rb") as f:
                    f.seek(offset)
                    data = f.read()
                if run["status"] not in FINAL:
                    data = data[: data.rfind(b"\n") + 1]  # nur ganze Zeilen
                offset += len(data)
                print(decode(data), end="", flush=True)
            if run["status"] in FINAL:
                print(f"{STATUS_TEXT[run['status']]}. {run['message']}".strip())
                return 124 if run["exit_code"] == 124 else STATUS_EXIT[run["status"]]
            time.sleep(1)

    def runs_list(self) -> int:
        store = self.store()
        where, args = ("job = ? COLLATE NOCASE", [self.args.job]) if self.args.job else ("1", [])
        for run in store.runs(where, args, limit=self.args.anzahl):
            end = run["ended_at"] or now_ms()
            took = duration_text(end - run["started_at"]) if run["started_at"] else "-"
            text = run["message"] or run["wait_reason"]
            print(f"{self.clock(run['queued_at'])}  {STATUS_TEXT[run['status']]:<24} {took:>12}  {run['id']}  {text}")
        return 0

    def log(self) -> int:
        store = self.store()
        run = self.find_run(store, self.args.lauf)
        if self.args.folgen:
            return self._follow(store, run["id"])
        path = runs.log_path(self.settings, run["id"])
        if not path.exists():
            raise CliError("Zu diesem Lauf gibt es kein Log.")
        print(decode(path.read_bytes()), end="")
        return 0

    def stop(self) -> int:
        store = self.store()
        runs.stop(store, self.find_run(store, self.args.lauf)["id"], getpass.getuser())
        print("Abbruch angefordert.")
        return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hopper", description="Orchestrierung für Apache Hop")
    parser.add_argument("--version", action="version", version=f"hopper {__version__}")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("HOPPER_ROOT", ".")),
        help="Ordner mit config, jobs und data (Standard: HOPPER_ROOT oder der aktuelle Ordner)",
    )
    commands = parser.add_subparsers(dest="befehl", required=True, metavar="Befehl")

    commands.add_parser("server", help="Planer und Weboberfläche starten (läuft bis Strg+C)").set_defaults(
        call=Cli.server
    )
    p = commands.add_parser("benutzer", help="Benutzer anlegen oder ändern, fragt nach dem Passwort")
    p.add_argument("name")
    p.add_argument("--rolle", choices=ROLE_NAMES, default="leser")
    p.add_argument("--anzeigename", default="")
    p.set_defaults(call=Cli.user)
    commands.add_parser("jobs", help="Jobs mit nächstem Start und Fehlern").set_defaults(call=Cli.jobs_list)
    p = commands.add_parser("naechste", help="nächste Startzeiten")
    p.add_argument("job", nargs="?")
    p.add_argument("-n", "--anzahl", type=int, default=5)
    p.set_defaults(call=Cli.next)
    p = commands.add_parser("start", help="Job in die Warteschlange stellen")
    p.add_argument("job")
    p.add_argument("parameter", nargs="*", metavar="NAME=WERT")
    p.add_argument("-w", "--warten", action="store_true", help="Log zeigen und auf das Ergebnis warten")
    p.set_defaults(call=Cli.start)
    p = commands.add_parser("laeufe", help="letzte Läufe")
    p.add_argument("job", nargs="?")
    p.add_argument("-n", "--anzahl", type=int, default=20)
    p.set_defaults(call=Cli.runs_list)
    p = commands.add_parser("log", help="Log eines Laufs")
    p.add_argument("lauf", help="Lauf-ID oder Jobname (dann der letzte Lauf)")
    p.add_argument("-f", "--folgen", action="store_true", help="fortlaufend anzeigen")
    p.set_defaults(call=Cli.log)
    p = commands.add_parser("stopp", help="Lauf abbrechen")
    p.add_argument("lauf", help="Lauf-ID oder Jobname (dann der letzte Lauf)")
    p.set_defaults(call=Cli.stop)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    try:
        return args.call(Cli(args))
    except CliError as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return e.code
    except AlreadyRunning as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return EXIT_BLOCKED
    except (ValueError, OSError, RuntimeError, LookupError, sqlite3.Error) as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        return 130
