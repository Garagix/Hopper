"""JSON-Dateien lesen und so schreiben, dass nie eine halbe Datei entsteht."""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any


def read_json(path: Path) -> Any:
    # utf-8-sig: Windows-Editoren schreiben gern ein BOM an den Anfang
    return json.loads(path.read_text(encoding="utf-8-sig"))


def to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def write_text(path: Path, text: str) -> None:
    """Erst daneben schreiben, dann umbenennen: Wer gleichzeitig liest, sieht den alten oder den neuen Stand."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        temp.write_text(text, encoding="utf-8", newline="\n")
        for attempt in range(10):
            try:
                os.replace(temp, path)
                return
            except PermissionError:  # Windows: Virenscanner oder Editor hält die Datei kurz offen
                if attempt == 9:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)
