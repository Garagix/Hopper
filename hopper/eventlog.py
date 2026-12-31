"""Wichtige Ereignisse in die Windows-Ereignisanzeige (Protokoll „Anwendung“).

So kann die Überwachung der IT reagieren, auch wenn Teams und E-Mail ausfallen. Nummern wie im alten Tool.
Planer und Worker schreiben nur in die Datenbank, der Server überträgt von dort. Nichts geht verloren,
wenn er gerade neu startet.
"""

from __future__ import annotations

import logging
from typing import Any

from .clock import DAY
from .hop import WINDOWS
from .logs import error_lines
from .messages import job_url, run_url
from .runs import log_path
from .settings import Settings
from .store import Store

EVENTS = {
    "lauf-fehler": ("error", 1001),
    "lauf-verloren": ("error", 1002),
    "lauf-lange": ("warning", 1003),
    "frist-verpasst": ("warning", 1004),
    "wartezeit-ueberschritten": ("warning", 1005),
    "job-ungueltig": ("warning", 2001),
    "planer-fehler": ("error", 3001),
    "meldungen-fehler": ("error", 3001),
    "laufwerk-fehler": ("warning", 3002),
    "selbstpruefung": ("warning", 3003),
    "zertifikat": ("warning", 3004),
    "archiv-fehler": ("warning", 3006),
}
START_FAILED = 3005
MAX_AGE = DAY / 2
MAX_TEXT = 30_000  # Windows nimmt höchstens 31.839 Zeichen
KEY = r"SYSTEM\CurrentControlSet\Services\EventLog\Application"
# Diese Datei gehört zu .NET Framework und damit zu jedem Windows. Sie gibt den Text unverändert wieder.
# Ohne sie zeigt die Ereignisanzeige vor jedem Eintrag, dass die Beschreibung fehlt.
MESSAGE_FILE = r"%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319\EventLogMessages.dll"

log = logging.getLogger("hopper")


def register(settings: Settings) -> None:
    """Meldet die Quelle an. Braucht Administratorrechte, einmal genügt."""
    import winreg

    with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, rf"{KEY}\{settings['eventLog']['source']}") as key:
        winreg.SetValueEx(key, "EventMessageFile", 0, winreg.REG_EXPAND_SZ, MESSAGE_FILE)
        winreg.SetValueEx(key, "TypesSupported", 0, winreg.REG_DWORD, 7)


def write(settings: Settings | None, level: str, number: int, text: str) -> None:
    """Fehler hier dürfen nie einen Lauf oder den Server stören."""
    config = settings["eventLog"] if settings else {"enabled": True, "source": "Hop-Orchestrator"}
    if not WINDOWS or not config["enabled"]:
        return
    try:
        import win32evtlog
        import win32evtlogutil

        kind = win32evtlog.EVENTLOG_ERROR_TYPE if level == "error" else win32evtlog.EVENTLOG_WARNING_TYPE
        win32evtlogutil.ReportEvent(config["source"], number, eventType=kind, strings=[text[:MAX_TEXT]])
    except Exception:
        log.exception("Eintrag in die Ereignisanzeige ist fehlgeschlagen")


def transfer(store: Store, settings: Settings, now: int) -> None:
    """Überträgt neue Ereignisse aus dem Protokoll von Hopper."""
    last, newest = store.get_state("eventlog_event"), store.last_event_id()
    if last == newest:
        return
    store.set_state("eventlog_event", newest)
    if last is None:  # erster Start: nichts Altes nachholen
        return
    for event in store.events_after(last, list(EVENTS)):
        if event["id"] <= newest and event["at"] >= now - MAX_AGE:
            write(settings, *EVENTS[event["kind"]], _text(settings, event))


def _text(settings: Settings, event: dict[str, Any]) -> str:
    lines = [f"Job {event['job']}: {event['text']}" if event["job"] else event["text"]]
    if event["run_id"]:
        lines += [run_url(settings, event["run_id"]), ""]
        if event["kind"] == "lauf-fehler":
            lines += error_lines(log_path(settings, event["run_id"]))
    elif event["job"]:
        lines.append(job_url(settings, event["job"]))
    return "\r\n".join(lines).strip()
