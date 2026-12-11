"""Admin-Freigabe (Anmelde-Passwort + Code statt Admin-Passwort, nur Inhaber) und Zugriffsmatrix."""
from datetime import timedelta

from sqlalchemy import select

from app.database import utcnow
from app.models import AuditLog, Membership, User, UserSession
from app.permissions import EDIT, NONE, READ, has_module
from app.services import admin_freigabe, totp
from tests.conftest import (
    PASSWORD,
    code_from,
    complete_wizard,
    ersteinrichtung,
    login,
    new_client,
    post,
)
from tests.test_rechte import _invite

ADMIN_BEREICHE = ["/einstellungen/firma", "/benutzer", "/benutzer/matrix", "/datensicherung", "/admin"]


def _setup(client):
    ersteinrichtung(client)
    complete_wizard(client)


def _fresh_login(outbox, email="chefin@example.org"):
    c = new_client()
    login(c, outbox, email, admin=False)
    return c


def _expire(db, email="chefin@example.org"):
    user = db.scalar(select(User).where(User.email == email))
    for sess in db.scalars(select(UserSession).where(UserSession.user_id == user.id)):
        sess.admin_until = utcnow() - timedelta(seconds=1)
    db.commit()


def _mail_code(c, outbox, weiter="/"):
    r = post(c, "/admin-freigabe/code", {"weiter": weiter})
    assert r.status_code == 200
    return code_from(outbox, "chefin@example.org")


def test_ersteinrichtung_ohne_admin_passwort(client):
    client.get("/ersteinrichtung")
    assert "Admin-Passwort" not in client.get("/ersteinrichtung").text
    ersteinrichtung(client)
    # direkt nach der Ersteinrichtung freigegeben (Passwort wurde gerade vergeben)
    complete_wizard(client)
    assert client.get("/einstellungen/firma").status_code == 200


