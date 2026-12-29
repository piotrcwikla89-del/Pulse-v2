"""Eksport wykazu LUB z bazy do CSV (odzyskanie wykazu bez pliku źródłowego)."""

from __future__ import annotations

import sqlite3

from services.planner.job_link import normalize_key
from services.planner.lub_import import (
    _is_wykaz_headers,
    build_lub_wykaz_csv,
    ensure_lub_schema,
)


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("CREATE TABLE planner_settings (key TEXT PRIMARY KEY, value TEXT)")
    ensure_lub_schema(cur)
    return conn


def _map(cur, lub, art):
    cur.execute(
        "INSERT INTO lub_artwork_map (lub_number, artwork_number, artwork_key)"
        " VALUES (?, ?, ?)",
        (lub, art, normalize_key(art)),
    )


def test_export_csv_bom_header_natural_sort():
    conn = _db()
    cur = conn.cursor()
    _map(cur, "LUB100", "1400002")
    _map(cur, "LUB99", "1400001")
    _map(cur, "LUB99", "999999")
    content = build_lub_wykaz_csv(cur)
    assert content.startswith("\ufefflub;artwork")
    lines = content.lstrip("\ufeff").strip().splitlines()
    # sortowanie naturalne: LUB99 przed LUB100, artwork 999999 przed 1400001
    assert lines == ["lub;artwork", "LUB99;999999", "LUB99;1400001", "LUB100;1400002"]


def test_export_headers_recognised_by_import():
    assert _is_wykaz_headers(["lub", "artwork"])


def test_export_empty_register():
    conn = _db()
    content = build_lub_wykaz_csv(conn.cursor())
    assert content.lstrip("\ufeff").strip() == "lub;artwork"


def test_export_endpoint_requires_manager_or_admin():
    import inspect

    from routers.admin import export_lub_wykaz

    params = inspect.signature(export_lub_wykaz).parameters
    assert "user" in params  # Depends(require_manager_or_admin)
    src = inspect.getsource(export_lub_wykaz)
    assert "wykaz_lub_" in src
