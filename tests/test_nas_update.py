"""NAS-Update (deploy/nas-update.sh) mit nachgebildeten Werkzeugen.

systemctl, curl, runuser und das Python des Programms werden durch kleine Ersatz-Skripte ersetzt – geprüft wird der
Ablauf: Sicherung vor dem Einspielen, .env und Daten bleiben unangetastet, Rückfall auf den alten Stand bei Fehlern,
„zurueck“ holt den Stand vor dem Update.
"""
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from app.config import BASE_DIR

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None or os.name == "nt", reason="nur unter Linux (bash, systemd-Pfade)")

STUBS = {
    "systemctl": r'''#!/bin/bash
echo "systemctl $*" >> "$PROTOKOLL"
if [ "$1" = "show" ]; then
  case "$4" in
    LoadState) echo loaded ;;
    WorkingDirectory) echo "$T_ORDNER" ;;
    User) echo "" ;;
    ExecStart) echo "{ path=$T_PY ; argv[]=$T_PY -m uvicorn app.main:app --host 0.0.0.0 --port 8443 --ssl-keyfile k --ssl-certfile c ; ignore_errors=no }" ;;
  esac
fi
''',
    "curl": r'''#!/bin/bash
echo "curl $*" >> "$PROTOKOLL"
[ -n "${CURL_FEHLER:-}" ] && grep -q NEU "$T_ORDNER/app/main.py" && exit 7
exit 0
''',
    "sleep": "#!/bin/bash\nexit 0\n",
}

PYTHON = r'''#!/bin/bash
echo "python $*" >> "$PROTOKOLL"
if [ "$2" = "alembic" ] && [ -n "${ALEMBIC_FEHLER:-}" ]; then echo "kaputt" > data/app.db; exit 1; fi
exit 0
'''


def _paket(tmp_path: Path, inhalt: str = "NEU") -> Path:
    quelle = tmp_path / "quelle"
    (quelle / "app").mkdir(parents=True)
    (quelle / "app" / "main.py").write_text(inhalt, encoding="utf-8")
    (quelle / "alembic").mkdir()
    (quelle / "alembic.ini").write_text("ini", encoding="utf-8")
    (quelle / "requirements.txt").write_text("fastapi", encoding="utf-8")
    (quelle / "run.py").write_text("run", encoding="utf-8")
    (quelle / "deploy").mkdir()
    (quelle / "deploy" / "nas-update.sh").write_bytes(b"echo hallo\r\n")
    paket = tmp_path / "paket.tar.gz"
    with tarfile.open(paket, "w:gz") as tar:
        for name in ("app", "alembic", "alembic.ini", "requirements.txt", "run.py", "deploy"):
            tar.add(quelle / name, arcname=name)
    return paket


def _setup(tmp_path: Path) -> tuple[Path, dict]:
    ordner = tmp_path / "volume1" / "buchhaltung-server" / "programm"
    (ordner / "app").mkdir(parents=True)
    (ordner / "app" / "main.py").write_text("ALT", encoding="utf-8")
    (ordner / "app" / "veraltet.py").write_text("weg", encoding="utf-8")
    (ordner / ".env").write_text("SECRET_KEY=geheim\n", encoding="utf-8")
    (ordner / "data" / "sicherungen").mkdir(parents=True)
    (ordner / "data" / "app.db").write_text("DATENBANK", encoding="utf-8")
    (ordner / "data" / "sicherungen" / "alt.zip").write_text("x", encoding="utf-8")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8", newline="\n")
        os.chmod(stubs / name, 0o755)
    py = tmp_path / "opt" / "python3"
    py.parent.mkdir()
    py.write_text(PYTHON, encoding="utf-8", newline="\n")
    os.chmod(py, 0o755)
    env = {**os.environ, "PROTOKOLL": (tmp_path / "protokoll.txt").as_posix(), "T_ORDNER": ordner.as_posix(),
           "T_PY": py.as_posix(), "NAS_UPDATE_OHNE_ROOT": "1", "PRUEF_SEKUNDEN": "4"}
    env["PATH"] = stubs.as_posix() + os.pathsep + env.get("PATH", "")
    return ordner, env


