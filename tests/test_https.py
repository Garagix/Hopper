"""Zertifikate: Antrag, Antwort der Zertifizierungsstelle, .pfx, und der Webserver mit HTTPS."""

import http.client
import json
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import free_port
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs7, pkcs12
from cryptography.x509.oid import NameOID

from hopper import cli, https
from hopper.errors import UserError
from hopper.server import Server
from hopper.settings import Settings

DAY = timedelta(days=1)


def named(text):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


class Authority:
    """Zertifizierungsstelle mit Zwischenstelle, wie in einer Firma üblich."""

    def __init__(self):
        self.root_key, self.key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
        self.root = self._sign("Wurzel", self.root_key.public_key(), "Wurzel", self.root_key, ca=True)
        self.middle = self._sign("Zwischen", self.key.public_key(), "Wurzel", self.root_key, ca=True)

    def _sign(self, name, public_key, issuer, key, ca=False, san=None, days=100):
        now = datetime.now(UTC)
        builder = (
            x509.CertificateBuilder().subject_name(named(name)).issuer_name(named(issuer)).public_key(public_key)
            .serial_number(x509.random_serial_number()).not_valid_before(now - 200 * DAY)
            .not_valid_after(now + days * DAY).add_extension(x509.BasicConstraints(ca, None), True)
        )  # fmt: skip
        if san:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in san]), False)
        return builder.sign(key, hashes.SHA256())

    def answer(self, request, days=100):
        san = request.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName)
        return self._sign(names[0], request.public_key(), "Zwischen", self.key, san=names, days=days)


@pytest.fixture(scope="module")
def authority():
    return Authority()


def hopper(env, *args):
    code = cli.main(["--root", str(env.root), "https", *args])
    env.settings = Settings.load(env.root)
    return code


def pem(*certificates):
    return b"".join(c.public_bytes(serialization.Encoding.PEM) for c in certificates)


def request_of(env):
    return x509.load_pem_x509_csr(https.Files.of(env.settings).request.read_bytes())


def test_request_and_answer(env, authority, tmp_path):
    assert hopper(env, "antrag", "hop01.firma.local", "HOP01") == 0
    leaf = authority.answer(request_of(env))
    # Windows-Zertifizierungsstellen liefern die Kette als .p7b, in beliebiger Reihenfolge
    file = tmp_path / "antwort.p7b"
    chain = [authority.root, authority.middle, leaf]
    file.write_bytes(pkcs7.serialize_certificates(chain, serialization.Encoding.DER))
    assert hopper(env, "zertifikat", str(file)) == 0
    files = https.Files.of(env.settings)
    assert files.certificate.read_bytes() == pem(leaf, authority.middle)
    assert not files.request.exists() and not files.request_key.exists()
    assert b"ENCRYPTED" in files.key.read_bytes()
    server = env.settings["server"]
    assert (server["protocol"], server["port"], server["httpRedirectPort"]) == ("https", 8443, env.port)
    assert env.settings["baseUrl"] == "https://hop01.firma.local:8443"
    assert https.check(env.settings)[0] == "ok"

    # Verlängerung mit demselben Schlüssel: Port und Umleitung bleiben
    renewed = authority._sign("x", leaf.public_key(), "Zwischen", authority.key, san=["hop01.firma.local"], days=10)
    file = tmp_path / "neu.cer"
    file.write_bytes(renewed.public_bytes(serialization.Encoding.DER))
    assert hopper(env, "zertifikat", str(file)) == 0
    assert env.settings["server"] == server
    assert https.check(env.settings)[0] == "warn"
    assert "noch 9 Tage" in https.expiry_warning(env.settings)


def test_pfx(env, authority, tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = authority._sign("a", key.public_key(), "Zwischen", authority.key, san=["*.firma.local"])
    file = tmp_path / "hop01.pfx"
    secret = serialization.BestAvailableEncryption(b"geheim")
    file.write_bytes(pkcs12.serialize_key_and_certificates(b"a", key, leaf, [authority.middle], secret))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "falsch")
    assert hopper(env, "zertifikat", str(file)) == 2
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "geheim")
    assert hopper(env, "zertifikat", str(file)) == 2  # aus dem Stern-Namen ergibt sich keine Adresse
    assert env.settings["server"]["protocol"] == "http"
    assert hopper(env, "zertifikat", str(file), "--adresse", "hop01.firma.local", "--port", "443") == 0
    assert env.settings["baseUrl"] == "https://hop01.firma.local"
    assert https.check(env.settings)[0] == "ok"


def test_unusable_certificates(env, authority, tmp_path):
    file = tmp_path / "a.cer"
    hopper(env, "antrag", "hop01")
    file.write_bytes(pem(authority.answer(request_of(env), days=-1)))
    with pytest.raises(UserError, match="abgelaufen"):
        https.import_file(env.settings, file)
    file.write_bytes(pem(authority.middle))
    with pytest.raises(UserError, match="keinen Schlüssel"):
        https.import_file(env.settings, file)
    file.write_bytes(b"Hallo")
    with pytest.raises(UserError, match="kein Zertifikat"):
        https.import_file(env.settings, file)
    with pytest.raises(UserError, match="kein gültiger Servername"):
        https.create_request(env.settings, ["https://hop01"])


def test_missing_certificate_stops_start(env):
    """Zum Beispiel mit der settings.json des alten Tools, das den Windows-Speicher nutzte."""
    env.configure(server={"address": "127.0.0.1", "port": env.port, "protocol": "https", "certificateSubject": "a"})
    with pytest.raises(UserError, match="kein Zertifikat eingespielt"):
        Server(env.settings).run()


def test_matches():
    assert https.matches(["hop01.firma.local"], "HOP01.firma.local")
    assert https.matches(["*.firma.local"], "hop01.firma.local")
    assert not https.matches(["*.firma.local"], "a.hop01.firma.local")
    assert not https.matches(["*.firma.local"], "firma.local")


def test_server_with_https_and_redirect(env):
    env.configure(server={"address": "127.0.0.1", "port": env.port})
    port = free_port()
    assert hopper(env, "selbst", "localhost", "--port", str(port)) == 0
    server = Server(env.settings)
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        trust = ssl.create_default_context(cafile=https.Files.of(env.settings).certificate)
        until = time.monotonic() + 15
        while True:
            try:
                secure = http.client.HTTPSConnection("localhost", port, context=trust, timeout=5)
                secure.request("GET", "/api/health")
                break
            except ConnectionError:
                assert time.monotonic() < until
                time.sleep(0.1)
        answer = secure.getresponse()
        assert json.loads(answer.read()) and answer.status in (200, 503)  # 503 bis zum ersten Takt
        assert secure.sock.version() in ("TLSv1.2", "TLSv1.3")

        plain = http.client.HTTPConnection("127.0.0.1", env.port, timeout=5)
        plain.request("GET", "//fremd.example/#/jobs")
        answer = plain.getresponse()
        answer.read()
        assert answer.status == 307
        assert answer.getheader("Location").startswith(f"https://localhost:{port}/fremd.example")
        plain.request("POST", "/webhook/a", headers={"X-Hop-Token": "x"})
        assert plain.getresponse().status == 403
    finally:
        server.stopping.set()
        thread.join(20)
    assert not thread.is_alive()
    assert hopper(env, "aus") == 0
    assert env.settings["server"]["protocol"] == "http" and env.settings["server"]["port"] == env.port
