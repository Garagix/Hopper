"""HTTPS: Zertifikat beantragen, einspielen, prüfen und die alte http-Adresse umleiten.

config/https/zertifikat.pem   Zertifikat, danach die Zwischenzertifikate
config/https/schluessel.pem   privater Schlüssel, verschlüsselt. Das Passwort dazu liegt in secrets.json
config/https/antrag.*         offener Antrag. Sein Schlüssel verlässt den Server nie
"""

from __future__ import annotations

import http.server
import ipaddress
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs7, pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .errors import UserError
from .files import read_json, to_json, write_text
from .settings import Settings, settings_path
from .vault import Vault

KEY_PASSWORD = "httpsKeyPassword"
REQUEST_PASSWORD = "httpsRequestPassword"
WARN_DAYS = 21
SELF_SIGNED_DAYS = 730
HOST = re.compile(r"(?=.{1,253}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*", re.IGNORECASE)


@dataclass(frozen=True)
class Files:
    folder: Path

    @classmethod
    def of(cls, settings: Settings) -> Files:
        return cls(settings.root / "config" / "https")

    @property
    def certificate(self) -> Path:
        return self.folder / "zertifikat.pem"

    @property
    def key(self) -> Path:
        return self.folder / "schluessel.pem"

    @property
    def request(self) -> Path:
        return self.folder / "antrag.csr"

    @property
    def request_key(self) -> Path:
        return self.folder / "antrag-schluessel.pem"


# --- Zertifikat besorgen ----------------------------------------------------------------------


def create_request(settings: Settings, names: list[str]) -> Path:
    """Antrag für die Zertifizierungsstelle der IT. Das laufende Zertifikat bleibt unberührt."""
    names = check_names(names)
    key = _new_key()
    request = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(_subject(names))
        .add_extension(_san(names), critical=False)
        .sign(key, hashes.SHA256())
    )
    files = Files.of(settings)
    _save_key(settings, files.request_key, REQUEST_PASSWORD, key)
    write_text(files.request, request.public_bytes(serialization.Encoding.PEM).decode())
    return files.request


def self_signed(settings: Settings, names: list[str]) -> x509.Certificate:
    """Nur für den Übergang: Browser warnen, bis das Zertifikat auf den Arbeitsplätzen verteilt ist."""
    names = check_names(names)
    key = _new_key()
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(_subject(names))
        .issuer_name(_subject(names))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=SELF_SIGNED_DAYS))
        .add_extension(_san(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    _save(settings, key, [certificate])
    return certificate


def import_file(settings: Settings, path: Path, password: str = "") -> x509.Certificate:
    """Zertifikat der IT: .pfx mit Schlüssel, oder .cer/.crt/.pem/.p7b als Antwort auf den eigenen Antrag."""
    data = path.read_bytes()
    if is_pfx(path):
        key, certificates = _read_pfx(data, password)
    else:
        certificates = _read_certificates(data)
        key = _key_for(settings, certificates)
    leaf = next((c for c in certificates if _same_key(c, key)), None)
    if not leaf:
        raise UserError("Zertifikat und privater Schlüssel gehören nicht zusammen.")
    if leaf.not_valid_after_utc <= datetime.now(UTC):
        raise UserError(f"Das Zertifikat ist am {leaf.not_valid_after_utc:%d.%m.%Y} abgelaufen.")
    if not names_of(leaf):
        raise UserError("Im Zertifikat steht kein DNS-Name (Subject Alternative Name). Browser lehnen es ab.")
    _save(settings, key, _chain(leaf, certificates))
    files = Files.of(settings)
    files.request.unlink(missing_ok=True)
    files.request_key.unlink(missing_ok=True)
    Vault(settings.root).set(REQUEST_PASSWORD, "")
    return leaf


def is_pfx(path: Path) -> bool:
    return path.suffix.lower() in (".pfx", ".p12")


def check_names(names: list[str]) -> list[str]:
    for name in names:
        if not HOST.fullmatch(name):
            raise UserError(f"'{name}' ist kein gültiger Servername, zum Beispiel hop01.firma.local.")
    return list(dict.fromkeys(n.lower() for n in names))


def _new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=3072)


def _subject(names: list[str]) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0][:64])])


def _san(names: list[str]) -> x509.SubjectAlternativeName:
    return x509.SubjectAlternativeName([x509.DNSName(n) for n in names])


