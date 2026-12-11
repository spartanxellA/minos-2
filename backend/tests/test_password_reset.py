"""¿Olvidaste tu contraseña?: enlace por correo de un solo uso, que no revela qué correos tienen cuenta, y enlace
generado por un administrador cuando no hay SMTP."""
import re

import pytest
from conftest import POSTGRES_URL, migrate, needs_postgres, reset_postgres
from fastapi.testclient import TestClient

from minos import password_reset
from minos.config import Settings
from minos.main import create_app

ADMIN = ("admin@minos.mx", "contraseña-admin-1")
PASSWORD = "contraseña-segura"
NEW = "otra-contraseña-nueva"
SMTP = {"host": "smtp.minos.test", "from_addr": "minos@minos.test"}


def _settings(request, tmp_path, email: dict) -> Settings:
    common = dict(env="development", role="api",
                  auth={"mode": "local", "bootstrap_admin_email": ADMIN[0], "bootstrap_admin_password": ADMIN[1],
                        "max_failed_logins": 3, "password_reset_per_email_per_hour": 2},
                  notifications={"dashboard_url": "https://minos.example.com/", "email": email})
    if request.param == "postgres":
        reset_postgres(POSTGRES_URL)
        migrate(POSTGRES_URL)
        return Settings(database_url=POSTGRES_URL, **common)
    return Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'minos.db'}", create_schema=True, **common)


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def settings(request, tmp_path):
    return _settings(request, tmp_path, SMTP)


@pytest.fixture(params=["sqlite"])
def settings_without_smtp(request, tmp_path):
    return _settings(request, tmp_path, {})


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    async def fake(settings, msg, timeout):
        sent.append(msg)

    monkeypatch.setattr(password_reset, "deliver", fake)
    return sent


def login(c, email, password):
    return c.post("/api/auth/login", json={"email": email, "password": password})


def ask(c, email, **kw):
    return c.post("/api/auth/password-reset/request", json={"email": email}, **kw)


def token_from(msg) -> str:
    url = re.search(r"https://minos\.example\.com/#reset=(\S+)", msg.get_content())
    assert url, msg.get_content()
    return url.group(1)


def audit_actions(admin) -> list[tuple[str, bool, dict | None]]:
    events = admin.get("/api/audit", params={"limit": 500}).json()["events"]
    return [(e["action"], e["success"], e["detail"]) for e in events if "reset" in e["action"]]


def test_reset_by_email_works_once_and_closes_sessions(settings, outbox):
    with TestClient(create_app(settings)) as admin, TestClient(create_app(settings)) as c:
        login(admin, *ADMIN)
        admin.post("/api/users", json={"email": "ana@minos.mx", "name": "Ana", "password": PASSWORD})
        login(c, "ana@minos.mx", PASSWORD)
        for _ in range(3):
            login(c, "ana@minos.mx", "mal")  # queda bloqueada en esa IP
        known, unknown = ask(c, "ANA@minos.mx"), ask(c, "nadie@minos.mx")
        assert known.status_code == unknown.status_code == 202
        assert known.json() == unknown.json()  # no revela qué correos tienen cuenta
        assert len(outbox) == 1
        assert outbox[0]["To"] == "ana@minos.mx" and outbox[0]["From"] == SMTP["from_addr"]
        token = token_from(outbox[0])

        check = c.post("/api/auth/password-reset/check", json={"token": token})
        assert check.status_code == 200 and check.json()["email"] == "ana@minos.mx"
        short = c.post("/api/auth/password-reset/confirm", json={"token": token, "newPassword": "corta"})
        assert short.status_code == 422
        assert c.post("/api/auth/password-reset/confirm", json={"token": token, "newPassword": NEW}).status_code == 204
        assert c.get("/api/auth/me").status_code == 401  # cerró las sesiones abiertas

        again = c.post("/api/auth/password-reset/confirm", json={"token": token, "newPassword": "y-otra-mas-1"})
        assert again.status_code == 400 and "no es válido" in again.json()["detail"]
        assert login(c, "ana@minos.mx", NEW).status_code == 200  # también quitó el bloqueo por intentos
        assert login(c, "ana@minos.mx", PASSWORD).status_code == 401

        actions = audit_actions(admin)
        assert ("auth.password_reset", True, {"via": "email"}) in actions
        assert ("auth.password_reset", False, {"reason": "invalid_or_expired"}) in actions
        assert ("auth.password_reset_requested", True, {"sent": True}) in actions
        assert ("auth.password_reset_requested", False, {"sent": False, "reason": "unknown_account"}) in actions
        assert token not in admin.get("/api/audit/export.csv").text


