"""Hop-Attrappe: verhält sich je nach Dateiname immer gleich."""

import subprocess
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
options = [a for a in sys.argv[1:] if a.startswith("--")]
file = Path(next(a for a in options if a.startswith("--file=")).removeprefix("--file="))
print("2026/12/29 10:00:00 - HopRun -", " | ".join(options), flush=True)

match file.stem:
    case "fehler":
        print("2026/12/29 10:00:01 - fehler - ERROR: Tabelle fehlt")
        sys.exit(1)
    case "lang":
        # Enkelprozess wie java unter hop-run.bat: muss beim Abbruch mit enden
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        print(f"KIND {child.pid}", flush=True)
        time.sleep(60)
    case "mittel":
        time.sleep(12)
    case "wackelig":
        # scheitert beim ersten Mal, danach nicht mehr
        marker = file.with_suffix(".schon-gelaufen")
        if not marker.exists():
            marker.touch()
            print("2026/12/29 10:00:01 - wackelig - ERROR: Verbindung verloren")
            sys.exit(1)
    case "umlaut":
        sys.stdout.flush()
        sys.stdout.buffer.write("Größe geprüft\n".encode() + "Größe ANSI\n".encode("cp1252"))
