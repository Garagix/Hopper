"""Der Windows-Dienst, mit der echten Dienstverwaltung. Läuft in GitHub Actions, weil es Administratorrechte braucht."""

import ctypes
import os
import secrets
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import psutil
import pytest
from conftest import Env

from hopper import cli, eventlog, https, runs, service
from hopper.server import server_running

WINDOWS_ADMIN = os.name == "nt" and ctypes.windll.shell32.IsUserAnAdmin()


def until(check, what, seconds=40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.2)
    raise AssertionError(f"Nicht eingetreten: {what}")


@pytest.fixture
def installed():
    """Eigener Dienst in einem Ordner, den auch das Dienstkonto lesen darf."""
    name = f"HopperTest{secrets.token_hex(3)}"
    env = Env(Path(os.environ["SYSTEMDRIVE"] + "\\") / name)
    env.configure(eventLog={"source": name})
    env.job("mittel", "mittel.hwf")
    env.job("fehler", "fehler.hwf")
    try:
        assert (
            cli.main(
                ["--root", str(env.root), "https", "selbst", "localhost", "--port", str(env.port), "--umleiten", "0"]
            )
            == 0
        )
        assert cli.main(["--root", str(env.root), "dienst", "einrichten", "--name", name]) == 0
        yield env, name
        log = env.settings.data / "logs" / "hopper.log"
        print(log.read_text(encoding="utf-8") if log.exists() else "kein hopper.log")
    finally:
        env.store.close()
        if service.query(name):
            assert cli.main(["--root", str(env.root), "dienst", "entfernen", "--name", name]) == 0
        import winreg

        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, rf"{eventlog.KEY}\{name}")
        shutil.rmtree(env.root, ignore_errors=True)


def powershell(command):
    done = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, encoding="oem")
    assert done.returncode == 0, done.stderr
    return done.stdout


def health(port, trust):
    try:
        with urllib.request.urlopen(f"https://localhost:{port}/api/health", context=trust, timeout=5) as answer:
            return answer.status == 200
    except ConnectionError, urllib.error.URLError:
        return False


def service_pid(name):
    return psutil.win_service_get(name).pid()


def enqueue(env, name):
    job = next(j for j in env.jobs() if j.name == name)
    return runs.enqueue(env.store, env.settings, job, "manual", "test")


@pytest.mark.skipif(not WINDOWS_ADMIN, reason="nur unter Windows als Administrator")
def test_service(installed):
    env, name = installed
    powershell(f"Start-Service {name}")
    until(lambda: server_running(env.settings.data), "Server läuft")
    # Das Dienstkonto kann den verschlüsselten Schlüssel lesen
    trust = ssl.create_default_context(cafile=https.Files.of(env.settings).certificate)
    until(lambda: health(env.port, trust), "HTTPS antwortet")
    found = service.query(name)
    assert found["running"] and found["automatic"]
    assert found["account"] == f"NT SERVICE\\{name}"

    # Ein laufender Lauf übersteht Stopp und Start des Dienstes
    run_id = enqueue(env, "mittel")
    until(lambda: (env.store.run(run_id) or {}).get("hop_pid"), "Hop läuft")
    powershell(f"Stop-Service {name}")
    assert not server_running(env.settings.data)
    run = env.store.run(run_id)
    assert run["status"] == "running" and psutil.pid_exists(run["worker_pid"])
    powershell(f"Start-Service {name}")
    assert env.wait(run_id, seconds=40)["status"] == "success"

    # Fehler stehen in der Ereignisanzeige, mit lesbarem Text
    env.wait(enqueue(env, "fehler"), seconds=40)
    query = (
        f"Get-WinEvent -FilterHashtable @{{LogName='Application'; ProviderName='{name}'; Id=1001}}"
        " -ErrorAction SilentlyContinue | ForEach-Object { $_.LevelDisplayName; $_.Message }; exit 0"
    )
    text = until(lambda: powershell(query), "Eintrag in der Ereignisanzeige")
    assert "Job fehler:" in text and "Tabelle fehlt" in text

    # Nach einem Absturz startet Windows den Dienst neu
    old = service_pid(name)
    psutil.Process(old).kill()
    until(lambda: service_pid(name) not in (None, 0, old), "Neustart nach Absturz", seconds=60)
    until(lambda: server_running(env.settings.data), "Server läuft wieder")


@pytest.mark.skipif(os.name != "nt", reason="nur unter Windows")
def test_folder_in_other_profile_is_refused(env):
    settings = env.settings
    profiles = Path(os.environ["PUBLIC"]).parent
    object.__setattr__(settings, "root", profiles / "jemand" / "hopper")
    with pytest.raises(ValueError, match="Benutzerprofil"):
        service._check_folders(settings, "NT SERVICE\\Hopper")


def test_accounts():
    assert service.normal_account("svc-hopper") == ".\\svc-hopper"
    assert service.normal_account(" ARI\\svc ") == "ARI\\svc"
    assert service.needs_password("ARI\\svc")
    assert not any(map(service.needs_password, ("", "ARI\\gmsa-hopper$", "NT SERVICE\\Hopper")))


def test_event_log_gets_each_event_once(env, monkeypatch):
    written = []
    monkeypatch.setattr(eventlog, "write", lambda _, level, number, text: written.append((level, number, text)))
    now = 1_800_000_000_000
    env.store.add_event(now, "planer-fehler", text="alt")
    eventlog.transfer(env.store, env.settings, now)  # erster Start: Altes zählt nicht
    env.store.add_event(now, "frist-verpasst", job="a", text="Frist 07:00 Uhr verpasst.")
    env.store.add_event(now, "login", user="anna")
    env.store.add_event(now - 2 * eventlog.MAX_AGE, "planer-fehler", text="zu alt")
    eventlog.transfer(env.store, env.settings, now)
    eventlog.transfer(env.store, env.settings, now)
    assert [w[:2] for w in written] == [("warning", 1004)]
    assert written[0][2].startswith("Job a: Frist 07:00 Uhr verpasst.\r\nhttp://localhost:8080/#/jobs/a")
