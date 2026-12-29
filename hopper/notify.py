"""Meldungen an Teams und per E-Mail.

Planer und Worker schreiben nur Ereignisse in die Datenbank. Der Notifier liest sie in einem eigenen
Thread und verschickt sie. So hält ein hängender Mailserver keinen Job auf, und nichts geht verloren,
wenn der Server gerade neu startet.

Zustand in der Datenbank:
  notify_event   bis zu diesem Ereignis ist alles in der Warteschlange
  notify_queue   was noch zu senden ist: Ereignis, Kanal, Versuche, nächster Versuch
"""

from __future__ import annotations

import http.client
import json
import logging
import smtplib
import ssl
import urllib.error
import urllib.request
from datetime import datetime, time, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any

from . import messages, stats
from .clock import DAY, MINUTE, count_text, to_local, zone
from .errors import UserError
from .jobs import Job
from .messages import Message
from .schedule import HHMM, int_list
from .settings import Settings
from .store import Store
from .vault import SMTP_PASSWORD, TEAMS_DEFAULT, TEAMS_PREFIX, Vault

EVENTS = {
    "lauf-fehler": "failed",
    "lauf-verloren": "lost",
    "lauf-lange": "longrun",
    "wartezeit-ueberschritten": "waittimeout",
    "frist-verpasst": "deadline",
    "lauf-ok": "success",
}
NAMES = {"teams": "Teams", "email": "E-Mail"}
SUMMARY = 0  # steht in der Warteschlange anstelle einer Ereignis-Nummer
RETRY_MINUTES = (1, 5, 15, 60)
MAX_AGE = DAY / 2  # war der Server länger aus, sind ältere Meldungen nicht mehr hilfreich
SUMMARY_WINDOW = timedelta(hours=3)
TIMEOUT_SECONDS = 20

log = logging.getLogger("hopper")


class DeliveryError(UserError):
    """Der Empfänger ist gerade nicht erreichbar. Ein neuer Versuch kann helfen."""


# --- Senden -----------------------------------------------------------------------------------


