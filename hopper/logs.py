"""Log-Datei eines Laufs (run.log)."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any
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


def read_chunk(path: Path, offset: int = -1, limit: int = 2 * 1024 * 1024) -> dict[str, Any]:
    """Ein Stück Log für die Weboberfläche, nur ganze Zeilen. offset < 0: das Ende der Datei.

    Der zurückgegebene offset ist die Stelle, ab der die Seite beim nächsten Mal weiterliest.
    """
    if not path.exists():
        return {"text": "", "offset": 0, "size": 0, "truncated": False}
    with path.open("rb") as f:
        size = f.seek(0, 2)
        start = max(0, size - limit) if offset < 0 else (0 if offset > size else offset)
        truncated = offset < 0 and start > 0
        f.seek(start)
        data = f.read(limit)
    # Eine einzelne Zeile, die länger als limit ist, wird mitten im Text geteilt
    end = data.rfind(b"\n") + 1 or (len(data) if len(data) == limit else 0)
    begin = data.find(b"\n") + 1 if truncated else 0
    return {"text": decode(data[begin:end]), "offset": start + end, "size": size, "truncated": truncated}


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