def _read_pfx(data: bytes, password: str) -> tuple[Any, list[x509.Certificate]]:
    try:
        key, certificate, others = pkcs12.load_key_and_certificates(data, password.encode() or None)
    except ValueError:
        raise UserError("Die Datei lässt sich nicht öffnen. Ist das Passwort richtig?") from None
    if not key or not certificate:
        raise UserError("In der Datei fehlt der private Schlüssel. Bitte mit Schlüssel exportieren lassen.")
    return key, [certificate, *others]


def _read_certificates(data: bytes) -> list[x509.Certificate]:
    for read in (
        x509.load_pem_x509_certificates,
        lambda d: [x509.load_der_x509_certificate(d)],
        pkcs7.load_pem_pkcs7_certificates,
        pkcs7.load_der_pkcs7_certificates,
    ):
        try:
            if found := read(data):
                return found
        except ValueError:
            continue
    raise UserError("In der Datei steht kein Zertifikat.")


def _key_for(settings: Settings, certificates: list[x509.Certificate]) -> Any:
    """Der Schlüssel des Antrags, sonst der bisherige (Verlängerung mit demselben Schlüssel)."""
    files = Files.of(settings)
    for path, secret in ((files.request_key, REQUEST_PASSWORD), (files.key, KEY_PASSWORD)):
        if path.exists():
            password = Vault(settings.root).get(secret).encode()
            key = serialization.load_pem_private_key(path.read_bytes(), password)
            if any(_same_key(c, key) for c in certificates):
                return key
    raise UserError(
        "Zu diesem Zertifikat gibt es hier keinen Schlüssel. Entweder zuerst 'hopper https antrag' ausführen und"
        " den Antrag einreichen, oder eine .pfx-Datei mit Schlüssel nehmen."
    )


def _same_key(certificate: x509.Certificate, key: Any) -> bool:
    return certificate.public_key() == key.public_key()


def _chain(leaf: x509.Certificate, certificates: list[x509.Certificate]) -> list[x509.Certificate]:
    """Zertifikat und Zwischenzertifikate in der richtigen Reihenfolge. Die Wurzel kennt der Browser selbst."""
    chain = [leaf]
    while not _self_signed(chain[-1]):
        issuer = next((c for c in certificates if c not in chain and _issued_by(chain[-1], c)), None)
        if not issuer or _self_signed(issuer):
            break
        chain.append(issuer)
    return chain


def _issued_by(certificate: x509.Certificate, issuer: x509.Certificate) -> bool:
    try:
        certificate.verify_directly_issued_by(issuer)
    except ValueError, TypeError, InvalidSignature:
        return False
    return True


def _self_signed(certificate: x509.Certificate) -> bool:
    return certificate.issuer == certificate.subject


def _save_key(settings: Settings, path: Path, secret: str, key: Any) -> None:
    password = secrets.token_urlsafe(32)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password.encode()),
    )
    write_text(path, pem.decode())
    Vault(settings.root).set(secret, password)


def _save(settings: Settings, key: Any, chain: list[x509.Certificate]) -> None:
    files = Files.of(settings)
    _save_key(settings, files.key, KEY_PASSWORD, key)
    pem = b"".join(c.public_bytes(serialization.Encoding.PEM) for c in chain)
    write_text(files.certificate, pem.decode())


# --- Ein- und ausschalten ---------------------------------------------------------------------


def switch_on(settings: Settings, name: str, port: int, redirect_port: int) -> str:
    """Trägt HTTPS in settings.json ein. Ergebnis: die neue Adresse."""
    check_names([name])  # auch kein Stern-Name: Unter dem kann niemand die Seite öffnen
    if port == redirect_port:
        raise UserError("HTTPS und die alte http-Adresse brauchen verschiedene Ports.")
    url = f"https://{name}" + ("" if port == 443 else f":{port}")
    _change(settings, {"protocol": "https", "port": port, "httpRedirectPort": redirect_port}, url)
    return url


def switch_off(settings: Settings, port: int) -> str:
    host = urlsplit(str(settings["baseUrl"])).hostname or "localhost"
    url = f"http://{host}:{port}"
    _change(settings, {"protocol": "http", "port": port, "httpRedirectPort": 0}, url)
    return url


def _change(settings: Settings, server: dict[str, Any], url: str) -> None:
    """Nur diese Werte ändern: Alles andere in der Datei bleibt, wie es ist."""
    path = settings_path(settings.root)
    values = read_json(path) if path.exists() else {}
    values["server"] = values.get("server", {}) | server
    values["baseUrl"] = url
    write_text(path, to_json(values))


