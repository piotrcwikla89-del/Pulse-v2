"""P0: hashowanie haseł, brak kont domyślnych, hasło korekty pod hashem."""
from __future__ import annotations

import logging
import sqlite3
import sys
from pathlib import Path

import pytest
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import helpers
import routers.admin as admin_router
import routers.auth as auth_router
import routers.magazyn as magazyn_router
import routers.planista as planista_router
import routers.polimery as polimery_router
from services import security
from services.security import ensure_first_admin, hash_password, is_hashed, verify_password

ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_ITERATIONS = security.PBKDF2_ITERATIONS


@pytest.fixture(autouse=True)
def _fast_pbkdf2(monkeypatch):
    # Testy nie muszą płacić pełnego kosztu produkcyjnego PBKDF2.
    monkeypatch.setattr(security, "PBKDF2_ITERATIONS", 5_000)


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " username TEXT UNIQUE NOT NULL, role TEXT NOT NULL, password TEXT)"
    )
    conn.execute(
        "CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    return conn


def _stored_password(conn, username):
    return conn.execute(
        "SELECT password FROM users WHERE username=?", (username,)
    ).fetchone()[0]


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/login",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "scheme": "http",
            "session": {},
        }
    )


# ==================== hash / verify ====================


def test_default_iterations_are_strong():
    assert _DEFAULT_ITERATIONS >= 600_000


def test_hash_format_and_verify():
    stored = hash_password("tajne-haslo-1")
    parts = stored.split("$")
    assert parts[0] == "pbkdf2_sha256"
    assert int(parts[1]) == 5_000  # wartość podmieniona w teście
    assert is_hashed(stored)
    assert "tajne-haslo-1" not in stored
    assert verify_password("tajne-haslo-1", stored)
    assert not verify_password("inne-haslo", stored)
    assert not verify_password("", stored)


def test_hash_uses_random_salt():
    assert hash_password("to-samo") != hash_password("to-samo")


def test_verify_legacy_plaintext():
    assert verify_password("stare", "stare")
    assert not verify_password("zle", "stare")
    assert not is_hashed("stare")


def test_verify_rejects_empty_and_missing():
    assert not verify_password("", "")
    assert not verify_password("cokolwiek", "")
    assert not verify_password("cokolwiek", None)
    assert not verify_password(None, "stare")
    assert not is_hashed(None)
    assert not is_hashed("pbkdf2_sha256$nie-liczba$@@$@@")
    # Uszkodzony hash nie jest porównywany jako plaintext.
    assert not verify_password("pbkdf2_sha256$1$@@$@@", "pbkdf2_sha256$1$@@$@@")


def test_hash_password_rejects_empty():
    with pytest.raises(ValueError):
        hash_password("")


# ==================== logowanie + migracja plaintext ====================


def test_login_migrates_plaintext_password_to_hash():
    conn = _db()
    conn.execute(
        "INSERT INTO users (username, role, password) VALUES ('szef', 'admin', 'stare-haslo')"
    )
    conn.commit()

    # Błędne hasło: brak logowania, plaintext zostaje bez zmian.
    response = auth_router.login(_request(), "szef", "zle-haslo", conn)
    assert response.status_code == 200
    assert _stored_password(conn, "szef") == "stare-haslo"

    # Poprawne hasło: logowanie działa i hasło jest już hashem.
    response = auth_router.login(_request(), "szef", "stare-haslo", conn)
    assert response.status_code == 303
    stored = _stored_password(conn, "szef")
    assert is_hashed(stored)
    assert verify_password("stare-haslo", stored)

    # Kolejne logowanie na hashu też działa.
    response = auth_router.login(_request(), "szef", "stare-haslo", conn)
    assert response.status_code == 303


def test_planista_verify_migrates_plaintext():
    conn = _db()
    conn.execute(
        "INSERT INTO users (username, role, password) VALUES ('plan', 'planista', 'sekret')"
    )
    conn.commit()
    cur = conn.cursor()
    assert not planista_router._verify_user_password(cur, "plan", "zle", conn)
    assert _stored_password(conn, "plan") == "sekret"
    assert planista_router._verify_user_password(cur, "plan", "sekret", conn)
    assert is_hashed(_stored_password(conn, "plan"))


