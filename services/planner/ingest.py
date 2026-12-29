"""Skan folderu PDF i lokalna ekstrakcja do katalogu color_jobs."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from db_compat import is_postgres
from services.planner.fs_browse import normalize_folder_path
from services.planner.settings import get_planner_setting, set_planner_setting


@dataclass
class ScanSummary:
    scanned: int = 0
    new_pending: int = 0
    unchanged: int = 0
    missing_root: bool = False
    blocked_root: bool = False
    errors: int = 0
    processed: int = 0
    failed: int = 0

    def as_text(self) -> str:
        if self.blocked_root:
            from services.runtime_env import SCAN_BLOCKED_MESSAGE

            return SCAN_BLOCKED_MESSAGE
        if self.missing_root:
            return "Brak folderu PDF lub ścieżka niedostępna"
        return (
            f"skan={self.scanned}, nowe={self.new_pending}, bez zmian={self.unchanged}, "
            f"przetworzone={self.processed}, błędy={self.failed + self.errors}"
        )


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_stat(path: Path) -> tuple[float | None, int | None]:
    try:
        st = path.stat()
        return st.st_mtime, st.st_size
    except OSError:
        return None, None


def _commit(cur) -> None:
    """Zwalnia lock SQLite między plikami OCR — inaczej równoległe requesty dostają database is locked."""

    conn = getattr(cur, "connection", None)
    if conn is not None:
        conn.commit()


def requeue_weak_ingests(cur) -> int:
    """Ponawia PDF ze statusem error / 0 kolorów — tylko gdy jest plik lub blob w DB."""

    from services.planner.pdf_blobs import ensure_blob_columns, ingest_has_source

    ensure_blob_columns(cur)
    n = 0
    cur.execute(
        """
        SELECT i.id, i.file_path
        FROM pdf_ingest_files i
        LEFT JOIN color_jobs j ON j.id = i.color_job_id
        WHERE i.status='error'
           OR (
             i.status='done'
             AND (
               i.color_job_id IS NULL
               OR COALESCE(j.color_count, 0) = 0
               OR COALESCE(j.extraction_status, '') = 'error'
             )
           )
        """
    )
    for row in cur.fetchall():
        ingest_id = int(row["id"] if hasattr(row, "keys") else row[0])
        file_path = str(row["file_path"] if hasattr(row, "keys") else row[1])
        if not ingest_has_source(cur, ingest_id, file_path):
            cur.execute(
                """
                UPDATE pdf_ingest_files
                SET status='error', last_error=?, processed_at=?
                WHERE id=?
                """,
                (
                    "Brak PDF na dysku i w bazie (Render: web≠worker). Wgraj ponownie.",
                    _now_iso(),
                    ingest_id,
                ),
            )
            continue
        cur.execute(
            """
            UPDATE pdf_ingest_files
            SET status='pending', last_error=NULL, scanned_at=?
            WHERE id=?
            """,
            (_now_iso(), ingest_id),
        )
        n += 1
    return n


def scan_pdf_folder(
    cur,
    root: str | None = None,
    *,
    process: bool = True,
    limit: int = 50,
    requeue_weak: bool = True,
) -> ScanSummary:
    """Rejestruje PDF z folderu w pdf_ingest_files; opcjonalnie od razu przetwarza kolejkę."""

    summary = ScanSummary()
    folder = normalize_folder_path(root or get_planner_setting(cur, "planner_pdf_root") or "")
    # P4: w trybie serwerowym skan tylko wewnątrz katalogu bazowego
    # (PLANNER_PDF_ROOT / uploady) — także gdy ścieżka pochodzi ze
    # starszego ustawienia w bazie. Tryb lokalny: dowolny folder.
    from services.runtime_env import path_allowed_for_scan

    if folder and not path_allowed_for_scan(folder):
        summary.blocked_root = True
        set_planner_setting(cur, "planner_last_scan_at", _now_iso())
        set_planner_setting(cur, "planner_last_scan_summary", summary.as_text())
        return summary
    if not folder or not os.path.isdir(folder):
        summary.missing_root = True
        set_planner_setting(cur, "planner_last_scan_at", _now_iso())
        set_planner_setting(cur, "planner_last_scan_summary", summary.as_text())
        return summary

    if requeue_weak:
        summary.new_pending += requeue_weak_ingests(cur)

    root_path = Path(folder)
    store_blobs = is_postgres()
    from services.runtime_env import is_local_mode

    resolved_root = root_path.resolve()
    for path in sorted(root_path.rglob("*.pdf")):
        if not path.is_file():
            continue
        # P4: symlink wewnątrz bazy nie może wyprowadzić skanu poza nią
        # (tryb serwerowy; lokalnie zachowanie jak dotychczas).
        if not is_local_mode():
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved != resolved_root and resolved_root not in resolved.parents:
                continue
        summary.scanned += 1
        file_path = str(path.resolve())
        mtime, size = _safe_stat(path)
        cur.execute(
            "SELECT id, file_hash, file_mtime, status FROM pdf_ingest_files WHERE file_path=?",
            (file_path,),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                """
                INSERT INTO pdf_ingest_files
                    (file_path, file_name, file_mtime, file_size, status, scanned_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (file_path, path.name, mtime, size, _now_iso()),
            )
            # Blob w DB — OCR worker na Render nie widzi dysku web.
            if store_blobs:
                try:
                    from services.planner.pdf_blobs import store_ingest_blob

                    store_ingest_blob(cur, file_path=file_path, content=path.read_bytes())
                except Exception:  # noqa: BLE001
                    pass
            summary.new_pending += 1
            # Krótka transakcja na plik — mniej deadlocki z OCR workerem.
            _commit(cur)
            continue

        row_mtime = row["file_mtime"] if hasattr(row, "keys") else row[2]
        row_status = row["status"] if hasattr(row, "keys") else row[3]
        row_id = row["id"] if hasattr(row, "keys") else row[0]
        changed = row_mtime is None or mtime is None or abs(float(row_mtime) - float(mtime)) > 0.5
        if changed:
            cur.execute(
                """
                UPDATE pdf_ingest_files
                SET file_mtime=?, file_size=?, status='pending', scanned_at=?, last_error=NULL
                WHERE id=?
                """,
                (mtime, size, _now_iso(), row_id),
            )
            if store_blobs:
                try:
                    from services.planner.pdf_blobs import store_ingest_blob_by_id

                    store_ingest_blob_by_id(cur, int(row_id), path.read_bytes())
                except Exception:  # noqa: BLE001
                    pass
            summary.new_pending += 1
            _commit(cur)
        else:
            summary.unchanged += 1
            if row_status == "done":
                cur.execute(
                    "UPDATE pdf_ingest_files SET scanned_at=? WHERE id=?",
                    (_now_iso(), row_id),
                )

    # Commit rejestracji zanim wejdziemy w OCR.
    _commit(cur)

    if process:
        # Krótka partia na webie — kolejne: /admin/planner-process-batch.
        proc = process_ingest_queue(cur, limit=min(max(limit, 1), 4), max_seconds=40.0)
        summary.processed = proc["processed"]
        summary.failed = proc["failed"]
        from services.planner.job_link import link_production_plans

        link_report = link_production_plans(cur)
        thumbs = refresh_existing_thumbnails(cur, limit=min(max(limit, 8), 20), force=False)
        extra = (
            f" | powiązano planów={link_report.get('linked', 0)}"
            f" | thumbs+={thumbs.get('updated', 0)}"
            f" | pending={pending_ingest_count(cur)}"
        )
    else:
        from services.planner.job_link import link_production_plans

        link_report = link_production_plans(cur)
        extra = (
            f" | powiązano planów={link_report.get('linked', 0)}"
            f" | pending={pending_ingest_count(cur)}"
        )

    set_planner_setting(cur, "planner_last_scan_at", _now_iso())
    set_planner_setting(cur, "planner_last_scan_summary", summary.as_text() + extra)
    _commit(cur)
    return summary


