<#
Installiert oder aktualisiert Hopper. Braucht weder git noch Python noch Internet.

Jede Version liegt in einem eigenen Ordner. Laufende Workflows behalten bei einem Update ihre Version,
und ein Wechsel zurück ist jederzeit möglich:

  <Ziel>\programm\hopper.cmd    Aufruf der eingestellten Version
  <Ziel>\programm\<Version>\    Python, Bibliotheken und Hopper
  <Ziel>\config, jobs, data     bleiben unverändert
#>
param(
    [string]$Ziel = 'C:\hopper',
    [string]$Dienst = 'Hopper',
    [string]$Version = ''  # leer = Version dieses Pakets, sonst eine schon installierte
)
$ErrorActionPreference = 'Stop'

function Set-ProgramRights([string]$Folder) {
    # Der Dienst führt diese Dateien aus. Ändern dürfen sie nur Administratoren und das System, lesen alle Angemeldeten.
    & icacls.exe $Folder /inheritance:r /grant '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' '*S-1-5-11:(OI)(CI)RX' /q | Out-Null
    if ($LASTEXITCODE) { throw "Die Rechte auf $Folder ließen sich nicht setzen." }
}

try {
    $user = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $user.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Bitte PowerShell „Als Administrator ausführen“.'
    }
    $Ziel = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Ziel).TrimEnd('\')
    $programs = Join-Path $Ziel 'programm'
    $fromPackage = -not $Version
    if ($fromPackage) { $Version = (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'version.txt') -Raw).Trim() }
    $folder = Join-Path $programs $Version

    if (Test-Path -LiteralPath $folder) {
        Write-Host "Version $Version ist schon da und wird eingestellt."
    }
    elseif (-not $fromPackage) {
        throw "Die Version $Version gibt es in $programs nicht."
    }
    else {
        Write-Host "Version $Version wird nach $folder entpackt ..."
        New-Item -ItemType Directory -Path $programs -Force | Out-Null
        Set-ProgramRights $programs
        # Erst fertig entpacken, dann umbenennen: So bleibt nach einem Abbruch keine halbe Version liegen
        $new = "$folder.neu"
        if (Test-Path -LiteralPath $new) { Remove-Item -LiteralPath $new -Recurse -Force }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory((Join-Path $PSScriptRoot 'programm.zip'), $new)
        Move-Item -LiteralPath $new -Destination $folder
    }
    $python = Join-Path $folder 'python\python.exe'

    if (Get-Service -Name $Dienst -ErrorAction SilentlyContinue) {
        & $python -I -m hopper --root $Ziel dienst umstellen --name $Dienst
        if ($LASTEXITCODE) { throw "Der Dienst $Dienst ließ sich nicht auf Version $Version umstellen." }
    }

    $call = Join-Path $programs 'hopper.cmd'
    $lines = @(
        '@echo off'
        'setlocal'
        'if not defined HOPPER_ROOT for %%I in ("%~dp0..") do set "HOPPER_ROOT=%%~fI"'
        "`"%~dp0$Version\python\python.exe`" -I -m hopper %*"
    )
    Set-Content -LiteralPath $call -Value $lines -Encoding Ascii

    Write-Host "Fertig. Hopper $Version ist eingestellt, Aufruf: $call"
    if (-not (Get-Service -Name $Dienst -ErrorAction SilentlyContinue)) {
        Write-Host @"

Nächste Schritte:
  Einstellungen des alten Tools übernehmen:  $call umzug C:\hop-orchestrator --einstellungen
  Ohne altes Tool einen Benutzer anlegen:    $call benutzer admin --rolle admin
  Dienst einrichten:                         $call dienst einrichten --konto 'DOMÄNE\svc-hopper'
  Dienst starten:                            Start-Service $Dienst
"@
    }
}
catch {
    Write-Host "Fehler: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
