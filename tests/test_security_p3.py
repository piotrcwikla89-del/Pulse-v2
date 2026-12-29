"""P3: uprawnienia magazynowe wg ról + audit log korekt magazynowych.

Minimalna aplikacja ASGI z prawdziwymi routerami magazyn/polimery/komponenty
(bez main.py — jego init_db() dotknąłby prawdziwej bazy), sesja jak w P2.
Macierz ról z dashboardu i can_edit/needs_edit_password:
farby/komponenty = admin/manager/operator_mieszalni,
polimery = admin/manager/prepress, odczyt list bez zmian.
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dependencies
import routers.komponenty as komponenty_router
import routers.magazyn as magazyn_router
import routers.maszyny as maszyny_router
import routers.polimery as polimery_router
from services.security import hash_password

EDIT_PASSWORD = "korekta-testowa"
USERS = [
    ("szef", "admin"),
    ("kierownik1", "manager"),
    ("mieszalnia1", "operator_mieszalni"),
    ("prepress1", "prepress"),
    ("drukarz1", "drukarz"),
    ("przewijarka1", "operator_przewijarki"),
    ("planista1", "planista"),
]


def _call(app, method, path, form=None, cookie=None, ajax=False):
    body = urlencode(form or {}).encode() if form is not None else b""
    headers = []
    if form is not None:
        headers.append((b"content-type", b"application/x-www-form-urlencoded"))
    if ajax:
        headers.append((b"x-requested-with", b"XMLHttpRequest"))
    if cookie:
        headers.append((b"cookie", cookie.encode()))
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
    resp_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, resp_headers, resp_body


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "pulse.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL, role TEXT NOT NULL, password TEXT);
        CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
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
        CREATE TABLE polymer_operations (id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TIMESTAMP DEFAULT CURRENT_TIMESTAMP, typ TEXT NOT NULL,
            polymer_id INTEGER NOT NULL, lokalizacja TEXT, uwagi TEXT);
        CREATE TABLE production_plans (id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_number TEXT, order_name TEXT, machine TEXT, status TEXT,
            sort_order INTEGER, lub_number TEXT);
        CREATE TABLE production_log (id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_type TEXT NOT NULL, description TEXT NOT NULL, machine TEXT,
            plan_id INTEGER, user TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE komponenty (id INTEGER PRIMARY KEY AUTOINCREMENT,
            kod TEXT NOT NULL UNIQUE, nazwa TEXT NOT NULL, kategoria TEXT,
            ilosc REAL NOT NULL DEFAULT 0, jednostka TEXT NOT NULL DEFAULT 'szt.',
            lokalizacja TEXT, uwagi TEXT, status TEXT NOT NULL DEFAULT 'dostepny',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        """
    )
    conn.executemany("INSERT INTO users (username, role, password) VALUES (?, ?, 'x')", USERS)
    conn.execute(
        "INSERT INTO system_settings (key, value) VALUES ('edit_password', ?)",
        (hash_password(EDIT_PASSWORD),),
    )
    conn.execute(
        "INSERT INTO farby (id, pantone, lub, artwork, polka, waga, status, data_produkcji)"
        " VALUES (1, 'PANTONE 123', 'LUB1', NULL, 'P1', 5.0, 'dostepna', '2999-01-01')"
    )
    conn.execute(
        "INSERT INTO polymers (id, lub, kolor, status, lokalizacja, data_waznosci, uwagi)"
        " VALUES (1, 'LUB1', 'CYAN', 'dostepna', 'S1', '2999-01-01', '')"
    )
    conn.execute(
        "INSERT INTO komponenty (id, kod, nazwa, kategoria, ilosc, jednostka, lokalizacja, uwagi)"
        " VALUES (1, 'K1', 'Komponent testowy', 'FARBY', 10, 'kg', 'A1', '')"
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
    app.include_router(komponenty_router.router)
    app.include_router(maszyny_router.router)

    @app.get("/login-sim/{username}")
    def login_sim(username: str, request: Request):
        request.session["username"] = username
        return JSONResponse({"ok": True})

    app.add_middleware(SessionMiddleware, secret_key="test-secret")

    def login(username):
        status, headers, _ = _call(app, "GET", f"/login-sim/{username}")
        assert status == 200
        for value in headers.get("set-cookie", []):
            if value.startswith("session="):
                return value.split(";", 1)[0]
        raise AssertionError("brak cookie sesji")

    def query(sql, params=()):
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute(sql, params).fetchall()]
        finally:
            c.close()

    return app, login, query


