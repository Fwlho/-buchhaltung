# Update für den NAS (Betrieb OHNE Docker): lädt die neue Programmversion von diesem Windows-Rechner hoch und
# spielt sie auf dem NAS ein (deploy/nas-update.sh: anhalten, sichern, einspielen, Datenbank anpassen, starten,
# prüfen – bei Problemen automatisch zurück zum alten Stand).
#
# Aufruf in PowerShell im Programmordner:
#     .\deploy\nas-hochladen.ps1 -Server IHR-NAS-BENUTZER@192.168.8.224
# Unterwegs wird zweimal gefragt: Ihr NAS-Passwort (Anmeldung) und noch einmal für sudo.
#
# Übertragen werden NUR die Programmdateien – nie die .env, nie der Ordner data (lokale Daten).
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [switch]$NurPaket   # nur das Paket bauen und den Inhalt anzeigen (zum Prüfen), nichts hochladen
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$teile = @("app", "alembic", "alembic.ini", "requirements.txt", "run.py", "deploy")
$paket = Join-Path $env:TEMP "buchhaltung-paket.tar.gz"

tar -czf $paket -C $root --exclude=__pycache__ --exclude=*.pyc @teile
if ($LASTEXITCODE -ne 0) { throw "Das Paket konnte nicht gebaut werden." }
if ($NurPaket) {
    tar -tzf $paket
    Write-Host "Paket: $paket"
    return
}

Write-Host "Lade die neue Version hoch nach $Server ..."
scp $paket (Join-Path $PSScriptRoot "nas-update.sh") "${Server}:/tmp/"
if ($LASTEXITCODE -ne 0) { throw "Hochladen fehlgeschlagen." }
Remove-Item $paket

Write-Host "Spiele die neue Version auf dem NAS ein (fragt nach dem sudo-Passwort) ..."
ssh -t $Server "sed -i 's/\r$//' /tmp/nas-update.sh && sudo bash /tmp/nas-update.sh /tmp/buchhaltung-paket.tar.gz; rc=`$?; rm -f /tmp/nas-update.sh /tmp/buchhaltung-paket.tar.gz; exit `$rc"
if ($LASTEXITCODE -ne 0) { throw "Das Update hat nicht geklappt - siehe Meldungen oben." }
Write-Host "Fertig."
