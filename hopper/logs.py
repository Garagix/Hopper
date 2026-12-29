"""Log-Datei eines Laufs (run.log)."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

from .clock import now_ms, to_local

ERROR_LINE = re.compile(r"\bERROR\b|Exception\b|\bFEHLER\b:", re.IGNORECASE)
STACK_LINE = re.compile(r"\s+at ")
MAX_ERROR_READ = 8 * 1024 * 1024


class RunLog:
    """Ein einziger Schreiber je Lauf. Hop-Ausgabe kommt als rohe Bytes, eigene Zeilen nie mitten in eine Hop-Zeile."""

    def __init__(self, path: Path, tz: ZoneInfo) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._tz = tz
        self._lock = threading.Lock()
        self._file = path.open("ab", buffering=0)
        self._at_line_start = True

    def raw(self, data: bytes) -> None:
        with self._lock:
            if data and not self._file.closed:
                self._file.write(data)
                self._at_line_start = data.endswith(b"\n")

    def line(self, text: str) -> None:
        stamp = to_local(now_ms(), self._tz).strftime("%Y/%m/%d %H:%M:%S")
        with self._lock:
            newline = "" if self._at_line_start else "\n"
            self._file.write(f"{newline}{stamp} - Orchestrator - {text}\n".encode())
            self._at_line_start = True

    def size(self) -> int:
        return self.path.stat().st_size

    def close(self) -> None:
        with self._lock:
            self._file.close()


def decode(data: bytes) -> str:
    """Hop schreibt UTF-8. Einzelne Zeilen in Windows-1252 (Treiber, cmd.exe) werden erkannt."""
    try:
        return data.decode()
    except UnicodeDecodeError:
        pass
    lines = []
    for line in data.splitlines(keepends=True):
        try:
            lines.append(line.decode())
        except UnicodeDecodeError:
            lines.append(line.decode("cp1252", errors="replace"))
    return "".join(lines)


def error_lines(path: Path, from_offset: int = 0, limit: int = 15) -> list[str]:
    """Die aussagekräftigsten Fehlerzeilen: die ersten drei und die letzten."""
    if not path.exists():
        return []
    with path.open("rb") as f:
        # Bei großen Logs das Ende lesen: Dort steht der Fehler, der den Lauf beendet hat.
        f.seek(max(from_offset, path.stat().st_size - MAX_ERROR_READ))
        text = decode(f.read())
    found = [t for t in text.splitlines() if ERROR_LINE.search(t) and not STACK_LINE.match(t)]
    if len(found) > limit:
        found = found[:3] + found[-(limit - 3) :]
    return [t if len(t) <= 500 else t[:500] + " …" for t in found]
