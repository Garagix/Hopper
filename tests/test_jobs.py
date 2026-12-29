import json
import shutil
from pathlib import Path

import pytest

from hopper.job_folder import JobFolder


def errors(env, name="a"):
    return " ".join(next(j for j in env.jobs() if j.name == name).errors)


def test_valid_job_keeps_old_format(env):
    env.job(environment="test-dev", steps=["ok.hwf", {"file": "zwei.hwf", "name": None}], after=None, parameters=None)
    job = env.jobs()[0]
    assert job.errors == [] and job.warnings == []
    assert [s["file"] for s in job["steps"]] == ["ok.hwf", "zwei.hwf"]
    assert job["after"] == [] and job["parameters"] == {}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"cron": "99 * * * *"}, "Cron"),
        ({"project": "fehlt"}, "nicht registriert"),
        ({"project": ""}, "Projekt fehlt"),
        ({"environment": "fremd"}, "gehört zu Projekt"),
        ({"environment": "nix"}, "nicht angelegt"),
        ({"steps": []}, "Mindestens ein Schritt"),
        ({"steps": ["fehlt.hwf"]}, "gibt es im Projektordner"),
        ({"steps": ["../ok.hwf"]}, "außerhalb"),
        ({"steps": ["C:\\x\\ok.hwf"]}, "relativ"),
        ({"steps": ["ok.txt"]}, ".hwf"),
        ({"steps": [{"type": "sql", "procedure": "p"}]}, "Datenbank-Verbindung fehlt"),
        ({"steps": [{"type": "sql", "procedure": "p", "connection": "weg"}]}, "Verbindung 'weg' gibt es nicht"),
        ({"steps": [{"type": "sql", "procedure": "p; DROP TABLE x"}]}, "Prozedurname ungültig"),
        ({"steps": [{"type": "http", "url": "file:///etc/passwd"}]}, "http://"),
        ({"steps": [{"type": "http", "url": "http://x", "method": "TRACE"}]}, "Methode 'TRACE'"),
        ({"steps": [{"type": "http", "url": "http://x", "expectStatus": "ok"}]}, "Erwarteter Status"),
        ({"steps": [{"type": "http", "url": "http://x", "headers": {"A B": "1"}}]}, "Header-Name"),
        ({"parameters": {"A": "1 & del *"}}, "nicht erlaubtes Zeichen"),
        ({"parameters": {"1A": "x"}}, "Parametername"),
        ({"retries": 11}, "höchstens 10"),
        ({"timeoutMinutes": "bald"}, "ganze Zahl"),
        ({"lockGroups": ["mit leer"]}, "Sperrgruppe"),
        ({"deadline": "7 Uhr"}, "Frist"),
        ({"after": ["niemand"]}, "existiert nicht"),
        ({"after": ["a"]}, "sich selbst"),
        ({"cronStartAt": "morgen"}, "gilt ab"),
    ],
)
def test_errors(env, fields, expected):
    env.job(**fields)
    assert expected in errors(env)


def test_cycle_duplicate_and_unreadable(env):
    env.job("a", after=["B"])  # Schreibweise ist egal
    env.job("b", after=["a"])
    env.job("frei")
    (env.job_folder / "kaputt.json").write_text("{")
    (env.job_folder / "liste.json").write_text("[]")
    (env.job_folder / "zweit.json").write_text(json.dumps(env.job("frei") | {"name": "FREI"}))
    assert "Kreis" in errors(env, "a") and "Kreis" in errors(env, "b")
    assert errors(env, "frei") == ""
    assert "doppelt" in errors(env, "FREI")
    assert "nicht lesbar" in errors(env, "kaputt") and "nicht lesbar" in errors(env, "liste")


def test_unreachable_project_is_only_a_warning(env):
    """Netzlaufwerk weg: Der Job bleibt aktiv und scheitert sichtbar, statt still nicht zu starten."""
    env.job()
    shutil.move(env.project, env.root / "weg")
    job = env.jobs()[0]
    assert not job.errors
    assert "gibt es nicht" in job.warnings[0]


def test_file_trigger_warns(env):
    env.job(fileTrigger={"path": "D:\\import"})
    assert "Datei-Auslöser" in env.jobs()[0].warnings[0]


def test_folder_unreachable_uses_last_state(env):
    env.job("a")
    env.job("b")
    folder = JobFolder(env.settings, env.store)
    assert len(folder.read()) == 2
    shutil.move(env.job_folder, env.root / "getrennt")

    jobs = folder.read()
    assert [j.name for j in jobs] == ["a", "b"] and "nicht erreichbar" in folder.problem
    # auch nach einem Neustart des Servers
    restarted = JobFolder(env.settings, env.store)
    assert [j.name for j in restarted.read()] == ["a", "b"]

    shutil.move(env.root / "getrennt", env.job_folder)
    (env.job_folder / "b.json").unlink()
    env.job("a", cron="0 6 * * *")
    jobs = folder.read()
    assert [j.name for j in jobs] == ["a"] and jobs[0].timer
    kinds = {e["kind"] for e in env.store.events()}
    assert sorted(kinds) == ["job-datei-entfernt", "job-datei-geaendert", "jobordner-da", "jobordner-weg"]


def test_one_locked_file_does_not_block_the_others(env, monkeypatch):
    env.job("a")
    env.job("b")
    folder = JobFolder(env.settings, env.store)
    folder.read()
    env.job("a", description="neu")
    env.job("b", description="neu")
    original = Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name == "a.json":
            raise PermissionError(13, "gesperrt")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    a, b = folder.read()
    assert (a["description"], b["description"]) == ("", "neu")
    assert "a.json" in folder.problem
