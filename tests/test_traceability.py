import importlib
import sys
import sqlite3
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

router = importlib.import_module("routers.traceability")


def test_can_view_traceability_for_admin_and_manager():
    assert router._can_view_traceability({"role": "admin"}) is True
    assert router._can_view_traceability({"role": "manager"}) is True
    assert router._can_view_traceability({"role": "drukarz"}) is False


def _setup_traceability_db(tmp_path):
    db_path = tmp_path / "traceability.sqlite"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE production_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT,
            order_number TEXT,
            artwork_number TEXT,
            lub_number TEXT,
            order_name TEXT,
            laminate TEXT,
            meters INTEGER,
            pieces INTEGER,
            planned_date DATE,
            status TEXT,
            assortment_prep_status TEXT,
            farby_prep_status TEXT,
            polimery_prep_status TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE production_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT,
            date DATE,
            shift TEXT,
            job_number TEXT,
            quantity INTEGER,
            ok_quantity INTEGER,
            nok_quantity INTEGER,
            notes TEXT,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            plan_id INTEGER
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE print_control_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT,
            date DATE,
            time TIME,
            job_number TEXT,
            status TEXT,
            notes TEXT,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            plan_id INTEGER,
            roll_meters REAL,
            roll_pieces INTEGER,
            dimensions_match TEXT,
            colors_match TEXT,
            barcode_grade TEXT,
            roll_no INTEGER
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE winding_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT,
            plan_id INTEGER,
            date DATE,
            shift TEXT,
            order_number TEXT,
            cut_meters REAL,
            ok_meters REAL,
            nok_meters REAL,
            notes TEXT,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            event_type TEXT,
            actor_user TEXT,
            machine TEXT,
            plan_id INTEGER,
            lub_number TEXT,
            payload TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE farby (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pantone TEXT,
            lub TEXT,
            polka TEXT,
            waga REAL,
            status TEXT,
            data_produkcji DATE
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE farba_lub_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            farba_id INTEGER,
            lub_number TEXT,
            plan_id INTEGER,
            assigned_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE polymers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lub TEXT NOT NULL,
            kolor TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'dostepna',
            lokalizacja TEXT,
            data_waznosci DATE,
            uwagi TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE production_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_type TEXT NOT NULL,
            description TEXT NOT NULL,
            machine TEXT,
            plan_id INTEGER,
            user TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    return conn, cur


def test_build_traceability_context_finds_plan_and_events(tmp_path):
    conn, cur = _setup_traceability_db(tmp_path)

    cur.execute(
        "INSERT INTO production_plans (machine, order_number, artwork_number, lub_number, order_name, status, assortment_prep_status, farby_prep_status, polimery_prep_status, meters, pieces) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("D1", "ZL-1001", "ART-77", "LUB-88", "Testowy nadruk", "in_progress", "ready", "ready", "ready", 500, 1000),
    )
    plan_id = cur.lastrowid
    cur.execute(
        "INSERT INTO production_reports (machine, date, shift, job_number, quantity, ok_quantity, nok_quantity, notes, created_by, plan_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("D1", "2026-07-19", "dzień", "JOB-001", 1000, 980, 20, "ok", "admin", plan_id),
    )
    cur.execute(
        "INSERT INTO print_control_reports (machine, date, time, job_number, status, notes, created_by, plan_id, roll_meters, roll_pieces, dimensions_match, colors_match, barcode_grade, roll_no) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("D1", "2026-07-19", "10:00", "JOB-001", "OK", "ok", "admin", plan_id, 120.0, 400, "tak", "tak", "A", 1),
    )
    cur.execute(
        "INSERT INTO winding_reports (machine, plan_id, date, shift, order_number, cut_meters, ok_meters, nok_meters, notes, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("W1", plan_id, "2026-07-19", "dzień", "ZL-1001", 500.0, 480.0, 20.0, "ok", "admin"),
    )
    cur.execute(
        "INSERT INTO events (event_type, actor_user, machine, plan_id, lub_number, payload) VALUES (?, ?, ?, ?, ?, ?)",
        ("JOB_STARTED", "admin", "D1", plan_id, "LUB-88", "Przygotowanie rozpoczęte"),
    )
    cur.execute(
        "INSERT INTO farby (pantone, lub, polka, waga, status, data_produkcji) VALUES (?, ?, ?, ?, ?, ?)",
        ("PANTONE 123", "LUB-88", "A1", 5.0, "dostepna", "2026-07-19"),
    )
    farba_id = cur.lastrowid
    cur.execute(
        "INSERT INTO farba_lub_assignments (farba_id, lub_number, plan_id, assigned_by) VALUES (?, ?, ?, ?)",
        (farba_id, "LUB-88", plan_id, "admin"),
    )
    cur.execute(
        "INSERT INTO polymers (lub, kolor, status, lokalizacja) VALUES (?, ?, ?, ?)",
        ("LUB-88", "Cyan", "dostepna", "R1"),
    )
    conn.commit()

    result = router._build_traceability_context(cur, "ZL-1001")

    assert result["plan"]["order_number"] == "ZL-1001"
    assert result["plan"]["lub_number"] == "LUB-88"
    assert result["materials"][0]["pantone"] == "PANTONE 123"
    assert result["polimery"][0]["kolor"] == "Cyan"
    assert result["events"][0]["event_type"] == "JOB_STARTED"
    assert result["plan"]["print_day"] == "2026-07-19"
    assert result["materials"][0]["data_produkcji_label"] == "2026-07-19"
    assert result["materials"][0]["age_days_on_print"] == 0
    assert result["materials"][0]["alert_on_print"] == "ok"

    by_art = router._build_traceability_context(cur, "ART-77")
    assert by_art["plans_count"] >= 1
    assert by_art["match_mode"] in ("artwork", "order", "mixed")

    by_lub = router._build_traceability_context(cur, "88")
    assert by_lub["plans_count"] >= 1
    assert by_lub["materials"][0]["pantone"] == "PANTONE 123"
    assert by_lub["polimery"][0]["kolor"] == "Cyan"

    by_lub_full = router._build_traceability_context(cur, "LUB-88")
    assert by_lub_full["plans_count"] >= 1


def test_empty_traceability_search_lists_only_20_most_recent_completed_jobs(tmp_path):
    conn, cur = _setup_traceability_db(tmp_path)
    for index in range(1, 37):
        cur.execute(
            "INSERT INTO production_plans (machine, order_number, artwork_number, order_name, status) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "D1",
                f"ZL-{index:04}",
                f"ART-{index}",
                f"Praca {index}",
                "planned" if index % 3 == 0 else "completed",
            ),
        )
    for index in range(37, 41):
        cur.execute(
            "INSERT INTO production_plans (machine, order_number, artwork_number, order_name, status) "
            "VALUES (?, ?, ?, ?, ?)",
            ("D1", f"ZL-{index:04}", f"ART-{index}", f"Praca {index}", "in_progress"),
        )
    conn.commit()

    result = router._build_traceability_context(cur, "")

    assert len(result["recent_plans"]) == 20
    assert [plan["order_number"] for plan in result["recent_plans"]] == [
        f"ZL-{index:04}"
        for index in range(36, 0, -1)
        if index % 3 != 0
    ][:20]
    assert result["plans"] == []


