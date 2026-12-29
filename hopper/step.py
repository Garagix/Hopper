"""Führt einen API- oder DB-Schritt aus: python -m hopper.step <Ordner> <Lauf-ID> <Schritt ab 0>

Der Worker startet dafür einen eigenen Prozess. So wirken Zeitlimit und Abbruch genau wie bei hop-run,
und ein abstürzender Datenbank-Treiber trifft nur diesen Schritt. Die Ausgabe landet im Log.

Exit-Codes: 0 = ok, 1 = Fehler, 124 = Zeitlimit.
"""

from __future__ import annotations

import base64
import http.client
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import database
from .clock import now_ms, to_local, zone
from .connections import Connections
from .errors import UserError
from .hop import Command, step_parameters
from .settings import Settings
from .store import Store
from .tls import tls_context
from .vault import Vault

TIMEOUT_VARIABLE = "HOPPER_TIMEOUT_SECONDS"
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.\-]*)\}")
MAX_ANSWER = 4000


def step_command(settings: Settings, run_id: str, idx: int, timeout: int) -> Command:
    """timeout: Sekunden, die dem Schritt noch bleiben, 0 = ohne Limit."""
    return Command(
        args=[sys.executable, "-P", "-m", "hopper.step", str(settings.root), run_id, str(idx)],
        env={
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
            "PYTHONUTF8": "1",
            TIMEOUT_VARIABLE: str(timeout),
        },
        cwd=settings.root,
        display="",
    )


def expand(text: str, variables: dict[str, str]) -> str:
    """${NAME} durch Parameter ersetzen. Unbekannte bleiben stehen und fallen so im Log auf."""
    return VARIABLE.sub(lambda m: variables.get(m[1], m[0]), text)


def status_expected(spec: str, status: int) -> bool:
    for part in (spec or "200-299").split(","):
        low, _, high = part.partition("-")
        if int(low) <= status <= int(high or low):
            return True
    return False


def authorization(c: dict[str, Any]) -> str:
    if c.get("value"):  # alte Form: fertiger Header
        return str(c["value"])
    match c["auth"]:
        case "bearer":
            return f"Bearer {c['token']}"
        case "basic":
            return "Basic " + base64.b64encode(f"{c['user']}:{c['password']}".encode()).decode()
        case _:
            return str(c["token"])


