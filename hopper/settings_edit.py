"""Einstellungen über die Weboberfläche ändern.

server, dataFolder, jobsFolder und driveMappings stehen bewusst nur in der Datei: Sie brauchen einen Neustart.
"""

from __future__ import annotations

import copy
import re
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from .clock import zone
from .errors import UserError
from .files import to_json, write_text
from .schedule import HHMM, int_list
from .settings import DEFAULTS, Settings, merge, settings_path

THEMES = ("system", "light", "dark")
CHANNELS = ("teams", "email")
EDITABLE = (
    "baseUrl", "timeZone", "maxParallelRuns", "retentionDays", "archive", "hop", "notify", "ui", "summary", "limits",
)  # fmt: skip
MAIL_ADDRESS = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")


def is_mail_address(text: str) -> bool:
    return bool(MAIL_ADDRESS.fullmatch(text))


def _whole_number(value: Any, what: str) -> int:
    if not re.fullmatch(r"[0-9]+", str(value)):
        raise UserError(f"{what} muss eine ganze Zahl ≥ 0 sein.")
    return int(value)


def _texts(value: Any) -> list[str]:
    return [t for t in (str(v).strip() for v in (value or [])) if t]


def _check_shape(expected: dict[str, Any], value: dict[str, Any]) -> None:
    for key, part in value.items():
        if isinstance(expected.get(key), dict):
            if not isinstance(part, dict):
                raise UserError(f"{key}: Aufbau ungültig.")
            _check_shape(expected[key], part)


def update(settings: Settings, body: dict[str, Any], teams_channels: list[str]) -> Settings:
    """Prüft und speichert. Fehlende Felder behalten ihren Wert."""
    changes = {k: body[k] for k in EDITABLE if body.get(k) is not None}
    _check_shape(DEFAULTS, changes)
    new = copy.deepcopy(merge(settings.raw, changes))

    limits = new["limits"]
    for key in ("maxRunMinutes", "maxWaitMinutes", "unusualMinExtraMinutes", "unusualMinRuns"):
        limits[key] = _whole_number(limits[key], f"Laufzeit-Wächter: {key}")
    try:
        limits["unusualFactor"] = float(limits["unusualFactor"])
    except TypeError, ValueError:
        limits["unusualFactor"] = -1.0
    if limits["unusualFactor"] != 0 and not 1.2 <= limits["unusualFactor"] <= 20:
        raise UserError("Laufzeit-Wächter: Faktor 0 (aus) oder 1,2 bis 20.")

    summary = new["summary"]
    if not HHMM.fullmatch(str(summary["time"])):
        raise UserError("Zusammenfassung: Uhrzeit als HH:mm, z. B. 07:00.")
    summary["days"] = int_list(summary["days"], 1, 7)
    summary["channels"] = [c for c in summary["channels"] or [] if c in CHANNELS]
    summary["emailTo"] = _texts(summary["emailTo"])
    for address in summary["emailTo"]:
        if not is_mail_address(address):
            raise UserError(f"Zusammenfassung: E-Mail-Adresse '{address}' ist ungültig.")
    if summary["teamsChannel"] and summary["teamsChannel"] not in teams_channels:
        raise UserError(f"Zusammenfassung: Teams-Kanal '{summary['teamsChannel']}' ist nicht eingerichtet.")
    if summary["enabled"] and not (summary["days"] and summary["channels"]):
        raise UserError("Zusammenfassung: mindestens einen Wochentag und einen Kanal wählen.")

    if new["ui"]["defaultTheme"] not in THEMES:
        raise UserError("Standard-Darstellung: system, light oder dark.")
    new["maxParallelRuns"] = _whole_number(new["maxParallelRuns"], "maxParallelRuns")
    if not 1 <= new["maxParallelRuns"] <= 20:
        raise UserError("maxParallelRuns: 1 bis 20.")
    new["retentionDays"] = _whole_number(new["retentionDays"], "retentionDays")
    archive = new["archive"]
    archive["enabled"] = bool(archive["enabled"])
    archive["folder"] = str(archive["folder"]).strip()
    if not archive["folder"]:
        raise UserError("Archiv: Bitte einen Ordner angeben.")
    archive["keepDays"] = _whole_number(archive["keepDays"], "Archiv: Tageskopien aufbewahren")
    if archive["keepDays"] < 1:
        raise UserError("Archiv: Tageskopien mindestens 1 Tag aufbewahren.")
    try:
        zone(str(new["timeZone"]))
    except ZoneInfoNotFoundError, ValueError, OSError:
        raise UserError(f"Zeitzone '{new['timeZone']}' ist unbekannt.") from None
    if not re.match(r"https?://", str(new["baseUrl"])):
        raise UserError("baseUrl muss mit http:// oder https:// beginnen.")
    email = new["notify"]["email"]
    email["to"] = _texts(email["to"])
    email["smtpPort"] = _whole_number(email["smtpPort"], "SMTP-Port")

    write_text(settings_path(settings.root), to_json(new))
    return Settings.load(settings.root)