def test_lub_and_artwork_return_all_historical_jobs(tmp_path):
    conn, cur = _setup_traceability_db(tmp_path)

    rows = [
        ("D6", "ZL-1001", "ART-77", "LUB4475", "Run 1", "completed"),
        ("D8", "ZL-2002", "ART-77", "LUB4475", "Run 2", "completed"),
        ("D10", "ZL-3003", "ART-88", "LUB4475", "Run 3", "completed"),
        ("D6", "ZL-4004", "ART-77", "LUB9999", "Other art same? wait", "planned"),
    ]
    # Fix: ZL-4004 should be different LUB for artwork-only overlap
    rows[3] = ("D6", "ZL-4004", "ART-77", "LUB9999", "Same artwork other LUB", "planned")

    for machine, order, art, lub, name, status in rows:
        cur.execute(
            "INSERT INTO production_plans (machine, order_number, artwork_number, lub_number, order_name, status, assortment_prep_status, farby_prep_status, polimery_prep_status, meters, pieces) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (machine, order, art, lub, name, status, "ready", "ready", "ready", 100, 200),
        )
    cur.execute(
        "INSERT INTO farby (pantone, lub, polka, waga, status, data_produkcji) VALUES (?, ?, ?, ?, ?, ?)",
        ("Red", "LUB4475", "B2", 2.0, "dostepna", "2026-01-01"),
    )
    cur.execute(
        "INSERT INTO polymers (lub, kolor, status, lokalizacja) VALUES (?, ?, ?, ?)",
        ("4475", "Magenta", "dostepna", "P2"),
    )
    conn.commit()

    by_lub = router._build_traceability_context(cur, "4475")
    assert by_lub["match_mode"] == "lub"
    assert by_lub["plans_count"] == 3
    orders = {p["order_number"] for p in by_lub["plans"]}
    assert orders == {"ZL-1001", "ZL-2002", "ZL-3003"}
    assert by_lub["polimery"][0]["kolor"] == "Magenta"
    # Widok klasyfikacji LUB — bez auto-wyboru jednego dossier, gdy jest wiele zleceń
    assert by_lub["plan"] is None

    by_art = router._build_traceability_context(cur, "ART-77")
    assert by_art["match_mode"] == "artwork"
    assert by_art["plans_count"] == 3
    art_orders = {p["order_number"] for p in by_art["plans"]}
    assert art_orders == {"ZL-1001", "ZL-2002", "ZL-4004"}

    # Drill-down do konkretnego historycznego zlecenia
    plan_id = next(p["id"] for p in by_lub["plans"] if p["order_number"] == "ZL-2002")
    detail = router._build_traceability_context(cur, "4475", plan_id=plan_id)
    assert detail["plan"]["order_number"] == "ZL-2002"
    related_orders = {p["order_number"] for p in detail["related_by_lub"]}
    assert "ZL-1001" in related_orders
    assert "ZL-3003" in related_orders
    assert "ZL-2002" not in related_orders


