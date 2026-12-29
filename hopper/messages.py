"""Inhalt der Meldungen: einmal beschrieben, als Teams-Karte und als E-Mail dargestellt."""

from __future__ import annotations

import platform
import re
from dataclasses import dataclass, field
from html import escape
from typing import Any
from urllib.parse import quote

from .clock import count_text, duration_text, now_ms, to_local, zone
from .settings import Settings

STATUS = {
    "queued": "wartet", "starting": "startet", "running": "läuft", "retrying": "wartet auf Wiederholung",
    "success": "erfolgreich", "failed": "fehlgeschlagen", "aborted": "abgebrochen", "lost": "verloren",
    "skipped": "übersprungen", "pending": "nicht gestartet",
}  # fmt: skip
TRIGGERS = {"cron": "Zeitplan", "manual": "von Hand", "cli": "Kommandozeile", "webhook": "Webhook", "test": "Test"}
# Art der Meldung: Titel und Farbe (Namen der Adaptive Cards)
ALARMS = {
    "failed": ("Fehlgeschlagen", "attention"),
    "lost": ("Verloren", "attention"),
    "longrun": ("Läuft ungewöhnlich lange", "warning"),
    "waittimeout": ("Nicht gestartet, zu lange gewartet", "warning"),
    "deadline": ("Frist verpasst", "warning"),
    "success": ("Erfolgreich", "good"),
}
COLORS = {"attention": "#b3261e", "warning": "#8a5a00", "good": "#1a7f4b", "accent": "#1d5fd6"}
MAX_LINES = 6  # Teams nimmt höchstens 28 KB je Nachricht an
MAX_STEPS = 15
LOG_TIME = re.compile(r"^\d{4}/\d\d/\d\d \d\d:\d\d:\d\d - ")


@dataclass
class Line:
    text: str
    link: str = ""  # Linktext vor dem Text
    url: str = ""
    bad: bool = False


@dataclass
class Message:
    label: str
    color: str
    heading: str
    subject: str
    sub: str = ""
    facts: list[tuple[str, str]] = field(default_factory=list)
    text: str = ""
    sections: list[tuple[str, list[Line]]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)


def _base(settings: Settings) -> str:
    return str(settings["baseUrl"]).rstrip("/")


def _job_url(settings: Settings, name: str) -> str:
    return f"{_base(settings)}/#/jobs/{quote(name, safe='')}"


def _run_url(settings: Settings, run_id: str) -> str:
    return f"{_base(settings)}/#/runs/{quote(run_id, safe='')}"


def alarm(
    settings: Settings, kind: str, job: str, text: str, run: dict[str, Any] | None, steps: list[dict[str, Any]]
) -> Message:
    label, color = ALARMS[kind]
    tz = zone(settings["timeZone"])
    message = Message(label, color, job, f"{label}: {job}", text=text)
    message.links.append(("Job öffnen", _job_url(settings, job)))
    if not run:
        message.sub = platform.node()
        return message
    snapshot = run["job_snapshot"]
    message.sub = ", ".join(t for t in (snapshot["project"], snapshot["environment"], run["host"]) if t)
    start, end = run["started_at"], run["ended_at"]
    who = f"nach {run['triggered_by']}" if run["trigger"] == "after" else TRIGGERS.get(run["trigger"], run["trigger"])
    if run["trigger"] in ("manual", "cli"):
        who += f" ({run['triggered_by']})"
    message.facts = [
        ("Start", f"{to_local(start, tz):%d.%m.%Y %H:%M}" if start else "nicht gestartet"),
        ("Dauer", duration_text((end or now_ms()) - start) if start else "-"),
        ("Versuch", f"{run['attempt']} von {run['max_attempts']}"),
        ("Auslöser", who),
    ]
    if kind == "deadline":
        message.facts.insert(0, ("Letzter Lauf heute", STATUS[run["status"]]))
    lines = []
    for step in steps[:MAX_STEPS]:
        detail = STATUS[step["status"]]
        if step["started_at"] and step["ended_at"]:
            detail += f", {duration_text(step['ended_at'] - step['started_at'])}"
        if step["status"] == "failed" and step["exit_code"] is not None:
            detail += f", Exit-Code {step['exit_code']}"
        lines.append(Line(f"{step['idx'] + 1}. {step['label']}: {detail}", bad=step["status"] == "failed"))
    if len(steps) > MAX_STEPS:
        lines.append(Line(f"und {count_text(len(steps) - MAX_STEPS, 'weiterer Schritt', 'weitere Schritte')}"))
    message.sections = [("Schritte", lines)]
    message.log = [LOG_TIME.sub("", t) for t in run["error_lines"] if t]
    message.links.insert(0, ("Lauf öffnen", _run_url(settings, run["id"])))
    return message