def pending_ingest_count(cur) -> int:
    cur.execute("SELECT COUNT(*) AS n FROM pdf_ingest_files WHERE status='pending'")
    row = cur.fetchone()
    return int(row["n"] if hasattr(row, "keys") else row[0] or 0)


def ingest_status_counts(cur) -> dict[str, int]:
    cur.execute(
        """
        SELECT status, COUNT(*) AS n
        FROM pdf_ingest_files
        GROUP BY status
        """
    )
    out = {"pending": 0, "done": 0, "error": 0}
    for row in cur.fetchall():
        status = (row["status"] if hasattr(row, "keys") else row[0]) or ""
        n = int(row["n"] if hasattr(row, "keys") else row[1] or 0)
        out[str(status)] = n
    return out


def process_ingest_queue(
    cur,
    *,
    limit: int = 50,
    max_seconds: float | None = 50.0,
) -> dict[str, int]:
    """Przetwarza oczekujące pliki. ``max_seconds`` chroni przed 502 na Renderze."""

    import time

    cur.execute(
        """
        SELECT id, file_path, file_name FROM pdf_ingest_files
        WHERE status='pending'
        ORDER BY id
        LIMIT ?
        """,
        (limit,),
    )
    rows = cur.fetchall()
    processed = 0
    failed = 0
    stopped_early = False
    started = time.monotonic()
    errors_sample: list[str] = []
    for row in rows:
        if max_seconds is not None and (time.monotonic() - started) >= float(max_seconds):
            stopped_early = True
            break
        ingest_id = row["id"] if hasattr(row, "keys") else row[0]
        file_path = row["file_path"] if hasattr(row, "keys") else row[1]
        file_name = row["file_name"] if hasattr(row, "keys") else (row[2] if len(row) > 2 else None)
        try:
            from services.planner.pdf_blobs import materialize_pdf

            path = materialize_pdf(
                cur,
                ingest_id=int(ingest_id),
                file_path=str(file_path),
                file_name=str(file_name) if file_name else None,
            )
            job_id = _extract_and_store(cur, path, ingest_file_path=str(file_path))
            cur.execute(
                """
                UPDATE pdf_ingest_files
                SET status='done', color_job_id=?, processed_at=?, last_error=NULL
                WHERE id=?
                """,
                (job_id, _now_iso(), ingest_id),
            )
            processed += 1
        except Exception as exc:  # noqa: BLE001 — logujemy do wiersza ingestu
            err = str(exc)[:500]
            cur.execute(
                """
                UPDATE pdf_ingest_files
                SET status='error', last_error=?, processed_at=?
                WHERE id=?
                """,
                (err, _now_iso(), ingest_id),
            )
            failed += 1
            if len(errors_sample) < 5:
                errors_sample.append(err)
        # Po każdym PDF — commit, żeby panel/notification poll nie wisiał na locku.
        _commit(cur)
    return {
        "processed": processed,
        "failed": failed,
        "pending": pending_ingest_count(cur),
        "stopped_early": int(stopped_early),
        "errors_sample": errors_sample,
    }


