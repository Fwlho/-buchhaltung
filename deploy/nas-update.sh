#!/bin/bash
# Spielt eine neue Programmversion auf dem NAS ein (Betrieb OHNE Docker, systemd-Dienst „buchhaltung“).
#
# Normalerweise startet dieses Skript automatisch über den Windows-Rechner:
#     .\deploy\nas-hochladen.ps1 -Server BENUTZER@NAS-IP
# Von Hand auf dem NAS:
#     sudo bash nas-update.sh /tmp/buchhaltung-paket.tar.gz     # neue Version einspielen
#     sudo bash nas-update.sh zurueck                          # Stand vor dem letzten Update zurückholen
#
# Ablauf: Programm anhalten → Sicherung (Programmordner inkl. .env und Daten) → neue Programmdateien einspielen →
# fehlende Python-Pakete nachinstallieren → Datenbank anpassen → Programm starten → prüfen, ob es antwortet.
# Klappt etwas nicht, wird automatisch der alte Stand (Programm UND Daten aus der Sicherung) zurückgeholt.
#
# Angefasst werden nur die Programmteile (app, alembic, alembic.ini, requirements.txt, run.py, deploy) –
# nie die .env, nie der Daten-Ordner. Wo das Programm liegt, unter welchem Benutzer und mit welchem Python es
# läuft, liest das Skript aus dem systemd-Dienst; es muss also nichts eingestellt werden.
set -uo pipefail

DIENST="${DIENST:-buchhaltung}"
BEHALTEN="${UPDATE_BEHALTEN:-5}"          # so viele „vor-update“-Sicherungen bleiben liegen
PRUEF_SEKUNDEN="${PRUEF_SEKUNDEN:-90}"    # so lange darf der Start dauern
TEILE=(app alembic alembic.ini requirements.txt run.py deploy)

fehler() { echo "FEHLER: $*" >&2; exit 1; }
schritt() { echo; echo "== $* =="; }

if [ "$(id -u)" != "0" ] && [ -z "${NAS_UPDATE_OHNE_ROOT:-}" ]; then
    fehler "Bitte mit sudo starten:  sudo bash $0 ${1:-}"
fi

# ---- Angaben aus dem systemd-Dienst -------------------------------------------------------------------------
wert() { systemctl show "$DIENST" -p "$1" --value 2>/dev/null; }
[ "$(wert LoadState)" = "loaded" ] || fehler "Der Dienst „$DIENST“ wurde nicht gefunden (systemctl status $DIENST)."
ORDNER="$(wert WorkingDirectory)"
BENUTZER="$(wert User)"
# ExecStart sieht so aus: { path=… ; argv[]=/opt/…/python3 -m uvicorn app.main:app … ; ignore_errors=no ; … }
BEFEHL="$(wert ExecStart | sed -n 's/.*argv\[\]=\([^;]*\);.*/\1/p')"
[ -n "$ORDNER" ] && [ -d "$ORDNER/app" ] && [ -f "$ORDNER/.env" ] \
    || fehler "Programmordner nicht erkannt (WorkingDirectory des Dienstes: „$ORDNER“)."

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
    erstes="${BEFEHL%% *}"
    case "$(basename "$erstes")" in
        python*) PY="$erstes" ;;
        *) [ -x "$(dirname "$erstes")/python3" ] && PY="$(dirname "$erstes")/python3" ;;
    esac
fi
[ -n "$PY" ] && [ -x "$PY" ] || fehler "Python des Programms nicht gefunden (Startbefehl: $BEFEHL). Notfalls: PYTHON=/pfad/python3 sudo -E bash $0 …"

