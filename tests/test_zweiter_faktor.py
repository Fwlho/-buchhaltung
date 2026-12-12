"""Anmeldung: Wechsel zwischen Authenticator-App und Code per E-Mail (entschieden 11.12.2026)."""
from sqlalchemy import select

from app.models import AuditLog, User
from app.services import totp
from app.services import zweiter_faktor as faktor
from tests.conftest import PASSWORD, code_from, ersteinrichtung, new_client, post

EMAIL = "chefin@example.org"


def _app_einrichten(db) -> str:
    user = db.scalar(select(User).where(User.email == EMAIL))
    secret = totp.start_setup(user)
    assert totp.confirm_setup(user, totp.code_at(secret, totp.current_step()))
    db.commit()
    return secret


def _login_password():
    c = new_client()
    c.get("/login")
    r = post(c, "/login", {"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200
    return c, r


def test_verfahren_auswahl(client, db):
    ersteinrichtung(client)
    user = db.scalar(select(User))
    assert faktor.methods(user) == ["email"]
    assert faktor.choose(user, "app") == "email"       # ohne App immer E-Mail
    _app_einrichten(db)
    db.refresh(user)
    assert faktor.methods(user) == ["app", "email"]
    assert faktor.choose(user, "") == "app"            # Standard App
    assert faktor.choose(user, "email") == "email"
    assert faktor.choose(user, "quatsch") == "app"


def test_ohne_app_immer_email(client, outbox):
    ersteinrichtung(client)
    c, r = _login_password()
    assert "an <strong>chefin@example.org</strong> geschickt" in r.text
    assert "Authenticator-App verwenden" not in r.text
    # auch ein erzwungenes ?methode=app zeigt die E-Mail-Seite
    assert "Code aus der E-Mail" in c.get("/login/code?methode=app").text
    r = post(c, "/login/code", {"code": code_from(outbox, EMAIL), "methode": "app"})
    assert r.status_code == 200 and "Abmelden" in r.text


def test_app_ist_standard_und_wechsel_zu_email(client, db, outbox):
    ersteinrichtung(client)
    secret = _app_einrichten(db)
    c, r = _login_password()
    assert "Code aus der Authenticator-App" in r.text and outbox == []

    # Wechsel: Code per E-Mail anfordern
    r = post(c, "/login/code/neu")
    assert "an <strong>chefin@example.org</strong> geschickt" in r.text
    assert "Stattdessen Authenticator-App verwenden" in r.text
    code = code_from(outbox, EMAIL)
    # ein App-Code gilt im E-Mail-Modus nicht
    r = post(c, "/login/code", {"code": totp.code_at(secret, totp.current_step()), "methode": "email"})
    assert r.status_code == 401
    r = post(c, "/login/code", {"code": code, "methode": "email"})
    assert r.status_code == 200 and "Abmelden" in r.text
    log = db.scalars(select(AuditLog).where(AuditLog.action == "login")).all()[-1]
    assert log.changes.get("verfahren") == "email"


def test_wechsel_zurueck_zur_app(client, db, outbox):
    ersteinrichtung(client)
    secret = _app_einrichten(db)
    c, _ = _login_password()
    post(c, "/login/code/neu")
    r = c.get("/login/code?methode=app")
    assert "Code aus der Authenticator-App" in r.text
    # der E-Mail-Code gilt im App-Modus nicht
    assert post(c, "/login/code", {"code": code_from(outbox, EMAIL), "methode": "app"}).status_code == 401
    r = post(c, "/login/code", {"code": totp.code_at(secret, totp.current_step() + 1), "methode": "app"})
    assert r.status_code == 200 and "Abmelden" in r.text
