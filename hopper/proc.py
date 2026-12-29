"""Prozesse erkennen und beenden (Windows und Linux)."""

from __future__ import annotations

import contextlib

import psutil


def start_time(pid: int) -> float:
    """Startzeit eines Prozesses, 0 = gibt es nicht."""
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return 0.0


def alive(pid: int, started: float) -> bool:
    if pid <= 0:
        return False
    try:
        process = psutil.Process(pid)
        # PIDs werden wiederverwendet: Die Startzeit muss passen (1 s Toleranz).
        return process.status() != psutil.STATUS_ZOMBIE and abs(process.create_time() - started) < 1
    except psutil.AccessDenied:
        return True
    except psutil.Error:
        return False


def kill_tree(pid: int) -> None:
    """Beendet einen Prozess mit allen Kindern (cmd.exe -> hop-run.bat -> java)."""
    try:
        parent = psutil.Process(pid)
        tree = [*parent.children(recursive=True), parent]
    except psutil.Error:
        return
    for process in tree:
        with contextlib.suppress(psutil.Error):
            process.kill()
    psutil.wait_procs(tree, timeout=15)
