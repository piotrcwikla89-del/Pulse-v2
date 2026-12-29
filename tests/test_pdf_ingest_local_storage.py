import sqlite3
from pathlib import Path

from services.planner import ingest


def test_local_folder_scan_does_not_duplicate_pdf_into_database(tmp_path: Path, monkeypatch):
    pdf_path = tmp_path / "job.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 test")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    cur.execute(
        """
        CREATE TABLE pdf_ingest_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT NOT NULL UNIQUE,
            file_name TEXT NOT NULL,
            file_hash TEXT,
            file_mtime REAL,
            file_size INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',
            file_blob BLOB,
            scanned_at TIMESTAMP
        )
        """
    )
    # P4: skan dowolnego folderu na dysku to tryb lokalny offline;
    # w trybie serwerowym obowiązuje katalog bazowy PLANNER_PDF_ROOT.
    monkeypatch.setenv("PULSE_LOCAL_MODE", "1")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(ingest, "is_postgres", lambda: False)
    monkeypatch.setattr(
        "services.planner.job_link.link_production_plans",
        lambda cur: {"linked": 0},
    )

    summary = ingest.scan_pdf_folder(
        cur,
        str(tmp_path),
        process=False,
        requeue_weak=False,
    )

    cur.execute("SELECT file_blob FROM pdf_ingest_files WHERE file_path=?", (str(pdf_path.resolve()),))
    assert cur.fetchone()["file_blob"] is None
    assert summary.new_pending == 1
    conn.close()
