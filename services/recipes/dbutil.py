"""Pomocnicze odczyty wierszy SQLite/Postgres."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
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


def json_safe(value: Any) -> Any:
    """Przygotowuje wartości Postgres/SQLite do JSONResponse."""

    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, memoryview):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


def as_bytes(value: Any) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, bytearray):
        return bytes(value)
    return None


def bulk_execute(cur, sql: str, rows: list[tuple], *, page_size: int = 400) -> None:
    """Wsadowy zapis. Na Postgres używa execute_batch zamiast pętli INSERT."""

    if not rows:
        return
    raw = getattr(cur, "_raw", None)
    if raw is not None:
        from db_compat import adapt_sql_postgres, is_postgres

        if is_postgres():
            from psycopg2.extras import execute_batch

            execute_batch(raw, adapt_sql_postgres(sql), rows, page_size=page_size)
            return
    cur.executemany(sql, rows)