def test_admin_create_and_change_password_store_hashes():
    conn = _db()
    conn.execute(
        "INSERT INTO users (username, role, password) VALUES ('szef', 'admin', 'stare')"
    )
    conn.commit()
    admin = {"username": "szef", "role": "admin"}

    admin_router.add_user(_request(), "nowy", "drukarz", "haslo-nowego", "haslo-nowego", admin, conn)
    stored = _stored_password(conn, "nowy")
    assert is_hashed(stored) and verify_password("haslo-nowego", stored)

    # Zmiana hasła admina: bieżące plaintext przechodzi weryfikację, nowe = hash.
    admin_router.change_password(_request(), "stare", "nowe-haslo", admin, conn)
    stored = _stored_password(conn, "szef")
    assert is_hashed(stored) and verify_password("nowe-haslo", stored)

    # Błędne bieżące hasło nie zmienia zapisanego hasha.
    admin_router.change_password(_request(), "zle", "jeszcze-inne", admin, conn)
    assert _stored_password(conn, "szef") == stored


# ==================== brak kont domyślnych / pierwszy admin z env ====================


def test_no_default_account_seeding_without_env(caplog):
    conn = _db()
    with caplog.at_level(logging.WARNING, logger="pulse.security"):
        created = ensure_first_admin(conn.cursor(), environ={})
    assert created is False
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    assert "PULSE_ADMIN_USERNAME" in caplog.text
    assert "PULSE_ADMIN_PASSWORD" in caplog.text


def test_first_admin_from_env_only_when_users_empty():
    conn = _db()
    env = {"PULSE_ADMIN_USERNAME": "  piotrek ", "PULSE_ADMIN_PASSWORD": "mocne-haslo"}
    assert ensure_first_admin(conn.cursor(), environ=env) is True
    conn.commit()
    row = conn.execute("SELECT username, role, password FROM users").fetchone()
    assert row["username"] == "piotrek"
    assert row["role"] == "admin"
    assert is_hashed(row["password"])
    assert verify_password("mocne-haslo", row["password"])

    # Drugi start: tabela niepusta — nic nie dokładamy ani nie zmieniamy.
    assert ensure_first_admin(conn.cursor(), environ=env) is False
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_first_admin_requires_both_env_vars():
    conn = _db()
    assert ensure_first_admin(conn.cursor(), environ={"PULSE_ADMIN_USERNAME": "x"}) is False
    assert ensure_first_admin(conn.cursor(), environ={"PULSE_ADMIN_PASSWORD": "y"}) is False
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_existing_accounts_are_not_touched():
    conn = _db()
    conn.execute(
        "INSERT INTO users (username, role, password) VALUES ('ktos', 'manager', 'plaintext')"
    )
    conn.commit()
    env = {"PULSE_ADMIN_USERNAME": "inny", "PULSE_ADMIN_PASSWORD": "haslo"}
    assert ensure_first_admin(conn.cursor(), environ=env) is False
    rows = conn.execute("SELECT username, role, password FROM users").fetchall()
    assert [(r["username"], r["role"], r["password"]) for r in rows] == [
        ("ktos", "manager", "plaintext")
    ]


def test_no_default_password_literals_in_code():
    forbidden = ["admin" + "123", "drukarz" + "123", "planista" + "123", '"has' + 'lo"']
    for name in ("main.py", "db_compat.py", "upgrade_db.py", "helpers.py"):
        source = (ROOT / name).read_text(encoding="utf-8")
        for literal in forbidden:
            assert literal not in source, f"{literal} nadal w {name}"
    assert "seed_default_users" not in (ROOT / "main.py").read_text(encoding="utf-8")
    assert "seed_default_users" not in (ROOT / "db_compat.py").read_text(encoding="utf-8")


# ==================== hasło korekty ====================


def test_edit_password_unset_blocks_correction():
    conn = _db()
    cur = conn.cursor()
    assert helpers.get_edit_password(cur) is None
    assert helpers.edit_password_is_set(cur) is False
    assert helpers.verify_edit_password(cur, "cokolwiek") is False
    assert helpers.verify_edit_password(cur, "") is False


