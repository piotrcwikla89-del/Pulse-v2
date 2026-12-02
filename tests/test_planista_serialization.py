import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from routers.planista import _serialize_live_plan, _serialize_queues_enriched
from services.planner.pdf_resolve import resolve_plan_pdf


def test_live_plan_serializer_normalizes_postgres_date_for_json_response():
    plan = _serialize_live_plan(
        {
            "id": 1,
            "machine": "D6",
            "planned_date": date(2026, 12, 1),
        }
    )

    assert plan["planned_date"] == "2026-12-01"
    assert json.loads(json.dumps(plan))["planned_date"] == "2026-12-01"


def test_live_queue_pdf_preview_uses_artwork_and_materializes_ingest_blob(
    tmp_path: Path, monkeypatch
):
    import services.planner.pdf_blobs as pdf_blobs

    monkeypatch.setattr(pdf_blobs.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE color_jobs (
            id INTEGER PRIMARY KEY,
            order_number TEXT,
            artwork_number TEXT,
            order_name TEXT,
            source_path TEXT,
            source_hash TEXT,
            thumbnail_path TEXT,
            color_count INTEGER DEFAULT 0,
            raw_meta TEXT
        );
        CREATE TABLE color_separations (
            id INTEGER PRIMARY KEY,
            color_job_id INTEGER,
            station_no INTEGER,
            color_name TEXT,
            color_code TEXT,
            coverage REAL,
            sort_order INTEGER
        );
        CREATE TABLE pdf_ingest_files (
            id INTEGER PRIMARY KEY,
            file_path TEXT,
            file_name TEXT,
            color_job_id INTEGER,
            file_blob BLOB
        );
        """
    )
    missing_path = tmp_path / "web-cannot-see" / "ART-42.pdf"
    pdf_content = b"%PDF-1.4 stored in database"
    wrong_order_path = tmp_path / "wrong-artwork.pdf"
    wrong_order_path.write_bytes(b"%PDF-1.4 wrong artwork")
    cur.execute(
        """
        INSERT INTO color_jobs
            (id, order_number, artwork_number, source_path, color_count, raw_meta)
        VALUES (1, 'PDF-ORDER', 'ART-42', ?, 1, ?)
        """,
        (str(missing_path), '{"page_index": 1}'),
    )
    cur.execute(
        """
        INSERT INTO color_jobs
            (id, order_number, artwork_number, source_path, color_count)
        VALUES (2, 'ERP-ORDER', 'OTHER-ART', ?, 10)
        """,
        (str(wrong_order_path),),
    )
    cur.execute(
        """
        INSERT INTO pdf_ingest_files (id, file_path, file_name, color_job_id, file_blob)
        VALUES (7, ?, 'ART-42.pdf', 1, ?)
        """,
        (str(missing_path), pdf_content),
    )
    plan_row = {
        "id": 12,
        "machine": "D6",
        "order_number": "ERP-ORDER",
        "artwork_number": "ART-42",
        "status": "planned",
        "color_job_id": 2,
        "pdf_match_status": "missing",
    }
    queues = _serialize_queues_enriched(cur, {"D6": [plan_row]})
    plan = queues["D6"][0]

    assert plan["color_job_id"] == 1
    assert plan["pdf_available"] is True
    assert plan["pdf_url"] == "/maszyna/d6/job/12/pdf"
    assert plan["pdf_preview_url"] == "/maszyna/d6/job/12/pdf/page/2"
    assert plan["pdf_preview_page"] == 2
    assert plan["pdf_match_status"] == "matched"
    cur.execute("SELECT file_blob, file_name FROM pdf_ingest_files WHERE id=7")
    ingest = cur.fetchone()
    assert ingest["file_blob"] == pdf_content
    assert ingest["file_name"] == "ART-42.pdf"
    pdf = resolve_plan_pdf(cur, plan_row)
    assert pdf["color_job_id"] == 1
    assert Path(pdf["source_path"]).read_bytes() == pdf_content
    conn.close()
