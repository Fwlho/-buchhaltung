"""Passwort vergessen auf der Anmeldeseite: Code an die E-Mail-Adresse, dann neues Passwort (entschieden 11.12.2026)."""
from sqlalchemy import select

from app.models import AuditLog, UserSession
from tests.conftest import PASSWORD, code_from, ersteinrichtung, login, new_client, post

EMAIL = "chefin@example.org"
NEU = "ganz-neues-pw-77"


def _anfordern(c, email=EMAIL):
    c.get("/passwort-vergessen")
    return post(c, "/passwort-vergessen", {"email": email})


def test_link_auf_der_anmeldeseite(client):
    ersteinrichtung(client)
    c = new_client()
    assert 'href="/passwort-vergessen"' in c.get("/login").text
    assert "Code senden" in c.get("/passwort-vergessen").text


def test_passwort_zuruecksetzen(client, outbox, db):
    ersteinrichtung(client)
    c = new_client()
    r = _anfordern(c)
    assert "Falls ein Konto mit dieser E-Mail-Adresse besteht" in r.text
    mail = [m for m in outbox if m["to"] == EMAIL][-1]
    assert "Zurücksetzen Ihres Passworts" in mail["text"]
    code = code_from(outbox, EMAIL)

    r = post(c, "/passwort-vergessen/neu", {"email": EMAIL, "code": code, "password": "kurz", "password2": "kurz"})
    assert r.status_code == 400 and "mindestens 10 Zeichen" in r.text
    r = post(c, "/passwort-vergessen/neu", {"email": EMAIL, "code": "000000", "password": NEU, "password2": NEU})
    assert r.status_code == 401 and "Code ist falsch" in r.text
    r = post(c, "/passwort-vergessen/neu", {"email": EMAIL, "code": code, "password": NEU, "password2": NEU})
    assert r.status_code == 200 and "neues Passwort ist gespeichert" in r.text
    # alle bisherigen Anmeldungen beendet, das alte Passwort gilt nicht mehr
    assert db.scalar(select(UserSession)) is None
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert post(new_client(), "/login", {"email": EMAIL, "password": PASSWORD}).status_code == 401
    login(new_client(), outbox, EMAIL, password=NEU, admin=False)
    assert db.scalar(select(AuditLog).where(AuditLog.action == "passwort_zurueckgesetzt")) is not None


def test_unbekannte_adresse_verraet_nichts(client, outbox):
    ersteinrichtung(client)
    outbox.clear()
    r = _anfordern(new_client(), "niemand@example.org")
    assert r.status_code == 200 and "Falls ein Konto mit dieser E-Mail-Adresse besteht" in r.text
    assert outbox == []
    r = post(new_client(), "/passwort-vergessen/neu", {"email": "niemand@example.org", "code": "123456",
                                                       "password": NEU, "password2": NEU})
    assert r.status_code == 401


def test_fehlversuche_sperren(client, outbox):
    ersteinrichtung(client)
    c = new_client()
    _anfordern(c)
    code = code_from(outbox, EMAIL)
    for _ in range(5):
        post(c, "/passwort-vergessen/neu", {"email": EMAIL, "code": "000000", "password": NEU, "password2": NEU})
    r = post(c, "/passwort-vergessen/neu", {"email": EMAIL, "code": code, "password": NEU, "password2": NEU})
    assert r.status_code == 429