DATEN="$(grep -E '^DATA_DIR=' "$ORDNER/.env" | tail -n 1 | cut -d= -f2- | tr -d '"'"'"'\r')"
DATEN="${DATEN:-$ORDNER/data}"
case "$DATEN" in /*) ;; *) DATEN="$ORDNER/$DATEN" ;; esac

SICHERUNGEN="${UPDATE_SICHERUNGEN:-$(dirname "$ORDNER")/update-sicherungen}"

if [ -n "${PRUEF_URL:-}" ]; then
    URL="$PRUEF_URL"
else
    port="$(echo "$BEFEHL" | sed -n 's/.*--port[ =]\([0-9]*\).*/\1/p')"
    schema=http; case "$BEFEHL" in *ssl*) schema=https ;; esac
    host="$(echo "$BEFEHL" | sed -n 's/.*--host[ =]\([^ ]*\).*/\1/p')"
    case "$host" in ""|0.0.0.0|::|"[::]") host=127.0.0.1 ;; esac
    URL="$schema://$host:${port:-8443}/health"
fi

als() {  # als BENUTZER BEFEHL… – Programmteile laufen nie als root
    local wer="$1"; shift
    if [ -z "$wer" ] || [ "$wer" = "root" ] || [ "$wer" = "$(id -un)" ]; then "$@"; else runuser -u "$wer" -- "$@"; fi
}

laeuft() {
    local i=0
    while [ "$i" -lt "$PRUEF_SEKUNDEN" ]; do
        curl -fsk --max-time 5 "$URL" > /dev/null 2>&1 && return 0
        sleep 2; i=$((i + 2))
    done
    return 1
}

teile_entfernen() { for t in "${TEILE[@]}"; do rm -rf "${ORDNER:?}/$t"; done; }

sicherung_einspielen() {  # $1 = Sicherungsdatei
    systemctl stop "$DIENST" || true
    teile_entfernen
    tar -xzf "$1" -C / || return 1
    systemctl start "$DIENST"
}

# ---- Zurück zum Stand vor dem letzten Update ----------------------------------------------------------------
if [ "${1:-}" = "zurueck" ]; then
    datei="$(ls -1t "$SICHERUNGEN"/vor-update_*.tar.gz 2>/dev/null | head -n 1)"
    [ -n "$datei" ] || fehler "Keine Sicherung in $SICHERUNGEN gefunden."
    echo "Zurückholen: $datei"
    echo "ACHTUNG: Alles, was seit diesem Update im Programm erfasst wurde, geht dabei verloren."
    if [ "${ZUSTIMMUNG:-}" != "ja" ]; then
        read -r -p "Wirklich zurückholen? Zum Bestätigen „ja“ eingeben: " antwort
        [ "$antwort" = "ja" ] || fehler "Abgebrochen, nichts geändert."
    fi
    sicherung_einspielen "$datei" || fehler "Zurückholen fehlgeschlagen – bitte melden."
    if laeuft; then echo "Fertig: alter Stand läuft wieder ($URL)."; else fehler "Alter Stand eingespielt, aber das Programm antwortet nicht. Prüfen: journalctl -u $DIENST -n 50"; fi
    exit 0
fi

# ---- Neue Version einspielen --------------------------------------------------------------------------------
PAKET="${1:-}"
[ -n "$PAKET" ] && [ -f "$PAKET" ] || fehler "Paket fehlt. Aufruf: sudo bash $0 /tmp/buchhaltung-paket.tar.gz"
NEU="$(mktemp -d)"
trap 'rm -rf "$NEU"' EXIT
tar -xzf "$PAKET" -C "$NEU" || fehler "Das Paket ist beschädigt."
[ -f "$NEU/app/main.py" ] && [ -f "$NEU/alembic.ini" ] && [ -f "$NEU/requirements.txt" ] \
    || fehler "Das Paket enthält das Programm nicht vollständig – nichts geändert."
