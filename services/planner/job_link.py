"""Wiązanie planów / Excel z katalogiem PDF (order_number + artwork)."""

from __future__ import annotations

import re
from typing import Any

from db_compat import is_postgres

_DIGITS = re.compile(r"\d{5,}")
_ARTWORK_TOKEN = re.compile(r"(?:PS|ART|AW)?\d{6,}", re.IGNORECASE)


def _row_get(row, key, index=None, default=None):
    if row is None:
        return default
    if hasattr(row, "keys"):
        try:
            return row[key]
        except (KeyError, IndexError):
            return default
    if index is not None:
        try:
            return row[index]
        except (IndexError, TypeError):
            return default
    return default


def normalize_key(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", "", str(value).strip().upper())


def artwork_from_filename(filename: str | None) -> str | None:
    """Numer artworku z nazwy PDF zaimportowanego do planisty."""

    if not filename:
        return None
    from pdf_extractor_core.services.filenames import filename_order_hint

    artwork, _revision = filename_order_hint(filename)
    return artwork


def keys_from_text(*parts: str | None) -> list[str]:
    """Kandydaci do wiązania: pełne numery + tokeny artwork z nazwy/ścieżki."""

    seen: set[str] = set()
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        text = str(part)
        for token in _DIGITS.findall(text):
            key = normalize_key(token)
            if key and key not in seen:
                seen.add(key)
                out.append(key)
        for token in _ARTWORK_TOKEN.findall(text):
            key = normalize_key(token)
            if key and key not in seen:
                seen.add(key)
                out.append(key)
    return out


def infer_artwork_number(
    *,
    order_number: str | None,
    order_name: str | None,
    filename: str | None = None,
    document_revision: str | None = None,
) -> str | None:
    """Artwork ≠ numer zlecenia: bierze rewizję pliku albo drugi numer z nazwy."""

    if document_revision:
        return str(document_revision).strip() or None
    order_key = normalize_key(order_number)
    candidates: list[str] = []
    for raw in keys_from_text(order_name, filename):
        if raw == order_key:
            continue
        candidates.append(raw)
    if not candidates:
        return None
    # Preferuj dłuższe kody produktowe / PS…
    candidates.sort(key=lambda x: (0 if x.startswith("PS") else 1, -len(x), x))
    return candidates[0]


def find_color_job_id(
    cur,
    *,
    order_number: str | None = None,
    artwork_number: str | None = None,
    extra_keys: list[str] | None = None,
) -> int | None:
    """Szuka color_jobs po order_number / artwork_number / aliasach numerycznych."""

    keys: list[str] = []
    for value in (order_number, artwork_number):
        nk = normalize_key(value)
        if nk:
            keys.append(nk)
    for key in extra_keys or []:
        nk = normalize_key(key)
        if nk:
            keys.append(nk)
    # dedupe zachowując kolejność
    uniq: list[str] = []
    seen: set[str] = set()
    for key in keys:
        if key not in seen:
            seen.add(key)
            uniq.append(key)
    if not uniq:
        return None

    for key in uniq:
        cur.execute(
            """
            SELECT id FROM color_jobs
            WHERE UPPER(REPLACE(COALESCE(order_number,''), ' ', '')) = ?
               OR UPPER(REPLACE(COALESCE(artwork_number,''), ' ', '')) = ?
            ORDER BY CASE WHEN COALESCE(color_count,0) > 0 THEN 0 ELSE 1 END, id DESC
            LIMIT 1
            """,
            (key, key),
        )
        row = cur.fetchone()
        if row:
            return int(_row_get(row, "id", 0))

    # Fallback: numer w źródłowej ścieżce / nazwie
    for key in uniq:
        like = f"%{key}%"
        cur.execute(
            """
            SELECT id FROM color_jobs
            WHERE source_path LIKE ? OR order_name LIKE ?
            ORDER BY CASE WHEN COALESCE(color_count,0) > 0 THEN 0 ELSE 1 END, id DESC
            LIMIT 1
            """,
            (like, like),
        )
        row = cur.fetchone()
        if row:
            return int(_row_get(row, "id", 0))
    return None


def _ensure_pdf_match_status(cur) -> None:
    if is_postgres():
        cur.execute(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_schema='public' AND table_name='production_plans'
              AND column_name='pdf_match_status'
            """
        )
        if not cur.fetchone():
            cur.execute(
                "ALTER TABLE production_plans "
                "ADD COLUMN pdf_match_status TEXT NOT NULL DEFAULT 'missing'"
            )
        return

    cur.execute("PRAGMA table_info(production_plans)")
    columns = {row[1] for row in cur.fetchall()}
    if "pdf_match_status" not in columns:
        cur.execute(
            "ALTER TABLE production_plans "
            "ADD COLUMN pdf_match_status TEXT NOT NULL DEFAULT 'missing'"
        )


def _exact_job_ids(cur, column: str, value: str | None) -> list[int]:
    key = normalize_key(value)
    if not key:
        return []
    cur.execute(
        f"""
        SELECT id FROM color_jobs
        WHERE UPPER(REPLACE(COALESCE({column}, ''), ' ', ''))=?
        ORDER BY id DESC
        """,
        (key,),
    )
    return [int(_row_get(row, "id", 0)) for row in cur.fetchall()]


def _resolve_plan_color_job(
    cur,
    *,
    artwork_number: str | None,
    order_number: str | None,
) -> tuple[int | None, str]:
    """Uses exact identifiers only; multiple PDFs require a manual decision."""

    if artwork_number:
        artwork_ids = _exact_job_ids(cur, "artwork_number", artwork_number)
        if len(artwork_ids) == 1:
            return artwork_ids[0], "matched"
        if len(artwork_ids) > 1:
            return None, "ambiguous"

    order_ids = _exact_job_ids(cur, "order_number", order_number)
    if len(order_ids) == 1:
        return order_ids[0], "matched"
    if len(order_ids) > 1:
        return None, "ambiguous"
    return None, "missing"


def link_production_plans(cur) -> dict[str, int]:
    """Łączy plany z jednoznacznym PDF-em po artwork lub numerze zlecenia."""

    backfill_all_artworks(cur)
    _ensure_pdf_match_status(cur)
    cur.execute(
        """
        SELECT id, order_number, artwork_number, order_name, color_job_id, pdf_match_status
        FROM production_plans
        WHERE status IN ('planned', 'in_progress')
        """
    )
    rows = list(cur.fetchall())
    linked = 0
    refreshed = 0
    for row in rows:
        plan_id = int(_row_get(row, "id", 0))
        onum = _row_get(row, "order_number") or ""
        artwork = _row_get(row, "artwork_number") or ""
        existing = _row_get(row, "color_job_id")
        match_status = _row_get(row, "pdf_match_status") or "missing"
        job_id, resolved_status = _resolve_plan_color_job(
            cur,
            artwork_number=artwork,
            order_number=onum,
        )
        if not job_id and resolved_status == "missing" and existing is not None:
            # Keep an explicit link created by the importer when strict identifiers
            # cannot reproduce its filename/path-based match.
            cur.execute("SELECT id FROM color_jobs WHERE id=?", (int(existing),))
            if cur.fetchone():
                job_id = int(existing)
                resolved_status = "matched"
        if not job_id:
            if existing is not None or match_status != resolved_status:
                cur.execute(
                    """
                    UPDATE production_plans
                    SET color_job_id=NULL, pdf_match_status=?
                    WHERE id=?
                    """,
                    (resolved_status, plan_id),
                )
            continue
        cur.execute(
            "SELECT order_number, artwork_number, order_name FROM color_jobs WHERE id=?",
            (job_id,),
        )
        job = cur.fetchone()
        job_art = (_row_get(job, "artwork_number") if job else None) or artwork or None
        if existing and int(existing) == int(job_id) and artwork and match_status == "matched":
            continue
        cur.execute(
            """
            UPDATE production_plans
            SET color_job_id=?,
                pdf_match_status=?,
                artwork_number=COALESCE(NULLIF(?, ''), artwork_number)
            WHERE id=?
            """,
            (job_id, resolved_status, job_art, plan_id),
        )
        if existing and int(existing) == int(job_id):
            refreshed += 1
        else:
            linked += 1
    return {"linked": linked, "refreshed": refreshed, "checked": len(rows)}


def enrich_job_identifiers(cur, job_id: int) -> None:
    """Uzupełnia artwork_number z nazwy PDF, z ekstrakcji jako fallback."""

    cur.execute(
        "SELECT order_number, artwork_number, order_name, source_path FROM color_jobs WHERE id=?",
        (int(job_id),),
    )
    row = cur.fetchone()
    if not row:
        return
    existing = _row_get(row, "artwork_number")
    art = artwork_from_filename(_row_get(row, "source_path"))
    if not art and not existing:
        art = infer_artwork_number(
            order_number=_row_get(row, "order_number"),
            order_name=_row_get(row, "order_name"),
            filename=_row_get(row, "source_path"),
        )
    if art and art != existing:
        cur.execute("UPDATE color_jobs SET artwork_number=? WHERE id=?", (art, int(job_id)))


def backfill_all_artworks(cur) -> int:
    cur.execute(
        """
        SELECT id FROM color_jobs
        WHERE COALESCE(source_path, '') != ''
           OR artwork_number IS NULL
           OR artwork_number=''
        """
    )
    ids = [int(_row_get(r, "id", 0)) for r in cur.fetchall()]
    for jid in ids:
        enrich_job_identifiers(cur, jid)
    return len(ids)
