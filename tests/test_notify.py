import json
import socketserver
import threading
from email import message_from_bytes, policy
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hopper import messages, notify, runs, stats
from hopper.clock import DAY, MINUTE, from_local, now_ms, to_local, zone
from hopper.errors import UserError
from hopper.notify import Notifier
from hopper.vault import SMTP_PASSWORD, TEAMS_DEFAULT, TEAMS_PREFIX, Vault

MAIL = {
    "enabled": True,
    "smtpHost": "127.0.0.1",
    "smtpPort": 1,
    "from": "hopper@firma.example",
    "to": ["it@firma.example"],
}


class FakeTeams(HTTPServer):
    def __init__(self):
        self.status = 202
        self.cards = []
        super().__init__(("127.0.0.1", 0), FakeTeams.Handler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}/geheim"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.server.status == 202:
                self.server.cards.append((self.path, body))
            self.send_response(self.server.status)
            self.end_headers()

        def log_message(self, *args):
            pass


class FakeMailServer(socketserver.ThreadingTCPServer):
    def __init__(self):
        self.mails = []
        self.logins = []
        super().__init__(("127.0.0.1", 0), FakeMailServer.Handler)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            def say(text):
                self.wfile.write(text.encode() + b"\r\n")

            say("220 test")
            recipients = []
            while line := self.rfile.readline().decode().strip():
                word = line.split()[0].upper()
                if word == "EHLO":
                    say("250-test\r\n250 AUTH PLAIN")
                elif word == "AUTH":
                    self.server.logins.append(line)
                    say("235 ok")
                elif word == "RCPT":
                    recipients.append(line)
                    say("250 ok")
                elif word == "DATA":
                    say("354 los")
                    data = b""
                    while (row := self.rfile.readline()) != b".\r\n":
                        data += row
                    self.server.mails.append((recipients, message_from_bytes(data, policy=policy.default)))
                    say("250 ok")
                elif word == "QUIT":
                    say("221 bye")
                    return
                else:
                    say("250 ok")


def _serve(server):
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def teams(env):
    for server in _serve(FakeTeams()):
        Vault(env.root).set(TEAMS_DEFAULT, server.url)
        yield server


@pytest.fixture
def mailserver():
    yield from _serve(FakeMailServer())


@pytest.fixture
def notifier(env):
    env.job("a")
    env.configure(notify={"teams": {"enabled": True}})
    notifier = Notifier(env.store)
    tick(env, notifier)  # erster Takt: Vorhandenes wird nicht mehr gemeldet
    return notifier


def tick(env, notifier, now=0):
    notifier.tick(env.settings, env.jobs(), now or now_ms())


def end_run(env, kind="lauf-fehler", status="failed", at=0, name="a", **columns):
    job = next(j for j in env.jobs() if j.name == name)
    at = at or now_ms()
    run_id = runs.enqueue(env.store, env.settings, job, "cron", "Zeitplan", now=at - 5 * MINUTE)
    columns = {"message": "Fehlgeschlagen nach 1 Versuch.", "attempt": 1} | columns
    env.store.update_run(run_id, status=status, started_at=at - 4 * MINUTE, ended_at=at, **columns)
    env.store.update_step(run_id, 0, status=status, started_at=at - 4 * MINUTE, ended_at=at, exit_code=1)
    env.store.add_event(at, kind, job=name, run_id=run_id, text=columns["message"])
    return run_id


def events(env, kind):
    return [e for e in env.store.events() if e["kind"] == kind]


def card_text(body):
    return json.dumps(body, ensure_ascii=False)


def test_failed_run_is_reported_once(env, notifier, teams):
    run_id = end_run(env, error_lines=["2026/12/29 06:00:01 - Lesen - ERROR: ORA-12170 [klick](http://boese.example)"])
    tick(env, notifier)
    tick(env, notifier)
    [(path, body)] = teams.cards
    [attachment] = body["attachments"]
    card = attachment["content"]
    assert path == "/geheim" and attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert card["body"][0]["style"] == "attention"
    assert card["actions"][0] == {
        "type": "Action.OpenUrl", "title": "Lauf öffnen", "url": f"http://localhost:8080/#/runs/{run_id}",
    }  # fmt: skip
    assert "1. ok.hwf: fehlgeschlagen, 4 min 00 s, Exit-Code 1" in card_text(card)
    # Fremder Text steht nie in einem TextBlock: Der würde Markdown auswerten
    log = card["body"][-1]["items"][0]
    assert log["type"] == "RichTextBlock"
    assert log["inlines"][0]["text"] == "Lesen - ERROR: ORA-12170 [klick](http://boese.example)"
    assert events(env, "alarm-gesendet")[0]["run_id"] == run_id