# Dateien aus Windows haben manchmal CR LF-Zeilenenden – bash bricht daran ab
sed -i 's/\r$//' "$NEU"/deploy/*.sh 2>/dev/null || true

echo "Programmordner: $ORDNER"
echo "Daten:          $DATEN"
echo "Benutzer:       ${BENUTZER:-root}"
echo "Python:         $PY"
echo "Prüfadresse:    $URL"

schritt "1/6 Programm anhalten"
systemctl stop "$DIENST" || fehler "Das Programm ließ sich nicht anhalten."

schritt "2/6 Sicherung (Programm, .env und Daten)"
mkdir -p "$SICHERUNGEN" && chmod 700 "$SICHERUNGEN"
SICHERUNG="$SICHERUNGEN/vor-update_$(date +%Y-%m-%d_%H-%M-%S).tar.gz"
pfade=("${ORDNER#/}")
case "$DATEN/" in "$ORDNER"/*) ;; *) [ -d "$DATEN" ] && pfade+=("${DATEN#/}") ;; esac
# „sicherungen“ = die nächtlichen Sicherungen des Programms – die müssen nicht noch einmal mit
if ! tar -czf "$SICHERUNG" -C / --exclude=sicherungen --exclude=__pycache__ --exclude=.venv "${pfade[@]}"; then
    rm -f "$SICHERUNG"
    systemctl start "$DIENST"
    fehler "Sicherung fehlgeschlagen (Platz auf dem NAS?). Nichts geändert, alte Version läuft weiter."
fi
chmod 600 "$SICHERUNG"
echo "Gesichert: $SICHERUNG ($(du -h "$SICHERUNG" | cut -f1))"

rueckfall() {
    echo
    echo "!! $1 – hole den alten Stand zurück …" >&2
    if sicherung_einspielen "$SICHERUNG" && laeuft; then
        echo "Alter Stand läuft wieder ($URL). Die neue Version wurde NICHT eingespielt." >&2
        echo "Bitte die Meldungen oben an Claude schicken." >&2
    else
        echo "ACHTUNG: Auch der alte Stand startet nicht. Sicherung: $SICHERUNG" >&2
        echo "Meldungen ansehen: journalctl -u $DIENST -n 50" >&2
    fi
    exit 1
}

schritt "3/6 Neue Programmdateien einspielen"
teile_entfernen
for t in "${TEILE[@]}"; do
    [ -e "$NEU/$t" ] && cp -a "$NEU/$t" "$ORDNER/"
done
[ -n "$BENUTZER" ] && { chown -R "$BENUTZER:" $(for t in "${TEILE[@]}"; do [ -e "$ORDNER/$t" ] && echo "$ORDNER/$t"; done) || rueckfall "Rechte setzen fehlgeschlagen"; }

schritt "4/6 Python-Pakete prüfen"
py_besitzer="$(stat -c %U "$(readlink -f "$PY")")"
als "$py_besitzer" "$PY" -m pip install --disable-pip-version-check -q -r "$ORDNER/requirements.txt" \
    || rueckfall "Pakete konnten nicht installiert werden (Internet?)"

schritt "5/6 Datenbank anpassen"
( cd "$ORDNER" && als "$BENUTZER" "$PY" -m alembic upgrade head \
    && als "$BENUTZER" "$PY" -m app.services.tresor \
    && als "$BENUTZER" "$PY" -m app.services.neustart ) || rueckfall "Datenbank-Anpassung fehlgeschlagen"

schritt "6/6 Programm starten"
systemctl start "$DIENST" || rueckfall "Start fehlgeschlagen"
laeuft || rueckfall "Das Programm antwortet nach dem Start nicht"

# Alte „vor-update“-Sicherungen aufräumen
ls -1t "$SICHERUNGEN"/vor-update_*.tar.gz 2>/dev/null | tail -n +"$((BEHALTEN + 1))" | while read -r alt; do rm -f "$alt"; done

echo
echo "Fertig: Die neue Version läuft ($URL). Bitte im Browser neu anmelden."
echo "Falls doch etwas nicht stimmt:  sudo bash $ORDNER/deploy/nas-update.sh zurueck"
