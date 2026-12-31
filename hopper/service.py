"""Hopper als Windows-Dienst: einrichten, entfernen, ausführen. Ohne Zusatzprogramm wie NSSM.

Windows ruft beim Start service_main.py auf. Ein Stopp beendet nur den Server: Worker sind eigene Prozesse,
laufen weiter und werden beim nächsten Start wieder erfasst.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import re
import subprocess
import sysconfig
import time
from pathlib import Path
from typing import Any

from . import eventlog
from .errors import UserError
from .hop import WINDOWS
from .settings import Settings

if WINDOWS:
    import pywintypes
    import win32api
    import win32con
    import win32event
    import win32security
    import win32service
    import winerror

NAME = "Hopper"
DESCRIPTION = "Startet Workflows und Pipelines von Apache Hop nach Zeitplan und meldet Fehler."
RESTART_SECONDS = (10, 60, 300)  # nach einem Absturz: erster, zweiter, jeder weitere Neustart
STOP_SECONDS = 30
START_SECONDS = 60
ENV_NAME = "HOPPER_SERVICE"  # so erkennt die Selbstprüfung ihren Dienst

log = logging.getLogger("hopper")


# --- Ausführen --------------------------------------------------------------------------------


def host(root: str, name: str) -> None:
    """Läuft im Prozess des Dienstes und kehrt erst nach dem Stopp zurück."""
    import servicemanager
    import win32serviceutil

    from .server import Server

    os.chdir(root)
    os.environ[ENV_NAME] = name

    class Service(win32serviceutil.ServiceFramework):  # type: ignore[misc]
        _svc_name_ = name
        server: Server | None = None
        stopped = False

        def SvcStop(self) -> None:
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=STOP_SECONDS * 1000)
            self.stopped = True
            if self.server:
                self.server.stopping.set()

        SvcShutdown = SvcStop  # Windows fährt herunter

        def SvcDoRun(self) -> None:
            settings = None
            try:
                settings = Settings.load(root)
                _log_to_file(settings)
                self.server = Server(settings)
                if self.stopped:
                    return
                self.server.run()
            except BaseException as e:
                log.exception("Hopper ist abgebrochen")
                eventlog.write(settings, "error", eventlog.START_FAILED, f"Hopper ist nicht gestartet: {e}")
                logging.shutdown()
                # Ohne Abmeldung enden: Windows erkennt einen Absturz und startet den Dienst neu
                os._exit(1)

    servicemanager.Initialize(name, None)
    servicemanager.PrepareToHostSingle(Service)
    servicemanager.StartServiceCtrlDispatcher()


def _log_to_file(settings: Settings) -> None:
    """Ein Dienst hat kein Fenster. Was sonst dort steht, kommt in data/logs/hopper.log."""
    folder = settings.data / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        folder / "hopper.log", maxBytes=10_000_000, backupCount=5, encoding="utf-8"
    )
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=[handler])


# --- Einrichten -------------------------------------------------------------------------------


def command_line(settings: Settings, name: str) -> str:
    import sys

    main = Path(__file__).with_name("service_main.py")
    base = Path(sys._base_executable)  # type: ignore[attr-defined]
    packages = sysconfig.get_path("purelib")
    return subprocess.list2cmdline(
        [str(base), "-I", "-S", "-X", "utf8", str(main), packages, sys.executable, str(settings.root), name]
    )


def install(settings: Settings, name: str, account: str, password: str) -> list[str]:
    """Legt den Dienst an oder ändert ihn. account leer = eigenes Konto des Dienstes (NT SERVICE\\<Name>).

    Ergebnis: Hinweise, was noch zu tun ist.
    """
    _need_admin()
    account = normal_account(account) or f"NT SERVICE\\{name}"
    _check_folders(settings, account)
    command = command_line(settings, name)
    manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        kind, start = win32service.SERVICE_WIN32_OWN_PROCESS, win32service.SERVICE_AUTO_START
        on_error = win32service.SERVICE_ERROR_NORMAL
        if service := _open(manager, name):
            win32service.ChangeServiceConfig(
                service, kind, start, on_error, command, None, 0, None, account, password or None, name
            )
        else:
            service = win32service.CreateService(
                manager, name, name, win32service.SERVICE_ALL_ACCESS, kind, start, on_error,
                command, None, 0, None, account, password or None,
            )  # fmt: skip
        try:
            _configure(service)
        finally:
            win32service.CloseServiceHandle(service)
    finally:
        win32service.CloseServiceHandle(manager)
    _allow_logon(account)
    hints = _grant_folders(settings, account)
    eventlog.register(settings)
    return hints


def _configure(service: Any) -> None:
    change = win32service.ChangeServiceConfig2
    change(service, win32service.SERVICE_CONFIG_DESCRIPTION, DESCRIPTION)
    # Verzögert: Netzwerk und Dateifreigaben sind dann bereit
    change(service, win32service.SERVICE_CONFIG_DELAYED_AUTO_START_INFO, True)
    actions = [(win32service.SC_ACTION_RESTART, seconds * 1000) for seconds in RESTART_SECONDS]
    change(
        service,
        win32service.SERVICE_CONFIG_FAILURE_ACTIONS,
        {"ResetPeriod": 24 * 3600, "RebootMsg": "", "Command": "", "Actions": actions},
    )


def switch(settings: Settings, name: str) -> bool:
    """Lässt einen vorhandenen Dienst mit diesem Hopper laufen, für Updates. Konto und Passwort bleiben.

    Ergebnis: ob der Dienst jetzt läuft. Er wird nur gestartet, wenn er vorher lief.
    """
    from .server import server_running

    _need_admin()
    found = query(name)
    if not found:
        raise UserError(f"Den Dienst '{name}' gibt es nicht.")
    if not found["command"].casefold().endswith(subprocess.list2cmdline([str(settings.root), name]).casefold()):
        raise UserError(f"Der Dienst '{name}' gehört zu einem anderen Ordner: {found['command']}")
    _check_folders(settings, found["account"])
    manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        service = _open(manager, name)
        try:
            _stop_and_wait(service)
            keep = win32service.SERVICE_NO_CHANGE
            command = command_line(settings, name)
            win32service.ChangeServiceConfig(service, keep, keep, keep, command, None, 0, None, None, None, None)
            if not found["running"]:
                return False
            win32service.StartService(service, None)
        finally:
            win32service.CloseServiceHandle(service)
    finally:
        win32service.CloseServiceHandle(manager)
    end = time.monotonic() + START_SECONDS
    while not server_running(settings.data):
        if time.monotonic() > end:
            raise UserError(f"Der Dienst startet nicht. Der Grund steht in {settings.data / 'logs' / 'hopper.log'}.")
        time.sleep(0.5)
    return True


def remove(settings: Settings, name: str) -> None:
    """Stoppt und löscht den Dienst. Jobs, Einstellungen und Läufe bleiben."""
    _need_admin()
    manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        service = _open(manager, name)
        if not service:
            raise UserError(f"Den Dienst '{name}' gibt es nicht.")
        try:
            _stop_and_wait(service)
            win32service.DeleteService(service)
        finally:
            win32service.CloseServiceHandle(service)
    finally:
        win32service.CloseServiceHandle(manager)


def _stop_and_wait(service: Any) -> None:
    status = win32service.QueryServiceStatusEx(service)
    if status["CurrentState"] == win32service.SERVICE_STOPPED:
        return
    process = win32api.OpenProcess(win32con.SYNCHRONIZE, False, status["ProcessId"])
    win32service.ControlService(service, win32service.SERVICE_CONTROL_STOP)
    if win32event.WaitForSingleObject(process, STOP_SECONDS * 1000) != win32event.WAIT_OBJECT_0:
        raise UserError("Der Dienst reagiert nicht auf den Stopp. Bitte in der Diensteverwaltung nachsehen.")


def query(name: str) -> dict[str, Any] | None:
    """Zustand, Starttyp und Konto. None = Dienst gibt es nicht."""
    if not WINDOWS or not name:
        return None
    manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        access = win32service.SERVICE_QUERY_CONFIG | win32service.SERVICE_QUERY_STATUS
        service = _open(manager, name, access)
        if not service:
            return None
        try:
            config = win32service.QueryServiceConfig(service)
            state = win32service.QueryServiceStatus(service)[1]
        finally:
            win32service.CloseServiceHandle(service)
    finally:
        win32service.CloseServiceHandle(manager)
    return {
        "running": state == win32service.SERVICE_RUNNING,
        "automatic": config[1] == win32service.SERVICE_AUTO_START,
        "command": config[3],
        "account": config[7],
    }


def _open(manager: Any, name: str, access: int | None = None) -> Any:
    try:
        return win32service.OpenService(manager, name, access or win32service.SERVICE_ALL_ACCESS)
    except pywintypes.error as e:
        if e.winerror == winerror.ERROR_SERVICE_DOES_NOT_EXIST:
            return None
        raise


# --- Konto und Rechte -------------------------------------------------------------------------


def normal_account(account: str) -> str:
    """Windows erwartet DOMÄNE\\Name. Ohne Domäne ist ein Konto dieses Rechners gemeint."""
    account = account.strip()
    return account if not account or "\\" in account or "@" in account else f".\\{account}"


def needs_password(account: str) -> bool:
    """Verwaltete Konten (gMSA, enden auf $) und eingebaute Konten haben kein Passwort."""
    return bool(account) and not account.endswith("$") and not re.match(r"NT (SERVICE|AUTHORITY)\\", account, re.I)


def _need_admin() -> None:
    if not WINDOWS:
        raise UserError("Den Dienst gibt es nur unter Windows.")
    if not win32security.CheckTokenMembership(None, win32security.CreateWellKnownSid(26, None)):  # Administratoren
        raise UserError("Dafür braucht es Administratorrechte. Bitte PowerShell „Als Administrator ausführen“.")


def _check_folders(settings: Settings, account: str) -> None:
    """Ein fremdes Konto kommt nicht in ein Benutzerprofil. Das fiele sonst erst beim Start auf."""
    import sys

    profiles = Path(os.environ["PUBLIC"]).resolve().parent
    own = account.rpartition("\\")[2].casefold()
    for what, path in (
        ("Python", Path(sys._base_executable)),  # type: ignore[attr-defined]
        ("Hopper", Path(sys.executable)),
        ("Der Hopper-Ordner", settings.root),
    ):
        path = path.resolve()
        if path.is_relative_to(profiles) and path.relative_to(profiles).parts[0].casefold() != own:
            hint = "Bitte Python „für alle Benutzer“ installieren" if what == "Python" else "Bitte verschieben"
            raise UserError(
                f"{what} liegt in einem Benutzerprofil ({path}). Das Konto {account} kommt dort nicht hinein. "
                f"{hint}, zum Beispiel nach C:\\hopper, und die Einrichtung wiederholen."
            )


def _allow_logon(account: str) -> None:
    """Recht „Als Dienst anmelden“. Eine Gruppenrichtlinie der IT kann es später wieder entziehen."""
    if account.upper().startswith("NT "):
        return
    sid = _sid(account)
    policy = win32security.LsaOpenPolicy(None, win32security.POLICY_ALL_ACCESS)
    try:
        win32security.LsaAddAccountRights(policy, sid, ["SeServiceLogonRight"])
    finally:
        win32security.LsaClose(policy)


def _sid(account: str) -> Any:
    name = account.removeprefix(".\\")
    try:
        return win32security.LookupAccountName(None, name)[0]
    except pywintypes.error:
        raise UserError(f"Das Konto {account} gibt es nicht.") from None


def _grant_folders(settings: Settings, account: str) -> list[str]:
    """Schreibrechte auf config, data und jobs, Leserechte auf den Rest des Ordners."""
    sid = win32security.ConvertSidToStringSid(_sid(account))
    rights = [(settings.root, "RX")]
    own = [settings.root / "config", settings.data]
    if settings.jobs_folder.is_relative_to(settings.root):
        own.append(settings.jobs_folder)
    for folder in own:
        folder.mkdir(parents=True, exist_ok=True)
        rights.append((folder, "M"))
    hints = []
    for folder, right in rights:
        result = subprocess.run(
            ["icacls.exe", str(folder), "/grant", f"*{sid}:(OI)(CI){right}", "/q"],
            capture_output=True, encoding="oem", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
        )  # fmt: skip
        if result.returncode:
            hints.append(f"Rechte auf {folder} ließen sich nicht setzen: {(result.stderr or result.stdout).strip()}")
    if not settings.jobs_folder.is_relative_to(settings.root):
        hints.append(f"Das Konto {account} braucht Schreibrechte auf den Job-Ordner {settings.jobs_folder}.")
    return hints
