"""Zadania w tle: zatwierdzenie importu receptur i przeliczenie kandydatów magazynu."""

from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta
from typing import Any

from db_compat import get_db, is_postgres
from services.recipes.dbutil import row_dict, row_get
from services.recipes.importer import commit_batch
from services.recipes.matching import rebuild_candidates
from services.recipes.schema import ensure_recipe_tables
from time_utils import local_datetime_str

_LOCK = threading.Lock()
_STARTED: set[int] = set()
_STALE_AFTER = timedelta(minutes=10)


def _now() -> str:
    return local_datetime_str()


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value).replace("T", " ").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:26], fmt)
        except ValueError:
            continue
    return None


def job_to_dict(row: Any) -> dict[str, Any]:
    item = row_dict(row)
    item["pct"] = int(item.get("pct") or 0)
    item["current_n"] = int(item.get("current_n") or 0)
    item["total_n"] = int(item.get("total_n") or 0)
    for key in ("created_at", "updated_at", "finished_at"):
        if item.get(key) is not None:
            item[key] = str(item[key])
    return item


def get_job(cur, job_id: int) -> dict[str, Any] | None:
    ensure_recipe_tables(cur)
    cur.execute("SELECT * FROM recipe_jobs WHERE id=?", (job_id,))
    row = cur.fetchone()
    return None if row is None else job_to_dict(row)


def active_job(cur, *, batch_id: int | None = None) -> dict[str, Any] | None:
    ensure_recipe_tables(cur)
    if batch_id is None:
        cur.execute(
            """
            SELECT * FROM recipe_jobs
            WHERE status IN ('queued', 'running')
            ORDER BY id DESC LIMIT 1
            """
        )
    else:
        cur.execute(
            """
            SELECT * FROM recipe_jobs
            WHERE batch_id=? AND status IN ('queued', 'running')
            ORDER BY id DESC LIMIT 1
            """,
            (batch_id,),
        )
    row = cur.fetchone()
    return None if row is None else job_to_dict(row)


def latest_job_for_batch(cur, batch_id: int) -> dict[str, Any] | None:
    ensure_recipe_tables(cur)
    cur.execute(
        "SELECT * FROM recipe_jobs WHERE batch_id=? ORDER BY id DESC LIMIT 1",
        (batch_id,),
    )
    row = cur.fetchone()
    return None if row is None else job_to_dict(row)


def _pid_alive(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    try:
        os.kill(value, 0)
        return True
    except OSError:
        return False
    except Exception:  # noqa: BLE001
        return False


def recover_stale_jobs(cur) -> None:
    """Oznacza zawieszone zadania po restarcie. Świeży heartbeat zostaje bez zmian."""

    ensure_recipe_tables(cur)
    cur.execute(
        "SELECT id, batch_id, kind, status, updated_at, worker_pid FROM recipe_jobs WHERE status IN ('queued', 'running')"
    )
    now = datetime.now()
    for row in cur.fetchall():
        status = row_get(row, "status")
        pid = row_get(row, "worker_pid")
        updated = _parse_dt(row_get(row, "updated_at"))
        heartbeat_ok = updated is None or now - updated < _STALE_AFTER
        if status == "queued" and heartbeat_ok:
            continue
        if status == "running" and heartbeat_ok and pid is not None and _pid_alive(pid):
            continue
        job_id = row_get(row, "id")
        cur.execute(
            """
            UPDATE recipe_jobs
            SET status='error', error=?, finished_at=?, updated_at=?
            WHERE id=? AND status IN ('queued', 'running')
            """,
            ("Zadanie przerwane. Uruchom je ponownie.", _now(), _now(), job_id),
        )
        batch_id = row_get(row, "batch_id")
        if batch_id and row_get(row, "kind") == "commit_import":
            cur.execute(
                "UPDATE recipe_import_batches SET status='preview' WHERE id=? AND status='committing'",
                (batch_id,),
            )


def enqueue_commit(cur, batch_id: int, *, actor: str) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    recover_stale_jobs(cur)
    existing = active_job(cur, batch_id=batch_id)
    if existing:
        return existing
    cur.execute("SELECT id, status FROM recipe_import_batches WHERE id=?", (batch_id,))
    batch = cur.fetchone()
    if not batch:
        raise ValueError("Nie znaleziono importu")
    status = row_get(batch, "status")
    if status == "committed":
        raise ValueError("Ten import jest już zatwierdzony")
    if status not in ("preview", "committing"):
        raise ValueError("Ten import nie oczekuje na zatwierdzenie")
    cur.execute(
        "UPDATE recipe_import_batches SET status='committing' WHERE id=?",
        (batch_id,),
    )
    cur.execute(
        """
        INSERT INTO recipe_jobs (kind, batch_id, status, stage, detail, pct, actor, created_at, updated_at)
        VALUES ('commit_import', ?, 'queued', 'kolejka', 'Oczekiwanie na start', 0, ?, ?, ?)
        """,
        (batch_id, actor, _now(), _now()),
    )
    job_id = int(cur.lastrowid)
    return get_job(cur, job_id) or {"id": job_id, "status": "queued"}


def enqueue_rebuild(cur, *, actor: str) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    recover_stale_jobs(cur)
    existing = active_job(cur)
    if existing and existing.get("kind") == "rebuild_candidates":
        return existing
    if existing and existing.get("kind") == "commit_import":
        return existing
    cur.execute(
        """
        INSERT INTO recipe_jobs (kind, batch_id, status, stage, detail, pct, actor, created_at, updated_at)
        VALUES ('rebuild_candidates', NULL, 'queued', 'kolejka', 'Oczekiwanie na start', 0, ?, ?, ?)
        """,
        (actor, _now(), _now()),
    )
    job_id = int(cur.lastrowid)
    return get_job(cur, job_id) or {"id": job_id, "status": "queued"}


def start_job_thread(job_id: int) -> None:
    with _LOCK:
        if job_id in _STARTED:
            return
        _STARTED.add(job_id)
    thread = threading.Thread(target=_run_job_safe, args=(job_id,), daemon=True, name=f"recipe-job-{job_id}")
    thread.start()


def kick_pending_jobs(cur) -> None:
    recover_stale_jobs(cur)
    cur.execute("SELECT id FROM recipe_jobs WHERE status='queued' ORDER BY id")
    for row in cur.fetchall():
        start_job_thread(int(row_get(row, "id")))


def _update_progress(job_id: int, stage: str, detail: str, current: int, total: int, *, pct_from: int, pct_to: int) -> None:
    total = max(int(total or 0), 1)
    current = max(0, min(int(current or 0), total))
    span = max(pct_to - pct_from, 0)
    pct = pct_from + int(span * current / total)
    conn = get_db()
    try:
        if not is_postgres():
            conn.execute("PRAGMA busy_timeout=150")
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE recipe_jobs
            SET status='running', stage=?, detail=?, current_n=?, total_n=?, pct=?, updated_at=?
            WHERE id=?
            """,
            (stage, detail, current, total, pct, _now(), job_id),
        )
        conn.commit()
    except Exception:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        conn.close()


def _finish_job(job_id: int, *, status: str, error: str | None = None) -> None:
    conn = get_db()
    try:
        if not is_postgres():
            conn.execute("PRAGMA busy_timeout=2000")
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE recipe_jobs
            SET status=?, error=?, pct=CASE WHEN ?='done' THEN 100 ELSE pct END,
                stage=CASE WHEN ?='done' THEN 'gotowe' ELSE stage END,
                detail=CASE WHEN ?='done' THEN 'Zakończono' ELSE detail END,
                finished_at=?, updated_at=?
            WHERE id=?
            """,
            (status, error, status, status, status, _now(), _now(), job_id),
        )
        conn.commit()
    finally:
        conn.close()