def _extract_and_store(cur, path: Path, *, ingest_file_path: str | None = None) -> int:
    from pdf_extractor_core.services.hashing import file_sha256

    from services.planner.engine_factory import build_engine, default_process_options
    from services.planner.pdf_blobs import store_thumbnail_blob

    if not path.is_file():
        raise FileNotFoundError(f"Brak pliku: {path}")

    file_hash = file_sha256(path)
    cur.execute(
        "SELECT id, color_count FROM color_jobs WHERE source_hash=?",
        (file_hash,),
    )
    existing = cur.fetchone()
    if existing:
        existing_id = existing["id"] if hasattr(existing, "keys") else existing[0]
        existing_count = existing["color_count"] if hasattr(existing, "keys") else existing[1]
        if int(existing_count or 0) > 0:
            return int(existing_id)
        # Pusty wynik (np. wcześniejszy import bez OCR) — nadpisz.
        cur.execute("DELETE FROM color_separations WHERE color_job_id=?", (existing_id,))
        cur.execute("DELETE FROM color_jobs WHERE id=?", (existing_id,))

    engine = build_engine()
    result = engine.extract_separations(path, default_process_options(force=True))
    seps = list(result.separations or ())
    # Nazwa pliku (plate/SAP) ma pierwszeństwo — bardziej uniwersalne niż OCR treści.
    from pdf_extractor_core.services.filenames import filename_order_hint
    from services.planner.job_link import artwork_from_filename, infer_artwork_number

    file_hint, file_rev = filename_order_hint(path.name)
    order_number = result.order_number
    if file_hint and str(order_number or "").strip() == file_hint:
        order_number = None
    order_name = result.job_name or path.stem
    artwork = artwork_from_filename(path.name) or infer_artwork_number(
        order_number=str(order_number) if order_number else None,
        order_name=str(order_name) if order_name else None,
        filename=path.name,
        document_revision=result.document_revision or file_rev,
    )
    method = result.extraction_method.value if result.extraction_method else ""
    status_val = result.status.value if result.status else "ERROR"
    if status_val == "SUCCESS":
        status = "ok"
    elif status_val == "REVIEW":
        status = "partial"
    else:
        status = "error" if not seps else "partial"

    thumb = _maybe_thumbnail(path, file_hash)

    # source_path: oryginalna ścieżka z ingestu (web), nie tmp workera.
    stored_source = ingest_file_path or str(path)
    cur.execute(
        """
        INSERT INTO color_jobs
            (order_number, artwork_number, lub_number, order_name, source_path, source_hash,
             thumbnail_path, color_count, extraction_status, extraction_method, raw_meta, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(order_number) if order_number else None,
            artwork,
            None,
            str(order_name),
            stored_source,
            file_hash,
            thumb,
            len(seps),
            status,
            method,
            _result_meta_json(result),
            _now_iso(),
        ),
    )
    job_id = cur.lastrowid
    for idx, sep in enumerate(seps):
        station = None
        if sep.separation_number:
            try:
                station = int(str(sep.separation_number).strip())
            except ValueError:
                station = None
        cur.execute(
            """
            INSERT INTO color_separations
                (color_job_id, station_no, color_name, color_code, coverage, is_solid, is_raster, sort_order)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                station,
                str(sep.color_name),
                None,
                _as_float(sep.coverage),
                0,
                0,
                idx,
            ),
        )
    if thumb and job_id:
        try:
            from services.runtime_env import planner_thumbs_dir
            from services.planner.thumbnails import thumbnail_path_for

            png = thumbnail_path_for(file_hash, planner_thumbs_dir())
            store_thumbnail_blob(cur, job_id=int(job_id), png_path=png)
        except Exception:  # noqa: BLE001
            pass
    cur.execute(
        "UPDATE pdf_ingest_files SET file_hash=? WHERE file_path=?",
        (file_hash, stored_source),
    )
    return int(job_id)


