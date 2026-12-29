"""P5: CSV injection, XSS (escapowanie), nagłówki bezpieczeństwa, cookie.

Eksporty CSV testowane na prawdziwych routerach (magazyn, historia,
utylizacja, plany maszyny) z payloadami formuł w danych. XSS: filtr
tojson, confirm() z danymi użytkownika, return_to; statycznie też
folder-picker i toasty (brak harnessu JS — pilnujemy, że escapowanie
nie zniknie z szablonów). Nagłówki/cookie na minimalnej aplikacji ASGI
złożonej jak w main.py (bez importu main — init_db dotknąłby prawdziwej
bazy); kolejność middleware w main.py pilnuje test źródłowy.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dependencies
import helpers
import routers.magazyn as magazyn_router
import routers.maszyny as maszyny_router
import routers.polimery as polimery_router
from services.csv_safe import SafeCsvWriter, sanitize_csv_cell
from services.security_headers import (
    SecurityHeadersMiddleware,
    https_enabled,
    session_cookie_kwargs,
)

ROOT = Path(__file__).resolve().parents[1]
FORMULA = "=2+5+cmd|' /C calc'!A0"


def _call(app, method, path, cookie=None):
    headers = [(b"cookie", cookie.encode())] if cookie else []
    path_only, _, query = path.partition("?")
    scope = {
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
        "path": path_only, "raw_path": path_only.encode(),
        "query_string": query.encode(), "root_path": "", "headers": headers,
        "client": ("testclient", 50000), "server": ("testserver", 80),
    }
    sent, request_sent = [], False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        # StreamingResponse nasłuchuje disconnectu równolegle z wysyłką —
        # natychmiastowy disconnect ucinałby treść CSV w teście.
        await asyncio.sleep(3600)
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
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, resp_headers, body


# ==================== CSV: helper ====================


@pytest.mark.parametrize(
    "raw",
    [
        FORMULA,
        "+2+5",
        "-2+5",
        "@SUM(1+1)",
        "\t=2+5",
        "\r=2+5",
        "  =2+5",
        "\t@SUM(1+1)",
        "=HYPERLINK(\"http://evil.example\",\"x\")",
        "-abc",
        "+48 600 100 200",
    ],
)
def test_sanitize_neutralizes_formula_cells(raw):
    assert sanitize_csv_cell(raw) == "'" + raw


@pytest.mark.parametrize(
    "raw",
    [
        -5, -2.5, 0, 4.5, None, "",
        "-5", "+5", "-2,5", "+2.5", "-1.5e3", "2026-12-01",
        "PANTONE 123", "GOLD V2", "LUB4475", "a=b", "tekst - z myślnikiem",
    ],
)
def test_sanitize_keeps_numbers_and_plain_text(raw):
    """Liczby ujemne i zwykły tekst eksportują się jak dotychczas."""
    assert sanitize_csv_cell(raw) == raw


def test_safe_csv_writer_quoting_unchanged():
    output = io.StringIO()
    writer = SafeCsvWriter(output, delimiter=";")
    writer.writerow(["nazwa", "waga"])
    writer.writerow([FORMULA, -2.5])
    writer.writerow(['a;"b"', "x"])
    rows = list(csv.reader(io.StringIO(output.getvalue()), delimiter=";"))
    assert rows[0] == ["nazwa", "waga"]
    assert rows[1] == ["'" + FORMULA, "-2.5"]
    assert rows[2] == ['a;"b"', "x"]


# ==================== CSV: wszystkie eksporty ====================


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "pulse.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL, role TEXT NOT NULL, password TEXT);
        CREATE TABLE farby (id INTEGER PRIMARY KEY AUTOINCREMENT, pantone TEXT NOT NULL,
            lub TEXT, artwork TEXT, polka TEXT, waga REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'dostepna', data_produkcji TEXT NOT NULL);
        CREATE TABLE operacje (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL,
            typ TEXT NOT NULL, farba TEXT NOT NULL, ilosc TEXT NOT NULL,
            polka TEXT, uwagi TEXT, farba_id INTEGER);
        CREATE TABLE farba_lub_assignments (id INTEGER PRIMARY KEY AUTOINCREMENT,
            farba_id INTEGER NOT NULL, lub_number TEXT NOT NULL, plan_id INTEGER,
            assigned_by TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(farba_id, lub_number));
        CREATE TABLE polymers (id INTEGER PRIMARY KEY AUTOINCREMENT, lub TEXT NOT NULL,
            kolor TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'dostepna',
            lokalizacja TEXT, data_waznosci DATE, uwagi TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE production_plans (id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_number TEXT, order_name TEXT, artwork_number TEXT, machine TEXT,
            status TEXT, sort_order INTEGER, lub_number TEXT, import_meta TEXT);
        """
    )
    conn.execute("INSERT INTO users (username, role, password) VALUES ('szef', 'admin', 'x')")
    conn.execute(
        "INSERT INTO farby (id, pantone, lub, artwork, polka, waga, status, data_produkcji)"
        " VALUES (1, ?, ?, ?, ?, -2.5, 'dostepna', '2026-12-01')",
        (FORMULA, "+LUB1", "@artwork", "-P03"),
    )
    conn.execute(
        "INSERT INTO operacje (data, typ, farba, ilosc, polka, uwagi, farba_id)"
        " VALUES ('2026-12-20 10:00', 'utylizacja', ?, '-3', ?, ?, 1)",
        (FORMULA, "\t=P1", "@powod"),
    )
    conn.execute(
        "INSERT INTO production_plans (order_number, order_name, artwork_number,"
        " machine, status, sort_order, lub_number) VALUES (?, ?, ?, 'D6', 'planned', 1, ?)",
        (FORMULA, "+nazwa", "-art", "@LUB9"),
    )
    conn.commit()
    conn.close()

    def fake_get_db_raw():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(dependencies, "_get_db_raw", fake_get_db_raw)

    app = FastAPI()
    app.include_router(magazyn_router.router)
    app.include_router(polimery_router.router)
    app.include_router(maszyny_router.router)

    @app.get("/login-sim/{username}")
    def login_sim(username: str, request: Request):
        request.session["username"] = username
        return JSONResponse({"ok": True})

    app.add_middleware(SecurityHeadersMiddleware, hsts=False)
    app.add_middleware(SessionMiddleware, secret_key="test-secret", **session_cookie_kwargs())

    status, headers, _ = _call(app, "GET", "/login-sim/szef")
    assert status == 200
    cookie = next(v.split(";", 1)[0] for v in headers["set-cookie"] if v.startswith("session="))
    return app, cookie


