"""Das Installationspaket: installieren, als Dienst betreiben, bei laufendem Lauf aktualisieren und zurückwechseln.

Baut das Paket nicht selbst. HOPPER_TEST_PACKAGE nennt die ZIP-Datei aus paket/bauen.py.
"""

import os
import secrets
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from conftest import Env
from test_service import WINDOWS_ADMIN, enqueue, powershell, until

from hopper import eventlog, service
from hopper.server import server_running

PACKAGE = os.environ.get("HOPPER_TEST_PACKAGE")
pytestmark = pytest.mark.skipif(not (PACKAGE and WINDOWS_ADMIN), reason="HOPPER_TEST_PACKAGE ist nicht gesetzt")

# Wie auf einem Server ohne git und Python: nur Windows selbst im Suchpfad
SYSTEM = os.environ.get("SYSTEMROOT", "")
BARE = {
    k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "UV_", "VIRTUAL_ENV", "PSMODULEPATH"))
} | {"PATH": rf"{SYSTEM}\System32;{SYSTEM};{SYSTEM}\System32\WindowsPowerShell\v1.0"}


def call(*command):
    done = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", env=BARE, timeout=300)
    print(done.stdout, done.stderr)
    return done.returncode, done.stdout + done.stderr


@pytest.fixture
def target(tmp_path):
    name = f"HopperPaket{secrets.token_hex(3)}"
    env = Env(Path(os.environ["SYSTEMDRIVE"] + "\\") / name)
    env.configure(eventLog={"source": name})
    env.job("mittel", "mittel.hwf")
    unpacked = tmp_path / "paket mit leerzeichen"
    with zipfile.ZipFile(PACKAGE) as package:
        package.extractall(unpacked)

    def install(*options):
        script = str(unpacked / "installieren.ps1")
        return call(
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
            "-Ziel", str(env.root), "-Dienst", name, *options,
        )  # fmt: skip

    try:
        yield env, name, unpacked, install
        log = env.settings.data / "logs" / "hopper.log"
        print(log.read_text(encoding="utf-8") if log.exists() else "kein hopper.log")
    finally:
        env.store.close()
        if service.query(name):
            service.remove(env.settings, name)
            import winreg

            winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, rf"{eventlog.KEY}\{name}")
        shutil.rmtree(env.root, ignore_errors=True)


def test_install_update_and_back(target):
    env, name, unpacked, install = target
    first = (unpacked / "version.txt").read_text()
    code, text = install()
    assert code == 0 and "Nächste Schritte" in text
    hopper = str(env.root / "programm" / "hopper.cmd")
    code, text = call(hopper, "jobs")
    assert code == 0 and "mittel" in text
    # Alle Treiber sind dabei und laden ohne weitere Installation
    python = str(env.root / "programm" / first / "python" / "python.exe")
    assert call(python, "-I", "-c", "import mssql_python, oracledb, psycopg, pymysql, pyodbc, cryptography")[0] == 0

    assert call(hopper, "dienst", "einrichten", "--name", name)[0] == 0
    powershell(f"Start-Service {name}")
    until(lambda: server_running(env.settings.data), "Server läuft")

    # Update, während ein Lauf arbeitet: Er läuft mit der alten Version zu Ende
    run_id = enqueue(env, "mittel")
    until(lambda: (env.store.run(run_id) or {}).get("hop_pid"), "Hop läuft")
    (unpacked / "version.txt").write_text("neue-version")
    code, text = install()
    assert code == 0 and "Nächste Schritte" not in text
    found = service.query(name)
    assert found["running"] and "neue-version" in found["command"]
    assert found["account"] == f"NT SERVICE\\{name}"
    assert env.wait(run_id, seconds=40)["status"] == "success"
    assert env.wait(enqueue(env, "mittel"), seconds=40)["status"] == "success"

    # Zurück zur ersten Version, auch bei gestopptem Dienst. Er bleibt dann gestoppt
    powershell(f"Stop-Service {name}")
    assert install("-Version", first)[0] == 0
    found = service.query(name)
    assert not found["running"] and first in found["command"]
    assert first in Path(hopper).read_text()
    code, text = install("-Version", "gibt-es-nicht")
    assert code == 1 and "gibt es" in text


def test_program_folder_is_protected(target):
    env, _, _, install = target
    assert install()[0] == 0
    query = f"(Get-Acl '{env.root}\\programm').Access | ForEach-Object {{ $_.FileSystemRights }}"
    code, rights = call("powershell", "-NoProfile", "-Command", query)
    assert code == 0
    assert sorted(line.split(",")[0] for line in rights.splitlines()) == [
        "FullControl",
        "FullControl",
        "ReadAndExecute",
    ]