# --- Prüfen -----------------------------------------------------------------------------------


def load(settings: Settings) -> x509.Certificate:
    path = Files.of(settings).certificate
    if not path.exists():
        raise UserError(
            "HTTPS ist eingeschaltet, aber es ist kein Zertifikat eingespielt. Bitte 'hopper https zertifikat <Datei>'"
            " ausführen. Zertifikate aus dem Windows-Speicher nutzt Hopper nicht."
        )
    return x509.load_pem_x509_certificates(path.read_bytes())[0]


def server_options(settings: Settings) -> dict[str, Any]:
    """Angaben für den Webserver. Ein unbrauchbares Zertifikat verhindert den Start mit klarem Text."""
    certificate = load(settings)
    if certificate.not_valid_after_utc <= datetime.now(UTC):
        raise UserError(f"Das HTTPS-Zertifikat ist am {certificate.not_valid_after_utc:%d.%m.%Y} abgelaufen.")
    files = Files.of(settings)
    return {
        "ssl_certfile": str(files.certificate),
        "ssl_keyfile": str(files.key),
        "ssl_keyfile_password": Vault(settings.root).get(KEY_PASSWORD),
    }


def names_of(certificate: x509.Certificate) -> list[str]:
    try:
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return []
    return [*san.get_values_for_type(x509.DNSName), *map(str, san.get_values_for_type(x509.IPAddress))]


def matches(names: list[str], host: str) -> bool:
    """Ein Stern steht für genau einen Namensteil."""
    host = host.lower()
    try:
        ipaddress.ip_address(host)
        return host in names
    except ValueError:
        parent = host.partition(".")[2]
        return any(n.lower() == host or (parent and n.lower() == f"*.{parent}") for n in names)


def days_left(certificate: x509.Certificate) -> int:
    return (certificate.not_valid_after_utc - datetime.now(UTC)).days


def check(settings: Settings) -> tuple[str, str]:
    """Status und Text für die Selbstprüfung."""
    if settings["server"]["protocol"] != "https":
        return "warn", "Aus: Passwörter gehen unverschlüsselt durchs Netz. Einrichten: hopper https --help"
    try:
        certificate = load(settings)
    except (OSError, ValueError) as e:
        return "error", str(e)
    names, days = names_of(certificate), days_left(certificate)
    parts = [f"{', '.join(names)}, gültig bis {certificate.not_valid_after_utc:%d.%m.%Y} (noch {days} Tage)."]
    status = "ok"
    base = urlsplit(str(settings["baseUrl"]))
    if base.scheme != "https":
        status = "warn"
        parts.append(
            "Die Adresse der Weboberfläche (baseUrl) beginnt nicht mit https. Links in Meldungen passen nicht."
        )
    elif not matches(names, base.hostname or ""):
        status = "warn"
        parts.append(f"{base.hostname} steht nicht im Zertifikat. Browser warnen bei Links aus Meldungen.")
    if _self_signed(certificate):
        status = "warn"
        parts.append("Selbst ausgestellt: Browser warnen, bis es auf den Arbeitsplätzen verteilt ist.")
    if days < WARN_DAYS:
        status = "warn" if days >= 7 else "error"
        parts.append("Läuft bald ab. Bitte erneuern: hopper https antrag")
    return status, " ".join(parts)


def expiry_warning(settings: Settings) -> str:
    """Für die tägliche Meldung, leer = alles gut."""
    if settings["server"]["protocol"] != "https":
        return ""
    try:
        soon = days_left(load(settings)) < WARN_DAYS
    except OSError, ValueError:
        soon = True
    return f"HTTPS-Zertifikat: {check(settings)[1]}" if soon else ""


# --- Umleitung --------------------------------------------------------------------------------


class Redirect:
    """Alte http-Adresse: schickt Browser zur https-Adresse. Daten gibt es dort keine."""

    def __init__(self, host: str, port: int, target: str) -> None:
        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 10

            def do_GET(self) -> None:
                self.send_response(307)
                self.send_header("Location", target.rstrip("/") + "/" + self.path.lstrip("/"))
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_HEAD = do_GET

            def _refuse(self) -> None:
                # Nicht umleiten: Der Inhalt, etwa ein Schlüssel, ging gerade schon unverschlüsselt durchs Netz.
                text = f"Bitte {target} verwenden.".encode()
                self.send_response(403)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(text)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(text)

            do_POST = do_PUT = do_DELETE = do_PATCH = _refuse

            def log_message(self, *_: Any) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="umleitung", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
