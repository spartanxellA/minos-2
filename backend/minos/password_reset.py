"""¿Olvidaste tu contraseña?

- La persona escribe su correo en la pantalla de entrada (POST /api/auth/password-reset/request). La respuesta es la
  misma exista o no la cuenta, y el correo se manda después de responder, así que ni el texto ni el tiempo de
  respuesta revelan qué correos tienen cuenta.
- El correo lleva un enlace al tablero (…/#reset=<token>). El token va en el fragmento (#), que el navegador no manda
  al servidor ni a otros sitios. En la base solo queda su SHA-256; sirve una vez y vence en
  MINOS_AUTH__PASSWORD_RESET_TTL (1 h).
- Al restablecer se cierran todas las sesiones de la cuenta, se quitan los bloqueos por intentos y se borran los
  demás enlaces pendientes.
- Sin SMTP (MINOS_NOTIFICATIONS__EMAIL__HOST y __FROM_ADDR) no sale ningún correo: un administrador genera el enlace
  desde Usuarios (POST /api/users/{id}/reset-link, vence en MINOS_AUTH__ADMIN_RESET_LINK_TTL) y se lo hace llegar.
- Todo queda en la auditoría; nunca el token ni la contraseña.
"""
import hashlib
import logging
import secrets
import uuid
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import audit, db
from .auth import CurrentUser, Role, _same_origin, end_sessions, hash_password, normalize_email, require_role, token_hash
from .config import Settings
from .login_guard import LoginGuard
from .notifications import send_email, smtp_ready
from .schemas import Camel

log = logging.getLogger(__name__)

# Se puede reemplazar en pruebas.
deliver = send_email


async def get_session(request: Request):
    async with request.app.state.db.session() as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]
reset_router = APIRouter(prefix="/api/auth/password-reset")
admin_reset_router = APIRouter(prefix="/api/users", dependencies=[Depends(require_role(Role.ADMIN))])
Admin = Annotated[CurrentUser, Depends(require_role(Role.ADMIN))]

INVALID_LINK = "El enlace no es válido o ya venció. Pide uno nuevo."
TOO_MANY = "Demasiadas solicitudes. Vuelve a intentar más tarde."


class ResetRequest(Camel):
    email: str = Field(max_length=254)


class ResetToken(Camel):
    token: str = Field(min_length=20, max_length=200)


class ResetConfirm(ResetToken):
    new_password: str = Field(max_length=500)


class ResetCheck(Camel):
    email: str
    expires_at: datetime


class ResetLink(Camel):
    url: str
    expires_at: datetime