@pytest.mark.parametrize(
    ("kind", "status", "job", "count"),
    [
        ("lauf-ok", "success", {}, 0),
        ("lauf-ok", "success", {"alarmOnSuccess": True}, 1),
        ("lauf-lange", "running", {}, 1),
        ("wartezeit-ueberschritten", "skipped", {}, 1),
        ("lauf-uebersprungen", "skipped", {}, 0),
        ("lauf-abgebrochen", "aborted", {}, 0),
        ("lauf-verloren", "lost", {}, 1),
        ("lauf-fehler", "failed", {"alarm": ["email"]}, 0),
        ("lauf-fehler", "failed", {"alarm": []}, 0),
    ],
)
def test_who_gets_a_message(env, notifier, teams, kind, status, job, count):
    env.job("a", **job)
    end_run(env, kind, status)
    tick(env, notifier)
    assert len(teams.cards) == count
    assert notifier._queue() == []


def test_job_has_its_own_channel(env, notifier, teams):
    Vault(env.root).set(TEAMS_PREFIX + "Vertrieb", teams.url + "/vertrieb")
    env.job("a", alarmTeamsChannel="Vertrieb")
    end_run(env)
    env.job("b", alarmTeamsChannel="Weg")
    end_run(env, name="b")
    tick(env, notifier)
    assert [path for path, _ in teams.cards] == ["/geheim/vertrieb"]
    assert events(env, "alarm-fehler")[0]["text"] == "Teams: Teams-Kanal 'Weg' ist nicht eingerichtet."
    a, b = env.jobs()
    assert a.warnings == [] and "'Weg' ist nicht eingerichtet" in b.warnings[0] and not b.errors