def send_teams(vault: Vault, message: Message, channel: str = "") -> None:
    url = vault.get(TEAMS_PREFIX + channel if channel else TEAMS_DEFAULT)
    if not url:
        raise UserError(
            f"Teams-Kanal '{channel}' ist nicht eingerichtet." if channel else "Teams-Webhook-URL ist nicht hinterlegt."
        )
    data = json.dumps(messages.teams_card(message), ensure_ascii=False).encode()
    try:
        request = urllib.request.Request(url, data, {"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
            pass
    except urllib.error.HTTPError as e:
        e.close()
        raise DeliveryError(f"Teams lehnt die Nachricht ab (HTTP {e.code}).") from None
    except (OSError, http.client.HTTPException) as e:
        # Die Webhook-Adresse ist geheim und darf in keinem Fehlertext stehen
        raise DeliveryError(f"Teams ist nicht erreichbar: {getattr(e, 'reason', None) or type(e).__name__}") from None
    except ValueError:
        raise UserError("Die Teams-Webhook-URL ist ungültig.") from None


def send_mail(settings: Settings, vault: Vault, message: Message, to: list[str]) -> list[str]:
    """to leer = Standard-Empfänger. Ergebnis: an wen die Mail ging."""
    config = settings["notify"]["email"]
    to = to or [t for t in config["to"] if t]
    if not (config["smtpHost"] and config["from"] and to):
        raise UserError("SMTP-Server, Absender oder Empfänger fehlen.")
    mail = EmailMessage()
    try:
        mail["Subject"], mail["From"], mail["To"] = message.subject, config["from"], ", ".join(to)
    except ValueError as e:
        raise UserError(f"Absender oder Empfänger ist ungültig: {e}") from None
    mail["Date"] = formatdate(localtime=True)
    mail["Message-ID"] = make_msgid(domain=config["from"].rpartition("@")[2].strip("> ") or None)
    mail["Auto-Submitted"] = "auto-generated"  # sonst antworten Abwesenheitsnotizen
    mail.set_content(messages.mail_text(message))
    mail.add_alternative(messages.mail_html(message), subtype="html")

    tls = ssl.create_default_context()
    # Firmeneigene Zertifizierungsstellen erfüllen die strenge Prüfung ab Python 3.13 oft nicht.
    # Kette und Hostname werden weiter geprüft.
    tls.verify_flags &= ~ssl.VERIFY_X509_STRICT
    host, port = config["smtpHost"], int(config["smtpPort"])
    try:
        if config["useSsl"] and port == 465:  # verschlüsselt von Anfang an, sonst STARTTLS
            server: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_SECONDS, context=tls)
        else:
            server = smtplib.SMTP(host, port, timeout=TIMEOUT_SECONDS)
        with server:
            if config["useSsl"] and port != 465:
                server.starttls(context=tls)
            if config["user"]:
                server.login(config["user"], vault.get(SMTP_PASSWORD))
            refused = server.send_message(mail)
    except (OSError, smtplib.SMTPException) as e:
        raise DeliveryError(f"Mailserver {host}:{port}: {_smtp_text(e)}") from None
    if refused:
        # Nicht wiederholen: Die übrigen Empfänger haben die Mail schon
        raise UserError(f"Der Mailserver hat diese Empfänger abgelehnt: {', '.join(refused)}")
    return to


def _smtp_text(e: Exception) -> str:
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return f"Empfänger abgelehnt: {', '.join(e.recipients)}"
    if isinstance(e, smtplib.SMTPResponseException):
        reply = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else e.smtp_error
        return f"{e.smtp_code} {reply}"
    return str(e) or type(e).__name__


def _send(
    settings: Settings, vault: Vault, channel: str, message: Message, teams_channel: str, email_to: list[str]
) -> str:
    """Ergebnis: wohin gesendet wurde, für das Protokoll."""
    if channel == "teams":
        send_teams(vault, message, teams_channel)
        return f"teams ({teams_channel})" if teams_channel else "teams"
    send_mail(settings, vault, message, email_to)
    return f"email ({', '.join(email_to)})" if email_to else "email"


def _summary_target(settings: Settings) -> tuple[str, list[str]]:
    return settings["summary"]["teamsChannel"], [t for t in settings["summary"]["emailTo"] if t]


def _switched_off(settings: Settings, channel: str) -> str:
    if settings["notify"][channel]["enabled"]:
        return ""
    return f"{NAMES[channel]} ist unter Benachrichtigungen ausgeschaltet."


def send_summary_now(settings: Settings, vault: Vault, store: Store, jobs: list[Job], now: int) -> list[str]:
    """Von Hand ausgelöst. Fehler einzelner Kanäle stehen mit im Ergebnis."""
    message = messages.summary(settings, stats.summary(store, jobs, now))
    sent, errors = [], []
    for channel in settings["summary"]["channels"]:
        try:
            if text := _switched_off(settings, channel):
                raise UserError(text)
            sent.append(_send(settings, vault, channel, message, *_summary_target(settings)))
        except UserError as e:
            errors.append(f"{channel}: {e}")
    if not sent:
        raise UserError("\n".join(errors) or "Für die Zusammenfassung ist kein Kanal gewählt.")
    return sent + [f"Fehler {e}" for e in errors]


# --- Warteschlange ----------------------------------------------------------------------------


class Notifier:
    def __init__(self, store: Store) -> None:
        self.store = store

    def tick(self, settings: Settings, jobs: list[Job], now: int) -> None:
        self._collect(settings, jobs, now)
        self._plan_summary(settings, jobs, now)
        vault = Vault(settings.root)
        for item in [i for i in self._queue() if i["at"] <= now]:
            self._deliver(item, settings, vault, jobs, now)

    def _queue(self) -> list[dict[str, Any]]:
        return self.store.get_state("notify_queue", [])

    def _add(self, what: int, channels: list[str], now: int) -> None:
        added = [{"event": what, "channel": c, "tries": 0, "at": now} for c in channels]
        self.store.set_state("notify_queue", self._queue() + added)

    def _collect(self, settings: Settings, jobs: list[Job], now: int) -> None:
        """Neue Ereignisse einreihen. Ausgeschaltete Kanäle holen später nichts nach."""
        last = self.store.get_state("notify_event")
        if last == self.store.last_event_id():
            return
        with self.store.transaction():
            newest = self.store.last_event_id()  # ab hier schreibt niemand sonst
            for event in self.store.events_after(last, list(EVENTS)) if last is not None else []:
                if event["at"] < now - MAX_AGE:
                    continue
                target = self._target(event, jobs)
                if not target or (event["kind"] == "lauf-ok" and not target["alarmOnSuccess"]):
                    continue
                channels = [c for c in target["alarm"] if c in NAMES and settings["notify"][c]["enabled"]]
                self._add(event["id"], channels, now)
            self.store.set_state("notify_event", newest)

    def _target(self, event: dict[str, Any], jobs: list[Job]) -> dict[str, Any] | None:
        """Kanäle und Empfänger: aus dem Lauf, bei einer Frist aus dem Job von heute."""
        run = self.store.run(event["run_id"]) if event["run_id"] else None
        job = next((j.data for j in jobs if j.name == event["job"]), None)
        if event["kind"] == "frist-verpasst" and job:
            return job
        return run["job_snapshot"] if run else job

    def _plan_summary(self, settings: Settings, jobs: list[Job], now: int) -> None:
        config = settings["summary"]
        local = to_local(now, zone(settings["timeZone"]))
        today = local.date().isoformat()
        if not (
            config["enabled"]
            and HHMM.fullmatch(config["time"])
            and local.isoweekday() in int_list(config["days"], 1, 7)
        ):
            return
        due = datetime.combine(local.date(), time.fromisoformat(config["time"]))
        if local < due or self.store.get_state("summary_last") == today:
            return
        with self.store.transaction():
            self.store.set_state("summary_last", today)
            if local > due + SUMMARY_WINDOW:  # am Nachmittag hilft die Zusammenfassung vom Morgen nicht mehr
                return
            data = stats.summary(self.store, jobs, now)
            if config["skipIfOk"] and messages.summary_ok(data) and not data["running"]:
                return
            for channel in config["channels"]:
                if text := _switched_off(settings, channel):
                    self.store.add_event(now, "zusammenfassung-fehler", text=text)
                else:
                    self._add(SUMMARY, [channel], now)

    def _deliver(self, item: dict[str, Any], settings: Settings, vault: Vault, jobs: list[Job], now: int) -> None:
        event = self.store.event(item["event"]) if item["event"] != SUMMARY else None
        about = {"job": event["job"], "run_id": event["run_id"]} if event else {}
        name = "alarm" if event else "zusammenfassung"
        try:
            if event:
                target = self._target(event, jobs)
                if not target:  # Lauf und Job inzwischen gelöscht
                    self._finish(item)
                    return
                run = self.store.run(event["run_id"]) if event["run_id"] else None
                steps = self.store.steps(run["id"]) if run else []
                message = messages.alarm(settings, EVENTS[event["kind"]], event["job"], event["text"], run, steps)
                where = target["alarmTeamsChannel"], target["alarmEmailTo"]
            else:
                message = messages.summary(settings, stats.summary(self.store, jobs, now))
                where = _summary_target(settings)
            sent = _send(settings, vault, item["channel"], message, *where)
        except DeliveryError as e:
            text = f"{NAMES[item['channel']]}: {e}"
            if item["tries"] < len(RETRY_MINUTES):
                wait = RETRY_MINUTES[item["tries"]]
                self._finish(item, item | {"tries": item["tries"] + 1, "at": now + wait * MINUTE})
                text += f" Neuer Versuch in {count_text(wait, 'Minute', 'Minuten')}."
            else:
                self._finish(item)
                text += " Aufgegeben."
            self.store.add_event(now, f"{name}-fehler", text=text, **about)
            log.warning("Meldung nicht gesendet: %s", text)
        except Exception as e:
            # Auch bei einem unerwarteten Fehler aus der Warteschlange nehmen, sonst blockiert er sie für immer
            self._finish(item)
            text = str(e) if isinstance(e, UserError) else f"{type(e).__name__}: {e}"
            self.store.add_event(now, f"{name}-fehler", text=f"{NAMES[item['channel']]}: {text}", **about)
            if not isinstance(e, UserError):
                log.exception("Fehler beim Senden einer Meldung")
        else:
            self._finish(item)
            self.store.add_event(now, f"{name}-gesendet", text=sent, **about)

    def _finish(self, item: dict[str, Any], again: dict[str, Any] | None = None) -> None:
        """Nimmt einen Eintrag aus der Warteschlange oder ersetzt ihn durch den nächsten Versuch."""
        rest = [i for i in self._queue() if i != item]
        self.store.set_state("notify_queue", rest + ([again] if again else []))
