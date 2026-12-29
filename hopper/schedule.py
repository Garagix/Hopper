"""Zeitpläne: Cron (5 Felder) und Kalender im Stil der Windows-Aufgabenplanung.

Kalender-Felder:
  type     once | daily | weekly | monthly   ("cron" = das Feld cron des Jobs gilt)
  time     Startzeit HH:mm; date (nur once) JJJJ-MM-TT
  daily    everyDays (gezählt ab "Zeitplan gilt ab")
  weekly   everyWeeks, weekdays (1 = Mo … 7 = So)
  monthly  months, monthMode days (monthDays, lastDay) | weekdays (weekNumbers 1-4, 5 = letzte; monthWeekdays)
  repeatEveryMinutes / repeatForMinutes   ab der Startzeit wiederholen (0 = bis Tagesende)
  until    letzter Tag (leer = ohne Ende)
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .clock import exists, from_local, to_local
from .errors import UserError

HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
TYPES = ("cron", "once", "daily", "weekly", "monthly")
SEARCH_DAYS = 1500

MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
MONTHS = {
    n: i for i, n in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)
}
WEEKDAYS = {n: i for i, n in enumerate(["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"])}


class ScheduleError(UserError):
    pass


# --- Cron -------------------------------------------------------------------------------------


def _cron_field(field: str, low: int, high: int, label: str, names: dict[str, int] | None = None) -> frozenset[int]:
    values: set[int] = set()
    for part in field.split(","):
        if not part:
            raise ScheduleError(f"Cron: leeres Element im Feld '{label}'.")
        span, slash, step_text = part.partition("/")
        if slash and (not re.fullmatch(r"[0-9]+", step_text) or int(step_text) < 1):
            raise ScheduleError(f"Cron: ungültige Schrittweite '{part}' im Feld '{label}'.")
        step = int(step_text) if slash else 1
        if span == "*":
            start, end = low, high
        else:
            ends = span.split("-")
            if len(ends) > 2:
                raise ScheduleError(f"Cron: ungültiger Bereich '{part}' im Feld '{label}'.")
            numbers = []
            for e in ends:
                if names and e.upper() in names:
                    numbers.append(names[e.upper()])
                elif re.fullmatch(r"[0-9]+", e):
                    numbers.append(int(e))
                else:
                    raise ScheduleError(f"Cron: '{e}' ist im Feld '{label}' nicht erlaubt.")
            start = numbers[0]
            # "5/10" heißt: ab 5 bis zum Ende in Zehnerschritten
            end = numbers[1] if len(numbers) == 2 else (high if slash else start)
        if start < low or end > high or start > end:
            raise ScheduleError(f"Cron: '{part}' liegt außerhalb von {low}-{high} im Feld '{label}'.")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sonntag
    any_day: bool
    any_weekday: bool

    @classmethod
    def parse(cls, text: str) -> Cron:
        text = (text or "").strip()
        if not text:
            raise ScheduleError("Cron: Ausdruck ist leer.")
        fields = MACROS.get(text.lower(), text).split()
        if len(fields) != 5:
            raise ScheduleError(
                f"Cron: genau 5 Felder erwartet (Minute Stunde Tag Monat Wochentag), gefunden: {len(fields)}."
            )
        weekdays = _cron_field(fields[4], 0, 7, "Wochentag", WEEKDAYS)
        return cls(
            minutes=_cron_field(fields[0], 0, 59, "Minute"),
            hours=_cron_field(fields[1], 0, 23, "Stunde"),
            days=_cron_field(fields[2], 1, 31, "Tag"),
            months=_cron_field(fields[3], 1, 12, "Monat", MONTHS),
            weekdays=frozenset(d % 7 for d in weekdays),
            any_day=fields[2].startswith("*"),
            any_weekday=fields[4].startswith("*"),
        )

    def matches_day(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        day_ok = day.day in self.days
        weekday_ok = day.isoweekday() % 7 in self.weekdays
        # Klassische Cron-Regel: Sind Tag UND Wochentag eingeschränkt, reicht einer von beiden.
        if self.any_day and self.any_weekday:
            return True
        if self.any_day:
            return weekday_ok
        if self.any_weekday:
            return day_ok
        return day_ok or weekday_ok

    def minutes_of(self, day: date) -> list[int]:
        if not self.matches_day(day):
            return []
        return [h * 60 + m for h in sorted(self.hours) for m in sorted(self.minutes)]


# --- Kalender ---------------------------------------------------------------------------------


def schedule_defaults() -> dict[str, Any]:
    return {
        "type": "cron", "time": "06:00", "date": "", "everyDays": 1, "everyWeeks": 1, "weekdays": [1, 2, 3, 4, 5],
        "months": list(range(1, 13)), "monthMode": "days", "monthDays": [1], "lastDay": False,
        "weekNumbers": [1], "monthWeekdays": [1], "repeatEveryMinutes": 0, "repeatForMinutes": 0, "until": "",
    }  # fmt: skip


def int_list(value: Any, low: int, high: int) -> list[int]:
    items = value if isinstance(value, list) else [value]
    return sorted({int(str(v)) for v in items if re.fullmatch(r"[0-9]+", str(v)) and low <= int(str(v)) <= high})


def normalize_schedule(raw: Any) -> dict[str, Any]:
    result = schedule_defaults()
    if not isinstance(raw, dict):
        return result
    result.update(raw)
    for key in ("time", "date", "until", "monthMode"):
        result[key] = str(result[key] or "").strip()
    result["type"] = str(result["type"] or "").strip().lower() or "cron"
    for key, low, high in (
        ("weekdays", 1, 7), ("monthWeekdays", 1, 7), ("months", 1, 12), ("monthDays", 1, 31), ("weekNumbers", 1, 5),
    ):  # fmt: skip
        result[key] = int_list(result[key], low, high)
    result["lastDay"] = bool(result["lastDay"])
    for key in ("everyDays", "everyWeeks", "repeatEveryMinutes", "repeatForMinutes"):
        if re.fullmatch(r"[0-9]+", str(result[key])):
            result[key] = int(str(result[key]))
    return result


def _parse_date(text: str) -> date | None:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def check_schedule(s: dict[str, Any], start_at: str = "") -> list[str]:
    """Fehlertexte für einen Kalender-Zeitplan (leer = in Ordnung)."""
    kind = s["type"]
    if kind not in TYPES:
        return [f"Zeitplan: Art '{kind}' unbekannt (once, daily, weekly, monthly oder cron)."]
    if kind == "cron":
        return []

    def in_range(key: str, low: int, high: int) -> bool:
        return isinstance(s[key], int) and low <= s[key] <= high

    errors = []
    if not HHMM.fullmatch(s["time"]):
        errors.append(f"Zeitplan: Startzeit '{s['time']}' bitte als HH:mm angeben, z. B. 06:00.")
    if kind == "once" and not _parse_date(s["date"]):
        errors.append("Zeitplan einmalig: bitte ein Datum angeben.")
    if kind == "daily" and not in_range("everyDays", 1, 365):
        errors.append("Zeitplan täglich: „Alle … Tage“ muss 1 bis 365 sein.")
    if kind == "weekly":
        if not in_range("everyWeeks", 1, 52):
            errors.append("Zeitplan wöchentlich: „Alle … Wochen“ muss 1 bis 52 sein.")
        if not s["weekdays"]:
            errors.append("Zeitplan wöchentlich: mindestens einen Wochentag wählen.")
    if kind == "monthly":
        if not s["months"]:
            errors.append("Zeitplan monatlich: mindestens einen Monat wählen.")
        if s["monthMode"] == "weekdays":
            if not s["weekNumbers"] or not s["monthWeekdays"]:
                errors.append("Zeitplan monatlich: Woche (erste … letzte) und Wochentag wählen.")
        elif s["monthMode"] == "days":
            if not s["monthDays"] and not s["lastDay"]:
                errors.append("Zeitplan monatlich: mindestens einen Tag wählen.")
        else:
            errors.append(f"Zeitplan monatlich: Modus '{s['monthMode']}' unbekannt (days oder weekdays).")
    interval = {"daily": s["everyDays"], "weekly": s["everyWeeks"]}.get(kind, 1)
    if isinstance(interval, int) and interval > 1 and not start_at:
        errors.append(
            "Zeitplan: Bei „alle 2 oder mehr Tage/Wochen“ bitte „Zeitplan gilt ab“ angeben. Ab diesem Tag wird gezählt."
        )
    if not in_range("repeatEveryMinutes", 0, 1440):
        errors.append("Zeitplan: „Wiederholen alle … Minuten“ muss 0 bis 1440 sein.")
    if not in_range("repeatForMinutes", 0, 1440):
        errors.append("Zeitplan: „für die Dauer von … Minuten“ muss 0 bis 1440 sein (0 = bis Tagesende).")
    if s["until"] and not _parse_date(s["until"]):
        errors.append(f"Zeitplan: Enddatum '{s['until']}' bitte als Datum angeben.")
    return errors


@dataclass(frozen=True)
class Calendar:
    s: dict[str, Any]
    anchor: date | None  # Tag, ab dem bei "alle N Tage/Wochen" gezählt wird

    def matches_day(self, day: date) -> bool:
        s = self.s
        until = _parse_date(s["until"])
        if until and day > until:
            return False
        weekday = day.isoweekday()
        match s["type"]:
            case "once":
                return day.isoformat() == s["date"]
            case "daily":
                if s["everyDays"] <= 1:
                    return True
                return bool(self.anchor and day >= self.anchor and (day - self.anchor).days % s["everyDays"] == 0)
            case "weekly":
                if weekday not in s["weekdays"]:
                    return False
                if s["everyWeeks"] <= 1:
                    return True
                if not self.anchor or day < self.anchor:
                    return False
                monday = self.anchor - timedelta(days=self.anchor.weekday())
                return (day - monday).days // 7 % s["everyWeeks"] == 0
            case "monthly":
                if day.month not in s["months"]:
                    return False
                last = calendar.monthrange(day.year, day.month)[1]
                if s["monthMode"] == "weekdays":
                    if weekday not in s["monthWeekdays"]:
                        return False
                    return (day.day - 1) // 7 + 1 in s["weekNumbers"] or (5 in s["weekNumbers"] and day.day + 7 > last)
                return day.day in s["monthDays"] or (s["lastDay"] and day.day == last)
        return False

    def minutes_of(self, day: date) -> list[int]:
        if not self.matches_day(day):
            return []
        hour, minute = self.s["time"].split(":")
        first = int(hour) * 60 + int(minute)
        every = self.s["repeatEveryMinutes"]
        if every <= 0:
            return [first]
        length = self.s["repeatForMinutes"]
        return list(range(first, (min(1439, first + length) if length > 0 else 1439) + 1, every))


# --- Zeitplan eines Jobs ----------------------------------------------------------------------


@dataclass(frozen=True)
class Timer:
    """Einheitliche Sicht auf Cron und Kalender, inklusive „Zeitplan gilt ab“."""

    rule: Cron | Calendar
    tz: ZoneInfo
    start_ms: int = 0  # 0 = gilt sofort

    def matches(self, local: datetime) -> bool:
        if isinstance(self.rule, Cron):
            return (
                local.minute in self.rule.minutes
                and local.hour in self.rule.hours
                and self.rule.matches_day(local.date())
            )
        return local.hour * 60 + local.minute in self.rule.minutes_of(local.date())

    def next_after(self, after_ms: int, count: int = 1) -> list[int]:
        """Die nächsten Startzeiten nach after_ms (UTC-Millisekunden)."""
        if self.start_ms > 0:
            after_ms = max(after_ms, self.start_ms - 1)  # der Startzeitpunkt selbst zählt mit
        first = to_local(after_ms, self.tz).replace(second=0, microsecond=0) + timedelta(minutes=1)
        result: list[int] = []
        for offset in range(SEARCH_DAYS):
            day = first.date() + timedelta(days=offset)
            for minute in self.rule.minutes_of(day):
                local = datetime.combine(day, time(minute // 60, minute % 60))
                if local < first or not exists(local, self.tz):
                    continue
                ms = from_local(local, self.tz)
                if ms <= after_ms:
                    continue  # zweiter Durchgang der doppelten Stunde im Herbst
                result.append(ms)
                if len(result) >= count:
                    return result
        return result


def parse_start_at(text: str, tz: ZoneInfo) -> int:
    """„Zeitplan gilt ab“ als UTC-Millisekunden; 0 = leer oder ungültig."""
    for form in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return from_local(datetime.strptime(text, form), tz)
        except ValueError:
            continue
    return 0


def job_timer(job: dict[str, Any], tz: ZoneInfo) -> Timer | None:
    """Zeitplan eines Jobs; None = kein Zeitplan. Wirft ScheduleError bei ungültigem Cron."""
    start = parse_start_at(job["cronStartAt"], tz)
    if job["schedule"]["type"] != "cron":
        return Timer(Calendar(job["schedule"], to_local(start, tz).date() if start else None), tz, start)
    if not job["cron"]:
        return None
    return Timer(Cron.parse(job["cron"]), tz, start)