def test_message(settings: Settings) -> Message:
    return Message(
        "Testnachricht", "accent", "Hopper", "Testnachricht von Hopper", platform.node(),
        text="Wenn du das liest, funktioniert der Kanal.",
        log=["Beispiel - ERROR: So sehen Fehlerzeilen aus."],
        links=[("Hopper öffnen", _base(settings))],
    )  # fmt: skip


def summary_ok(data: dict[str, Any]) -> bool:
    return not (data["failed"] or data["deadlineMisses"] or data["slow"] or data["invalidJobs"])


def summary(settings: Settings, data: dict[str, Any]) -> Message:
    """data ist das Ergebnis von stats.summary()."""
    tz = zone(settings["timeZone"])
    ok = summary_ok(data)
    missed = len(data["deadlineMisses"])

    def clock(ms: int) -> str:
        return f"{to_local(ms, tz):%d.%m. %H:%M}"

    def run_line(entry: dict[str, Any], text: str) -> Line:
        return Line(text, entry["job"], _run_url(settings, entry["id"]))

    sections = [
        ("Fehlgeschlagen", [run_line(p, f"{clock(p['endedAt'])}, {p['message']}") for p in data["problems"]]),
        (
            "Frist verpasst",
            [Line(m["reason"], m["job"], _job_url(settings, m["job"])) for m in data["deadlineMisses"]],
        ),
        (
            "Langsamer als üblich",
            [
                run_line(s, f"{duration_text(s['durationMs'])} statt {duration_text(s['medianMs'])}, +{s['percent']} %")
                for s in data["slow"]
            ],
        ),
        ("Läuft gerade", [run_line(r, f"seit {clock(r['since'])}") for r in data["running"]]),
        ("Fehlerhafte Jobs", [Line("", name, _job_url(settings, name)) for name in data["invalidJobs"]]),
    ]
    problems = [
        text
        for number, text in (
            (data["failed"], f"{data['failed']} fehlgeschlagen"),
            (missed, count_text(missed, "Frist verpasst", "Fristen verpasst")),
            (len(data["slow"]), f"{len(data['slow'])} langsamer als üblich"),
            (len(data["invalidJobs"]), count_text(len(data["invalidJobs"]), "Job fehlerhaft", "Jobs fehlerhaft")),
        )
        if number
    ]
    runs = count_text(data["total"], "Lauf", "Läufe")
    return Message(
        "Alles in Ordnung" if ok else "Bitte ansehen",
        "good" if ok else "warning",
        "Die letzten 24 Stunden",
        f"Hopper: {runs}, alles in Ordnung" if ok else f"Hopper: {', '.join(problems)}",
        f"{to_local(data['until'], tz):%d.%m.%Y}, {platform.node()}",
        facts=[
            ("Läufe", str(data["total"])),
            ("Erfolgreich", str(data["success"])),
            ("Fehlgeschlagen", str(data["failed"])),
            ("Frist verpasst", str(missed)),
        ],
        text="Keine Fehler, keine verpassten Fristen, keine auffällig langsamen Läufe." if ok else "",
        sections=[(title, _shorten(lines)) for title, lines in sections],
        links=[("Übersicht öffnen", f"{_base(settings)}/#/"), ("Läufe öffnen", f"{_base(settings)}/#/runs")],
    )


def _shorten(lines: list[Line]) -> list[Line]:
    rest = len(lines) - MAX_STEPS
    return lines if rest <= 0 else [*lines[:MAX_STEPS], Line(f"und {rest} weitere")]


# --- Teams ------------------------------------------------------------------------------------


