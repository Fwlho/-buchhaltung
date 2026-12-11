"""Admin-Freigabe: Anmelde-Passwort + Code (Authenticator-App oder E-Mail) eingeben, Freigabe beenden.

Es gibt kein eigenes Admin-Passwort mehr (entschieden 11.12.2026). Logik in app/services/admin_freigabe.py,
die Abfrage selbst sitzt zentral in app/deps.py. Nur für Inhaber/innen und den Plattform-Admin.
"""
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import require_user
from app.models import User, UserSession
from app.services import admin_freigabe as svc
from app.services import anmeldung, audit
from app.services import zweiter_faktor as faktor
from app.templating import redirect, render

router = APIRouter(prefix=svc.PAGE)


def _allowed(db: Session, user: User) -> None:
    if not svc.may_unlock(db, user):
        raise HTTPException(403, "Admin-Bereiche gibt es nur für Inhaber.")


def _page(request: Request, user: User, weiter: str, methode: str, status_code: int = 200, **extra):
    method = faktor.choose(user, methode)
    return render(request, "admin_freigabe.html", status_code=status_code, weiter=svc.safe_next(weiter),
                  methode=method, app_mode=method == faktor.APP, can_switch=len(faktor.methods(user)) > 1,
                  email=user.email, errors=extra.pop("errors", {}), **extra)


def _locked_message(db: Session, user: User) -> str | None:
    remaining = svc.lock_remaining(db, user)
    if remaining:
        return f"Zu viele Fehlversuche. Bitte in etwa {max(1, remaining // 60)} Minute(n) erneut versuchen."
    return None


def _failure(request: Request, db: Session, user: User) -> None:
    if svc.register_failure(db, user):
        audit.log(db, action="admin_freigabe_gesperrt", entity="benutzer", entity_id=user.id, user_id=user.id,
                  ip=anmeldung.client_ip(request))


@router.get("")
def form(request: Request, weiter: str = "/", verworfen: str = "", methode: str = "",
         user: User = Depends(require_user), db: Session = Depends(get_db)):
    _allowed(db, user)
    return _page(request, user, weiter, methode, verworfen=bool(verworfen))


@router.post("")
def unlock(
    request: Request,
    password: str = Form(""),
    code: str = Form(""),
    methode: str = Form(""),
    weiter: str = Form("/"),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    _allowed(db, user)
    locked = _locked_message(db, user)
    if locked:
        return _page(request, user, weiter, methode, status_code=429, errors={"password": locked})
    if not svc.check_password(user, password):
        _failure(request, db, user)
        db.commit()
        return _page(request, user, weiter, methode, status_code=401,
                     errors={"password": "Das Passwort ist falsch."})
    method = faktor.choose(user, methode)
    ok, message = faktor.check(db, user, method, code)
    if not ok:
        db.commit()  # verbrauchte Code-Versuche zählen
        return _page(request, user, weiter, method, status_code=401, errors={"code": message})
    svc.clear_failures(db, user)
    sess: UserSession = request.state.session
    svc.unlock(sess)
    audit.log(db, action="admin_freigegeben", entity="benutzer", entity_id=user.id, user_id=user.id,
              ip=anmeldung.client_ip(request), changes={"verfahren": method})
    db.commit()
    return redirect(svc.safe_next(weiter), message or None, "hinweis") if message else redirect(svc.safe_next(weiter))


@router.post("/code")
def send_code(request: Request, weiter: str = Form("/"), user: User = Depends(require_user),
              db: Session = Depends(get_db)):
    """Code per E-Mail senden – auch als Wechsel von der Authenticator-App zur E-Mail."""
    _allowed(db, user)
    status, message = anmeldung.send_login_code(db, user)
    db.commit()
    query = urlencode({"weiter": svc.safe_next(weiter), "methode": faktor.EMAIL})
    return redirect(f"{svc.PAGE}?{query}", message, {"gesendet": "ok", "wartezeit": "hinweis"}.get(status, "fehler"))


@router.post("/sperren")
def end_unlock(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    svc.lock(request.state.session)
    db.commit()
    return redirect("/", "Die Admin-Bereiche sind wieder gesperrt.")
