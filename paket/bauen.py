"""Baut das Installationspaket für Windows: dist/hopper-<Stand>.zip

Das Paket enthält Python und alle Bibliotheken. Der Zielrechner braucht weder git noch Python noch Internet.
Aufruf: uv run paket/bauen.py
"""

from __future__ import annotations

import compileall
import hashlib
import io
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from py_compile import PycInvalidationMode

# Offizielles Python der Python Software Foundation als NuGet-Paket. Zum Aktualisieren beide Werte ändern.
PYTHON = "3.14.11"
PYTHON_SHA256 = "8a4fa1ea5416120d30b6488ac4757cd0ccca3f132e3b7da22d696ccad30090ae"
PYTHON_URL = f"https://api.nuget.org/v3-flatcontainer/python/{PYTHON}/python.{PYTHON}.nupkg"

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


def run(*command: str | Path) -> str:
    return subprocess.run(command, cwd=REPO, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout


def add_python(target: Path) -> None:
    with urllib.request.urlopen(PYTHON_URL, timeout=120) as answer:
        content = answer.read()
    if (found := hashlib.sha256(content).hexdigest()) != PYTHON_SHA256:
        raise SystemExit(f"Python {PYTHON} hat eine unerwartete Prüfsumme: {found}")
    with tempfile.TemporaryDirectory() as folder, zipfile.ZipFile(io.BytesIO(content)) as package:
        package.extractall(folder, [n for n in package.namelist() if n.startswith("tools/")])
        shutil.copytree(Path(folder) / "tools", target)


def add_packages(python: Path) -> None:
    """Genau die Versionen aus uv.lock, mit geprüften Prüfsummen, dazu Hopper selbst."""
    target = python / "Lib" / "site-packages"
    install = (
        "uv", "pip", "install", "--quiet", "--target", target, "--no-deps", "--only-binary", ":all:",
        "--python-platform", "windows", "--python-version", "3.14", "--link-mode", "copy",
    )  # fmt: skip
    with tempfile.TemporaryDirectory() as folder:
        listed = Path(folder) / "pakete.txt"
        run("uv", "export", "--quiet", "--locked", "--no-dev", "--no-emit-project", "--output-file", listed)
        run(*install, "--require-hashes", "-r", listed)
        run("uv", "build", "--quiet", "--wheel", "--out-dir", folder)
        run(*install, next(Path(folder).glob("hopper-*.whl")))
    for scripts in ("bin", "Scripts"):  # enthalten den Pfad dieses Rechners
        shutil.rmtree(target / scripts, ignore_errors=True)


def main() -> None:
    version = run("git", "log", "-1", "--format=%cd-%h", "--date=format:%Y.%m.%d", "--abbrev=7").strip()
    dist = REPO / "dist"
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        python = Path(folder) / "python"
        add_python(python)
        add_packages(python)
        # Der Dienst darf im Programmordner nicht schreiben, daher jetzt übersetzen. Ohne Vergleich der
        # Dateizeit, denn die ändert sich beim Entpacken.
        compileall.compile_dir(
            python / "Lib", quiet=2, force=True, workers=0, stripdir=folder,
            invalidation_mode=PycInvalidationMode.UNCHECKED_HASH,
        )  # fmt: skip
        program = Path(shutil.make_archive(str(Path(folder) / "programm"), "zip", folder, "python"))
        result = dist / f"hopper-{version}.zip"
        # Ein ZIP im ZIP: Der Explorer muss nur vier Dateien entpacken, und lange Pfade stören nicht
        with zipfile.ZipFile(result, "w") as package:
            package.write(program, "programm.zip")
            package.writestr("version.txt", version)
            for name in ("installieren.ps1", "LIESMICH.txt"):
                # Windows PowerShell 5.1 erkennt Umlaute nur mit BOM
                text = (HERE / name).read_text(encoding="utf-8")
                package.writestr(name, text.replace("\n", "\r\n").encode("utf-8-sig"))
    print(f"{result} ({result.stat().st_size / 1e6:.0f} MB)")


if __name__ == "__main__":
    main()