def test_ink_age_on_print_day_and_pdf(tmp_path):
    conn, cur = _setup_traceability_db(tmp_path)
    cur.execute(
        "INSERT INTO production_plans (machine, order_number, artwork_number, lub_number, order_name, status, assortment_prep_status, farby_prep_status, polimery_prep_status, meters, pieces, planned_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("D6", "ZL-AGE", "ART-AGE", "LUB500", "Aged ink job", "completed", "ready", "ready", "ready", 100, 200, "2025-06-01"),
    )
    plan_id = cur.lastrowid
    cur.execute(
        "INSERT INTO print_control_reports (machine, date, time, job_number, status, notes, created_by, plan_id, roll_meters, roll_pieces, dimensions_match, colors_match, barcode_grade, roll_no) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("D6", "2025-06-15", "09:00", "ZL-AGE", "OK", "", "op", plan_id, 50.0, 100, "tak", "tak", "A", 1),
    )
    cur.execute(
        "INSERT INTO farby (pantone, lub, polka, waga, status, data_produkcji) VALUES (?, ?, ?, ?, ?, ?)",
        ("OldRed", "LUB500", "A1", 1.0, "dostepna", "2024-01-01"),
    )
    farba_id = cur.lastrowid
    cur.execute(
        "INSERT INTO farba_lub_assignments (farba_id, lub_number, plan_id, assigned_by) VALUES (?, ?, ?, ?)",
        (farba_id, "LUB500", plan_id, "op"),
    )
    conn.commit()

    ctx = router._build_traceability_context(cur, "ZL-AGE")
    assert ctx["plan"]["print_day"] == "2025-06-15"
    mat = ctx["materials"][0]
    assert mat["data_produkcji_label"] == "2024-01-01"
    assert mat["age_days_on_print"] == 531  # 2025-06-15 - 2024-01-01
    assert mat["alert_on_print"] == "przeterminowana"

    from services.traceability_pdf import render_traceability_pdf

    pdf = render_traceability_pdf(ctx, generated_by="tester")
    assert pdf[:4] == b"%PDF"
