# Hopper

Hopper startet Workflows und Pipelines von Apache Hop nach Zeitplan, in der richtigen Reihenfolge und mit Wiederholung bei Fehlern. Es löst das PowerShell-Tool „Hop-Orchestrator“ ab.

**Stand:** Alle geplanten Teile sind fertig: Kern, Weboberfläche, Meldungen, API- und DB-Schritte, Windows-Dienst, HTTPS und der Umzug vom alten Tool.

![Übersicht mit Beispieldaten](docs/uebersicht.png)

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
.venv\Scripts\hopper benutzer admin --rolle admin
.venv\Scripts\hopper server
```

Der Server ist danach unter `http://localhost:8080` erreichbar.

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
| `hopper archiv jetzt\|zurueckholen` | Datenbank archivieren, siehe unten |
| `hopper umzug <alter Ordner> [Job …]` | Jobs vom alten Tool übernehmen, siehe unten |
| `hopper dienst einrichten\|status\|umstellen\|entfernen` | Windows-Dienst, siehe unten |
| `hopper https antrag\|zertifikat\|selbst\|status\|aus` | HTTPS, siehe unten |
| `hopper benutzer <Name> --rolle leser\|bediener\|admin` | Benutzer anlegen oder Passwort neu setzen |

Exit-Codes: 0 erfolgreich, 1 fehlgeschlagen, 2 Aufruf falsch, 3 abgebrochen, 4 übersprungen oder verloren, 5 Server läuft nicht, 124 Zeitlimit.

## Ordner

```text
<HOPPER_ROOT>/
  config/settings.json   gleiches Format wie im alten Tool
  config/users.json      Benutzer mit Passwort-Hash, gleiches Format
  config/secrets.json    Passwörter und Webhook-Adressen, unter Windows mit DPAPI verschlüsselt
  jobs/*.json            gleiches Format, darf auf einem Netzlaufwerk liegen (jobsFolder)
  data/hopper.db         Läufe, Warteschlange, Protokoll. Muss auf einer lokalen Platte liegen
  data/runs/<Tag>/<Lauf>/run.log
```

### Archiv der Datenbank

Jede Nacht um 03:00 Uhr legt Hopper eine vollständige, geprüfte Kopie von `hopper.db` an, ohne den Betrieb anzuhalten. Kurz danach löscht das Aufräumen Läufe, die älter als 90 Tage sind (`retentionDays`).

```mermaid
flowchart LR
    D[(hopper.db<br/>letzte 90 Tage)] -->|jede Nacht 03:00| T[Tageskopien<br/>14 Tage]
    T -->|erste im Monat| M[Monatskopien<br/>für immer]
    M -->|hopper archiv zurueckholen| D
```

- **Ordner und Dauer:** Administration, Einstellungen. Voreingestellt ist `data/archiv`. Gegen einen Plattenschaden hilft nur ein anderes Laufwerk oder eine Freigabe, auf der das Dienstkonto schreiben darf.
- **Sofort:** `hopper archiv jetzt`, mit `--ordner` auch woandershin. Diese Kopien löscht Hopper nie.
- **Ansehen:** Jede Kopie ist eine einzelne SQLite-Datei, lesbar zum Beispiel mit dem DB Browser for SQLite.
- **Zurückholen:** Dienst stoppen, `hopper archiv zurueckholen <Datei>`, Dienst starten. Was damals wartete oder lief, startet nicht noch einmal. Die bisherige Datenbank bleibt als `hopper-ersetzt-….db` liegen.
- **Nicht enthalten:** die Logs in `data/runs` und die Ordner `config` und `jobs`. Für ein vollständiges Backup diese Ordner mitsichern. Bitte `hopper.db` nicht im laufenden Betrieb kopieren, die neuesten Änderungen stehen in einer Nebendatei.
- **Fehler:** stehen im Protokoll, in der Ereignisanzeige (3006) und unter Administration, Betrieb. Hopper versucht es stündlich wieder.

Hopper liest Änderungen an Jobs und Einstellungen von selbst ein. Nur Adresse und Port (`server`) brauchen einen Neustart.

Hop schreibt seine Audit-Dateien nach `data/hop-audit`. Einen anderen Ordner legt die Umgebungsvariable `HOP_AUDIT_FOLDER` fest.

## Betrieb als Windows-Dienst

Der Dienst startet mit dem Server und läuft auch, wenn niemand angemeldet ist. Ein Zusatzprogramm wie NSSM ist nicht nötig.