def test_retry_until_teams_is_back(env, notifier, teams):
    teams.status = 503
    now = now_ms()
    end_run(env, at=now)
    tick(env, notifier, now)
    [error] = events(env, "alarm-fehler")
    assert error["text"] == "Teams: Teams lehnt die Nachricht ab (HTTP 503). Neuer Versuch in 1 Minute."
    teams.status = 202
    tick(env, notifier, now + MINUTE // 2)
    assert teams.cards == []
    tick(env, Notifier(env.store), now + MINUTE)  # auch nach einem Neustart
    assert len(teams.cards) == 1 and notifier._queue() == []


def test_gives_up_and_never_shows_the_webhook(env, notifier, teams):
    Vault(env.root).set(TEAMS_DEFAULT, "http://127.0.0.1:1/geheim")
    now = now_ms()
    end_run(env, at=now)
    for minutes in (0, 1, 6, 21, 81, 200):
        tick(env, notifier, now + minutes * MINUTE)
    errors = [e["text"] for e in events(env, "alarm-fehler")]
    assert len(errors) == 5 and errors[0].endswith("Aufgegeben.") and not notifier._queue()
    assert not any("geheim" in e for e in errors)


def test_nothing_is_sent_later(env, notifier, teams):
    """Weder nach dem Einschalten eines Kanals noch nach einem langen Ausfall."""
    env.configure()
    end_run(env)
    tick(env, notifier)
    env.configure(notify={"teams": {"enabled": True}})
    end_run(env, at=now_ms() - DAY)
    tick(env, notifier)
    assert teams.cards == []


def test_missed_deadline_without_run(env, notifier, teams):
    env.store.add_event(now_ms(), "frist-verpasst", job="a", text="Frist 06:30 Uhr verpasst. Kein Lauf.")
    env.store.add_event(now_ms(), "frist-verpasst", job="geloescht", text="x")
    tick(env, notifier)
    [(_, body)] = teams.cards
    assert "Frist 06:30 Uhr verpasst. Kein Lauf." in card_text(body)
    assert [a["title"] for a in body["attachments"][0]["content"]["actions"]] == ["Job öffnen"]


def test_mail(env, notifier, mailserver):
    port = mailserver.server_address[1]
    env.configure(notify={"email": MAIL | {"smtpPort": port, "user": "dienst"}})
    Vault(env.root).set(SMTP_PASSWORD, "geheim")
    env.job("a", alarmEmailTo=["x@firma.example", "y@firma.example"])
    end_run(env, message="Fehler bei <Kunde> & Größe", error_lines=["<script>alert(1)</script>"])
    tick(env, notifier)
    assert not events(env, "alarm-fehler")
    [(recipients, mail)] = mailserver.mails
    assert len(recipients) == 2 and len(mailserver.logins) == 1
    assert mail["Subject"] == "Fehlgeschlagen: a" and mail["To"] == "x@firma.example, y@firma.example"
    text, html = (mail.get_body([kind]).get_content() for kind in ("plain", "html"))
    assert "Fehler bei <Kunde> & Größe" in text
    assert "Fehler bei &lt;Kunde&gt; &amp; Größe" in html and "<script>" not in html


def test_mail_errors_are_readable(env):
    env.configure(notify={"email": MAIL})
    message = messages.test_message(env.settings)
    with pytest.raises(notify.DeliveryError, match="Mailserver 127.0.0.1:1:"):
        notify.send_mail(env.settings, Vault(env.root), message, [])
    env.configure(notify={"email": MAIL | {"from": "a@b.example\nBcc: x@y.example"}})
    with pytest.raises(UserError, match="Absender oder Empfänger ist ungültig"):
        notify.send_mail(env.settings, Vault(env.root), message, [])


def summary_settings(env, **values):
    env.configure(
        notify={"teams": {"enabled": True}},
        summary={"enabled": True, "time": "07:00", "days": [1, 2, 3, 4, 5, 6, 7], "channels": ["teams"]} | values,
    )


def at(env, hour, minute=0, days=0):
    tz = zone(env.settings["timeZone"])
    return from_local(
        to_local(now_ms() + days * DAY, tz).replace(hour=hour, minute=minute, second=0, microsecond=0), tz
    )


def test_summary_once_a_day(env, notifier, teams):
    summary_settings(env)
    for hour, minute in ((6, 59), (7, 0), (7, 1), (9, 0)):
        tick(env, notifier, at(env, hour, minute))
    assert len(teams.cards) == 1
    tick(env, notifier, at(env, 11, days=1))  # Server war am Morgen aus
    assert len(teams.cards) == 1
    tick(env, notifier, at(env, 8, days=2))
    assert len(teams.cards) == 2


def test_summary_can_stay_quiet(env, notifier, teams):
    summary_settings(env, skipIfOk=True)
    tick(env, notifier, at(env, 7))
    assert teams.cards == []
    end_run(env, "lauf-ok", at=at(env, 6, days=1))
    tick(env, notifier, at(env, 7, days=1))
    assert teams.cards[-1][1]["summary"] == "Hopper: 1 fehlgeschlagen"


def test_summary_text(env, notifier):
    end_run(env)
    env.store.add_event(now_ms(), "frist-verpasst", job="a", text="Frist 06:30 Uhr verpasst.")
    message = messages.summary(env.settings, stats.summary(env.store, env.jobs(), now_ms()))
    assert message.subject == "Hopper: 1 fehlgeschlagen, 1 Frist verpasst"
    text = messages.mail_text(message)
    assert "- a Frist 06:30 Uhr verpasst." in text and "Langsamer" not in text


def test_large_card_stays_below_the_limit(env, notifier):
    env.job("a", steps=[{"file": "ok.hwf", "name": "S" * 200}] * 60)
    run_id = end_run(env, error_lines=["x" * 5000] * 40)
    run, steps = env.store.run(run_id), env.store.steps(run_id)
    message = messages.alarm(env.settings, "failed", "a", "Text", run, steps)
    assert len(json.dumps(messages.teams_card(message), ensure_ascii=False).encode()) < 28_000
