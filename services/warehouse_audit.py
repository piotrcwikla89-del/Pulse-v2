"""
P3: uprawnienia magazynowe i audit log korekt magazynowych.

Macierz ról wynika z kodu/UI (dashboard, can_edit/needs_edit_password,
linki „Przypisz ręcznie" w planach maszyn):
- magazyn farb i komponentów: admin, manager, operator_mieszalni
  (edycja katalogu komponentów: tylko admin/manager — jak dotąd),
- magazyn polimerów: admin, manager, prepress,
- eksporty CSV magazynu farb: jak magazyn farb.

Odczyt list magazynu (GET /magazyn, /polimery, wiersze, historia,
raport utylizacji) świadomie bez zmian — patrz raport P3.

Audit log: istniejące tabele operacji (operacje, polymer_operations)
nie mają użytkownika ani starych/nowych wartości pól, więc korekty
trafiają do osobnej tabeli warehouse_correction_audit — jeden wiersz
na zmienione pole: kto, kiedy, pozycja, pole, stara i nowa wartość,
oraz czy korekta szła przez wspólne hasło korekty (via='haslo_korekty')
czy samym uprawnieniem roli (via='rola'). Dzięki temu przyszłe
wycofanie hasła korekty (decyzja Piotrka) nie wymaga zmiany audytu.
"""
from __future__ import annotations

from db_compat import is_postgres
from time_utils import local_datetime_str

FARBY_ROLES = ("admin", "manager", "operator_mieszalni")
POLIMERY_ROLES = ("admin", "manager", "prepress")
AUDIT_VIEW_ROLES = ("admin", "manager")

AUDIT_TABLE_SQL_SQLITE = """
CREATE TABLE IF NOT EXISTS warehouse_correction_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    username TEXT NOT NULL,
    role TEXT,
    warehouse TEXT NOT NULL,
    item_id INTEGER,
    item_label TEXT,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    via TEXT NOT NULL DEFAULT 'rola'
)
"""

AUDIT_TABLE_SQL_POSTGRES = """
CREATE TABLE IF NOT EXISTS warehouse_correction_audit (
    id SERIAL PRIMARY KEY,
    created_at TEXT NOT NULL,
    username TEXT NOT NULL,
    role TEXT,
    warehouse TEXT NOT NULL,
    item_id INTEGER,
    item_label TEXT,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    via TEXT NOT NULL DEFAULT 'rola'
)
"""


def ensure_audit_table(cur) -> None:
    """Idempotentna migracja tabeli audytu (SQLite i Postgres)."""
    cur.execute(AUDIT_TABLE_SQL_POSTGRES if is_postgres() else AUDIT_TABLE_SQL_SQLITE)


def _normalize(value) -> str:
    if value is None:
        return ""
    return str(value)


def _values_equal(old, new) -> bool:
    # Liczby porównujemy numerycznie (2.0 z bazy == 2 z formularza),
    # teksty dokładnie, None traktujemy jak pusty string.
    numeric = (
        (isinstance(old, (int, float)) and not isinstance(old, bool))
        or (isinstance(new, (int, float)) and not isinstance(new, bool))
    )
    if numeric:
        try:
            return float(old) == float(new)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass
    return _normalize(old) == _normalize(new)


def record_correction(cur, *, user: dict, warehouse: str, item_id,
                      item_label: str, changes: dict, via: str = "rola") -> int:
    """Zapisz audit korekt: jeden wiersz na faktycznie zmienione pole.

    ``changes``: {pole: (stara_wartość, nowa_wartość)}. Pola bez zmiany
    są pomijane. Zwraca liczbę zapisanych wierszy. Wywoływać w tej samej
    transakcji co edycja (commit robi router).
    """
    ensure_audit_table(cur)
    now = local_datetime_str(fmt="%Y-%m-%d %H:%M:%S")
    written = 0
    for field, (old, new) in changes.items():
        if _values_equal(old, new):
            continue
        cur.execute(
            """
            INSERT INTO warehouse_correction_audit
                (created_at, username, role, warehouse, item_id, item_label,
                 field, old_value, new_value, via)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                user.get("username", ""),
                user.get("role"),
                warehouse,
                item_id,
                item_label,
                field,
                None if old is None else str(old),
                None if new is None else str(new),
                via,
            ),
        )
        written += 1
    return written


def list_recent_corrections(cur, limit: int = 200) -> list[dict]:
    ensure_audit_table(cur)
    cur.execute(
        "SELECT * FROM warehouse_correction_audit ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return [dict(row) for row in cur.fetchall()]