```mermaid
sequenceDiagram
    participant W as Windows (Dienste)
    participant H as Hopper-Dienst
    participant L as Hop-Läufe
    W->>H: Start
    H->>L: startet Läufe als eigene Prozesse
    W->>H: Stopp
    Note over L: laufen weiter
    W->>H: Start
    H->>L: erfasst laufende Läufe wieder
```

### Installieren, ohne git, Python und Internet

Unter [Releases](https://github.com/Garagix/Hopper/releases) liegt nach jeder Änderung ein fertiges Paket `hopper-<Version>.zip`. Es enthält Python und alle Bibliotheken, wie ein Umzugskarton, in dem auch das Werkzeug liegt. Nur Apache Hop und Java müssen auf dem Server schon vorhanden sein.

```mermaid
flowchart LR
    G[GitHub baut und<br/>testet das Paket] --> R[Release<br/>hopper-….zip]
    R -->|am eigenen Rechner<br/>herunterladen| K[auf den Server<br/>kopieren, entpacken]
    K --> I[installieren.ps1]
    I -->|erstes Mal| D[Dienst<br/>einrichten]
    I -->|Update| U[Dienst wechselt<br/>zur neuen Version]
```

Im entpackten Ordner, in einer PowerShell als Administrator:

```powershell
powershell -ExecutionPolicy Bypass -File .\installieren.ps1
```

Hopper liegt danach in `C:\hopper` (anderer Ordner: `-Ziel D:\hopper`). Alle Befehle in diesem Text laufen dort über `C:\hopper\programm\hopper`, und `HOPPER_ROOT` muss nicht gesetzt sein.

- **Update:** neues Paket entpacken und dasselbe Skript starten. Es stellt den Dienst um. Laufende Workflows laufen mit der alten Version zu Ende. Einstellungen, Jobs und Läufe bleiben.
- **Zurück:** `installieren.ps1 -Version <Ordnername aus C:\hopper\programm>`
- **Aufräumen:** Jede Version braucht rund 200 MB. Alte Ordner in `C:\hopper\programm` darfst du löschen.
- **Python:** Das Paket bringt sein eigenes mit. Sicherheitsupdates für Python kommen deshalb mit einem neuen Paket, nicht über die Softwareverteilung.

### Dienst einrichten

In einer PowerShell als Administrator:

```powershell
C:\hopper\programm\hopper dienst einrichten --konto 'DOMÄNE\svc-hopper'
Start-Service Hopper
```

- **Konto:** Am besten ein verwaltetes Dienstkonto (gMSA, Name endet auf `$`), dann fragt niemand nach einem Passwort. Ohne `--konto` nimmt der Dienst sein eigenes Konto `NT SERVICE\Hopper`. Es meldet sich im Netz als Rechner an.
- **Rechte:** Die Einrichtung gibt dem Konto Schreibrechte auf `config`, `data` und `jobs` und das Recht „Als Dienst anmelden“. Hop, Java und die Hop-Projekte muss es selbst lesen dürfen.
- **Variablen:** `HOP_HOME` und `JAVA_HOME` müssen Systemvariablen sein, oder die Pfade stehen in den Einstellungen.
- **Netzlaufwerke:** Ein Dienst sieht Laufwerke aus deiner Anmeldung nicht. Trage sie in `settings.json` ein: `"driveMappings": { "F:": "\\\\fileserver\\hop" }`.
- **Prüfung:** Administration, Betrieb zeigt, was dem Dienstkonto fehlt.
- **Absturz:** Windows startet den Dienst nach 10 Sekunden neu, danach nach 1 und 5 Minuten.
- **Log des Dienstes:** `data/logs/hopper.log`
- **Ohne Paket:** Hopper läuft auch aus einer eigenen Python-Umgebung als Dienst. Python 3.14 muss dann **für alle Benutzer** installiert sein und Hopper außerhalb eines Benutzerprofils liegen. Vor einem Update mit `pip install .` den Dienst stoppen und warten, bis kein Lauf mehr aktiv ist.

### HTTPS

Ohne HTTPS gehen Passwörter unverschlüsselt durchs Netz. Hopper bringt HTTPS selbst mit, ein IIS davor ist nicht nötig.

```mermaid
flowchart LR
    A[hopper https antrag<br/>hop01.firma.local hop01] -->|antrag.csr| B[Zertifizierungsstelle<br/>der IT]
    B -->|.cer oder .p7b| C[hopper https zertifikat<br/>Datei]
    D[IT liefert .pfx] --> C
    C --> E[Restart-Service Hopper]
```

- **Eigener Antrag (empfohlen):** Der private Schlüssel verlässt den Server nie. Die IT nimmt die Vorlage „Webserver“.
- **Fertige `.pfx` der IT:** direkt mit `hopper https zertifikat <Datei>`, das Passwort wird abgefragt.
- **Übergang:** `hopper https selbst <Servername>`. Browser warnen, bis `config/https/zertifikat.pem` auf den Arbeitsplätzen verteilt ist.

Danach gilt Port 8443, und die alte http-Adresse leitet dorthin um (`--port`, `--umleiten`). `baseUrl` ändert sich mit, damit Links in Meldungen stimmen. Webhook-Aufrufer müssen die neue Adresse nutzen: Über http nimmt Hopper keine Daten mehr an.

- **Firewall:** `New-NetFirewallRule -DisplayName Hopper -Direction Inbound -Protocol TCP -LocalPort 8443,8080 -Action Allow`
- **Verlängern:** wie beim ersten Mal, dann den Dienst neu starten. Ab 21 Tagen vor Ablauf warnt Hopper täglich in der Ereignisanzeige.
- **Schlüssel:** verschlüsselt in `config/https`, das Passwort dazu liegt mit DPAPI geschützt in `secrets.json`.
- **Zurück zu http:** `hopper https aus`, dann neu starten.

### Ereignisanzeige

Wichtige Ereignisse stehen zusätzlich im Windows-Protokoll „Anwendung“, damit die Überwachung der IT reagieren kann. Quelle ist `Hop-Orchestrator` wie im alten Tool, änderbar mit `eventLog.source`. Danach `hopper dienst einrichten` wiederholen.

| ID | Stufe | Ereignis |
|---|---|---|
| 1001 | Fehler | Lauf fehlgeschlagen |
| 1002 | Fehler | Lauf verloren |
| 1003 | Warnung | Lauf dauert ungewöhnlich lange |
| 1004 | Warnung | Frist verpasst |
| 1005 | Warnung | zu lange gewartet, nicht gestartet |
| 2001 | Warnung | Job-Datei ungültig |
| 3001 | Fehler | Fehler im Planer oder bei den Meldungen |
| 3002 | Warnung | Netzlaufwerk nicht verbunden |
| 3003 | Warnung | Selbstprüfung beim Start hat Fehler gefunden |
| 3004 | Warnung | HTTPS-Zertifikat läuft in weniger als 21 Tagen ab |
| 3005 | Fehler | Hopper ist nicht gestartet |
| 3006 | Warnung | Datenbank ließ sich nicht archivieren |

## Umzug vom alten Tool

Beide Tools laufen eine Zeit lang nebeneinander, und die Jobs ziehen in kleinen Gruppen um. Wie bei einem Büroumzug: Abteilung für Abteilung, und jeder Schreibtisch steht immer nur an einem Ort.

```mermaid
flowchart LR
    A[1 Einstellungen<br/>übernehmen] --> B[2 Dienst auf<br/>Port 8081 starten]
    B --> C[3 Eine Gruppe<br/>umziehen]
    C --> D{4 Einige Tage<br/>gut gelaufen?}
    D -->|ja, nächste Gruppe| C
    D -->|nein| E[zurück ins<br/>alte Tool]
    D -->|ja, alle fertig| F[5 Altes Tool<br/>abschalten]
```

```powershell
# Mit dem Installationspaket steht hopper für C:\hopper\programm\hopper. Das alte Tool liegt im Beispiel in C:\hop-orchestrator

# 1 Einstellungen, Benutzer, Passwörter und Verbindungen kopieren
hopper umzug C:\hop-orchestrator --einstellungen --port 8081

# 2 Dienst einrichten und starten, dann Administration, Betrieb ansehen
hopper dienst einrichten --konto 'DOMÄNE\svc-hopper'
Start-Service Hopper

# 3 Überblick mit Gruppen, dann eine Gruppe umziehen
hopper umzug C:\hop-orchestrator
hopper umzug C:\hop-orchestrator job_a job_b

# Falls etwas nicht passt
hopper umzug C:\hop-orchestrator job_a job_b --zurueck
```

- **Nie doppelt:** Der Umzug pausiert einen Job zuerst im alten Tool und legt ihn dann in Hopper an. Die Datei im alten Tool bleibt, ihre Beschreibung beginnt mit „[umgezogen nach Hopper]“. Bitte dort nicht wieder einschalten.
- **Gruppen:** Folgejobs und Sperrgruppen wirken nur innerhalb eines Tools. Was so verbunden ist, zieht gemeinsam um.
- **Prüfung vorher:** Hopper lehnt den Umzug ab, wenn ein Job gerade läuft, in weniger als 3 Minuten startet oder in Hopper einen Fehler hätte.
- **Webhooks:** Die Schlüssel ziehen mit um, Aufrufer müssen nur die Adresse ändern.
- **Läufe von früher** bleiben im alten Tool. Die übliche Dauer lernt Hopper neu, die Warnung „ungewöhnlich lange“ kommt deshalb erst nach 5 erfolgreichen Läufen.
- **Zum Schluss:** Dienst des alten Tools stoppen und auf „Deaktiviert“ stellen, Morgen-Zusammenfassung in Hopper einschalten, HTTPS einrichten.

## Weboberfläche

| Bereich | Frage, die er beantwortet |
|---|---|
| Übersicht | Was ist kaputt, was läuft, was kommt heute noch? |
| Jobs | Wie geht es jedem Job? Jede Job-Seite zeigt Schritte mal Läufe als Raster und frühere Fassungen |
| Läufe | Warum ist ein Lauf fehlgeschlagen? Die Ursache steht oben, das Log springt zur Stelle |
| Ablauf | Welcher Job startet nach welchem, und wie weit ist die Kette? |
| Administration | Verbindungen, Meldungen, Benutzer, Hop-Projekte, Einstellungen, Prüfung (nur Admins) |

Die Oberfläche ist HTML, CSS und JavaScript ohne Framework und ohne Build-Schritt. Sie lädt nichts aus dem Internet. Die Schrift Inter (OFL) und die Symbole von Phosphor (MIT) liegen im Repo, ihre Lizenzen daneben.

## API- und DB-Schritte

Ein Schritt kann statt Hop auch eine API aufrufen oder eine Prozedur in einer Datenbank starten. `${NAME}` steht darin für einen Parameter. Die Zugangsdaten liegen als Verbindung unter Administration, nie im Job.

| Datenbank | Parameter | Auf dem Server nötig |
|---|---|---|
| SQL Server | nach Name | nichts, der Treiber ist dabei |
| Oracle ab 12.1 | nach Name | nichts. Nur die Anmeldung mit dem Windows-Konto braucht den Oracle Client |
| PostgreSQL | nach Name | nichts. Funktionen gehen auch |
| MySQL | nach Reihenfolge | nichts |
| ODBC, zum Beispiel DB2 | nach Reihenfolge | Treiber und Datenquelle (System-DSN, 64 Bit) |

- **Fehler:** Ein Rückgabewert ungleich 0 (SQL Server) und jeder Fehler der Datenbank lassen den Schritt fehlschlagen.
- **Log:** Meldungen der Prozedur (`PRINT`, `DBMS_OUTPUT`, `RAISE NOTICE`) und die ersten 20 Zeilen jedes Ergebnisses.
- **Zeitlimit:** Die Datenbank bricht 15 Sekunden vor dem Limit des Jobs selbst ab. Bei einem Abbruch von Hand kann eine Prozedur in der Datenbank noch weiterlaufen.
- **TNS-Alias bei Oracle:** Server leer lassen. Die Umgebungsvariable `TNS_ADMIN` nennt den Ordner der `tnsnames.ora`.
- **SQL Server:** Ohne die Option `Encrypt=yes` ist nur die Anmeldung verschlüsselt, wie im alten Tool.

## Meldungen

Hopper meldet an Teams (Webhook aus „Workflows“) und per E-Mail. Eingerichtet wird das unter Administration, Benachrichtigungen. Jeder Job kann einen eigenen Teams-Kanal und eigene Empfänger haben.

| Anlass | Wer bekommt es |
|---|---|
| Lauf fehlgeschlagen oder verloren | jeder Job mit eingeschaltetem Alarm |
| Lauf dauert ungewöhnlich lange | wie oben, abschaltbar mit `unusualAlarm` |
| Frist verpasst, zu lange gewartet | wie oben |
| Lauf erfolgreich | nur mit `alarmOnSuccess` |
| Morgen-Zusammenfassung | Kanäle der Zusammenfassung |

Ist Teams oder der Mailserver nicht erreichbar, folgen neue Versuche nach 1, 5, 15 und 60 Minuten. Sie überstehen auch einen Neustart. Was gesendet wurde und was nicht, steht im Protokoll. Ein neu eingeschalteter Kanal bekommt keine alten Meldungen.

## API

Pfade, Felder und Fehlertexte sind die des alten Tools. Die Vertragstests des alten Tools prüfen das.

- **Rollen:** Leser sehen, Bediener starten und stoppen, Admins ändern.
- **Anmeldung:** `POST /login` setzt ein Sitzungs-Cookie. Nach 5 Fehlversuchen ist der Name 15 Minuten gesperrt.
- **Ändernde Aufrufe** brauchen den Header `X-Hop-UI`. Er schützt vor Aufrufen durch fremde Webseiten.
- **Webhook:** `POST /webhook/<Job>` mit dem Header `X-Hop-Token` startet einen Job von außen.

Neu gegenüber dem alten Tool:

| Aufruf | Zweck |
|---|---|
| `GET /api/jobs/<Name>/history` | frühere Fassungen der Job-Datei mit Zeit und Benutzer |
| `GET /api/plan?start=…&end=…` | Tagesplan: Läufe und geplante Starts je Job, Zeiten in Millisekunden |
| `GET /api/runs?steps=1` | Läufe mit den Ergebnissen ihrer Schritte |
| `POST /api/runs/<ID>/rerun` mit `{"fromStep": 2}` | Lauf ab einem Schritt wiederholen, gezählt ab 0 |

## Unterschiede zum alten Tool

- **Meldungen:** Das alte Tool versuchte es nur einmal. Hopper wiederholt.
- **Teams-Kanal fehlt:** Der Job bekommt eine Warnung und läuft weiter. Im alten Tool galt er als fehlerhaft und startete nicht.
- **Active Directory:** Die Anmeldung über AD entfällt, es gibt nur lokale Benutzer.
- **Sitzungen:** Eine neue Rolle gilt erst nach der nächsten Anmeldung. Ein neues Passwort beendet die anderen Sitzungen.
- **Projektordner nicht erreichbar:** Der Job startet und schlägt sichtbar fehl. Das alte Tool ließ ihn still aus.
- **Ende der Sommerzeit:** Beide Tools starten einen Job um 02:30 Uhr nur einmal, in der ersten der beiden Stunden. Die Vorschau des alten Tools zeigte die zweite.
- **HTTPS:** Das Zertifikat liegt in `config/https`, nicht im Windows-Speicher. `certificateSubject` und `certificateThumbprint` haben keine Wirkung.
- **Datei-Auslöser:** entfällt. Ein Job mit `fileTrigger` bekommt eine Warnung.
- **Verbindungen in alter Form** (fertiger Connection-String): bei Datenbanken bitte neu erfassen. Die Weboberfläche zeigt sie an.

## Entwicklung

```powershell
uv sync
uv run pytest -n auto
uv run ruff check
uv run paket/bauen.py   # Installationspaket in dist/
```

Die Tests brauchen weder Hop noch Java, eine Attrappe ersetzt `hop-run`. Die Tests für PostgreSQL und MySQL laufen nur mit einer Datenbank, siehe `tests/test_step.py`. SQL Server und Oracle sind nicht automatisch getestet. `tests/data/startzeiten.json` enthält Startzeiten, die das alte Tool berechnet hat.

| Modul | Aufgabe |
|---|---|
| `server.py` | Hauptprozess, Takt, nächtliches Aufräumen |
| `planner.py` | was startet, was wartet, was wird übersprungen |
| `worker.py` | ein Lauf: Schritte, Wiederholung, Zeitlimits |
| `schedule.py` | Cron und Kalender-Zeitpläne |
| `jobs.py`, `job_folder.py` | Jobs prüfen, Job-Ordner lesen und ändern |
| `web/` | Webserver, Anmeldung, API, Datenstrom für Änderungen |
| `web/static/assets/` | Oberfläche: Einstieg `app.js`, in `js/` `core.js` (Darstellung, API-Aufrufe) und eine Datei je Seite |
| `step.py`, `database.py` | API- und DB-Schritte, Unterschiede der Datenbank-Treiber |
| `notify.py`, `messages.py` | Meldungen: Warteschlange und Versand, Inhalt und Darstellung |
| `users.py`, `vault.py`, `connections.py` | Benutzer, Passwörter, Verbindungen |
| `stats.py`, `checks.py`, `projects.py`, `settings_edit.py` | Auswertungen, Systemprüfung, Hop-Projekte, Einstellungen ändern |
| `hop.py` | Hop-Projekte und Aufruf von `hop-run` |
| `service.py`, `service_main.py`, `eventlog.py` | Windows-Dienst, Ereignisanzeige |
| `archive.py` | Archiv der Datenbank |
| `https.py` | Zertifikate, Umleitung von http |
| `migrate.py` | Umzug vom alten Tool |
| `store.py` | SQLite |
| `runs.py`, `logs.py`, `proc.py`, `drives.py`, `clock.py`, `settings.py`, `cli.py` | Helfer |
