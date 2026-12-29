"""Benutzer in config/users.json, gleiches Format wie im alten Tool. Das Passwort steht dort nur als Hash."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import UserError
from .files import read_json, to_json, write_text

ROLES = ("viewer", "operator", "admin")  # Leser, Bediener, Admin: jede Rolle darf auch alles davor
USERNAME = re.compile(r"[A-Za-z0-9._\-]{2,40}")
MIN_PASSWORD = 10
ITERATIONS = 210_000


@dataclass(frozen=True)
class User:
    username: str
    name: str
    role: str

    def may(self, needed: str) -> bool:
        return ROLES.index(self.role) >= ROLES.index(needed)


def _hash(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations, 32)


def hash_password(password: str) -> dict[str, Any]:
    salt = secrets.token_bytes(16)
    return {
        "algo": "pbkdf2-sha256",
        "iterations": ITERATIONS,
        "salt": base64.b64encode(salt).decode(),
        "hash": base64.b64encode(_hash(password, salt, ITERATIONS)).decode(),
    }


NOBODY = hash_password(secrets.token_hex())


def check_password(stored: dict[str, Any], password: str) -> bool:
    calculated = _hash(password, base64.b64decode(stored["salt"]), int(stored["iterations"]))
    return hmac.compare_digest(calculated, base64.b64decode(stored["hash"]))


class Users:
    def __init__(self, root: Path) -> None:
        self.path = root / "config" / "users.json"
        self._lock = threading.Lock()

    def all(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        data = read_json(self.path)
        # PowerShell speichert eine Liste mit einem Eintrag als einzelnes Objekt
        return data if isinstance(data, list) else [data]

    def find(self, username: str) -> dict[str, Any] | None:
        return next((u for u in self.all() if u["username"].lower() == username.lower()), None)

    def login(self, username: str, password: str) -> User | None:
        found = self.find(username)
        # Auch bei unbekanntem Namen rechnen, sonst verrät die Antwortzeit, welche Namen es gibt
        correct = check_password((found or {}).get("password") or NOBODY, password)
        if not found or not correct or found.get("disabled") or found["role"] not in ROLES:
            return None
        return User(found["username"], found.get("name") or found["username"], found["role"])

    def save(self, username: str, *, name: str = "", role: str, password: str = "", disabled: bool = False) -> None:
        if not USERNAME.fullmatch(username):
            raise UserError("Benutzername: 2 bis 40 Zeichen, Buchstaben, Ziffern, . _ -")
        if role not in ROLES:
            raise UserError("Rolle muss viewer, operator oder admin sein.")
        with self._lock:
            users = self.all()
            user = next((u for u in users if u["username"].lower() == username.lower()), None)
            if not user:
                if not password:
                    raise UserError("Für neue Benutzer ist ein Passwort nötig.")
                user = {"username": username}
                users.append(user)
            if password:
                if len(password) < MIN_PASSWORD:
                    raise UserError(f"Passwort: mindestens {MIN_PASSWORD} Zeichen.")
                user["password"] = hash_password(password)
            user |= {"name": name or username, "role": role, "disabled": disabled}
            self._write(users)

    def remove(self, username: str) -> None:
        with self._lock:
            self._write([u for u in self.all() if u["username"].lower() != username.lower()])

    def _write(self, users: list[dict[str, Any]]) -> None:
        if not any(u["role"] == "admin" and not u.get("disabled") for u in users):
            raise UserError("Es muss mindestens einen aktiven Admin geben.")
        write_text(self.path, to_json(users))