def teams_card(message: Message) -> dict[str, Any]:
    """Nachricht mit einer Adaptive Card, wie sie der Webhook aus Teams „Workflows“ erwartet."""

    def label(text: str, **style: Any) -> dict[str, Any]:
        return {"type": "TextBlock", "text": text, "wrap": True, "spacing": "None"} | style

    def plain(text: str, spacing: str = "None", **style: Any) -> dict[str, Any]:
        """Fremder Text. TextBlock würde Markdown darin auswerten, zum Beispiel Links aus einem Log."""
        run = {"type": "TextRun", "text": text[:300] + " …" if len(text) > 300 else text} | style
        return {"type": "RichTextBlock", "spacing": spacing, "inlines": [run]}

    def title(text: str) -> dict[str, Any]:
        return label(text, weight="Bolder", spacing="Medium", separator=True)

    head = [
        label(message.label, weight="Bolder", color=message.color.capitalize()),
        plain(message.heading, "Small", weight="Bolder", size="Large"),
    ]
    if message.sub:
        head.append(plain(message.sub, isSubtle=True, size="Small"))
    body: list[dict[str, Any]] = [{"type": "Container", "style": message.color, "bleed": True, "items": head}]
    if message.facts:
        columns = [
            {
                "type": "Column",
                "width": "stretch",
                "items": [label(name, isSubtle=True, size="Small"), plain(value, weight="Bolder")],
            }
            for name, value in message.facts
        ]
        body.append({"type": "ColumnSet", "spacing": "Medium", "columns": columns})
    if message.text:
        body.append(plain(message.text, "Medium"))
    for name, lines in message.sections:
        if not lines:
            continue
        body.append(title(name))
        for line in lines:
            if line.link:
                body.append(label(f"[{line.link}]({line.url})", spacing="Small"))
            if line.text:
                style = {"color": "Attention", "weight": "Bolder"} if line.bad else {}
                body.append(plain(line.text, "None" if line.link else "Small", **style))
    if message.log:
        rows = [plain(t, "Small", fontType="Monospace", size="Small") for t in message.log[:MAX_LINES]]
        if (more := len(message.log) - MAX_LINES) > 0:
            rows.append(label(f"und {count_text(more, 'weitere Zeile', 'weitere Zeilen')} im Log", isSubtle=True))
        body += [
            title("Fehler im Log"),
            {"type": "Container", "style": "emphasis", "spacing": "Small", "items": rows},
        ]
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.5",
        "msteams": {"width": "Full"},
        "fallbackText": message.subject,
        "body": body,
        "actions": [{"type": "Action.OpenUrl", "title": name, "url": url} for name, url in message.links],
    }
    return {
        "type": "message",
        "summary": message.subject,
        "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}
        ],
    }


# --- E-Mail -----------------------------------------------------------------------------------


def mail_text(message: Message) -> str:
    """Für Programme, die kein HTML anzeigen."""
    parts = [f"{message.label}: {message.heading}\n{message.sub}"]
    parts.append("\n".join(f"{name}: {value}" for name, value in message.facts))
    parts.append(message.text)
    for name, lines in message.sections:
        if lines:
            parts.append("\n".join([f"{name}:", *(f"- {' '.join(filter(None, (r.link, r.text)))}" for r in lines)]))
    parts.append("\n".join(message.log))
    parts.append("\n".join(f"{name}: {url}" for name, url in message.links))
    return "\n\n".join(p for p in parts if p.strip()) + "\n"


def mail_html(message: Message) -> str:
    """Stile direkt am Element und Tabellen: Outlook kennt nicht mehr."""
    color = COLORS[message.color]
    out = [
        "<div style='font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#1b2430;max-width:680px'>",
        f"<p style='margin:0;color:{color};font-weight:bold'>{escape(message.label)}</p>",
        f"<h2 style='margin:2px 0;font-size:20px'>{escape(message.heading)}</h2>",
        f"<p style='margin:0 0 14px;color:#5b6675'>{escape(message.sub)}</p>",
    ]
    if message.facts:
        rows = "".join(
            f"<tr><td style='padding:2px 16px 2px 0;color:#5b6675'>{escape(name)}</td><td>{escape(value)}</td></tr>"
            for name, value in message.facts
        )
        out.append(f"<table style='font-size:14px;border-collapse:collapse'>{rows}</table>")
    if message.text:
        out.append(f"<p>{escape(message.text)}</p>")
    for name, lines in message.sections:
        if not lines:
            continue
        out.append(f"<p style='margin:16px 0 4px;font-weight:bold'>{escape(name)}</p>")
        for line in lines:
            link = f"<a href='{escape(line.url)}'>{escape(line.link)}</a> " if line.link else ""
            style = f";color:{COLORS['attention']};font-weight:bold" if line.bad else ""
            out.append(f"<p style='margin:2px 0{style}'>{link}{escape(line.text)}</p>")
    if message.log:
        text = escape("\n".join(message.log))
        out.append("<p style='margin:16px 0 4px;font-weight:bold'>Fehler im Log</p>")
        out.append(
            f"<pre style='background:#f2f4f7;padding:10px;font-size:12px;white-space:pre-wrap;margin:0'>{text}</pre>"
        )
    links = " &nbsp; ".join(f"<a href='{escape(url)}'>{escape(name)}</a>" for name, url in message.links)
    out.append(f"<p style='margin-top:18px'>{links}</p></div>")
    return "".join(out)
