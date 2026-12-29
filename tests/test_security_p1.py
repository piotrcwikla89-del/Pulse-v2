"""P1: integralność raportów produkcji — ilości i numer zlecenia.

Decyzja: raport bez aktywnego planu jest legalny (panel maszyny celowo ma
wolny numer zlecenia, a resolve_plan_id_for_job dopasowuje tylko plany
planned/in_progress tej maszyny), więc nie jest blokowany, tylko oznaczany
plan_verified=0 i widoczny w traceability. Ilości niespójne są odrzucane.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from urllib.parse import unquote_plus

import pytest
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import routers.maszyny as maszyny
import routers.traceability as traceability
from helpers import validate_report_quantities

ROOT = Path(__file__).resolve().parents[1]
USER = {"username": "operator1", "role": "drukarz"}


def _request(ajax: bool = False) -> Request:
    headers = [(b"x-requested-with", b"XMLHttpRequest")] if ajax else []
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/maszyna/d6/raport-produkcji",
            "headers": headers,
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "scheme": "http",
            "session": {"machine": "D6"},
        }
    )


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE production_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT, order_number TEXT,
            order_name TEXT, lub_number TEXT, artwork_number TEXT,
            status TEXT DEFAULT 'planned', planned_date TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE production_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT NOT NULL, date DATE NOT NULL,
            shift TEXT NOT NULL, job_number TEXT NOT NULL, start_time TIME, end_time TIME,
            quantity INTEGER NOT NULL, ok_quantity INTEGER NOT NULL, nok_quantity INTEGER NOT NULL,
            notes TEXT, created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, plan_id INTEGER, plan_verified INTEGER
        );
        CREATE TABLE print_control_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT NOT NULL, date DATE NOT NULL,
            time TIME NOT NULL, job_number TEXT NOT NULL, status TEXT NOT NULL, notes TEXT,
            created_by TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            plan_id INTEGER, roll_meters REAL, roll_pieces INTEGER,
            dimensions_match TEXT, colors_match TEXT, barcode_grade TEXT, roll_no INTEGER,
            plan_verified INTEGER
        );
        CREATE TABLE production_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, operation_type TEXT, description TEXT,
            machine TEXT, plan_id INTEGER, user TEXT, created_at TEXT
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT, actor_user TEXT,
            machine TEXT, plan_id INTEGER, lub_number TEXT, payload TEXT, created_at TEXT
        );
        CREATE TABLE notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT, plan_id INTEGER,
            message TEXT, target_role TEXT, created_by TEXT, event_key TEXT
        );
        CREATE TABLE notification_settings (event_key TEXT PRIMARY KEY, enabled INTEGER);
        CREATE TABLE problem_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT, is_active INTEGER DEFAULT 1
        );
        CREATE TABLE production_report_issues (
            id INTEGER PRIMARY KEY AUTOINCREMENT, production_report_id INTEGER,
            problem_category_id INTEGER, machine TEXT, plan_id INTEGER,
            reported_by TEXT, short_note TEXT
        );
        CREATE TABLE farby (id INTEGER PRIMARY KEY, lub TEXT, data_produkcji TEXT);
        CREATE TABLE polymers (id INTEGER PRIMARY KEY, lub TEXT);
        CREATE TABLE farba_lub_assignments (farba_id INTEGER, lub_number TEXT, plan_id INTEGER);
        CREATE TABLE winding_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, machine TEXT, plan_id INTEGER,
            date TEXT, shift TEXT, order_number TEXT, cut_meters REAL,
            ok_meters REAL, nok_meters REAL, notes TEXT, created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    return conn


def _add_plan(conn, order_number="ZL-100", status="in_progress", machine="D6"):
    cur = conn.execute(
        "INSERT INTO production_plans (machine, order_number, status) VALUES (?, ?, ?)",
        (machine, order_number, status),
    )
    conn.commit()
    return cur.lastrowid


def _panel_report(conn, job_number, quantity, ok, nok, ajax=False):
    return maszyny.maszyna_dodaj_raport_produkcji(
        "d6", _request(ajax=ajax), job_number=job_number, quantity=quantity,
        ok_quantity=ok, nok_quantity=nok, notes="", user=USER, conn=conn,
    )


def _reports(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM production_reports ORDER BY id")]


# ==================== walidacja ilości (jednostkowo) ====================

@pytest.mark.parametrize(
    "quantity,ok,nok",
    [(100, 90, 10), (0, 0, 0), (5, 5, 0), (5, 0, 5)],
)
def test_consistent_quantities_accepted(quantity, ok, nok):
    assert validate_report_quantities(quantity, ok, nok) is None


@pytest.mark.parametrize(
    "quantity,ok,nok",
    [(100, 90, 1), (100, 90, 11), (0, 90, 10), (100, -1, 101), (-5, 0, 0), (10, 5, -1)],
)
def test_inconsistent_or_negative_quantities_rejected(quantity, ok, nok):
    error = validate_report_quantities(quantity, ok, nok)
    assert error
    assert "nie" in error  # komunikat po polsku


# ==================== panel maszyny ====================

def test_panel_inconsistent_quantities_not_saved():
    conn = _db()
    _add_plan(conn)
    resp = _panel_report(conn, "ZL-100", 100, 90, 1)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    assert "Ilości się nie zgadzają" in unquote_plus(resp.headers["location"])
    assert _reports(conn) == []


def test_panel_inconsistent_quantities_ajax_400():
    conn = _db()
    resp = _panel_report(conn, "ZL-100", 100, 90, 1, ajax=True)
    assert resp.status_code == 400
    assert json.loads(resp.body)["success"] is False
    assert _reports(conn) == []


def test_panel_consistent_report_with_plan_verified():
    conn = _db()
    plan_id = _add_plan(conn)
    resp = _panel_report(conn, "ZL-100", 100, 90, 10)
    assert resp.headers["location"].endswith("success=dodano")
    (report,) = _reports(conn)
    assert report["plan_id"] == plan_id
    assert report["plan_verified"] == 1


def test_panel_unknown_order_saved_as_unverified_with_warning():
    conn = _db()
    resp = _panel_report(conn, "TEST-AUDYT-2026-12-12", 100, 90, 10)
    assert resp.headers["location"].endswith("success=bez_planu")
    (report,) = _reports(conn)
    assert report["plan_id"] is None
    assert report["plan_verified"] == 0


def test_panel_completed_plan_order_is_unverified_not_blocked():
    # resolve dopasowuje tylko planned/in_progress — raport po zakończeniu
    # planu nadal ma się zapisać, ale oznaczony.
    conn = _db()
    _add_plan(conn, status="completed")
    resp = _panel_report(conn, "ZL-100", 10, 10, 0, ajax=True)
    assert json.loads(resp.body)["plan_verified"] is False
    assert _reports(conn)[0]["plan_verified"] == 0


def test_panel_empty_job_number_rejected():
    conn = _db()
    resp = _panel_report(conn, "   ", 10, 10, 0)
    assert "error=" in resp.headers["location"]
    assert _reports(conn) == []


# ==================== finalizacja zlecenia (submit-report) ====================

def _submit(conn, plan_id, quantity, ok, nok, job_number="ZL-100"):
    return maszyny.submit_report(
        "d6", plan_id, _request(), report_type="production",
        report_date="2026-12-29", shift="dzien", job_number=job_number,
        status="", notes="", problem_categories=[], problem_short_note="",
        ok_quantity=ok, nok_quantity=nok, quantity=quantity,
        roll_meters=0, roll_pieces=0,
        dimensions_match="", colors_match="", barcode_grade="",
        user=USER, conn=conn,
    )


def test_finalize_inconsistent_quantities_rejected_without_finalizing():
    conn = _db()
    plan_id = _add_plan(conn)
    resp = _submit(conn, plan_id, 100, 90, 1)
    assert resp.status_code == 303
    assert "Ilości się nie zgadzają" in unquote_plus(resp.headers["location"])
    assert _reports(conn) == []
    status = conn.execute(
        "SELECT status FROM production_plans WHERE id=?", (plan_id,)
    ).fetchone()[0]
    assert status == "in_progress"  # brak zapisu częściowego / finalizacji


def test_finalize_consistent_quantities_saved_verified():
    conn = _db()
    plan_id = _add_plan(conn)
    _submit(conn, plan_id, 100, 90, 10)
    (report,) = _reports(conn)
    assert report["plan_id"] == plan_id
    assert report["plan_verified"] == 1
    assert report["job_number"] == "ZL-100"


def test_finalize_job_number_taken_from_plan_not_post():
    conn = _db()
    plan_id = _add_plan(conn)
    _submit(conn, plan_id, 10, 10, 0, job_number="PODMIENIONY")
    assert _reports(conn)[0]["job_number"] == "ZL-100"


# ==================== kontrola zadruku z panelu ====================

def test_panel_print_control_unknown_order_unverified_and_negative_rejected():
    conn = _db()
    resp = maszyny.maszyna_dodaj_raport_zadruku(
        "d6", _request(), job_number="BRAK-PLANU-1", notes="",
        roll_meters=100.0, roll_pieces=50, dimensions_match="tak",
        colors_match="tak", barcode_grade="A", user=USER, conn=conn,
    )
    assert resp.headers["location"].endswith("success=bez_planu")
    row = dict(conn.execute("SELECT * FROM print_control_reports").fetchone())
    assert row["plan_id"] is None and row["plan_verified"] == 0

    resp = maszyny.maszyna_dodaj_raport_zadruku(
        "d6", _request(), job_number="BRAK-PLANU-1", notes="",
        roll_meters=-5.0, roll_pieces=50, dimensions_match="tak",
        colors_match="tak", barcode_grade="A", user=USER, conn=conn,
    )
    assert "error=ilosc" in resp.headers["location"]
    assert conn.execute("SELECT COUNT(*) FROM print_control_reports").fetchone()[0] == 1


# ==================== traceability ====================

def test_traceability_finds_unverified_report_by_job_number():
    conn = _db()
    _panel_report(conn, "TEST-AUDYT-2026-12-12", 100, 90, 10)
    context = traceability._build_traceability_context(
        conn.cursor(), "TEST-AUDYT-2026-12-12"
    )
    assert context["plans"] == []
    (report,) = context["unverified_reports"]
    assert report["job_number"] == "TEST-AUDYT-2026-12-12"
    assert report["plan_verified"] == 0


def test_traceability_case_insensitive_and_verified_not_duplicated():
    conn = _db()
    plan_id = _add_plan(conn)
    _panel_report(conn, "ZL-100", 10, 9, 1)
    _panel_report(conn, "zl-100", 5, 5, 0)  # inny zapis = brak dopasowania planu
    context = traceability._build_traceability_context(conn.cursor(), "ZL-100")
    assert [p["id"] for p in context["plans"]] == [plan_id]
    assert [r["job_number"] for r in context["reports"]] == ["ZL-100"]
    assert [r["job_number"] for r in context["unverified_reports"]] == ["zl-100"]


# ==================== migracje ====================

def test_migration_adds_plan_verified_sqlite_and_postgres():
    # main.py przy imporcie uruchamia init_db(), więc sprawdzamy źródło.
    for fname in ("main.py", "db_compat.py"):
        source = (ROOT / fname).read_text(encoding="utf-8")
        assert '("plan_verified", "INTEGER")' in source, fname
        assert "plan_verified INTEGER" in source, fname
        assert "CASE WHEN plan_id IS NULL THEN 0 ELSE 1 END" in source, fname
        assert "WHERE plan_verified IS NULL" in source, fname  # idempotentny backfill
