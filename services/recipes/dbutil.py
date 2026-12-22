"""Pomocnicze odczyty wierszy SQLite/Postgres."""

from __future__ import annotations

from typing import Any


def row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except Exception:
        pass
    try:
        return row[key]
    except Exception:
        return default


def row_dict(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {k: row[k] for k in row.keys()}
    return {}


def rows_dict(rows: Any) -> list[dict[str, Any]]:
    return [row_dict(r) for r in rows]
