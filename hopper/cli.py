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
from typing import TYPE_CHECKING, Any

from . import __version__, archive, https, runs, service
from .clock import duration_text, now_ms, to_local, zone
from .job_folder import JobFolder
from .jobs import Job
from .logs import decode
from .migrate import Group, Migration
from .server import AlreadyRunning, Server, server_running, single_instance
from .settings import Settings
from .store import FINAL, Store
from .users import Users

if TYPE_CHECKING:
    from cryptography import x509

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

    # --- Archiv ---

    def archive_now(self) -> int:
        target = archive.create_now(self.settings, self.args.ordner)
        print(f"Datenbank archiviert: {target} ({target.stat().st_size / 1e6:.1f} MB)")
        return 0

    def archive_restore(self) -> int:
        with single_instance(self.settings.data):  # der Server darf nicht laufen
            print(f"Die Datenbank wird ersetzt durch {self.args.datei}. Neuere Läufe sind danach nicht mehr zu sehen.")
            if not self.args.ja and input("Jetzt ersetzen? [j/N] ").strip().lower() not in ("j", "ja"):
                print("Nichts geändert.")
                return 0
            replaced = archive.restore(self.settings, self.args.datei)
        print("Fertig." + (f" Die bisherige Datenbank liegt in {replaced}." if replaced else ""))
        return 0

    # --- Umzug vom alten Tool ---

    def migrate(self) -> int:
        migration = Migration(self.settings, self.args.ordner)
        if self.args.einstellungen:
            for hint in migration.copy_settings(self.args.port):
                print(f"Hinweis: {hint}")
            print(
                "Einstellungen, Benutzer, Passwörter und Verbindungen sind übernommen. Das alte Tool ist unverändert."
            )
            return 0
        if self.args.zurueck:
            jobs = migration.check_back(self.args.job)
            question, action = "Zurück ins alte Tool", migration.move_back
        elif self.args.job:
            jobs, hints = migration.check_move(self.args.job)
            for hint in hints:
                print(f"Hinweis: {hint}")
            question, action = "Umziehen nach Hopper", migration.move
        else:
            return self._show_migration(migration)
        if not jobs:
            raise CliError("Bitte mindestens einen Job nennen.")
        print(f"{question}: {', '.join(j.name for j in jobs)}")
        if not self.args.ja and input("Jetzt umziehen? [j/N] ").strip().lower() not in ("j", "ja"):
            print("Nichts geändert.")
            return 0
        action(jobs)
        print("Fertig. Beide Tools lesen die Änderung in den nächsten 30 Sekunden ein.")
        return 0

    def _show_migration(self, migration: Migration) -> int:
        groups = migration.groups()
        moved = len(migration.old_jobs()) - sum(len(g.jobs) for g in groups)
        print(f"{moved} Jobs umgezogen, {sum(len(g.jobs) for g in groups)} noch im alten Tool.")
        for number, group in enumerate(groups, 1):
            self._show_group(number, group)
        if twice := migration.active_twice():
            print(f"\nACHTUNG, an beiden Stellen aktiv: {', '.join(twice)}. Bitte im alten Tool pausieren.")
            return 1
        return 0

    def _show_group(self, number: int, group: Group) -> None:
        print(f"\nGruppe {number}" + (f": {'; '.join(group.reasons)}" if group.reasons else ""))
        for job in group.jobs:
            following = job.timer.next_after(now_ms())[:1] if job.timer and job.enabled and not job.errors else []
            state = "fehlerhaft" if job.errors else ("aktiv" if job.enabled else "pausiert")
            print(f"  {job.name:<40} {state:<11} {self.clock(following[0]) if following else '-'}")

    # --- HTTPS ---

    def https_request(self) -> int:
        path = https.create_request(self.settings, self.args.servername)
        print(f"Antrag: {path}")
        print("Bitte bei der Zertifizierungsstelle der IT einreichen, Vorlage „Webserver“.")
        print("Danach: hopper https zertifikat <Datei von der IT>")
        return 0

    def https_import(self) -> int:
        path = self.args.datei
        password = getpass.getpass("Passwort der Datei: ") if https.is_pfx(path) else ""
        return self._https_on(https.import_file(self.settings, path, password))

    def https_self_signed(self) -> int:
        self._https_on(https.self_signed(self.settings, self.args.servername))
        print(f"Browser warnen, bis {https.Files.of(self.settings).certificate} auf den Arbeitsplätzen verteilt ist.")
        return 0

    def _https_on(self, certificate: x509.Certificate) -> int:
        names = https.names_of(certificate)
        server = self.settings["server"]
        on = server["protocol"] == "https"
        port = self.args.port or (int(server["port"]) if on else 8443)
        redirect = self.args.umleiten
        if redirect is None:
            redirect = int(server["httpRedirectPort"] if on else server["port"])
        url = https.switch_on(self.settings, self.args.adresse or names[0], port, redirect)
        print(f"Zertifikat für {', '.join(names)}, gültig bis {certificate.not_valid_after_utc:%d.%m.%Y}.")
        print(f"Adresse nach dem Neustart von Hopper: {url}")
        return 0

    def https_off(self) -> int:
        port = int(self.settings["server"]["httpRedirectPort"]) or 8080
        print(f"HTTPS ist aus. Adresse nach dem Neustart von Hopper: {https.switch_off(self.settings, port)}")
        return 0

    def https_status(self) -> int:
        status, text = https.check(self.settings)
        print(text)
        return 0 if status == "ok" else 1

    # --- Windows-Dienst ---

    def service_install(self) -> int:
        account = service.normal_account(self.args.konto)
        password = getpass.getpass(f"Passwort von {account}: ") if service.needs_password(account) else ""
        for hint in service.install(self.settings, self.args.name, account, password):
            print(f"Hinweis: {hint}", file=sys.stderr)
        print(f"Dienst {self.args.name} ist eingerichtet. Starten: Start-Service {self.args.name}")
        return 0

    def service_switch(self) -> int:
        running = service.switch(self.settings, self.args.name)
        print(f"Dienst {self.args.name} nutzt jetzt diese Version und {'läuft' if running else 'ist gestoppt'}.")
        return 0

    def service_remove(self) -> int:
        service.remove(self.settings, self.args.name)
        print(f"Dienst {self.args.name} ist entfernt. Jobs, Einstellungen und Läufe sind noch da.")
        return 0

    def service_status(self) -> int:
        found = service.query(self.args.name)
        if not found:
            raise CliError(f"Den Dienst '{self.args.name}' gibt es nicht. Einrichten: hopper dienst einrichten")
        print(f"Dienst:    {self.args.name}, {'läuft' if found['running'] else 'läuft nicht'}")
        print(f"Starttyp:  {'automatisch' if found['automatic'] else 'nicht automatisch'}")
        print(f"Konto:     {found['account']}")
        print(f"Aufruf:    {found['command']}")
        return 0 if found["running"] else EXIT_BLOCKED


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

    p = commands.add_parser("umzug", help="Jobs vom alten Tool übernehmen, ohne Jobnamen: Überblick")
    p.add_argument("ordner", type=Path, help="Ordner des alten Tools")
    p.add_argument("job", nargs="*", help="diese Jobs umziehen")
    p.add_argument("--zurueck", action="store_true", help="diese Jobs zurück ins alte Tool")
    p.add_argument("--ja", action="store_true", help="nicht nachfragen")
    p.add_argument("--einstellungen", action="store_true", help="Einstellungen, Benutzer und Verbindungen übernehmen")
    p.add_argument("--port", type=int, default=8081, help="Port von Hopper, solange beide laufen (Standard: 8081)")
    p.set_defaults(call=Cli.migrate)
    p = commands.add_parser("archiv", help="Datenbank sofort archivieren oder aus dem Archiv zurückholen")
    actions = p.add_subparsers(dest="aktion", required=True, metavar="Aktion")
    p = actions.add_parser("jetzt", help="sofort eine Kopie anlegen, auch im laufenden Betrieb")
    p.add_argument("--ordner", type=Path, help="anderer Ordner als in den Einstellungen")
    p.set_defaults(call=Cli.archive_now)
    p = actions.add_parser("zurueckholen", help="Datenbank durch eine Kopie ersetzen, bei gestopptem Hopper")
    p.add_argument("datei", type=Path)
    p.add_argument("--ja", action="store_true", help="nicht nachfragen")
    p.set_defaults(call=Cli.archive_restore)
    p = commands.add_parser("https", help="HTTPS einrichten, wirkt nach einem Neustart von Hopper")
    actions = p.add_subparsers(dest="aktion", required=True, metavar="Aktion")
    p = actions.add_parser("antrag", help="Zertifikat bei der IT beantragen, der Schlüssel bleibt hier")
    p.add_argument("servername", nargs="+", help="Namen des Servers, z. B. hop01.firma.local hop01")
    p.set_defaults(call=Cli.https_request)
    imported = actions.add_parser("zertifikat", help="Zertifikat der IT einspielen und HTTPS einschalten")
    imported.add_argument("datei", type=Path, help=".pfx mit Schlüssel, oder .cer/.p7b als Antwort auf den Antrag")
    imported.set_defaults(call=Cli.https_import)
    own = actions.add_parser("selbst", help="selbst ausgestelltes Zertifikat, nur für den Übergang")
    own.add_argument("servername", nargs="+")
    own.set_defaults(call=Cli.https_self_signed)
    for p in (imported, own):
        p.add_argument("--port", type=int, help="Standard: 8443")
        p.add_argument("--umleiten", type=int, metavar="PORT", help="alte http-Adresse, 0 = keine Umleitung")
        p.add_argument("--adresse", default="", help="Name für Links in Meldungen (Standard: erster im Zertifikat)")
    actions.add_parser("aus", help="zurück zu http").set_defaults(call=Cli.https_off)
    actions.add_parser("status", help="Namen und Ablauf des Zertifikats").set_defaults(call=Cli.https_status)

    p = commands.add_parser("dienst", help="Hopper als Windows-Dienst einrichten")
    actions = p.add_subparsers(dest="aktion", required=True, metavar="Aktion")
    p = actions.add_parser("einrichten", help="Dienst anlegen oder ändern (als Administrator)")
    p.add_argument(
        "--konto", default="", help="DOMÄNE\\Name, ein gMSA endet auf $ (Standard: eigenes Konto des Dienstes)"
    )
    p.set_defaults(call=Cli.service_install)
    actions.add_parser("umstellen", help="vorhandenen Dienst mit dieser Hopper-Version betreiben").set_defaults(
        call=Cli.service_switch
    )
    actions.add_parser("entfernen", help="Dienst stoppen und löschen").set_defaults(call=Cli.service_remove)
    actions.add_parser("status", help="Zustand, Starttyp und Konto").set_defaults(call=Cli.service_status)
    for p in actions.choices.values():
        p.add_argument("--name", default=service.NAME, help=f"Name des Dienstes (Standard: {service.NAME})")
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
