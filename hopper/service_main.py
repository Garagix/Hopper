"""Startpunkt des Windows-Dienstes: python -I -S service_main.py <site-packages> <python der venv> <Ordner> <Dienstname>

Die Dienstverwaltung muss python.exe selbst starten. Das python.exe einer venv ist nur ein Starter, der einen
zweiten Prozess öffnet, und den kennt Windows nicht. Deshalb läuft der Dienst mit dem eigentlichen Python und
holt sich die Pakete der venv selbst.
"""

import site
import sys

if __name__ == "__main__":
    packages, python, root, name = sys.argv[1:]
    site.addsitedir(packages)
    sys.executable = python  # damit starten die Worker

    from hopper.service import host

    host(root, name)