# ==================== farby: rola bez uprawnień ====================


@pytest.mark.parametrize("username", ["drukarz1", "przewijarka1", "planista1", "prepress1"])
def test_farby_mutations_denied_without_side_effect(env, username):
    app, login, query = env
    cookie = login(username)
    for path, form in [
        ("/pobierz", {"id": 1}),
        ("/zwrot", {"id": 1, "waga": 4}),
        ("/utylizacja", {"id": 1, "powod": "x"}),
        ("/przywroc", {"id": 1, "nowa_data": "2999-01-01", "nowa_waga": 4}),
        ("/dodaj_farba", {"pantone": "X", "polka": "P2", "waga": 1}),
        ("/pobierz_wszystkie", {"search_field": "lub", "search_value": "LUB"}),
        ("/farba/1/przypisz-lub", {"assign_lub": "LUB9"}),
        ("/farba/1/edytuj", {"pantone": "X", "waga": 1, "data_produkcji": "2999-01-01"}),
    ]:
        status, _, body = _call(app, "POST", path, form, cookie, ajax=True)
        assert status == 403, (username, path, status, body[:200])
        assert b"brak_dostepu" in body
    farba = query("SELECT status, waga, pantone FROM farby WHERE id=1")[0]
    assert farba == {"status": "dostepna", "waga": 5.0, "pantone": "PANTONE 123"}
    assert query("SELECT COUNT(*) AS n FROM farby")[0]["n"] == 1
    assert query("SELECT COUNT(*) AS n FROM farba_lub_assignments")[0]["n"] == 0
    assert query("SELECT COUNT(*) AS n FROM operacje")[0]["n"] == 0


@pytest.mark.parametrize("username", ["drukarz1", "przewijarka1", "planista1", "prepress1"])
def test_farby_csv_exports_denied(env, username):
    app, login, _ = env
    cookie = login(username)
    for path in ["/magazyn/export", "/export", "/export_raport_utylizacji"]:
        status, _, body = _call(app, "GET", path, cookie=cookie)
        assert status == 403, (username, path, status)
        assert b"PANTONE" not in body


def test_farby_form_denial_redirects_with_message(env):
    app, login, _ = env
    cookie = login("drukarz1")
    status, headers, _ = _call(app, "POST", "/pobierz", {"id": 1}, cookie)
    assert status == 303
    assert "error=brak_dostepu" in headers["location"][0]


# ==================== farby: role uprawnione jak dziś ====================


@pytest.mark.parametrize("username", ["szef", "kierownik1", "mieszalnia1"])
def test_farby_roles_can_operate_and_export(env, username):
    app, login, query = env
    cookie = login(username)
    status, _, body = _call(app, "POST", "/pobierz", {"id": 1}, cookie, ajax=True)
    assert status == 200 and b'"success":true' in body.replace(b" ", b"")
    assert query("SELECT status FROM farby WHERE id=1")[0]["status"] == "w_uzyciu"
    status, _, _ = _call(app, "POST", "/zwrot", {"id": 1, "waga": 4.5}, cookie, ajax=True)
    assert status == 200
    for path in ["/magazyn/export", "/export", "/export_raport_utylizacji"]:
        status, headers, _ = _call(app, "GET", path, cookie=cookie)
        assert status == 200, (username, path)
        assert "text/csv" in headers["content-type"][0]


# ==================== polimery ====================


@pytest.mark.parametrize("username", ["drukarz1", "przewijarka1", "planista1", "mieszalnia1"])
def test_polimery_mutations_denied_without_side_effect(env, username):
    app, login, query = env
    cookie = login(username)
    for path, form in [
        ("/pobierz_polimer", {"id": 1}),
        ("/zwroc_polimer", {"id": 1}),
        ("/uszkodz_polimer", {"id": 1}),
        ("/utylizuj_polimer", {"id": 1}),
        ("/przywroc_polimer", {"id": 1}),
        ("/dodaj_polimer", {"lub": "LUB2", "kolor": "MAGENTA"}),
        ("/polimer/1/przypisz-lub", {"assign_lub": "LUB9"}),
        ("/polimer/1/edytuj", {"lub": "LUB9", "kolor": "X"}),
    ]:
        status, _, body = _call(app, "POST", path, form, cookie, ajax=True)
        assert status == 403, (username, path, status, body[:200])
    polimer = query("SELECT status, lub, kolor FROM polymers WHERE id=1")[0]
    assert polimer == {"status": "dostepna", "lub": "LUB1", "kolor": "CYAN"}
    assert query("SELECT COUNT(*) AS n FROM polymers")[0]["n"] == 1