def _as_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _result_meta_json(result) -> str:
    try:
        return json.dumps(result.to_dict(), ensure_ascii=False)[:8000]
    except Exception:  # noqa: BLE001
        return "{}"


def _maybe_thumbnail(path: Path, file_hash: str, *, force: bool = False) -> str | None:
    """Miniatura wyciętego wzoru (ew. z kolejnych stron) — bez wpływu na ekstrakcję farb."""

    from services.planner.thumbnails import render_artwork_thumbnail, thumbnail_path_for
    from services.runtime_env import planner_thumbs_dir

    out_dir = planner_thumbs_dir()
    out_path = thumbnail_path_for(file_hash, out_dir)
    return render_artwork_thumbnail(path, out_path, force=force)


def refresh_existing_thumbnails(cur, *, limit: int = 80, force: bool = True) -> dict[str, int]:
    """Przebudowuje miniatury dla istniejących color_jobs (bez ponownej ekstrakcji farb)."""

    cur.execute(
        """
        SELECT id, source_path, source_hash, thumbnail_path
        FROM color_jobs
        WHERE source_path IS NOT NULL AND source_path != ''
        ORDER BY id DESC
        LIMIT ?
        """,
        (int(limit),),
    )
    updated = 0
    skipped = 0
    failed = 0
    for row in cur.fetchall():
        job_id = row["id"] if hasattr(row, "keys") else row[0]
        source = row["source_path"] if hasattr(row, "keys") else row[1]
        file_hash = row["source_hash"] if hasattr(row, "keys") else row[2]
        path = Path(str(source))
        if not path.is_file():
            skipped += 1
            continue
        if not file_hash:
            try:
                from pdf_extractor_core.services.hashing import file_sha256

                file_hash = file_sha256(path)
            except Exception:  # noqa: BLE001
                failed += 1
                continue
        # Przebuduj, gdy brak miniatury, stara wersja w URL albo force.
        from services.planner.thumbnails import THUMB_VERSION

        old_thumb = ""
        try:
            old_thumb = str(row["thumbnail_path"] if hasattr(row, "keys") else row[3] or "")
        except Exception:  # noqa: BLE001
            old_thumb = ""
        needs_rebuild = force or (f"_{THUMB_VERSION}.png" not in old_thumb)
        url = _maybe_thumbnail(path, str(file_hash), force=needs_rebuild)
        if not url:
            failed += 1
            continue
        cur.execute(
            "UPDATE color_jobs SET thumbnail_path=?, updated_at=? WHERE id=?",
            (url, _now_iso(), int(job_id)),
        )
        try:
            from services.planner.pdf_blobs import store_thumbnail_blob
            from services.planner.thumbnails import thumbnail_path_for
            from services.runtime_env import planner_thumbs_dir

            store_thumbnail_blob(
                cur,
                job_id=int(job_id),
                png_path=thumbnail_path_for(str(file_hash), planner_thumbs_dir()),
            )
        except Exception:  # noqa: BLE001
            pass
        updated += 1
    _commit(cur)
    return {"updated": updated, "skipped": skipped, "failed": failed}