def _h(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def reset_url(settings: Settings, token: str) -> str:
    return f"{settings.notifications.dashboard_url.rstrip('/')}/#reset={token}"


async def _issue(session: AsyncSession, user: db.User, via: str, ttl, now: datetime) -> tuple[str, datetime]:
    """Crea un enlace nuevo; los anteriores del mismo tipo dejan de servir (solo vale el último)."""
    R = db.PasswordReset
    await session.execute(delete(R).where(R.expires_at <= now))
    await session.execute(delete(R).where(R.user_id == user.id, R.via == via))
    token = secrets.token_urlsafe(32)
    expires = now + ttl
    session.add(R(token_hash=token_hash(token), user_id=user.id, created_at=now, expires_at=expires, via=via))
    return token, expires


async def _valid(session: AsyncSession, token: str, now: datetime) -> tuple[db.PasswordReset, db.User] | None:
    row = (await session.execute(
        select(db.PasswordReset, db.User).join(db.User, db.User.id == db.PasswordReset.user_id)
        .where(db.PasswordReset.token_hash == token_hash(token))
    )).first()
    if row is None:
        return None
    reset, user = row
    return (reset, user) if reset.expires_at > now and user.active else None


async def _too_many(request: Request, key: str, limit: int) -> bool:
    if limit <= 0:
        return False
    return await request.app.state.bus.hit(key, 3600) > limit


def _forbid_other_sites(request: Request) -> None:
    if not _same_origin(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Origen no permitido")


# --- Correo ---------------------------------------------------------------------------------------

_EMAIL = {
    "es": ("minOS: restablece tu contraseña",
           "Hola {name}:\n\nAlguien (esperamos que tú) pidió restablecer la contraseña de tu cuenta de minOS ({email}).\n\n"
           "Para elegir una nueva, abre este enlace antes de {minutes} minutos:\n{url}\n\n"
           "El enlace sirve una sola vez. Si no fuiste tú, ignora este correo: tu contraseña sigue igual.\n"),
    "en": ("minOS: reset your password",
           "Hi {name},\n\nSomeone (hopefully you) asked to reset the password of your minOS account ({email}).\n\n"
           "To choose a new one, open this link within {minutes} minutes:\n{url}\n\n"
           "The link works only once. If it wasn't you, ignore this email: your password stays the same.\n"),
    "fr": ("minOS : réinitialisez votre mot de passe",
           "Bonjour {name},\n\nQuelqu'un (vous, nous l'espérons) a demandé à réinitialiser le mot de passe de votre compte "
           "minOS ({email}).\n\nPour en choisir un nouveau, ouvrez ce lien dans les {minutes} minutes :\n{url}\n\n"
           "Le lien ne fonctionne qu'une seule fois. Si ce n'était pas vous, ignorez cet e-mail : votre mot de passe "
           "reste inchangé.\n"),
}


def reset_email(settings: Settings, user: db.User, url: str) -> EmailMessage:
    subject, body = _EMAIL.get(user.language or "es", _EMAIL["es"])
    minutes = max(int(settings.auth.password_reset_ttl.total_seconds() // 60), 1)
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.notifications.email.from_addr
    msg["To"] = user.email
    msg.set_content(body.format(name=user.name, email=user.email, minutes=minutes, url=url))
    return msg


async def _send_reset_email(request: Request, msg: EmailMessage, user_id: uuid.UUID, email: str) -> None:
    """Corre después de responder. Si el servidor de correo falla, queda en el registro y en la auditoría."""
    settings = _settings(request)
    try:
        await deliver(settings.notifications.email, msg, settings.notifications.timeout.total_seconds())
    except Exception as ex:
        log.warning("No se pudo mandar el correo para restablecer la contraseña de %s: %s", email, ex)
        async with request.app.state.db.session() as session:
            audit.record(session, request, "auth.password_reset_email_failed", actor_email=email, success=False,
                         entity_type="user", entity_id=user_id, entity_label=email,
                         detail={"error": f"{type(ex).__name__}: {ex}"[:300]})
            await session.commit()


# --- Rutas públicas (pantalla de entrada) ---------------------------------------------------------


@reset_router.post("/request", status_code=status.HTTP_202_ACCEPTED)
async def request_reset(body: ResetRequest, request: Request, session: Session, tasks: BackgroundTasks):
    """Siempre responde lo mismo; si el correo tiene una cuenta activa (y hay SMTP), le llega el enlace."""
    settings = _settings(request)
    if settings.auth.mode == "off":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "El inicio de sesión está apagado.")
    _forbid_other_sites(request)
    a = settings.auth
    email = normalize_email(body.email)
    ip = audit.client_ip(request) or "desconocida"
    if await _too_many(request, f"reset:ip:{_h(ip)}", a.password_reset_per_ip_per_hour):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY, headers={"Retry-After": "3600"})

    now = datetime.now(UTC)
    user = await session.scalar(select(db.User).where(db.User.email == email))
    if user is None or not user.active:
        reason = "unknown_account" if user is None else "inactive"
    elif await _too_many(request, f"reset:email:{_h(email)}", a.password_reset_per_email_per_hour):
        reason = "rate_limited"
    elif not smtp_ready(settings.notifications.email):
        reason = "smtp_not_configured"
    else:
        reason = None
    detail = {"sent": reason is None} | ({"reason": reason} if reason else {})
    audit.record(session, request, "auth.password_reset_requested", actor_email=email, success=reason is None,
                 entity_type="user", entity_id=user and user.id, entity_label=email, detail=detail)
    if reason is None:
        token, _ = await _issue(session, user, "email", a.password_reset_ttl, now)
        tasks.add_task(_send_reset_email, request, reset_email(settings, user, reset_url(settings, token)), user.id, email)
    await session.commit()
    return {"message": "Si el correo tiene una cuenta, te llegará un enlace para elegir una contraseña nueva."}


@reset_router.post("/check", response_model=ResetCheck)
async def check_reset(body: ResetToken, request: Request, session: Session):
    """Para la pantalla de restablecer: dice de qué cuenta es el enlace, o que ya no sirve."""
    found = await _valid(session, body.token, datetime.now(UTC))
    if found is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, INVALID_LINK)
    reset, user = found
    return ResetCheck(email=user.email, expires_at=reset.expires_at)


@reset_router.post("/confirm", status_code=status.HTTP_204_NO_CONTENT)
async def confirm_reset(body: ResetConfirm, request: Request, session: Session):
    _forbid_other_sites(request)
    settings = _settings(request)
    ip = audit.client_ip(request) or "desconocida"
    now = datetime.now(UTC)
    found = await _valid(session, body.token, now)
    if found is None:
        # Un token de 256 bits no se adivina; aun así se limita y se anota, por si alguien lo intenta en masa.
        audit.record(session, request, "auth.password_reset", success=False, detail={"reason": "invalid_or_expired"})
        await session.commit()
        if await _too_many(request, f"reset:bad:{_h(ip)}", 20):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY, headers={"Retry-After": "3600"})
        raise HTTPException(status.HTTP_400_BAD_REQUEST, INVALID_LINK)
    reset, user = found
    minimum = settings.auth.min_password_length
    if len(body.new_password) < minimum:
        raise HTTPException(422, f"La contraseña debe tener al menos {minimum} caracteres.")
    via = reset.via
    user.password_hash = hash_password(body.new_password)
    user.failed_logins = 0
    user.locked_until = None
    await end_sessions(session, user.id)  # también borra este enlace y los demás pendientes
    await LoginGuard(request.app.state.bus, settings.auth).unlock(user.email)
    audit.record(session, request, "auth.password_reset", CurrentUser(user.id, user.email, user.name, Role(user.role)),
                 entity_type="user", entity_id=user.id, entity_label=user.email, detail={"via": via})
    await session.commit()


# --- Administradores: enlace para mandar a mano ---------------------------------------------------


@admin_reset_router.post("/{user_id}/reset-link", response_model=ResetLink)
async def create_reset_link(user_id: uuid.UUID, request: Request, session: Session, me: Admin):
    """Para cuando no hay SMTP o el correo no llega: el administrador copia el enlace y se lo hace llegar."""
    user = await session.get(db.User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cuenta no encontrada")
    if not user.active:
        raise HTTPException(status.HTTP_409_CONFLICT, "La cuenta está desactivada; actívala primero.")
    settings = _settings(request)
    token, expires = await _issue(session, user, "admin", settings.auth.admin_reset_link_ttl, datetime.now(UTC))
    audit.record(session, request, "user.reset_link_created", me, entity_type="user", entity_id=user.id,
                 entity_label=user.email, detail={"expiresAt": expires.isoformat()})
    await session.commit()
    return ResetLink(url=reset_url(settings, token), expires_at=expires)