def test_edit_password_plaintext_migrates_on_first_use():
    conn = _db()
    conn.execute(
        "INSERT INTO system_settings (key, value) VALUES ('edit_password', 'korekta-1')"
    )
    conn.commit()
    cur = conn.cursor()
    assert helpers.verify_edit_password(cur, "zle") is False
    assert helpers.get_edit_password(cur) == "korekta-1"  # bez migracji przy błędzie
    assert helpers.verify_edit_password(cur, "korekta-1") is True
    conn.commit()
    stored = helpers.get_edit_password(cur)
    assert is_hashed(stored)
    assert helpers.verify_edit_password(cur, "korekta-1") is True
    assert helpers.verify_edit_password(cur, "zle") is False


def test_set_edit_password_stores_hash():
    conn = _db()
    admin = {"username": "szef", "role": "admin"}
    admin_router.set_edit_password(_request(), "nowa-korekta", "nowa-korekta", admin, conn)
    stored = helpers.get_edit_password(conn.cursor())
    assert is_hashed(stored)
    assert "nowa-korekta" not in stored
    assert helpers.verify_edit_password(conn.cursor(), "nowa-korekta")

    # Niezgodne potwierdzenie nie nadpisuje hasła.
    admin_router.set_edit_password(_request(), "inna", "rozna", admin, conn)
    assert helpers.get_edit_password(conn.cursor()) == stored


def test_edit_password_not_shown_in_admin_panel():
    template = (ROOT / "templates" / "admin_panel.html").read_text(encoding="utf-8")
    router_source = (ROOT / "routers" / "admin.py").read_text(encoding="utf-8")
    assert "edit_password_current" not in template
    assert "edit_password_current" not in router_source
    # Formularz zmiany zostaje.
    assert "/admin/set-edit-password" in template


def test_magazyn_correction_gate_and_migration():
    conn = _db()
    conn.execute(
        "CREATE TABLE farby (id INTEGER PRIMARY KEY, pantone TEXT, lub TEXT,"
        " artwork TEXT, polka TEXT, waga REAL, status TEXT, data_produkcji TEXT)"
    )
    conn.execute(
        "CREATE TABLE operacje (id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT,"
        " typ TEXT, farba TEXT, ilosc TEXT, polka TEXT, uwagi TEXT, farba_id INTEGER)"
    )
    conn.execute(
        "INSERT INTO farby VALUES (1, 'PANTONE 1', 'LUB1', NULL, 'A1', 2.5, 'dostepna', '2026-01-01')"
    )
    conn.commit()
    operator = {"username": "mieszalnia", "role": "operator_mieszalni"}

    # Hasło korekty nieustawione: edycja zablokowana.
    response = magazyn_router.farba_edytuj(
        1, _request(), "PANTONE 1", "LUB1", "", "A2", 3.0, "2026-01-02",
        "cokolwiek", operator, conn,
    )
    assert "bledne_haslo" in response.headers["location"]

    # Ustawione (stary plaintext): poprawne hasło działa i migruje na hash.
    conn.execute(
        "INSERT INTO system_settings (key, value) VALUES ('edit_password', 'korekta-1')"
    )
    conn.commit()
    response = magazyn_router.farba_edytuj(
        1, _request(), "PANTONE 1", "LUB1", "", "A2", 3.0, "2026-01-02",
        "korekta-1", operator, conn,
    )
    assert "success=edytowano" in response.headers["location"]
    assert is_hashed(helpers.get_edit_password(conn.cursor()))

    # Admin/manager działają bez hasła korekty, jak dotychczas.
    manager = {"username": "kierownik", "role": "manager"}
    response = magazyn_router.farba_edytuj(
        1, _request(), "PANTONE 1", "LUB1", "", "A3", 3.0, "2026-01-02",
        "", manager, conn,
    )
    assert "success=edytowano" in response.headers["location"]


def test_polimery_correction_gate_when_unset():
    conn = _db()
    prepress = {"username": "pre", "role": "prepress"}
    response = polimery_router.polimer_edytuj(
        1, _request(), "LUB1", "kolor", "", "", "", "cokolwiek", prepress, conn
    )
    assert "bledne_haslo" in response.headers["location"]
