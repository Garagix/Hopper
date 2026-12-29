"""Verbindungen: benannte Zugangsdaten für API- und DB-Schritte, verschlüsselt abgelegt (siehe vault.py)."""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any

from .errors import UserError
from .vault import CONNECTION_PREFIX, NAME, Vault

if TYPE_CHECKING:
    from .jobs import Job

KINDS = {
    "sqlserver": "SQL Server",
    "oracle": "Oracle",
    "postgresql": "PostgreSQL",
    "mysql": "MySQL",
    "odbc": "ODBC (z. B. DB2)",
    "http": "API (Authorization-Header)",
}
# Mögliche Anmeldungen, die erste ist der Standard
LOGINS = {
    "sqlserver": ("windows", "password"),
    "oracle": ("password", "os"),
    "postgresql": ("password",),
    "mysql": ("password",),
    "odbc": ("password", "none"),
    "http": ("bearer", "basic", "header"),
}
DEFAULT_PORT = {"oracle": "1521", "postgresql": "5432", "mysql": "3306"}
PUBLIC_FIELDS = ("server", "port", "database", "auth", "user", "options", "trustServerCertificate")
SECRET_FIELDS = ("password", "token")
OWN_FIELD = re.compile(
    r"(password|pwd|user ?id|uid|user|integrated security|trusted_connection|data source|server|host|dsn)",
    re.IGNORECASE,
)


def parse_options(text: str) -> dict[str, str]:
    options = {}
    for part in filter(None, (p.strip() for p in text.split(";"))):
        key, equals, value = part.partition("=")
        if not equals or not key.strip():
            raise UserError("Weitere Optionen: Format Schlüssel=Wert;Schlüssel=Wert.")
        if OWN_FIELD.fullmatch(key.strip()):
            raise UserError(f"Weitere Optionen: '{key.strip()}' bitte in den eigenen Feldern angeben.")
        options[key.strip()] = value.strip()
    return options


def _target(c: dict[str, Any]) -> str:
    """Kurzbeschreibung ohne Geheimnisse, z. B. "sql01 / dwh"."""
    if c.get("value"):
        return "(alte Form: Connection-String)"
    if c["kind"] == "http":
        return {"bearer": "Bearer-Token", "basic": f"Basic ({c.get('user')})", "header": "eigener Header-Wert"}[
            c["auth"]
        ]
    server, database = c.get("server", ""), c.get("database", "")
    if c["kind"] == "odbc":
        return server
    if c["kind"] == "oracle" and not server:
        return f"TNS {database}"
    port = c.get("port") or DEFAULT_PORT.get(c["kind"], "")
    return f"{server}{':' if port else ''}{port} / {database}"