@pytest.mark.parametrize("username", ["szef", "kierownik1", "prepress1"])
def test_polimery_roles_can_operate(env, username):
    app, login, query = env
    cookie = login(username)
    status, _, _ = _call(app, "POST", "/pobierz_polimer", {"id": 1}, cookie, ajax=True)
    assert status == 200
    assert query("SELECT status FROM polymers WHERE id=1")[0]["status"] == "w_uzyciu"
    status, _, _ = _call(app, "POST", "/zwroc_polimer", {"id": 1}, cookie, ajax=True)
    assert status == 200
    assert query("SELECT status FROM polymers WHERE id=1")[0]["status"] == "dostepna"


# ==================== komponenty ====================


def test_komponenty_roles(env):
    app, login, query = env
    # drukarz/prepress: ani pobranie, ani edycja katalogu
    for username in ["drukarz1", "prepress1", "planista1"]:
        cookie = login(username)
        status, _, _ = _call(app, "POST", "/komponenty/1/pobierz", {"ilosc": 1}, cookie, ajax=True)
        assert status == 403, username
    assert query("SELECT ilosc FROM komponenty WHERE id=1")[0]["ilosc"] == 10
    # operator mieszalni: pobranie tak, edycja katalogu nie (jak dotąd)
    cookie = login("mieszalnia1")
    status, _, _ = _call(app, "POST", "/komponenty/1/pobierz", {"ilosc": 2}, cookie)
    assert status == 303
    assert query("SELECT ilosc FROM komponenty WHERE id=1")[0]["ilosc"] == 8
    status, _, _ = _call(
        app, "POST", "/komponenty/1/edytuj",
        {"kod": "K1", "nazwa": "Zmieniona", "ilosc": 99}, cookie, ajax=True,
    )
    assert status == 403
    assert query("SELECT nazwa, ilosc FROM komponenty WHERE id=1")[0] == {
        "nazwa": "Komponent testowy", "ilosc": 8,
    }


# ==================== audit log korekt ====================


def _audit(query):
    return query(
        "SELECT username, role, warehouse, item_id, item_label, field,"
        " old_value, new_value, via, created_at FROM warehouse_correction_audit ORDER BY id"
    )


def test_audit_farba_edit_via_edit_password(env):
    app, login, query = env
    cookie = login("mieszalnia1")
    # błędne hasło: brak zmiany i brak audytu
    status, headers, _ = _call(
        app, "POST", "/farba/1/edytuj",
        {"pantone": "PANTONE 123", "lub": "LUB1", "polka": "P9", "waga": 4.25,
         "data_produkcji": "2999-01-01", "edit_password": "zle"},
        cookie,
    )
    assert status == 303 and "bledne_haslo" in headers["location"][0]
    assert query("SELECT polka FROM farby WHERE id=1")[0]["polka"] == "P1"

    status, _, _ = _call(
        app, "POST", "/farba/1/edytuj",
        {"pantone": "PANTONE 123", "lub": "LUB1", "polka": "P9", "waga": 4.25,
         "data_produkcji": "2999-01-01", "edit_password": EDIT_PASSWORD},
        cookie,
    )
    assert status == 303
    rows = _audit(query)
    # tylko zmienione pola: polka i waga
    assert [(r["field"], r["old_value"], r["new_value"]) for r in rows] == [
        ("polka", "P1", "P9"),
        ("waga", "5.0", "4.25"),
    ]
    assert all(
        r["username"] == "mieszalnia1" and r["role"] == "operator_mieszalni"
        and r["warehouse"] == "farby" and r["item_id"] == 1
        and r["item_label"] == "PANTONE 123" and r["via"] == "haslo_korekty"
        and r["created_at"]
        for r in rows
    )