def test_freigabe_mit_passwort_und_email_code(client, outbox, db):
    _setup(client)
    c = _fresh_login(outbox)
    assert c.get("/rechnungen").status_code == 200   # Alltagsarbeit ohne Freigabe
    for url in ADMIN_BEREICHE:
        r = c.get(url, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/admin-freigabe?weiter="), url

    page = c.get("/einstellungen/bank").text
    assert "Admin-Freigabe" in page and "Anmelde-Passwort" in page and "Code per E-Mail senden" in page
    assert "Admin-Passwort festlegen" not in page
    code = _mail_code(c, outbox, "/einstellungen/bank")
    r = post(c, "/admin-freigabe", {"password": "falsch-falsch", "code": code, "weiter": "/einstellungen/bank"})
    assert r.status_code == 401 and "Passwort ist falsch" in r.text
    r = post(c, "/admin-freigabe", {"password": PASSWORD, "code": "000000", "weiter": "/einstellungen/bank"})
    assert r.status_code == 401 and "Code ist falsch" in r.text
    r = post(c, "/admin-freigabe", {"password": PASSWORD, "code": code, "weiter": "/einstellungen/bank"},
             follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/einstellungen/bank"
    for url in ADMIN_BEREICHE:
        assert c.get(url, follow_redirects=False).status_code == 200, url
    assert db.scalar(select(AuditLog).where(AuditLog.action == "admin_freigegeben")) is not None

    # Freigabe gilt nur für diese Anmeldung
    other = _fresh_login(outbox)
    assert other.get("/einstellungen/firma", follow_redirects=False).status_code == 303


def test_freigabe_mit_authenticator_app_standard_und_wechsel(client, outbox, db):
    _setup(client)
    user = db.scalar(select(User).where(User.email == "chefin@example.org"))
    secret = totp.start_setup(user)
    totp.confirm_setup(user, totp.code_at(secret, totp.current_step()))
    db.commit()
    c = new_client()
    c.get("/login")
    post(c, "/login", {"email": "chefin@example.org", "password": PASSWORD})
    post(c, "/login/code/neu")   # Anmeldung per E-Mail-Code, damit der nächste App-Code frei bleibt
    r = post(c, "/login/code", {"code": code_from(outbox, "chefin@example.org"), "methode": "email"})
    assert "Abmelden" in r.text

    page = c.get("/admin-freigabe").text   # Standard: App
    assert "Code aus der Authenticator-App" in page and "Stattdessen Code per E-Mail senden" in page
    r = post(c, "/admin-freigabe", {"password": PASSWORD, "code": totp.code_at(secret, totp.current_step() + 1),
                                    "methode": "app", "weiter": "/einstellungen/firma"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/einstellungen/firma"

    # Wechsel auf E-Mail funktioniert ebenfalls
    post(c, "/admin-freigabe/sperren")
    r = post(c, "/admin-freigabe/code", {"weiter": "/benutzer"})
    assert "Code aus der E-Mail" in r.text and "Stattdessen Authenticator-App verwenden" in r.text
    r = post(c, "/admin-freigabe", {"password": PASSWORD, "code": code_from(outbox, "chefin@example.org"),
                                    "methode": "email", "weiter": "/benutzer"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/benutzer"


def test_abgelaufene_freigabe_verwirft_formular(client, outbox, db):
    _setup(client)
    _expire(db)
    r = post(client, "/einstellungen/firma", {"firma.name": "Gehackt"}, follow_redirects=False,
             headers={"referer": "http://testserver/einstellungen/firma"})
    assert r.status_code == 303
    assert r.headers["location"] == "/admin-freigabe?weiter=%2Feinstellungen%2Ffirma&verworfen=1"
    assert "Gehackt" not in client.get("/").text
    assert "nicht gespeichert" in client.get(r.headers["location"]).text


def test_fehlversuche_sperren(client, outbox):
    _setup(client)
    c = _fresh_login(outbox)
    code = _mail_code(c, outbox)
    for _ in range(admin_freigabe.MAX_FAILURES):
        post(c, "/admin-freigabe", {"password": "falsch-falsch", "code": code})
    r = post(c, "/admin-freigabe", {"password": PASSWORD, "code": code})
    assert r.status_code == 429 and "Zu viele Fehlversuche" in r.text
    assert c.get("/einstellungen/firma", follow_redirects=False).status_code == 303


def test_eingeladene_inhaberin_braucht_kein_admin_passwort(client, outbox, db):
    _setup(client)
    post(client, "/benutzer/einladen", {"name": "Bea", "email": "bea@example.org", "role": "inhaber"})
    from tests.conftest import link_from
    c = new_client()
    c.get(link_from(outbox, "bea@example.org"))
    post(c, link_from(outbox, "bea@example.org"), {"name": "Bea", "password": PASSWORD, "password2": PASSWORD})

    r = c.get("/einstellungen/firma")
    assert "Admin-Freigabe" in r.text and "Admin-Passwort festlegen" not in r.text
    post(c, "/admin-freigabe/code", {"weiter": "/einstellungen/firma"})
    r = post(c, "/admin-freigabe", {"password": PASSWORD, "code": code_from(outbox, "bea@example.org"),
                                    "weiter": "/einstellungen/firma"})
    assert r.status_code == 200 and "Muster Service" in r.text


def test_keine_admin_bereiche_fuer_andere_rollen(client, outbox, db):
    _setup(client)
    for email, role in (("max@example.org", "mitarbeiter"), ("bea@example.org", "buchhaltung"),
                        ("stb@example.org", "steuerberater")):
        c = _invite(client, outbox, email, role)
        assert c.get("/admin-freigabe").status_code == 403
        assert post(c, "/admin-freigabe/code", {}).status_code == 403
        for url in ADMIN_BEREICHE:
            assert c.get(url, follow_redirects=False).status_code == 403, (role, url)
        start = c.get("/").text
        assert 'href="/einstellungen"' not in start and 'href="/benutzer"' not in start
        konto = c.get("/konto").text
        assert "Admin-Bereiche" not in konto and "Admin-Passwort" not in konto
    # auch ein ausdrücklich gesetztes Einzelrecht öffnet keinen Admin-Bereich
    assert not has_module("buchhaltung", {"einstellungen": EDIT, "benutzer": EDIT}, "einstellungen")
    assert not has_module("steuerberater", {"benutzer": READ}, "benutzer")


def test_konto_admin_bereiche_sperren(client, outbox):
    _setup(client)
    konto = client.get("/konto").text
    assert "Admin-Bereiche" in konto and "freigegeben" in konto and "Admin-Passwort ändern" not in konto
    assert client.get("/einstellungen/firma", follow_redirects=False).status_code == 200
    r = post(client, "/admin-freigabe/sperren")
    assert "wieder gesperrt" in r.text
    assert client.get("/einstellungen/firma", follow_redirects=False).status_code == 303


def test_weiterleitung_nur_innerhalb_des_programms():
    for bad in ("https://boese.example", "//boese.example", "/\\boese.example", "", None, "/admin-freigabe"):
        assert admin_freigabe.safe_next(bad) == "/"
    assert admin_freigabe.safe_next("/einstellungen/bank?x=1") == "/einstellungen/bank?x=1"


# ------------------------------------------------------------- Zugriffsmatrix
def _membership(db, email) -> Membership:
    db.expire_all()
    user = db.scalar(select(User).where(User.email == email))
    return db.scalar(select(Membership).where(Membership.user_id == user.id))


def test_matrix_zeigt_und_speichert_rechte(client, outbox, db):
    _setup(client)
    _invite(client, outbox, "max@example.org", "mitarbeiter")
    m = _membership(db, "max@example.org")
    owner = _membership(db, "chefin@example.org")

    page = client.get("/benutzer/matrix").text
    assert "Zugriffsmatrix" in page and "max@example.org" in page
    assert f'name="p_{m.id}_angebote"' in page and f'name="p_{owner.id}_angebote"' not in page  # Inhaber fest

    data = {f"zeile_{m.id}": "1", **{f"p_{m.id}_{k}": v for k, v in m.permissions.items()},
            f"p_{m.id}_euer": READ, f"p_{m.id}_angebote": NONE, f"x_{m.id}": "festschreiben"}
    r = post(client, "/benutzer/matrix", data)
    assert "1 Person(en) geändert" in r.text
    m = _membership(db, "max@example.org")
    assert m.permissions["euer"] == READ and m.permissions["angebote"] == NONE
    assert m.extra_rights == ["festschreiben"]
    assert db.scalar(select(AuditLog).where(AuditLog.action == "rechte_geaendert")) is not None
    assert "Keine Änderungen" in post(client, "/benutzer/matrix", data).text


def test_matrix_bietet_keine_admin_bereiche_an(client, outbox, db):
    _setup(client)
    _invite(client, outbox, "bea@example.org", "buchhaltung")
    bea = _membership(db, "bea@example.org")
    page = client.get("/benutzer/matrix").text
    assert f'name="p_{bea.id}_einstellungen"' not in page and f'name="p_{bea.id}_benutzer"' not in page
    # gefälschtes Formular: Admin-Bereiche werden nie als Einzelrecht gespeichert
    data = {f"zeile_{bea.id}": "1", **{f"p_{bea.id}_{k}": v for k, v in bea.permissions.items()},
            f"p_{bea.id}_einstellungen": EDIT, f"p_{bea.id}_benutzer": EDIT, f"p_{bea.id}_euer": READ}
    post(client, "/benutzer/matrix", data)
    bea = _membership(db, "bea@example.org")
    assert bea.permissions["einstellungen"] == NONE and bea.permissions["benutzer"] == NONE
    post(client, f"/benutzer/{bea.id}", {"role": "buchhaltung", "is_active": "1", "aktion": "speichern",
                                         **{f"perm_{k}": v for k, v in bea.permissions.items()},
                                         "perm_benutzer": EDIT})
    assert _membership(db, "bea@example.org").permissions["benutzer"] == NONE


def test_matrix_nur_mit_recht_benutzerverwaltung(client, outbox):
    _setup(client)
    c = _invite(client, outbox, "max@example.org", "mitarbeiter")
    assert c.get("/benutzer/matrix").status_code == 403
    assert post(c, "/benutzer/matrix", {}).status_code == 403
