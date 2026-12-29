"""Windows-Laufwerke: Netzlaufwerke verbinden und die Datenbank vor Netzlaufwerken schützen."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .hop import WINDOWS

DRIVE_REMOTE = 4  # Rückgabewert von GetDriveTypeW


def is_network_path(path: Path) -> bool:
    """SQLite im WAL-Modus funktioniert nicht auf Netzlaufwerken."""
    if not WINDOWS:
        return False
    import ctypes

    anchor = path.resolve().anchor
    return anchor.startswith("\\\\") or ctypes.windll.kernel32.GetDriveTypeW(anchor) == DRIVE_REMOTE  # type: ignore[attr-defined]


def connect(mappings: dict[str, str]) -> list[str]:
    """Verbindet die Laufwerke aus driveMappings für das Konto des Dienstes. Rückgabe: Fehlertexte.

    Ein Dienst sieht die Laufwerke aus der eigenen Anmeldung nicht. Hop-Läufe erben die Verbindung.
    Es gelten die Rechte des Dienstkontos, ein Passwort steht nirgends.
    """
    if not WINDOWS:
        return []
    problems = []
    for name, target in mappings.items():
        drive = name.strip().rstrip(":\\").upper() + ":"
        unc = target.strip().rstrip("\\")
        if not re.fullmatch(r"[A-Z]:", drive):
            problems.append(f"Ungültiger Laufwerksbuchstabe '{name}'.")
        elif not re.match(r"\\\\[^\\]+\\[^\\]+", unc):
            problems.append(f"Für {drive} bitte einen UNC-Pfad angeben (\\\\server\\freigabe).")
        elif not Path(f"{drive}\\").exists():
            _net_use(drive, "/delete", "/y")  # alte, getrennte Verbindung lösen
            result = _net_use(drive, unc, "/persistent:no")
            if result.returncode:
                problems.append(f"net use {drive} {unc} ist fehlgeschlagen: {result.stdout.strip()}")
    return problems


def _net_use(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["net.exe", "use", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="oem" if WINDOWS else None,
        errors="replace",
        timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0,
    )