def _run(env: dict, *args: str) -> subprocess.CompletedProcess:
    skript = (BASE_DIR / "deploy" / "nas-update.sh").as_posix()
    return subprocess.run([BASH, skript, *args], env=env, capture_output=True, text=True, encoding="utf-8",
                          timeout=60)


def _sicherungen(ordner: Path) -> list[Path]:
    return sorted((ordner.parent / "update-sicherungen").glob("vor-update_*.tar.gz"))


def test_update_spielt_neue_version_ein(tmp_path):
    ordner, env = _setup(tmp_path)
    r = _run(env, _paket(tmp_path).as_posix())
    assert r.returncode == 0, r.stdout + r.stderr
    assert (ordner / "app" / "main.py").read_text(encoding="utf-8") == "NEU"
    assert not (ordner / "app" / "veraltet.py").exists()          # gelöschte Dateien bleiben nicht liegen
    assert (ordner / ".env").read_text(encoding="utf-8") == "SECRET_KEY=geheim\n"
    assert (ordner / "data" / "app.db").read_text(encoding="utf-8") == "DATENBANK"
    assert (ordner / "deploy" / "nas-update.sh").read_bytes() == b"echo hallo\n"   # CR LF entfernt
    protokoll = (tmp_path / "protokoll.txt").read_text(encoding="utf-8")
    assert protokoll.index("systemctl stop") < protokoll.index("-m alembic upgrade head") < protokoll.index("systemctl start")
    assert "pip install" in protokoll and "app.services.tresor" in protokoll and "app.services.neustart" in protokoll
    assert "https://127.0.0.1:8443/health" in protokoll
    sicherungen = _sicherungen(ordner)
    assert len(sicherungen) == 1
    with tarfile.open(sicherungen[0]) as tar:
        namen = tar.getnames()
    assert any(n.endswith("programm/.env") for n in namen)
    assert any(n.endswith("data/app.db") for n in namen)
    assert not any("sicherungen" in n for n in namen)


def test_fehler_bei_datenbank_holt_alten_stand_zurueck(tmp_path):
    ordner, env = _setup(tmp_path)
    r = _run({**env, "ALEMBIC_FEHLER": "1"}, _paket(tmp_path).as_posix())
    assert r.returncode == 1
    assert "Alter Stand läuft wieder" in r.stderr
    assert (ordner / "app" / "main.py").read_text(encoding="utf-8") == "ALT"
    assert (ordner / "app" / "veraltet.py").exists()
    assert (ordner / "data" / "app.db").read_text(encoding="utf-8") == "DATENBANK"


def test_programm_antwortet_nicht_rueckfall(tmp_path):
    ordner, env = _setup(tmp_path)
    r = _run({**env, "CURL_FEHLER": "1"}, _paket(tmp_path).as_posix())
    assert r.returncode == 1
    assert (ordner / "app" / "main.py").read_text(encoding="utf-8") == "ALT"


def test_unvollstaendiges_paket_aendert_nichts(tmp_path):
    ordner, env = _setup(tmp_path)
    kaputt = tmp_path / "kaputt.tar.gz"
    with tarfile.open(kaputt, "w:gz") as tar:
        tar.add(ordner / ".env", arcname="nur.txt")
    r = _run(env, kaputt.as_posix())
    assert r.returncode == 1 and "nicht vollständig" in r.stderr
    assert (ordner / "app" / "main.py").read_text(encoding="utf-8") == "ALT"
    assert "systemctl stop" not in (tmp_path / "protokoll.txt").read_text(encoding="utf-8")


def test_zurueck_holt_stand_vor_dem_update(tmp_path):
    ordner, env = _setup(tmp_path)
    assert _run(env, _paket(tmp_path).as_posix()).returncode == 0
    (ordner / "data" / "app.db").write_text("NACH UPDATE", encoding="utf-8")
    r = _run({**env, "ZUSTIMMUNG": "ja"}, "zurueck")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (ordner / "app" / "main.py").read_text(encoding="utf-8") == "ALT"
    assert (ordner / "data" / "app.db").read_text(encoding="utf-8") == "DATENBANK"