def _run_job_safe(job_id: int) -> None:
    try:
        run_job(job_id)
    finally:
        with _LOCK:
            _STARTED.discard(job_id)


def run_job(job_id: int) -> None:
    conn = get_db()
    cur = conn.cursor()
    try:
        ensure_recipe_tables(cur)
        cur.execute(
            "UPDATE recipe_jobs SET status='running', stage=?, detail=?, worker_pid=?, updated_at=? WHERE id=? AND status='queued'",
            ("start", "Uruchamianie", os.getpid(), _now(), job_id),
        )
        claimed = int(cur.rowcount or 0)
        conn.commit()
        if claimed == 0:
            return
        job = get_job(cur, job_id)
        if not job:
            return
        kind = job.get("kind")
        actor = job.get("actor") or "system"
        if kind == "commit_import":
            batch_id = int(job["batch_id"])

            def progress(stage, detail, current, total):
                _update_progress(job_id, stage, detail, current, total, pct_from=1, pct_to=82)

            commit_batch(cur, batch_id, actor=actor, progress=progress)
            conn.commit()
            _update_progress(job_id, "magazyn", "Start dopasowania do magazynu", 0, 1, pct_from=83, pct_to=83)

            def match_progress(stage, detail, current, total):
                _update_progress(job_id, stage, detail, current, total, pct_from=83, pct_to=99)

            rebuild_candidates(cur, progress=match_progress)
            conn.commit()
        elif kind == "rebuild_candidates":

            def match_progress(stage, detail, current, total):
                _update_progress(job_id, stage, detail, current, total, pct_from=1, pct_to=99)

            rebuild_candidates(cur, progress=match_progress)
            conn.commit()
        else:
            raise ValueError(f"Nieznany typ zadania: {kind}")
        _finish_job(job_id, status="done")
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            job = get_job(cur, job_id)
            if job and job.get("kind") == "commit_import" and job.get("batch_id"):
                cur.execute(
                    "SELECT status FROM recipe_import_batches WHERE id=?",
                    (job["batch_id"],),
                )
                batch = cur.fetchone()
                if batch and row_get(batch, "status") == "committing":
                    cur.execute(
                        "UPDATE recipe_import_batches SET status='preview' WHERE id=?",
                        (job["batch_id"],),
                    )
                    conn.commit()
        except Exception:  # noqa: BLE001
            pass
        _finish_job(job_id, status="error", error=str(exc)[:500])
    finally:
        conn.close()