def test_only_the_latest_link_works_and_requests_are_limited(settings, outbox):
    with TestClient(create_app(settings)) as c:
        ask(c, ADMIN[0])
        ask(c, ADMIN[0])
        ask(c, ADMIN[0])  # pasa del límite por correo: responde igual, pero no manda nada
        assert len(outbox) == 2
        first, second = map(token_from, outbox)
        assert c.post("/api/auth/password-reset/check", json={"token": first}).status_code == 400
        assert c.post("/api/auth/password-reset/check", json={"token": second}).status_code == 200


def test_reset_links_expire(settings, outbox):
    settings.auth.password_reset_ttl = settings.auth.password_reset_ttl * 0
    with TestClient(create_app(settings)) as c:
        ask(c, ADMIN[0])
        token = token_from(outbox[0])
        assert c.post("/api/auth/password-reset/confirm", json={"token": token, "newPassword": NEW}).status_code == 400


def test_changing_the_password_another_way_cancels_pending_links(settings, outbox):
    with TestClient(create_app(settings)) as c:
        ask(c, ADMIN[0])
        login(c, *ADMIN)
        c.post("/api/auth/password", json={"currentPassword": ADMIN[1], "newPassword": PASSWORD})
        assert c.post("/api/auth/password-reset/check", json={"token": token_from(outbox[0])}).status_code == 400


def test_requests_from_another_site_are_rejected(settings, outbox):
    with TestClient(create_app(settings)) as c:
        assert ask(c, ADMIN[0], headers={"origin": "https://otro-sitio.example"}).status_code == 403
        assert outbox == []


def test_without_smtp_an_admin_generates_the_link(settings_without_smtp, outbox):
    settings = settings_without_smtp
    with TestClient(create_app(settings)) as admin, TestClient(create_app(settings)) as c:
        login(admin, *ADMIN)
        ana = admin.post("/api/users", json={"email": "ana@minos.mx", "password": PASSWORD}).json()
        login(c, "ana@minos.mx", PASSWORD)
        assert c.post(f"/api/users/{ana['id']}/reset-link").status_code == 403  # solo administradores

        assert ask(c, "ana@minos.mx").status_code == 202
        assert outbox == []  # sin SMTP no sale nada, pero responde igual

        r = admin.post(f"/api/users/{ana['id']}/reset-link")
        assert r.status_code == 200
        url = r.json()["url"]
        assert url.startswith("https://minos.example.com/#reset=")
        token = url.split("#reset=")[1]
        assert c.post("/api/auth/password-reset/confirm", json={"token": token, "newPassword": NEW}).status_code == 204
        assert login(c, "ana@minos.mx", NEW).status_code == 200

        actions = audit_actions(admin)
        assert ("auth.password_reset_requested", False, {"sent": False, "reason": "smtp_not_configured"}) in actions
        assert ("auth.password_reset", True, {"via": "admin"}) in actions
        assert any(a == "user.reset_link_created" for a, _, _ in actions)


def test_deactivated_accounts_cannot_reset(settings, outbox):
    with TestClient(create_app(settings)) as admin:
        login(admin, *ADMIN)
        ana = admin.post("/api/users", json={"email": "ana@minos.mx", "password": PASSWORD}).json()
        link = admin.post(f"/api/users/{ana['id']}/reset-link").json()["url"]
        admin.patch(f"/api/users/{ana['id']}", json={"active": False})
        token = link.split("#reset=")[1]
        assert admin.post("/api/auth/password-reset/check", json={"token": token}).status_code == 400
        assert admin.post(f"/api/users/{ana['id']}/reset-link").status_code == 409
        ask(admin, "ana@minos.mx")
        assert outbox == []


def test_a_failing_mail_server_is_recorded(settings, monkeypatch):
    async def broken(settings, msg, timeout):
        raise ConnectionRefusedError("sin servidor")

    monkeypatch.setattr(password_reset, "deliver", broken)
    with TestClient(create_app(settings)) as c:
        assert ask(c, ADMIN[0]).status_code == 202
        login(c, *ADMIN)
        events = c.get("/api/audit", params={"action": "auth.password_reset_email_failed"}).json()["events"]
        assert len(events) == 1 and "sin servidor" in events[0]["detail"]["error"]
