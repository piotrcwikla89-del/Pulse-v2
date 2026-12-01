"""Safe cleanup operations for planner data."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from db_compat import is_postgres


def _value(row: Any, key: str, index: int):
    return row[key] if hasattr(row, "keys") else row[index]


def _tables_with_column(cur, column: str) -> list[str]:
    if is_postgres():
        cur.execute(
            """
            SELECT c.table_name
            FROM information_schema.columns c
            JOIN information_schema.tables t
              ON t.table_schema=c.table_schema AND t.table_name=c.table_name
            WHERE c.table_schema=current_schema()
              AND t.table_type='BASE TABLE'
              AND c.column_name=?
            """,
            (column,),
        )
        return [str(_value(row, "table_name", 0)) for row in cur.fetchall()]

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    tables = [str(_value(row, "name", 0)) for row in cur.fetchall()]
    matching = []
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        cur.execute(f"PRAGMA table_info({quoted})")
        if any(str(_value(row, "name", 1)) == column for row in cur.fetchall()):
            matching.append(table)
    return matching


def clear_queued_plans(cur) -> dict[str, int]:
    """Delete unstarted plans without deleting plans referenced by production history."""

    cur.execute("SELECT id FROM production_plans WHERE status='planned'")
    planned_ids = {int(_value(row, "id", 0)) for row in cur.fetchall()}
    linked_ids: set[int] = set()

    for table in _tables_with_column(cur, "plan_id"):
        if table == "production_plans" or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            continue
        quoted = '"' + table.replace('"', '""') + '"'
        cur.execute(
            f"""
            SELECT DISTINCT linked.plan_id
            FROM {quoted} linked
            JOIN production_plans plan ON plan.id=linked.plan_id
            WHERE plan.status='planned'
            """
        )
        linked_ids.update(int(_value(row, "plan_id", 0)) for row in cur.fetchall())

    deletable_ids = planned_ids - linked_ids
    for plan_id in deletable_ids:
        cur.execute(
            "DELETE FROM production_plans WHERE id=? AND status='planned'",
            (plan_id,),
        )
    deleted_plans = len(deletable_ids)

    cur.execute("SELECT id FROM plan_drafts WHERE status='open'")
    open_draft_ids = [int(_value(row, "id", 0)) for row in cur.fetchall()]
    if open_draft_ids:
        cur.execute(
            "DELETE FROM plan_draft_items WHERE draft_id IN "
            "(SELECT id FROM plan_drafts WHERE status='open')"
        )
        cur.execute(
            "UPDATE plan_publish_log SET draft_id=NULL "
            "WHERE draft_id IN (SELECT id FROM plan_drafts WHERE status='open')"
        )
        cur.execute("DELETE FROM plan_drafts WHERE status='open'")

    return {
        "deleted_plans": deleted_plans,
        "retained_linked_plans": len(planned_ids & linked_ids),
        "deleted_drafts": len(open_draft_ids),
    }


def clear_pdf_imports(cur) -> dict[str, Any]:
    """Delete PDF ingest data and PDF-created jobs, preserving independent Excel jobs."""

    cur.execute("SELECT file_path, color_job_id FROM pdf_ingest_files")
    ingest_rows = cur.fetchall()
    source_paths = [
        str(_value(row, "file_path", 0))
        for row in ingest_rows
        if _value(row, "file_path", 0)
    ]
    source_path_set = set(source_paths)
    linked_job_ids = {
        int(_value(row, "color_job_id", 1))
        for row in ingest_rows
        if _value(row, "color_job_id", 1) is not None
    }

    cur.execute("SELECT id, source_path, extraction_method, thumbnail_path FROM color_jobs")
    pdf_job_ids: list[int] = []
    thumbnail_paths: list[str] = []
    linked_shared_jobs: set[int] = set()
    for row in cur.fetchall():
        job_id = int(_value(row, "id", 0))
        source_path = _value(row, "source_path", 1)
        extraction_method = str(_value(row, "extraction_method", 2) or "").upper()
        if extraction_method == "EXCEL" and job_id in linked_job_ids:
            linked_shared_jobs.add(job_id)
        elif source_path in source_path_set:
            pdf_job_ids.append(job_id)
            thumbnail_path = _value(row, "thumbnail_path", 3)
            if thumbnail_path:
                thumbnail_paths.append(str(thumbnail_path))

    for job_id in pdf_job_ids:
        cur.execute(
            "UPDATE production_plans SET color_job_id=NULL, pdf_match_status='missing' "
            "WHERE color_job_id=?",
            (job_id,),
        )
        cur.execute("UPDATE plan_draft_items SET color_job_id=NULL WHERE color_job_id=?", (job_id,))
        cur.execute("DELETE FROM color_separations WHERE color_job_id=?", (job_id,))
        cur.execute("DELETE FROM color_jobs WHERE id=?", (job_id,))

    cur.execute("SELECT COUNT(*) AS n FROM pdf_ingest_files")
    ingest_count = int(_value(cur.fetchone(), "n", 0) or 0)
    cur.execute("DELETE FROM pdf_ingest_files")

    return {
        "deleted_ingest_records": ingest_count,
        "deleted_jobs": len(pdf_job_ids),
        "preserved_excel_jobs": len(linked_shared_jobs),
        "source_paths": list(dict.fromkeys(source_paths)),
        "thumbnail_paths": list(dict.fromkeys(thumbnail_paths)),
    }


def remove_files(paths: list[str], expected_suffix: str) -> dict[str, Any]:
    removed = 0
    missing = 0
    errors: list[str] = []
    seen: set[str] = set()
    for raw_path in paths:
        try:
            path = Path(raw_path)
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            if path.suffix.lower() != expected_suffix:
                errors.append(f"{path.name}: nieoczekiwany typ pliku")
                continue
            path.unlink()
            removed += 1
        except FileNotFoundError:
            missing += 1
        except (OSError, ValueError) as exc:
            errors.append(f"{Path(raw_path).name}: {exc}")
    return {"removed": removed, "missing": missing, "errors": errors}