def test_audit_polimer_edit_via_edit_password_and_manager_role(env):
    app, login, query = env
    cookie = login("prepress1")
    status, _, _ = _call(
        app, "POST", "/polimer/1/edytuj",
        {"lub": "LUB1", "kolor": "CYAN", "lokalizacja": "S7",
         "data_waznosci": "2999-01-01", "uwagi": "", "edit_password": EDIT_PASSWORD},
        cookie,
    )
    assert status == 303
    rows = _audit(query)
    assert [(r["field"], r["old_value"], r["new_value"], r["via"]) for r in rows] == [
        ("lokalizacja", "S1", "S7", "haslo_korekty")
    ]
    assert rows[0]["warehouse"] == "polimery" and rows[0]["username"] == "prepress1"

    # manager bez hasła korekty — via='rola'
    cookie = login("kierownik1")
    status, _, _ = _call(
        app, "POST", "/farba/1/edytuj",
        {"pantone": "PANTONE 124", "lub": "LUB1", "polka": "P1", "waga": 5,
         "data_produkcji": "2999-01-01"},
        cookie,
    )
    assert status == 303
    rows = _audit(query)
    assert (rows[-1]["field"], rows[-1]["old_value"], rows[-1]["new_value"], rows[-1]["via"]) == (
        "pantone", "PANTONE 123", "PANTONE 124", "rola",
    )


def test_audit_komponent_edit_and_lub_assignment(env):
    app, login, query = env
    cookie = login("szef")
    status, _, _ = _call(
        app, "POST", "/komponenty/1/edytuj",
        {"kod": "K1", "nazwa": "Komponent testowy", "kategoria": "FARBY",
         "ilosc": 7, "jednostka": "kg", "lokalizacja": "A1", "uwagi": ""},
        cookie,
    )
    assert status == 303
    status, _, _ = _call(
        app, "POST", "/farba/1/przypisz-lub", {"assign_lub": "LUB9"}, cookie
    )
    assert status == 303
    rows = _audit(query)
    assert [(r["warehouse"], r["field"], r["old_value"], r["new_value"]) for r in rows] == [
        ("komponenty", "ilosc", "10.0", "7.0"),
        ("farby", "przypisanie_lub", "", "LUB9"),
    ]


def test_audit_view_admin_manager_only(env):
    app, login, _ = env
    cookie = login("mieszalnia1")
    _call(
        app, "POST", "/farba/1/edytuj",
        {"pantone": "PANTONE 123", "lub": "LUB1", "polka": "P9", "waga": 5,
         "data_produkcji": "2999-01-01", "edit_password": EDIT_PASSWORD},
        cookie,
    )
    for username, expected in [("szef", 200), ("kierownik1", 200),
                               ("mieszalnia1", 403), ("prepress1", 403), ("drukarz1", 403)]:
        status, _, body = _call(app, "GET", "/magazyn/audit-korekt", cookie=login(username))
        assert status == expected, username
        if expected == 200:
            assert b"mieszalnia1" in body and b"P9" in body


# ==================== odczyt bez zmian ====================


@pytest.mark.parametrize(
    "username", ["drukarz1", "przewijarka1", "planista1", "prepress1", "mieszalnia1"]
)
def test_warehouse_read_lists_unchanged(env, username):
    app, login, _ = env
    cookie = login(username)
    for path in ["/magazyn", "/polimery", "/get_row/1", "/get_polimer_row/1", "/historia"]:
        status, _, body = _call(app, "GET", path, cookie=cookie)
        assert status == 200, (username, path, status, body[:200])


def test_plany_csv_export_roles(env):
    """Eksport CSV planów: przycisk w UI tylko admin/manager/drukarz."""
    app, login, _ = env
    for username in ["szef", "kierownik1", "drukarz1"]:
        status, headers, _ = _call(
            app, "GET", "/maszyna/d6/export-csv", cookie=login(username)
        )
        assert status == 200, username
        assert "text/csv" in headers["content-type"][0]
    for username in ["mieszalnia1", "prepress1", "przewijarka1", "planista1"]:
        status, _, _ = _call(
            app, "GET", "/maszyna/d6/export-csv", cookie=login(username)
        )
        assert status == 403, username