def _cells(body: bytes, delimiter=","):
    text = body.decode("utf-8-sig")
    return [cell for row in csv.reader(io.StringIO(text), delimiter=delimiter) for cell in row]


def _assert_no_formula_cells(cells):
    import re

    for cell in cells:
        stripped = cell.lstrip(" \t\r\n")
        if re.fullmatch(r"[+-]?(\d+([.,]\d*)?|[.,]\d+)([eE][+-]?\d+)?", stripped):
            continue  # liczba (też ujemna) — arkusz czyta ją jako liczbę
        assert not (stripped[:1] in ("=", "+", "-", "@") and cell[:1] != "'"), cell


def test_magazyn_export_csv_injection_neutralized(env):
    app, cookie = env
    status, headers, body = _call(app, "GET", "/magazyn/export", cookie)
    assert status == 200
    cells = _cells(body, delimiter=";")
    _assert_no_formula_cells(cells)
    assert "'" + FORMULA in cells
    assert "'@artwork" in cells
    assert "-2.5" in cells  # ujemna waga bez apostrofu


@pytest.mark.parametrize("path", ["/export", "/export_raport_utylizacji?od=2026-12-01&do=2026-12-31"])
def test_historia_i_utylizacja_csv_injection_neutralized(env, path):
    app, cookie = env
    status, _, body = _call(app, "GET", path, cookie)
    assert status == 200
    cells = _cells(body)
    _assert_no_formula_cells(cells)
    assert "'" + FORMULA in cells
    assert "'@powod" in cells
    assert "-3" in cells  # ilość ujemna (tekstowa liczba) bez zmian


