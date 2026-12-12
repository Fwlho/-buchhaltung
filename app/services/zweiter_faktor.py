"""Zweiter Faktor bei Anmeldung und „Admin-Passwort vergessen“: Authenticator-App oder Code per E-Mail.

Entschieden 11.12.2026: Wer eine Authenticator-App eingerichtet hat, bekommt sie als Standard angeboten,
kann aber jederzeit auf einen Code per E-Mail wechseln (und zurück). Ohne eingerichtete App immer E-Mail.
"""
from sqlalchemy.orm import Session

from app.models import User
from app.services import anmeldung, totp

APP = "app"
EMAIL = "email"
LABELS = {APP: "Authenticator-App", EMAIL: "Code per E-Mail"}


def methods(user: User) -> list[str]:
    """Mögliche Verfahren, das erste ist der Standard."""
    return [APP, EMAIL] if totp.enabled(user) else [EMAIL]


def choose(user: User, wanted: str | None) -> str:
    """Gewünschtes Verfahren, falls möglich – sonst der Standard (App, ohne App E-Mail)."""
    available = methods(user)
    return wanted if wanted in available else available[0]


def check(db: Session, user: User, method: str, code: str) -> tuple[bool, str]:
    """Code des gewählten Verfahrens prüfen. Gibt (ok, Meldung) zurück."""
    if choose(user, method) == APP:
        return totp.check(db, user, code)
    return anmeldung.check_login_code(db, user, code)
