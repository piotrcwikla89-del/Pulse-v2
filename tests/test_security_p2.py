"""P2: CSRF, operacje zmieniające stan tylko POST, sesja weryfikowana w bazie.

Testy integracyjne wołają aplikację ASGI bezpośrednio (bez httpx/TestClient,
którego nie ma w venv) na minimalnej aplikacji z tymi samymi middleware co
main.py: SessionMiddleware na zewnątrz, CSRFMiddleware wewnątrz.
Nie importujemy main.py — jego init_db() przy imporcie dotknąłby prawdziwej bazy.
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI, File, Form, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dependencies
import routers.auth as auth_router
import routers.maszyny as maszyny_router
import routers.przewijarki as przewijarki_router
from dependencies import get_current_user, require_admin
from services.csrf import CSRFMiddleware, inject_csrf_into_html, rotate_csrf_token

ROOT = Path(__file__).resolve().parents[1]


# ==================== pomocnik ASGI ====================


def _call(app, method, path, body=b"", headers=None, cookie=None):
    """Jedno żądanie HTTP do aplikacji ASGI; zwraca (status, nagłówki, body)."""
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookie:
        raw_headers.append((b"cookie", cookie.encode()))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    sent = []
    request_sent = False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    resp_headers = {}
    for m in sent:
        if m["type"] == "http.response.start":
            for k, v in m.get("headers", []):
                resp_headers.setdefault(k.decode().lower(), []).append(v.decode())
    resp_body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return status, resp_headers, resp_body


def _session_cookie(headers) -> str:
    for value in headers.get("set-cookie", []):
        if value.startswith("session="):
            return value.split(";", 1)[0]
    raise AssertionError(f"brak cookie sesji w {headers}")


def _token_from_html(body: bytes) -> str:
    match = re.search(rb'name="csrf_token" value="([^"]+)"', body)
    assert match, body[:500]
    return match.group(1).decode()


@pytest.fixture()
def app_and_state(tmp_path, monkeypatch):
    """Minimalna aplikacja z middleware jak w main.py + baza użytkowników."""
    db_path = tmp_path / "users.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " username TEXT UNIQUE NOT NULL, role TEXT NOT NULL, password TEXT)"
    )
    conn.executemany(
        "INSERT INTO users (username, role, password) VALUES (?, ?, 'x')",
        [("operator1", "drukarz"), ("szef", "admin")],
    )
    conn.commit()
    conn.close()

    def fake_get_db_raw():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(dependencies, "_get_db_raw", fake_get_db_raw)

    state = {"submitted": []}
    app = FastAPI()

    @app.get("/form")
    def form_page():
        return HTMLResponse(
            '<html><head><title>t</title></head><body>'
            '<form method="post" action="/submit"><input name="pole"></form>'
            '<form method="get" action="/form"><input name="q"></form>'
            "</body></html>"
        )

    @app.post("/submit")
    def submit(pole: str = Form("")):
        state["submitted"].append(pole)
        return JSONResponse({"ok": True, "pole": pole})

    @app.post("/upload")
    async def upload(plik: UploadFile = File(...)):
        data = await plik.read()
        state["submitted"].append(("upload", plik.filename, len(data)))
        return JSONResponse({"ok": True, "size": len(data)})

    @app.post("/login-sim")
    def login_sim(request: Request):
        request.session["username"] = "operator1"
        request.session["role"] = "drukarz"
        rotate_csrf_token(request.session)
        return JSONResponse({"ok": True})

    @app.get("/forge-admin")
    def forge_admin(request: Request):
        # Symulacja podrobionej/podniesionej roli w cookie sesji.
        request.session["username"] = "operator1"
        request.session["role"] = "admin"
        return JSONResponse({"ok": True})

    @app.get("/forge-deleted")
    def forge_deleted(request: Request):
        request.session["username"] = "nie-ma-takiego"
        request.session["role"] = "admin"
        return JSONResponse({"ok": True})

    @app.get("/whoami")
    def whoami(user=Depends(get_current_user)):
        return JSONResponse({"user": user})

    @app.get("/admin-only")
    def admin_only(user=Depends(require_admin)):
        return JSONResponse({"user": user})

    # Kolejność jak w main.py: CSRF dodane pierwsze = wewnątrz sesji.
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    return app, state


def _get_form(app):
    status, headers, body = _call(app, "GET", "/form")
    assert status == 200
    return _session_cookie(headers), _token_from_html(body), body


# ==================== CSRF: formularze ====================


def test_form_gets_token_and_get_form_does_not(app_and_state):
    app, _ = app_and_state
    _, token, body = _get_form(app)
    assert body.count(b'<input type="hidden" name="csrf_token"') == 1  # tylko formularz POST
    assert b'name="csrf-token"' in body  # meta dla fetch
    assert b"__pulseCsrfInstalled" in body  # skrypt dokłada nagłówek fetch
    assert token


def test_post_without_token_rejected_and_handler_not_run(app_and_state):
    app, state = app_and_state
    cookie, _token, _ = _get_form(app)
    status, _, _ = _call(
        app, "POST", "/submit", b"pole=atak",
        {"content-type": "application/x-www-form-urlencoded"}, cookie,
    )
    assert status == 403
    assert state["submitted"] == []


def test_post_without_any_session_rejected(app_and_state):
    app, state = app_and_state
    status, _, _ = _call(
        app, "POST", "/submit", b"pole=atak&csrf_token=cokolwiek",
        {"content-type": "application/x-www-form-urlencoded"},
    )
    assert status == 403
    assert state["submitted"] == []


def test_post_with_form_token_accepted(app_and_state):
    app, state = app_and_state
    cookie, token, _ = _get_form(app)
    status, _, body = _call(
        app, "POST", "/submit", f"csrf_token={token}&pole=wartosc".encode(),
        {"content-type": "application/x-www-form-urlencoded"}, cookie,
    )
    assert status == 200
    assert state["submitted"] == ["wartosc"]


def test_post_with_wrong_token_rejected(app_and_state):
    app, state = app_and_state
    cookie, _token, _ = _get_form(app)
    status, _, _ = _call(
        app, "POST", "/submit", b"csrf_token=podrobiony-token-1234567890&pole=x",
        {"content-type": "application/x-www-form-urlencoded"}, cookie,
    )
    assert status == 403
    assert state["submitted"] == []


def test_post_with_header_token_accepted_fetch(app_and_state):
    app, state = app_and_state
    cookie, token, _ = _get_form(app)
    status, _, _ = _call(
        app, "POST", "/submit", b"pole=fetch",
        {
            "content-type": "application/x-www-form-urlencoded",
            "x-csrf-token": token,
            "x-requested-with": "XMLHttpRequest",
        },
        cookie,
    )
    assert status == 200
    assert state["submitted"] == ["fetch"]


def test_json_post_without_header_rejected_with_header_accepted(app_and_state):
    app, state = app_and_state
    cookie, token, _ = _get_form(app)
    status, _, _ = _call(
        app, "POST", "/submit", b"{}",
        {"content-type": "application/json"}, cookie,
    )
    assert status == 403
    status, _, _ = _call(
        app, "POST", "/submit", b"pole=json",
        {
            "content-type": "application/x-www-form-urlencoded",
            "x-csrf-token": token,
        },
        cookie,
    )
    assert status == 200


def test_multipart_upload_with_form_token_and_intact_file(app_and_state):
    app, state = app_and_state
    cookie, token, _ = _get_form(app)
    boundary = "----testboundary"
    payload = b"%PDF-fake-" + b"x" * 5000
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="csrf_token"\r\n\r\n'
        f"{token}\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="plik"; filename="a.pdf"\r\n'
        "Content-Type: application/pdf\r\n\r\n"
    ).encode() + payload + f"\r\n--{boundary}--\r\n".encode()
    status, _, resp = _call(
        app, "POST", "/upload", body,
        {"content-type": f"multipart/form-data; boundary={boundary}"}, cookie,
    )
    assert status == 200
    assert state["submitted"] == [("upload", "a.pdf", len(payload))]


def test_multipart_upload_without_token_rejected(app_and_state):
    app, state = app_and_state
    cookie, _token, _ = _get_form(app)
    boundary = "----testboundary"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="plik"; filename="a.pdf"\r\n\r\n'
        "dane\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    status, _, _ = _call(
        app, "POST", "/upload", body,
        {"content-type": f"multipart/form-data; boundary={boundary}"}, cookie,
    )
    assert status == 403
    assert state["submitted"] == []


def test_token_rotates_on_login_old_token_dead(app_and_state):
    app, state = app_and_state
    cookie, old_token, _ = _get_form(app)
    status, headers, _ = _call(
        app, "POST", "/login-sim", b"",
        {"x-csrf-token": old_token}, cookie,
    )
    assert status == 200
    cookie = _session_cookie(headers)
    # Stary token nie działa po rotacji.
    status, _, _ = _call(
        app, "POST", "/submit", f"csrf_token={old_token}&pole=x".encode(),
        {"content-type": "application/x-www-form-urlencoded"}, cookie,
    )
    assert status == 403
    # Nowy token z kolejnej strony działa.
    status, headers, body = _call(app, "GET", "/form", cookie=cookie)
    new_token = _token_from_html(body)
    assert new_token != old_token
    status, _, _ = _call(
        app, "POST", "/submit", f"csrf_token={new_token}&pole=ok".encode(),
        {"content-type": "application/x-www-form-urlencoded"}, cookie,
    )
    assert status == 200
    assert state["submitted"] == ["ok"]


def test_inject_skips_get_forms_and_is_idempotent():
    html = (
        '<html><head></head><body><form method="get" action="/x"></form>'
        '<form method="POST" action="/y"></form></body></html>'
    )
    once = inject_csrf_into_html(html, "tok123")
    assert once.count('<input type="hidden" name="csrf_token"') == 1
    assert 'name="csrf-token" content="tok123"' in once
    twice = inject_csrf_into_html(once, "tok123")
    assert twice.count('<meta name="csrf-token"') == 1
    assert twice.count('<input type="hidden" name="csrf_token"') == 1
    assert twice.count("__pulseCsrfInstalled") == once.count("__pulseCsrfInstalled")


# ==================== sesja weryfikowana w bazie ====================


def test_forged_admin_role_in_cookie_not_elevated(app_and_state):
    app, _ = app_and_state
    cookie, _token, _ = _get_form(app)
    status, headers, _ = _call(app, "GET", "/forge-admin", cookie=cookie)
    cookie = _session_cookie(headers)
    status, _, body = _call(app, "GET", "/whoami", cookie=cookie)
    assert status == 200
    assert b'"role":"drukarz"' in body.replace(b" ", b"")
    status, _, _ = _call(app, "GET", "/admin-only", cookie=cookie)
    assert status == 403


def test_deleted_user_session_rejected(app_and_state):
    app, _ = app_and_state
    cookie, _token, _ = _get_form(app)
    status, headers, _ = _call(app, "GET", "/forge-deleted", cookie=cookie)
    cookie = _session_cookie(headers)
    status, _, body = _call(app, "GET", "/whoami", cookie=cookie)
    assert b'"user":null' in body.replace(b" ", b"")
    status, _, _ = _call(app, "GET", "/admin-only", cookie=cookie)
    assert status == 403


def test_role_change_in_db_applies_immediately(app_and_state, tmp_path):
    app, _ = app_and_state
    cookie, _token, _ = _get_form(app)
    status, headers, _ = _call(app, "GET", "/forge-admin", cookie=cookie)
    cookie = _session_cookie(headers)
    conn = sqlite3.connect(tmp_path / "users.db")
    conn.execute("UPDATE users SET role='manager' WHERE username='operator1'")
    conn.commit()
    conn.close()
    status, _, body = _call(app, "GET", "/whoami", cookie=cookie)
    assert b'"role":"manager"' in body.replace(b" ", b"")


# ==================== GET nie zmienia stanu ====================


def _route_methods(router, path):
    methods = set()
    for route in router.routes:
        if getattr(route, "path", None) == path:
            methods |= set(getattr(route, "methods", set()) or set())
    return methods


@pytest.mark.parametrize(
    "path",
    [
        "/maszyna/{machine}/job/{plan_id}/problem",
        "/maszyna/{machine}/job/{plan_id}/call-manager",
        "/maszyna/{machine}/job/{plan_id}/call-mieszalnia",
        "/maszyna/{machine}/job/{plan_id}/call-prepress",
        "/maszyna/{machine}/job/{plan_id}/start",
        "/maszyna/{machine}/job/{plan_id}/raport-zadruku",
        "/maszyna/{machine}/job/{plan_id}/raport-produkcji",
    ],
)
def test_machine_actions_post_only(path):
    methods = _route_methods(maszyny_router.router, path)
    assert "POST" in methods
    assert "GET" not in methods


@pytest.mark.parametrize(
    "path",
    [
        "/przewijarka/{machine}/job/{plan_id}/call-manager",
        "/przewijarka/{machine}/job/{plan_id}/start",
        "/przewijarka/{machine}/job/{plan_id}/complete",
    ],
)
def test_rewinder_actions_post_only(path):
    methods = _route_methods(przewijarki_router.router, path)
    assert "POST" in methods
    assert "GET" not in methods


def test_logout_post_only():
    methods = _route_methods(auth_router.router, "/logout")
    assert methods == {"POST"}


def test_machine_complete_get_is_readonly_redirect():
    # GET complete maszyny tylko przekierowuje do formularza raportu
    # (finalizacja następuje POST-em submit-report) — zostaje GET.
    methods = _route_methods(
        maszyny_router.router, "/maszyna/{machine}/job/{plan_id}/complete"
    )
    assert methods == {"GET"}


def test_templates_have_no_get_action_links():
    offenders = []
    for template in (ROOT / "templates").glob("*.html"):
        text = template.read_text(encoding="utf-8")
        if 'href="/logout"' in text:
            offenders.append(f"{template.name}: logout GET")
        for action in (
            "/problem\"", "/call-manager\"", "/call-mieszalnia\"",
            "/call-prepress\"", "/start\"", "/start?", "/complete\"",
        ):
            if f'href="/maszyna' in text and action in text.split('href="/maszyna', 1)[-1][:200]:
                offenders.append(f"{template.name}: {action}")
            if f'href="/przewijarka' in text and action in text.split('href="/przewijarka', 1)[-1][:200]:
                offenders.append(f"{template.name}: {action}")
    assert offenders == []


def test_main_wires_csrf_inside_session():
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert main_src.index("add_middleware(CSRFMiddleware)") < main_src.index(
        "add_middleware(\n    SessionMiddleware"
    )