def test_plany_maszyny_csv_injection_neutralized(env):
    app, cookie = env
    status, headers, body = _call(app, "GET", "/maszyna/d6/export-csv", cookie)
    assert status == 200
    cells = _cells(body)
    _assert_no_formula_cells(cells)
    assert "'" + FORMULA in cells
    assert "'+nazwa" in cells
    assert "'@LUB9" in cells
    assert "plany_d6.csv" in headers["content-disposition"][0]


def test_plany_csv_filename_sanitized(env):
    app, cookie = env
    status, headers, _ = _call(app, "GET", '/maszyna/d6"x/export-csv', cookie)
    assert status == 200
    disposition = headers["content-disposition"][0]
    assert disposition == "attachment; filename=plany_d6_x.csv"


# ==================== XSS ====================


def test_tojson_escapes_script_and_attribute_breakout():
    helpers.init_jinja_env()
    payload = {"nazwa": "</script><script>alert(1)</script>'\"&"}
    encoded = str(helpers.env.filters["tojson"](payload))
    assert "</script>" not in encoded
    assert "<" not in encoded and ">" not in encoded
    assert "'" not in encoded
    # Wartość po JSON.parse jest identyczna jak przed escapowaniem.
    assert json.loads(encoded) == payload


def test_tojson_in_template_contexts():
    helpers.init_jinja_env()
    payload = "x');alert(1);//</script>"
    html = helpers.env.from_string(
        "<script>const a = {{ v|tojson }};</script>"
        "<div data-plan-json='{{ v|tojson }}'></div>"
        "<button onclick='return confirm({{ v|tojson }})'>x</button>"
    ).render(v=payload)
    assert html.count("</script>") == 1
    assert "');alert" not in html
    assert "\\u0027" in html and "\\u003c/script\\u003e" in html
    # Atrybut onclick w pojedynczych cudzysłowach nie może zostać zamknięty
    # przez ograniczniki stringa JSON ani apostrof z danych.
    onclick = html.split("onclick='", 1)[1].split("'>x</button>", 1)[0]
    assert "'" not in onclick


def test_error_param_from_url_is_escaped(env):
    app, cookie = env
    payload = "<script>alert(1)</script>"
    status, _, body = _call(app, "GET", f"/magazyn?error={payload}", cookie)
    assert status == 200
    assert payload.encode() not in body


@pytest.mark.parametrize(
    "value,prefixes,expected",
    [
        ("/maszyna/d6/plany", ("/maszyna/", "/plany"), "/maszyna/d6/plany"),
        ("/plany", ("/maszyna/", "/plany"), "/plany"),
        ("javascript:alert(1)", None, ""),
        ("//evil.example/x", None, ""),
        ("/\\evil.example", None, ""),
        ("https://evil.example", None, ""),
        ("/magazyn", ("/maszyna/", "/plany"), ""),
        ("/admin/receptury/3", None, "/admin/receptury/3"),
        ("/x\r\nSet-Cookie: a=b", None, ""),
        ("", None, ""),
        (None, None, ""),
    ],
)
def test_safe_local_path(value, prefixes, expected):
    assert helpers.safe_local_path(value, prefixes) == expected


def test_return_to_javascript_not_rendered_as_href(env):
    app, cookie = env
    for path in (
        "/magazyn?return_to=javascript:alert(1)",
        "/polimery?return_to=javascript:alert(1)",
        "/magazyn?return_to=//evil.example",
    ):
        status, _, body = _call(app, "GET", path, cookie)
        assert status == 200
        assert b'href="javascript:' not in body
        assert b'href="//evil.example"' not in body
    status, _, body = _call(app, "GET", "/magazyn?assign_lub=LUB1&return_to=/maszyna/d6/plany", cookie)
    assert status == 200
    assert b'href="/maszyna/d6/plany"' in body


