"""Login (Passwort + Code aus der Authenticator-App oder per E-Mail) und Logout.

Mit eingerichteter App ist sie Standard; auf der Code-Seite lässt sich auf E-Mail wechseln und zurück
(``?methode=email|app``, app/services/zweiter_faktor.py). Ohne App immer E-Mail."""
from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import current_session, public
from app.models import User, UserSession
from app.services import anmeldung as svc
from app.services import audit, totp
from app.services import zweiter_faktor as faktor
from app.templating import redirect, render

router = APIRouter()


def _pending_user(request: Request, db: Session) -> User | None:
    sess = current_session(request, db)
    if sess is None or sess.stage != "code":
        return None
    return db.get(User, sess.user_id)


@router.get("/login", dependencies=[Depends(public)])
def login_form(request: Request, db: Session = Depends(get_db)):
    sess = current_session(request, db)
    if sess is not None and sess.stage == "ok":
        return redirect("/")
    return render(request, "login.html", email="")


@router.get("/abgelaufen", dependencies=[Depends(public)])
def expired(request: Request, weiter: str = "/", bereich: str = "", db: Session = Depends(get_db)):
    """Ziel des automatischen Neuladens nach Ablauf der Zeit (``base.html``). Prüft OHNE die Sitzung zu
    verlängern: abgelaufen -> Anmeldung bzw. Admin-Freigabe; sonst (Aktivität in einem anderen Fenster) zurück."""
    from app.services import admin_freigabe

    target = admin_freigabe.safe_next(weiter)
    sess = svc.find_session(db, request.cookies.get(svc.SESSION_COOKIE), touch=False)
    if sess is None or sess.stage != "ok":
        minutes = int(svc.SESSION_IDLE.total_seconds() // 60)
        return redirect("/login", f"Aus Sicherheitsgründen wurden Sie nach {minutes} Minuten ohne Aktivität "
                                  "abgemeldet. Bitte neu anmelden.", "hinweis")
    if bereich == "admin" and not admin_freigabe.is_unlocked(sess):
        return redirect(admin_freigabe.unlock_url_for(target), "Die Admin-Bereiche wurden nach "
                        f"{int(admin_freigabe.IDLE.total_seconds() // 60)} Minuten ohne Nutzung gesperrt.", "hinweis")
    return redirect(target)


@router.post("/login", dependencies=[Depends(public)])
def login_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    db: Session = Depends(get_db),
):
    ip = svc.client_ip(request)
    locked = svc.lock_remaining(db, ip, email)
    if locked:
        minutes = max(1, locked // 60)
        return render(request, "login.html", status_code=429, email=email,
                      error=f"Zu viele Fehlversuche. Bitte in etwa {minutes} Minute(n) erneut versuchen.")

    user = svc.check_password(db, email, password)
    if user is None:
        svc.register_failure(db, ip, email)
        audit.log(db, action="login_fehlgeschlagen", entity="benutzer", changes={"email": svc.normalize_email(email)},
                  ip=ip)
        db.commit()
        return render(request, "login.html", status_code=401, email=email,
                      error="E-Mail-Adresse oder Passwort ist falsch.")

    svc.clear_failures(db, ip, email)
    db.execute(delete(UserSession).where(UserSession.user_id == user.id, UserSession.stage == "code"))
    token = svc.create_session(db, user, "code", request)
    db.commit()

    if totp.enabled(user):  # Authenticator-App statt E-Mail-Code (ein gehacktes Postfach reicht dann nicht)
        response = redirect("/login/code", "Bitte den Code aus Ihrer Authenticator-App eingeben.")
        svc.set_session_cookie(response, token)
        return response
    status, message = svc.send_login_code(db, user)
    db.commit()
    if status == "fehler":
        svc.end_session(db, token)
        db.commit()
        return render(request, "login.html", status_code=503, email=email, error=message)
    response = redirect("/login/code", message, "ok" if status == "gesendet" else "hinweis")
    svc.set_session_cookie(response, token)
    return response


def _code_page(request: Request, user: User, method: str, status_code: int = 200, **extra):
    return render(request, "login_code.html", status_code=status_code, email=user.email, methode=method,
                  app_mode=method == faktor.APP, can_switch=len(faktor.methods(user)) > 1, **extra)


@router.get("/login/code", dependencies=[Depends(public)])
def code_form(request: Request, methode: str = "", db: Session = Depends(get_db)):
    user = _pending_user(request, db)
    if user is None:
        return redirect("/login")
    return _code_page(request, user, faktor.choose(user, methode))


@router.post("/login/code", dependencies=[Depends(public)])
def code_submit(request: Request, code: str = Form(""), methode: str = Form(""), db: Session = Depends(get_db)):
    user = _pending_user(request, db)
    if user is None:
        return redirect("/login", "Die Anmeldung ist abgelaufen. Bitte erneut anmelden.", "fehler")
    method = faktor.choose(user, methode)
    ok, message = faktor.check(db, user, method, code)
    if not ok:
        db.commit()
        return _code_page(request, user, method, status_code=401, error=message)

    svc.end_session(db, request.cookies.get(svc.SESSION_COOKIE))
    token = svc.complete_login(db, user, request)
    audit.log(db, action="login", entity="benutzer", entity_id=user.id, user_id=user.id, ip=svc.client_ip(request),
              changes={"verfahren": method})
    db.commit()
    response = redirect("/", message or None, "hinweis") if message else redirect("/")
    svc.set_session_cookie(response, token)
    return response


@router.post("/login/code/neu", dependencies=[Depends(public)])
def code_resend(request: Request, db: Session = Depends(get_db)):
    """Code per E-Mail (neu) senden – auch als Wechsel von der Authenticator-App zur E-Mail."""
    user = _pending_user(request, db)
    if user is None:
        return redirect("/login")
    status, message = svc.send_login_code(db, user)
    db.commit()
    return redirect(f"/login/code?methode={faktor.EMAIL}", message,
                    {"gesendet": "ok", "wartezeit": "hinweis"}.get(status, "fehler"))


@router.post("/logout", dependencies=[Depends(public)])
def logout(request: Request, db: Session = Depends(get_db)):
    svc.end_session(db, request.cookies.get(svc.SESSION_COOKIE))
    db.commit()
    response = redirect("/login", "Sie wurden abgemeldet.")
    response.delete_cookie(svc.SESSION_COOKIE, path="/")
    return response
