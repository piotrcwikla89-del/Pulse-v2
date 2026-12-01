import sqlite3

from services.planner.cleanup import clear_pdf_imports, clear_queued_plans, remove_files


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE production_plans (
            id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            color_job_id INTEGER,
            pdf_match_status TEXT NOT NULL DEFAULT 'missing'
        );
        CREATE TABLE production_reports (
            id INTEGER PRIMARY KEY,
            plan_id INTEGER
        );
        CREATE TABLE plan_drafts (id INTEGER PRIMARY KEY, status TEXT NOT NULL);
        CREATE TABLE plan_draft_items (
            id INTEGER PRIMARY KEY,
            draft_id INTEGER NOT NULL,
            color_job_id INTEGER
        );
        CREATE TABLE plan_publish_log (id INTEGER PRIMARY KEY, draft_id INTEGER);
        CREATE TABLE pdf_ingest_files (
            id INTEGER PRIMARY KEY,
            file_path TEXT,
            color_job_id INTEGER,
            file_blob BLOB
        );
        CREATE TABLE color_jobs (
            id INTEGER PRIMARY KEY,
            source_path TEXT,
            extraction_method TEXT,
            thumbnail_path TEXT
        );
        CREATE TABLE color_separations (
            id INTEGER PRIMARY KEY,
            color_job_id INTEGER NOT NULL
        );
        """
    )
    return conn


def test_clear_queued_plans_preserves_history_linked_and_active_plans():
    conn = _db()
    cur = conn.cursor()
    cur.executemany(
        "INSERT INTO production_plans (id, status) VALUES (?, ?)",
        [(1, "planned"), (2, "planned"), (3, "in_progress"), (4, "completed")],
    )
    cur.execute("INSERT INTO production_reports (plan_id) VALUES (2)")
    cur.executemany("INSERT INTO plan_drafts (id, status) VALUES (?, ?)", [(1, "open"), (2, "published")])
    cur.executemany(
        "INSERT INTO plan_draft_items (draft_id) VALUES (?)",
        [(1,), (2,)],
    )
    cur.execute("INSERT INTO plan_publish_log (draft_id) VALUES (1)")

    result = clear_queued_plans(cur)

    assert result == {
        "deleted_plans": 1,
        "retained_linked_plans": 1,
        "deleted_drafts": 1,
    }
    assert [row[0] for row in cur.execute("SELECT id FROM production_plans ORDER BY id")] == [2, 3, 4]
    assert [row[0] for row in cur.execute("SELECT id FROM plan_drafts ORDER BY id")] == [2]
    assert cur.execute("SELECT draft_id FROM plan_publish_log").fetchone()[0] is None
    assert cur.execute("SELECT COUNT(*) FROM plan_draft_items").fetchone()[0] == 1


def test_clear_pdf_imports_removes_pdf_data_and_preserves_excel_catalog(tmp_path):
    conn = _db()
    cur = conn.cursor()
    source = tmp_path / "source.pdf"
    source.write_bytes(b"pdf")
    thumbnail = tmp_path / "thumb.png"
    thumbnail.write_bytes(b"png")
    cur.executemany(
        "INSERT INTO production_plans (id, status, color_job_id, pdf_match_status) VALUES (?, ?, ?, ?)",
        [(1, "planned", 10, "matched"), (2, "completed", 11, "matched")],
    )
    cur.execute(
        "INSERT INTO pdf_ingest_files (file_path, color_job_id, file_blob) VALUES (?, ?, ?)",
        (str(source), 11, b"blob"),
    )
    cur.executemany(
        "INSERT INTO color_jobs (id, source_path, extraction_method, thumbnail_path) VALUES (?, ?, ?, ?)",
        [(10, str(source), "OCR", str(thumbnail)), (11, "excel-source.xlsx", "EXCEL", None)],
    )
    cur.executemany(
        "INSERT INTO color_separations (color_job_id) VALUES (?)",
        [(10,), (11,)],
    )

    result = clear_pdf_imports(cur)

    assert result["deleted_ingest_records"] == 1
    assert result["deleted_jobs"] == 1
    assert result["preserved_excel_jobs"] == 1
    assert result["source_paths"] == [str(source)]
    assert result["thumbnail_paths"] == [str(thumbnail)]
    assert tuple(
        cur.execute(
            "SELECT color_job_id, pdf_match_status FROM production_plans WHERE id=1"
        ).fetchone()
    ) == (None, "missing")
    assert cur.execute("SELECT color_job_id FROM production_plans WHERE id=2").fetchone()[0] == 11
    assert [row[0] for row in cur.execute("SELECT id FROM color_jobs")] == [11]

    source_result = remove_files(result["source_paths"], ".pdf")
    thumbnail_result = remove_files(result["thumbnail_paths"], ".png")
    assert source_result["removed"] == 1
    assert thumbnail_result["removed"] == 1
    assert not source.exists()
    assert not thumbnail.exists()
