"""Testy importu planu produkcyjnego ERP."""

from __future__ import annotations

import sqlite3
import sys
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook

from services.planner.plan_excel import (
    import_production_plan_bytes,
    is_production_plan_headers,
    map_workstation,
)
from services.planner.lub_import import ensure_lub_schema


def test_map_workstation():
    assert map_workstation("16-D006") == "D6"
    assert map_workstation("16-D008") == "D8"
    assert map_workstation("16-D010") == "D10"
    assert map_workstation("16-P001") == "P1"
    assert map_workstation("16-P002") == "P2"
    assert map_workstation("") is None


def test_is_production_plan_headers():
    assert is_production_plan_headers(
        ["Stanowisko robocze", "Zlecenie", "Artwork Number", "Opis materiału"]
    )
    assert not is_production_plan_headers(["Order Number", "Color Name"])


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE color_jobs (
            id INTEGER PRIMARY KEY,
            order_number TEXT,
            artwork_number TEXT,
            lub_number TEXT,
            order_name TEXT,
            source_path TEXT,
            color_count INTEGER DEFAULT 0
        );
        CREATE TABLE production_plans (
            id INTEGER PRIMARY KEY,
            machine TEXT NOT NULL,
            order_number TEXT NOT NULL,
            artwork_number TEXT,
            lub_number TEXT,
            order_name TEXT,
            laminate TEXT,
            meters INTEGER,
            pieces INTEGER,
            planned_date DATE,
            status TEXT DEFAULT 'planned',
            assortment_prep_status TEXT DEFAULT 'pending',
            farby_prep_status TEXT DEFAULT 'pending',
            polimery_prep_status TEXT DEFAULT 'pending',
            color_job_id INTEGER,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE system_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    cur.execute(
        "INSERT INTO color_jobs (id, order_number, artwork_number, order_name, color_count) "
        "VALUES (1, '1570599', '1570599', 'CONTINENTE', 6)"
    )
    ensure_lub_schema(cur)
    return conn


def _xlsx():
    wb = Workbook()
    ws = wb.active
    ws.append(
        [
            "Stanowisko robocze",
            "Setup Start date",
            "Setup Start time",
            "Zlecenie",
            "Materiał",
            "Status materiału",
            "Opis materiału",
            "Parent",
            "Numer Wzorca",
            "Artwork Number",
            "Foil",
            "Print_360",
            "Web",
            "Web Stock",
            "Production order qty",
            "Remain to Produce",
            "Lenght",
            "Slit Width",
            "No of Impressions",
            "Raw Web Used",
            "Liczba kolorow",
            "Diametre Web",
            "WBPR order qty UN",
            "Priority text",
            "Typ",
            "Earliest MAD",
            "Nazwa 1",
            "Opis materiału",
            "Dział Sprz.",
        ]
    )
    ws.append(
        [
            "16-D006",
            None,
            None,
            1004481816,
            1570829,
            "X2",
            1570599,
            1570598,
            "LUB4250",
            "CONTINENTE",
            None,
            None,
            1102139,
            242782,
            34468,
            34468,
            157.16,
            113,
            3,
            11489,
            6,
            None,
            None,
            "HIGH",
            None,
            None,
            "CONTINENTE",
            "WDI CONTINENTE ANTICARIE",
            None,
        ]
    )
    ws.append(
        [
            "16-D010",
            None,
            None,
            1004489999,
            1500001,
            "X2",
            9999999,
            None,
            None,
            "NO PDF JOB",
            None,
            None,
            None,
            None,
            100,
            100,
            50,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "NO PDF JOB",
            None,
        ]
    )
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_production_plan_links_and_stores_meta():
    conn = _db()
    cur = conn.cursor()
    report = import_production_plan_bytes(cur, _xlsx(), filename="plan.xlsx", imported_by="tester")
    assert not report.errors
    assert report.created == 2
    assert report.linked_pdf == 1
    assert report.unlinked_pdf == 1
    assert report.by_machine.get("D6") == 1
    assert report.by_machine.get("D10") == 1
    row = cur.execute(
        "SELECT * FROM production_plans WHERE order_number='1004481816'"
    ).fetchone()
    assert row["machine"] == "D6"
    assert str(row["artwork_number"]) == "1570599"
    assert str(row["lub_number"]) == "LUB4250"
    assert int(row["color_job_id"]) == 1
    assert row["import_meta"] and '"fields"' in row["import_meta"]
    assert "Stanowisko robocze" not in __import__("json").loads(row["import_meta"])["fields"][0]["label"]
    meta = __import__("json").loads(row["import_meta"])
    labels = [f["label"] for f in meta["fields"]]
    assert "Setup Start date" in labels
    assert "Artwork Number" in labels
    assert "Opis materiału (2)" in labels
    assert str(row["material_number"]) == "1570829"
    assert str(row["priority_text"]) == "HIGH"
    assert str(row["customer_name"] or "") == "CONTINENTE"
    batch = cur.execute("SELECT * FROM plan_import_batches").fetchone()
    assert batch is not None
    conn.close()


def test_import_planytest_file_all_columns():
    sample = Path("/home/ubuntu/.cursor/projects/agent-repos-tmp-3c690c477a0f5b2f/uploads/planytest_0a95.xlsx")
    if not sample.is_file():
        return
    conn = _db()
    cur = conn.cursor()
    report = import_production_plan_bytes(
        cur, sample.read_bytes(), filename="planytest.xlsx", imported_by="tester", replace_planned=True
    )
    assert report.created >= 100
    assert report.column_count >= 27  # all except workstation
    row = cur.execute(
        "SELECT import_meta, machine FROM production_plans WHERE machine='D6' LIMIT 1"
    ).fetchone()
    assert row is not None
    meta = __import__("json").loads(row["import_meta"])
    assert len(meta["fields"]) >= 27
    assert all(f["label"].lower() != "stanowisko robocze" for f in meta["fields"])
    conn.close()


def _single_plan_xlsx(
    machine: str,
    order_number: int,
    artwork: int,
    lub_number: str | None = "LUB4250",
) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(["Stanowisko robocze", "Zlecenie", "Artwork Number", "Numer Wzorca"])
    ws.append([machine, order_number, artwork, lub_number])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_full_plan_import_uses_order_d_artwork_g_and_name_j_and_links_by_artwork():
    conn = _db()
    cur = conn.cursor()
    wb = Workbook()
    ws = wb.active
    headers = [
        "Stanowisko robocze",
        "B",
        "C",
        "Zlecenie",
        "Materiał",
        "F",
        "Artwork Number",
        "H",
        "I",
        "Nazwa",
    ]
    ws.append(headers)
    ws.append(["16-D006", None, None, 1004481816, 1570829, None, 1570599, None, None, "CONTINENTE"])

    buf = BytesIO()
    wb.save(buf)
    report = import_production_plan_bytes(cur, buf.getvalue(), filename="plan.xlsx")

    row = cur.execute(
        "SELECT order_number, artwork_number, order_name, material_number, color_job_id "
        "FROM production_plans WHERE order_number='1004481816'"
    ).fetchone()
    assert report.created == 1
    assert report.linked_pdf == 1
    assert row["order_number"] == "1004481816"
    assert str(row["artwork_number"]) == "1570599"
    assert row["order_name"] == "CONTINENTE"
    assert row["material_number"] == "1570829"
    assert row["color_job_id"] == 1
    conn.close()


def test_reimport_moves_existing_order_and_keeps_omitted_rows_active():
    conn = _db()
    cur = conn.cursor()
    import_production_plan_bytes(cur, _xlsx(), filename="first.xlsx")
    cur.execute(
        "UPDATE production_plans SET machine='D8', sort_order=17 WHERE order_number='1004481816'"
    )

    report = import_production_plan_bytes(
        cur,
        _single_plan_xlsx("16-D006", 1004481816, 1570599),
        filename="second.xlsx",
    )

    moved = cur.execute(
        "SELECT machine, sort_order, status FROM production_plans WHERE order_number='1004481816'"
    ).fetchone()
    omitted = cur.execute(
        "SELECT status FROM production_plans WHERE order_number='1004489999'"
    ).fetchone()
    assert (moved["machine"], moved["sort_order"], moved["status"]) == ("D6", 0, "planned")
    assert omitted["status"] == "planned"
    assert report.updated == 1
    assert report.inactivated == 0
    conn.close()


def test_reimport_same_machine_preserves_manual_queue_order():
    conn = _db()
    cur = conn.cursor()
    import_production_plan_bytes(cur, _xlsx(), filename="first.xlsx")
    cur.execute(
        "UPDATE production_plans SET sort_order=17 WHERE order_number='1004481816'"
    )

    report = import_production_plan_bytes(
        cur,
        _single_plan_xlsx("16-D006", 1004481816, 1570599),
        filename="second.xlsx",
    )
    row = cur.execute(
        "SELECT machine, sort_order FROM production_plans WHERE order_number='1004481816'"
    ).fetchone()
    assert row["machine"] == "D6"
    assert row["sort_order"] == 17
    assert report.updated == 1
    conn.close()


def test_import_is_idempotent_for_one_hundred_orders():
    conn = _db()
    cur = conn.cursor()
    wb = Workbook()
    ws = wb.active
    ws.append(["Stanowisko robocze", "Zlecenie", "Artwork Number"])
    for index in range(100):
        ws.append(["16-D006", 2000000 + index, 3000000 + index])
    buf = BytesIO()
    wb.save(buf)
    content = buf.getvalue()

    first = import_production_plan_bytes(cur, content, filename="100.xlsx")
    cur.execute(
        "UPDATE production_plans SET sort_order=77 WHERE order_number='2000000'"
    )
    second = import_production_plan_bytes(cur, content, filename="100.xlsx")

    assert first.created == 100
    assert second.created == 0
    assert second.updated == 100
    assert cur.execute("SELECT COUNT(*) FROM production_plans").fetchone()[0] == 100
    preserved = cur.execute(
        "SELECT sort_order FROM production_plans WHERE order_number='2000000'"
    ).fetchone()
    assert preserved["sort_order"] == 77
    conn.close()


def test_duplicate_order_numbers_are_skipped_and_database_index_rejects_duplicate():
    conn = _db()
    wb = Workbook()
    ws = wb.active
    ws.append(["Stanowisko robocze", "Zlecenie", "Artwork Number"])
    ws.append(["16-D006", "1004481816", "1570599"])
    ws.append(["16-D008", "1004481816", "1570600"])
    buf = BytesIO()
    wb.save(buf)

    cur = conn.cursor()
    report = import_production_plan_bytes(cur, buf.getvalue(), filename="duplicate.xlsx")
    assert report.created == 1
    assert report.duplicates == 1
    assert report.skipped == 1
    try:
        cur.execute(
            "INSERT INTO production_plans (machine, order_number) VALUES ('D8', '1004481816')"
        )
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("Database index should reject duplicate order numbers")
    conn.close()


def test_in_progress_machine_is_locked_but_excel_data_is_updated():
    conn = _db()
    cur = conn.cursor()
    import_production_plan_bytes(
        cur, _single_plan_xlsx("16-D008", 1004481816, 1570599), filename="first.xlsx"
    )
    cur.execute(
        "UPDATE production_plans SET status='in_progress', farby_prep_status='ready' "
        "WHERE order_number='1004481816'"
    )
    report = import_production_plan_bytes(
        cur, _single_plan_xlsx("16-D006", 1004481816, 1570600), filename="second.xlsx"
    )

    row = cur.execute(
        "SELECT machine, status, artwork_number, farby_prep_status "
        "FROM production_plans WHERE order_number='1004481816'"
    ).fetchone()
    assert row["machine"] == "D8"
    assert row["status"] == "in_progress"
    assert str(row["artwork_number"]) == "1570600"
    assert row["farby_prep_status"] == "ready"
    assert report.machine_conflicts == 1
    assert report.updated == 1
    conn.close()


def test_completed_order_is_preserved_and_not_recreated():
    conn = _db()
    cur = conn.cursor()
    import_production_plan_bytes(
        cur, _single_plan_xlsx("16-D008", 1004481816, 1570599), filename="first.xlsx"
    )
    cur.execute(
        "UPDATE production_plans SET status='completed' WHERE order_number='1004481816'"
    )
    report = import_production_plan_bytes(
        cur, _single_plan_xlsx("16-D006", 1004481816, 1570600), filename="second.xlsx"
    )
    row = cur.execute(
        "SELECT machine, status, artwork_number FROM production_plans "
        "WHERE order_number='1004481816'"
    ).fetchone()
    assert row["machine"] == "D8"
    assert row["status"] == "completed"
    assert str(row["artwork_number"]) == "1570599"
    assert report.completed_skipped == 1
    assert cur.execute("SELECT COUNT(*) FROM production_plans").fetchone()[0] == 1
    conn.close()


def test_plan_import_links_lub_by_artwork_from_imported_map():
    conn = _db()
    cur = conn.cursor()
    ensure_lub_schema(cur)
    cur.execute(
        """
        INSERT INTO lub_artwork_map (lub_number, artwork_number, artwork_key)
        VALUES ('LUB777', '1570599', '1570599')
        """
    )

    import_production_plan_bytes(
        cur,
        _single_plan_xlsx("16-D006", 1004481816, 1570599, None),
        filename="plan.xlsx",
    )
    row = cur.execute(
        "SELECT lub_number FROM production_plans WHERE order_number='1004481816'"
    ).fetchone()
    assert row["lub_number"] == "LUB777"
    conn.close()
