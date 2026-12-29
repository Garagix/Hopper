"""Zeit: gespeichert wird immer in Unix-Millisekunden (UTC), gerechnet wird in Ortszeit."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

MINUTE = 60_000
DAY = 24 * 60 * MINUTE


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def zone(name: str) -> ZoneInfo:
    # Das alte Tool nahm auch den Windows-Namen
    return ZoneInfo("Europe/Berlin" if name == "W. Europe Standard Time" else name)


def to_local(ms: int, tz: ZoneInfo) -> datetime:
    """Ortszeit ohne Zeitzone (wie auf der Uhr an der Wand)."""
    return datetime.fromtimestamp(ms / 1000, tz).replace(tzinfo=None, fold=0)


def from_local(local: datetime, tz: ZoneInfo) -> int:
    """Bei doppelten Uhrzeiten im Herbst zählt die erste."""
    return round(local.replace(tzinfo=tz, fold=0).timestamp() * 1000)


def exists(local: datetime, tz: ZoneInfo) -> bool:
    """Im Frühjahr gibt es die Uhrzeiten 02:00 bis 02:59 nicht."""
    aware = local.replace(tzinfo=tz)
    return aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None, fold=0) == local.replace(fold=0)


def duration_text(ms: int) -> str:
    if ms <= 0:
        return "-"
    seconds = ms // 1000
    if seconds >= 3600:
        return f"{seconds // 3600} h {seconds % 3600 // 60:02} min"
    if seconds >= 60:
        return f"{seconds // 60} min {seconds % 60:02} s"
    return f"{round(ms / 1000)} s"


def count_text(n: float, one: str, many: str) -> str:
    number = str(int(n)) if n == int(n) else f"{n:.1f}".replace(".", ",")
    return f"{number} {one if n == 1 else many}"