class Step:
    def __init__(self, settings: Settings, run: dict[str, Any], idx: int, timeout: int) -> None:
        self.tz = zone(settings["timeZone"])
        job = run["job_snapshot"]
        self.step: dict[str, Any] = job["steps"][idx]
        self.timeout = timeout
        # Werte für ${NAME}: Parameter des Jobs und des Starts
        self.variables = step_parameters(job, {"parameters": {}}, run["parameters"])
        self.connections = Connections(Vault(settings.root))

    def log(self, source: str, text: str) -> None:
        stamp = to_local(now_ms(), self.tz).strftime("%Y/%m/%d %H:%M:%S")
        for line in text.splitlines() or [""]:
            print(f"{stamp} - {source} - {line}", flush=True)

    def run(self) -> int:
        try:
            return self.call_api() if self.step["type"] == "http" else self.call_procedure()
        except database.QueryTimeout:
            self.log("DB", "FEHLER: Zeitlimit erreicht, die Datenbank hat die Prozedur abgebrochen.")
            return 124
        except (UserError, database.Failed) as e:
            self.log("DB" if self.step["type"] == "sql" else "API", f"FEHLER: {e}")
            return 1

    # --- API ---

    def call_api(self) -> int:
        step, variables = self.step, dict(self.variables)
        for key, value in step["parameters"].items():
            variables[key] = expand(str(value), variables)
        url = expand(step["url"], variables)
        if "${" in url:
            self.log("API", f"WARNUNG: Unbekannte Variable in der URL: {url}")
        if not re.match(r"https?://", url, re.IGNORECASE):
            raise UserError(f"Die URL muss mit http:// oder https:// beginnen: {url}")
        body = expand(str(step["body"]), variables) if step["method"] != "GET" else ""
        headers = {k: expand(str(v), variables) for k, v in step["headers"].items()}
        try:
            request = urllib.request.Request(
                quote(url, safe="%/:=&?~#+!$,;'@()*[]"), body.encode() if body else None, headers, method=step["method"]
            )
        except ValueError as e:
            raise UserError(f"Die URL ist ungültig: {e}") from None
        if body and not request.has_header("Content-type"):
            kind = "application/json" if body.lstrip().startswith(("{", "[")) else "text/plain"
            request.add_header("Content-Type", f"{kind}; charset=utf-8")
        if step["connection"]:
            # Nicht an ein anderes Ziel weitergeben, wenn die API umleitet
            request.add_unredirected_header("Authorization", authorization(self.connections.find(step["connection"])))
        used = f" (Verbindung {step['connection']})" if step["connection"] else ""
        self.log("API", f"{step['method']} {url}{used}")

        started = time.monotonic()
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls_context()))
        try:
            try:
                response = opener.open(request, timeout=self.timeout or None)
            except urllib.error.HTTPError as e:
                response = e  # auch 404 und 500 sind Antworten
            with response:
                status = response.status
                data = response.read(MAX_ANSWER * 4 + 1)
                charset = response.headers.get_content_charset() or "utf-8"
        except TimeoutError:
            raise UserError(f"Keine Antwort nach {self.timeout} Sekunden.") from None
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise UserError(f"Kein Aufruf möglich: {getattr(e, 'reason', None) or e or type(e).__name__}") from None
        self.log("API", f"Antwort: HTTP {status} nach {_milliseconds(started)} ms")
        try:
            text = data.decode(charset, errors="replace").strip()
        except LookupError:
            text = data.decode(errors="replace").strip()
        if text:
            self.log("API", f"Inhalt: {text[:MAX_ANSWER]}{' … (gekürzt)' if len(text) > MAX_ANSWER else ''}")
        if not status_expected(step["expectStatus"], status):
            self.log("API", f"FEHLER: HTTP {status}, erwartet war {step['expectStatus'] or '200-299'}.")
            return 1
        return 0

    # --- Datenbank ---

    def call_procedure(self) -> int:
        step = self.step
        db = database.connect(self.connections.find(step["connection"]), lambda text: self.log("DB", text))
        try:
            self.log("DB", f"Verbunden mit {step['connection']} ({db.describe()})")
            parameters = {k: expand(str(v), self.variables) for k, v in step["parameters"].items()}
            shown = ", ".join(f"{k}={v}" for k, v in parameters.items())
            self.log("DB", f"Starte Prozedur {step['procedure']}{' mit ' if shown else ''}{shown}")
            started = time.monotonic()
            # Etwas früher als der Worker: Nur so endet die Arbeit auch in der Datenbank.
            # Nach einem beendeten Prozess rechnet Oracle sonst weiter, bis die Prozedur fertig ist.
            limit = max(5, self.timeout - 15) if self.timeout else 0
            returned = db.call(step["procedure"], parameters, limit)
            result = "" if returned is None else f", Rückgabewert {returned}"
            self.log("DB", f"Fertig nach {_milliseconds(started)} ms{result}.")
            if returned:
                self.log("DB", f"FEHLER: Prozedur meldet Rückgabewert {returned} (0 = ok).")
                return 1
            return 0
        finally:
            db.close()


def _milliseconds(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def main(root: str, run_id: str, idx: str) -> int:
    settings = Settings.load(root)
    store = Store(settings.database)
    run = store.run(run_id)
    store.close()
    if not run:
        print(f"FEHLER: Lauf {run_id} gibt es nicht.")
        return 1
    return Step(settings, run, int(idx), int(os.environ.get(TIMEOUT_VARIABLE) or 0)).run()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(main(*sys.argv[1:]))