class Connections:
    def __init__(self, vault: Vault) -> None:
        self.vault = vault

    def find(self, name: str) -> dict[str, Any]:
        """Mit Geheimnissen. Ältere Einträge haben statt der Einzelfelder einen fertigen Connection-String (value)."""
        text = self.vault.get(CONNECTION_PREFIX + name)
        if not text:
            raise UserError(f"Verbindung '{name}' gibt es nicht.")
        return json.loads(text)

    def kinds(self) -> dict[str, str]:
        """Name und Art aller Verbindungen. Art leer = nicht lesbar, etwa nach einem Umzug auf einen anderen Rechner."""
        result = {}
        for name in self.vault.names(CONNECTION_PREFIX):
            try:
                result[name] = str(self.find(name)["kind"])
            except Exception:
                result[name] = ""
        return result

    def public(self, name: str) -> dict[str, Any]:
        c = self.find(name)
        shown = {k: c[k] for k in PUBLIC_FIELDS if k in c}
        stored = {f"{k}Set": bool(c.get(k)) for k in SECRET_FIELDS}
        return {"name": name, "kind": c["kind"], "legacy": bool(c.get("value"))} | shown | stored

    def all(self, jobs: list[Job]) -> list[dict[str, Any]]:
        result = []
        for name in self.vault.names(CONNECTION_PREFIX):
            c = self.find(name)
            result.append(
                {
                    "name": name,
                    "kind": c["kind"],
                    "kindLabel": KINDS.get(c["kind"], c["kind"]),
                    "protected": self.vault.status(CONNECTION_PREFIX + name)["protected"],
                    "target": _target(c),
                    "user": c.get("user") or "",
                    "legacy": bool(c.get("value")),
                    "jobs": self.used_by(name, jobs),
                }
            )
        return result

    @staticmethod
    def used_by(name: str, jobs: list[Job]) -> list[str]:
        return [j.name for j in jobs if any(s.get("connection") == name for s in j["steps"])]

    def save(self, name: str, data: dict[str, Any]) -> None:
        """Ein leeres Passwort oder Token behält beim Ändern den bisherigen Wert."""
        if not NAME.fullmatch(name):
            raise UserError("Name: Buchstaben, Ziffern, Leerzeichen, _ und -, höchstens 40 Zeichen.")
        kind = str(data.get("kind") or "")
        if kind not in KINDS:
            raise UserError(f"Art '{kind}' unbekannt.")
        auth = str(data.get("auth") or LOGINS[kind][0])
        if auth not in LOGINS[kind]:
            raise UserError(f"Anmeldung '{auth}' passt nicht zu {KINDS[kind]}.")
        exists = name in self.vault.names(CONNECTION_PREFIX)
        old = self.find(name) if exists else {}
        keep = old if (old.get("kind"), old.get("auth")) == (kind, auth) and not old.get("value") else {}

        def text(key: str) -> str:
            return str(data.get(key) or "").strip()

        def secret(key: str, missing: str) -> str:
            value = str(data.get(key) or "") or keep.get(key, "")
            if not value:
                raise UserError(missing)
            return value

        def user_and_password() -> dict[str, str]:
            if not text("user"):
                raise UserError("Benutzer fehlt.")
            return {"user": text("user"), "password": secret("password", "Passwort fehlt.")}

        c: dict[str, Any] = {"kind": kind, "auth": auth}
        if kind == "http":
            if auth == "basic":
                c |= user_and_password()
                if ":" in c["user"]:
                    raise UserError("Der Benutzer darf bei Basic keinen Doppelpunkt enthalten.")
            else:
                c["token"] = secret("token", "Token bzw. Header-Wert fehlt.")
        else:
            c |= {k: text(k) for k in ("server", "port", "database", "options")}
            if c["port"] and not re.fullmatch(r"[0-9]{1,5}", c["port"]):
                raise UserError("Port: nur Ziffern.")
            if kind == "oracle":
                if not c["database"]:
                    raise UserError("Dienstname bzw. TNS-Alias fehlt.")
            elif not c["server"]:
                raise UserError("DSN fehlt." if kind == "odbc" else "Server fehlt.")
            if kind == "sqlserver":
                c["trustServerCertificate"] = bool(data.get("trustServerCertificate"))
            parse_options(c["options"])
            if auth == "password":
                c |= user_and_password()
        self.vault.set(CONNECTION_PREFIX + name, json.dumps(c, ensure_ascii=False))

    def remove(self, name: str, jobs: list[Job]) -> None:
        if users := self.used_by(name, jobs):
            raise UserError(f"Die Verbindung wird noch von diesen Jobs benutzt: {', '.join(users)}")
        self.vault.set(CONNECTION_PREFIX + name, "")

    def test(self, name: str) -> str:
        from . import database  # erst hier: die Treiber braucht sonst nur der Schritt

        c = self.find(name)
        if c["kind"] == "http":
            return "API-Verbindungen werden erst beim Aufruf geprüft."
        started = time.monotonic()
        try:
            db = database.connect(c)
        except database.Failed as e:
            raise UserError(str(e)) from None
        try:
            return f"Verbindung steht ({db.describe()}, {round((time.monotonic() - started) * 1000)} ms)."
        finally:
            db.close()
