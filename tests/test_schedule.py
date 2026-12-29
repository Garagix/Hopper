import json
from datetime import datetime
from pathlib import Path

import pytest

from hopper.clock import from_local, to_local, zone
from hopper.jobs import normalize_job
from hopper.schedule import Cron, ScheduleError, Timer, check_schedule, job_timer, normalize_schedule

TZ = zone("Europe/Berlin")


def ms(text: str) -> int:
    return from_local(datetime.fromisoformat(text), TZ)


def following(timer: Timer, after: str, count: int = 3) -> list[str]:
    return [f"{to_local(t, TZ):%Y-%m-%d %H:%M}" for t in timer.next_after(ms(after), count)]


def cron(text: str) -> Timer:
    return Timer(Cron.parse(text), TZ)


def calendar(start_at: str = "", **fields) -> Timer:
    timer = job_timer({"cron": "", "cronStartAt": start_at, "schedule": normalize_schedule(fields)}, TZ)
    assert timer
    return timer


@pytest.mark.parametrize(
    ("text", "after", "expected"),
    [
        ("0 6 * * 1-5", "2026-12-31T07:00", ["2027-01-01 06:00", "2027-01-04 06:00", "2027-01-05 06:00"]),
        ("*/20 8 * * *", "2026-12-29T08:20", ["2026-12-29 08:40", "2026-12-30 08:00", "2026-12-30 08:20"]),
        ("5/30 0 * * *", "2026-12-29T00:00", ["2026-12-29 00:05", "2026-12-29 00:35", "2026-12-30 00:05"]),
        # Tag UND Wochentag eingeschränkt: einer von beiden reicht
        ("0 0 13 * FRI", "2026-11-10T00:00", ["2026-11-13 00:00", "2026-11-20 00:00", "2026-11-27 00:00"]),
        ("0 0 * * 7", "2026-12-29T00:00", ["2027-01-03 00:00", "2027-01-10 00:00", "2027-01-17 00:00"]),
        ("@monthly", "2026-12-29T00:00", ["2027-01-01 00:00", "2027-02-01 00:00", "2027-03-01 00:00"]),
        ("0 0 29 FEB *", "2026-12-29T00:00", ["2028-02-29 00:00"]),
    ],
)
def test_cron(text, after, expected):
    assert following(cron(text), after, len(expected)) == expected


@pytest.mark.parametrize(
    "text", ["", "* * * *", "60 * * * *", "* 24 * * *", "5-1 * * * *", "a * * * *", "*/0 * * * *", "1,,2 * * * *"]
)
def test_cron_rejects(text):
    with pytest.raises(ScheduleError):
        Cron.parse(text)


def test_calendar():
    assert following(calendar(type="weekly", time="22:15", weekdays=[1, 7]), "2026-12-29T00:00") == [
        "2027-01-03 22:15", "2027-01-04 22:15", "2027-01-10 22:15",
    ]  # fmt: skip
    assert following(calendar("2026-12-01T00:00", type="daily", everyDays=10), "2026-12-12T00:00") == [
        "2026-12-21 06:00", "2026-12-31 06:00", "2027-01-10 06:00",
    ]  # fmt: skip
    # letzter Freitag im Monat
    last_friday = calendar(type="monthly", monthMode="weekdays", weekNumbers=[5], monthWeekdays=[5])
    assert following(last_friday, "2026-12-26T00:00") == ["2027-01-29 06:00", "2027-02-26 06:00", "2027-03-26 06:00"]
    month_end = calendar(type="monthly", monthDays=[], lastDay=True, until="2027-02-28")
    assert following(month_end, "2026-12-31T12:00") == ["2027-01-31 06:00", "2027-02-28 06:00"]
    repeated = calendar(type="once", date="2027-01-05", time="08:00", repeatEveryMinutes=30, repeatForMinutes=60)
    assert following(repeated, "2026-12-29T00:00", 9) == ["2027-01-05 08:00", "2027-01-05 08:30", "2027-01-05 09:00"]


def test_start_at_counts_itself():
    timer = calendar("2027-03-01T06:00", type="daily")
    assert following(timer, "2026-12-29T00:00", 1) == ["2027-03-01 06:00"]


def test_daylight_saving():
    # Frühjahr: 02:30 gibt es am 28.03.2027 nicht. Herbst: 02:30 gibt es am 31.10.2027 zweimal, die erste zählt.
    assert following(cron("30 2 * * *"), "2027-03-27T00:00", 2) == ["2027-03-27 02:30", "2027-03-29 02:30"]
    first = cron("30 2 * * *").next_after(ms("2027-10-31T00:00"), 2)
    assert first[0] == ms("2027-10-31T03:00") - 90 * 60_000
    assert f"{to_local(first[1], TZ):%d. %H:%M}" == "01. 02:30"


def test_check_schedule():
    assert check_schedule(normalize_schedule({"type": "daily"})) == []
    assert "gilt ab" in check_schedule(normalize_schedule({"type": "daily", "everyDays": 2}))[0]
    assert check_schedule(normalize_schedule({"type": "weekly", "weekdays": []}))
    assert check_schedule(normalize_schedule({"type": "once", "date": "2027-02-30"}))
    assert check_schedule(normalize_schedule({"type": "quatsch"}))
    assert check_schedule(normalize_schedule({"type": "daily", "time": "25:00"}))


def test_same_times_as_old_tool():
    """startzeiten.json enthält die Antworten des alten Tools (Get-HoJobCronNext) auf dieselben Zeitpläne.

    Einzige bekannte Abweichung ist die doppelte Stunde am Ende der Sommerzeit (siehe README), sie fehlt hier.
    """
    data = json.loads((Path(__file__).parent / "data" / "startzeiten.json").read_text())
    for entry in data["jobs"]:
        timer = job_timer(normalize_job(entry["job"], "x.json"), TZ)
        assert [timer.next_after(after, 4) for after in data["after"]] == entry["next"], entry["job"]