def test_templates_escape_user_data_in_js_contexts():
    """Miejsca bez harnessu JS: escapowanie musi zostać w szablonach."""
    folder = (ROOT / "templates/_folder_picker.html").read_text()
    assert "${escapeHtml(item.name)}" in folder
    assert "${item.name}" not in folder
    for name in ("magazyn.html", "polimery.html"):
        text = (ROOT / "templates" / name).read_text()
        assert "toastBody.textContent = message" in text
        assert '<div class="toast-body">${message}</div>' not in text
        assert "confirm('Przypisać" not in text
    admin = (ROOT / "templates/admin_panel.html").read_text()
    assert "confirm('Usunąć użytkownika {{" not in admin
    assert "|tojson" in admin


# ==================== nagłówki i cookie ====================


def _headers_app(hsts=False):
    app = FastAPI()

    @app.get("/strona")
    def strona(request: Request):
        request.session["username"] = "szef"
        return HTMLResponse("<html><body>ok</body></html>")

    @app.get("/wlasny-naglowek")
    def wlasny():
        return HTMLResponse("ok", headers={"X-Frame-Options": "SAMEORIGIN"})

    app.add_middleware(SecurityHeadersMiddleware, hsts=hsts)
    app.add_middleware(SessionMiddleware, secret_key="test-secret", **session_cookie_kwargs())
    return app


def test_security_headers_present():
    status, headers, _ = _call(_headers_app(), "GET", "/strona")
    assert status == 200
    assert headers["x-content-type-options"] == ["nosniff"]
    assert headers["x-frame-options"] == ["DENY"]
    assert headers["referrer-policy"] == ["same-origin"]
    assert "camera=()" in headers["permissions-policy"][0]
    csp = headers["content-security-policy-report-only"][0]
    assert "default-src 'self'" in csp
    assert "https://cdn.jsdelivr.net" in csp
    assert "https://cdnjs.cloudflare.com" in csp
    assert "frame-ancestors 'none'" in csp
    # CSP tylko report-only — wymuszająca zepsułaby inline skrypty szablonów.
    assert "content-security-policy" not in headers
    assert "strict-transport-security" not in headers


def test_security_headers_on_errors_and_not_overwriting():
    status, headers, _ = _call(_headers_app(hsts=True), "GET", "/nie-ma-takiej")
    assert status == 404
    assert headers["x-content-type-options"] == ["nosniff"]
    assert headers["strict-transport-security"] == ["max-age=31536000"]

    status, headers, _ = _call(_headers_app(), "GET", "/wlasny-naglowek")
    assert status == 200
    assert headers["x-frame-options"] == ["SAMEORIGIN"]


def test_session_cookie_flags(monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.delenv("FORCE_HTTPS", raising=False)
    assert https_enabled() is False
    assert session_cookie_kwargs() == {"https_only": False, "same_site": "lax"}

    _, headers, _ = _call(_headers_app(), "GET", "/strona")
    cookie = next(v for v in headers["set-cookie"] if v.startswith("session="))
    assert "httponly" in cookie.lower()
    assert "samesite=lax" in cookie.lower()
    assert "secure" not in cookie.lower()  # lokalnie HTTP: bez Secure

    monkeypatch.setenv("RENDER", "true")
    assert https_enabled() is True
    assert session_cookie_kwargs() == {"https_only": True, "same_site": "lax"}
    _, headers, _ = _call(_headers_app(), "GET", "/strona")
    cookie = next(v for v in headers["set-cookie"] if v.startswith("session="))
    assert "secure" in cookie.lower()
    assert "httponly" in cookie.lower()
    assert "samesite=lax" in cookie.lower()


def test_main_wires_headers_outermost_and_cookie_kwargs():
    main = (ROOT / "main.py").read_text()
    assert "app.add_middleware(SecurityHeadersMiddleware, hsts=https_enabled())" in main
    assert "**session_cookie_kwargs()" in main
    # Ostatnie add_middleware = warstwa najbardziej zewnętrzna.
    assert main.index("add_middleware(UploadSizeLimitMiddleware)") < main.index(
        "add_middleware(SecurityHeadersMiddleware"
    )
