# Hopper

Hopper startet Workflows und Pipelines von Apache Hop nach Zeitplan, in der richtigen Reihenfolge und mit Wiederholung bei Fehlern. Es löst das PowerShell-Tool „Hop-Orchestrator“ ab.

**Stand:** Kern ohne Weboberfläche (Schritt 2 von 4). Es fehlen noch: Weboberfläche und API, Anmeldung, Teams- und E-Mail-Meldungen, API- und DB-Schritte, Betrieb als Windows-Dienst.

## So arbeitet Hopper

Ein Bahnhof als Bild: Der **Planer** ist der Fahrdienstleiter, die **Warteschlange** der Bahnsteig, jeder **Worker** ein eigener Zug. Fällt ein Zug aus, fährt der Rest weiter.

```mermaid
flowchart LR
    J[Job-Dateien<br/>jobs/*.json] -->|alle 10 s lesen| P[Planer<br/>Takt alle 2 s]
    P -->|Zeitplan fällig<br/>Vorgänger erfolgreich| Q[(Warteschlange<br/>SQLite)]
    M[hopper start] --> Q
    Q -->|Platz frei, keine Sperre| W[Worker<br/>1 Prozess je Lauf]
    W --> H[hop-run]
    W -->|Status, Schritte| D[(hopper.db)]
    H -->|Ausgabe| L[run.log]
```

Regeln der Warteschlange, älteste Läufe zuerst:

| Situation | Was passiert |
|---|---|
| Alle Plätze belegt (`maxParallelRuns`) | wartet |
| Eine Sperrgruppe (`lockGroups`) ist belegt | wartet |
| Derselbe Job läuft noch (`allowParallel: false`) | Zeitplan: übersprungen, sonst: wartet |
| Wartezeit über `maxWaitMinutes` | übersprungen, mit Eintrag im Protokoll |
| Job ist pausiert | übersprungen, außer beim Start von Hand |

Außerdem gilt:

- **Folgejobs:** `after` startet einen Job nach jedem erfolgreichen Lauf *eines* der genannten Jobs.
- **Wiederholung:** Sie beginnt beim fehlgeschlagenen Schritt, nicht von vorn.
- **Neustart:** Laufende Hop-Läufe überleben einen Neustart des Servers und werden wieder erfasst.
- **Pause:** War der Server aus, werden höchstens 10 Minuten nachgeholt.
- **Netzlaufwerk weg:** Es gilt der zuletzt gelesene Stand der Job-Dateien, auch nach einem Neustart.

## Ausprobieren

Voraussetzungen: Python 3.14, Apache Hop und Java. Das Beispiel nutzt das Hop-Projekt `beispiel/hop-projekt`.

```powershell
py -3.14 -m venv .venv
.venv\Scripts\pip install .

# Hop bekannt machen und das Beispielprojekt anmelden (nur einmal)
$env:HOP_HOME = 'C:\hop\client\hop'
& "$env:HOP_HOME\hop-conf.bat" --project-create --project=beispiel --project-home="$PWD\beispiel\hop-projekt"

$env:HOPPER_ROOT = "$PWD\beispiel"
.venv\Scripts\hopper jobs
.venv\Scripts\hopper server
```

In einem zweiten Fenster (`HOP_HOME` und `HOPPER_ROOT` dort auch setzen):

```powershell
.venv\Scripts\hopper start beispiel_folgejob LAUF_NAME=test --warten
```

| Befehl | Zweck |
|---|---|
| `hopper server` | Planer starten, läuft bis Strg+C |
| `hopper jobs` | Jobs mit nächstem Start, Fehlern und Warnungen |
| `hopper naechste [Job] -n 10` | nächste Startzeiten |
| `hopper start <Job> [NAME=WERT …] [--warten]` | Job starten |
| `hopper laeufe [Job]` | letzte Läufe |
| `hopper log <Lauf oder Job> [--folgen]` | Log ansehen |
| `hopper stopp <Lauf oder Job>` | Lauf abbrechen |

Exit-Codes: 0 erfolgreich, 1 fehlgeschlagen, 2 Aufruf falsch, 3 abgebrochen, 4 übersprungen oder verloren, 5 Server läuft nicht, 124 Zeitlimit.

## Ordner

```text
<HOPPER_ROOT>/
  config/settings.json   gleiches Format wie im alten Tool
  jobs/*.json            gleiches Format, darf auf einem Netzlaufwerk liegen (jobsFolder)
  data/hopper.db         Läufe, Warteschlange, Protokoll. Muss auf einer lokalen Platte liegen
  data/runs/<Tag>/<Lauf>/run.log
```

## Unterschiede zum alten Tool

- **Projektordner nicht erreichbar:** Der Job startet und schlägt sichtbar fehl. Das alte Tool ließ ihn still aus.
- **Ende der Sommerzeit:** Beide Tools starten einen Job um 02:30 Uhr nur einmal, in der ersten der beiden Stunden. Die Vorschau des alten Tools zeigte die zweite.
- **Datei-Auslöser:** entfällt. Ein Job mit `fileTrigger` bekommt eine Warnung.
- **API- und DB-Schritte:** Ein Job mit so einem Schritt gilt bis zu ihrer Umsetzung als fehlerhaft und startet nicht.

## Entwicklung

```powershell
uv sync
uv run pytest -n auto
uv run ruff check
```

Die Tests brauchen weder Hop noch Java, eine Attrappe ersetzt `hop-run`. `tests/data/startzeiten.json` enthält Startzeiten, die das alte Tool berechnet hat.

| Modul | Aufgabe |
|---|---|
| `server.py` | Hauptprozess, Takt, nächtliches Aufräumen |
| `planner.py` | was startet, was wartet, was wird übersprungen |
| `worker.py` | ein Lauf: Schritte, Wiederholung, Zeitlimits |
| `schedule.py` | Cron und Kalender-Zeitpläne |
| `jobs.py` | Job-Dateien lesen und prüfen |
| `hop.py` | Hop-Projekte und Aufruf von `hop-run` |
| `store.py` | SQLite |
| `runs.py`, `logs.py`, `proc.py`, `drives.py`, `clock.py`, `settings.py`, `cli.py` | Helfer |
