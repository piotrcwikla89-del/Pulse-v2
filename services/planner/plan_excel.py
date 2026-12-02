"""Import planów produkcyjnych z Excel (format ERP: Stanowisko / Zlecenie / Artwork)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from io import BytesIO
from typing import Any

from helpers import PRODUCTION_MACHINES, WINDING_MACHINES
from services.planner.job_link import link_production_plans

try:
    from openpyxl import load_workbook
except ImportError:  # pragma: no cover
    load_workbook = None  # type: ignore


_ALL_MACHINES = tuple(PRODUCTION_MACHINES) + tuple(WINDING_MACHINES)
_ORDER_NUMBER_COLUMN = 3
_ARTWORK_NUMBER_COLUMN = 6
_ORDER_NAME_COLUMN = 9


@dataclass
class ProductionPlanImportReport:
    sheet: str = ""
    rows_read: int = 0
    created: int = 0
    updated: int = 0
    inactivated: int = 0
    linked_pdf: int = 0
    unlinked_pdf: int = 0
    skipped: int = 0
    duplicates: int = 0
    machine_conflicts: int = 0
    completed_skipped: int = 0
    comments: int = 0
    by_machine: dict[str, int] = field(default_factory=dict)
    batch_id: int | None = None
    column_count: int = 0
    errors: list[str] = field(default_factory=list)

    def as_text(self) -> str:
        parts = [
            f"Plan produkcyjny ({self.sheet})",
            f"wiersze={self.rows_read}",
            f"nowe={self.created}",
            f"aktualizacje={self.updated}",
            f"duplikaty pominięte={self.duplicates}",
            f"błędy={len(self.errors)}",
            f"konflikty maszyny={self.machine_conflicts}",
            f"ukończone pominięte={self.completed_skipped}",
            f"PDF={self.linked_pdf}",
            f"bez PDF={self.unlinked_pdf}",
            f"pominięte={self.skipped}",
        ]
        if self.column_count:
            parts.append(f"kolumny={self.column_count}")
        if self.by_machine:
            dist = ", ".join(f"{k}:{v}" for k, v in sorted(self.by_machine.items()))
            parts.append(f"maszyny[{dist}]")
        if self.errors:
            parts.append("szczegóły błędów: " + " | ".join(self.errors[:2]))
            if len(self.errors) > 2:
                parts.append(f"pozostałe błędy={len(self.errors) - 2}")
        return " · ".join(parts)


def is_production_plan_headers(headers: list[Any]) -> bool:
    norms = {_norm(h) for h in headers if h is not None}
    return (
        "stanowisko robocze" in norms
        and "zlecenie" in norms
        and ("artwork number" in norms or "artwork" in norms)
    )


def _norm(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip().lower().replace("_", " ")
    return re.sub(r"\s+", " ", text)


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _cell_num(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _cell_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def map_workstation(raw: str) -> str | None:
    """16-D006 → D6, 16-P001 → P1 itd."""

    text = (raw or "").strip().upper().replace(" ", "")
    if not text:
        return None
    simple_machine_labels = {
        "6": "D6",
        "DRUK6": "D6",
        "MASZYNA6": "D6",
        "8": "D8",
        "DRUK8": "D8",
        "MASZYNA8": "D8",
        "10": "D10",
        "DRUK10": "D10",
        "MASZYNA10": "D10",
    }
    if text in simple_machine_labels:
        return simple_machine_labels[text]
    m = re.search(r"D0*(\d{1,2})$", text)
    if m:
        num = int(m.group(1))
        if num == 6:
            return "D6"
        if num == 8:
            return "D8"
        if num == 10:
            return "D10"
    m = re.search(r"P0*(\d{1,2})$", text)
    if m:
        num = int(m.group(1))
        if num == 1:
            return "P1"
        if num == 2:
            return "P2"
    for code in _ALL_MACHINES:
        if text == code or text.endswith(code):
            return code
    return None


def _unique_header_labels(headers: list[Any]) -> list[str]:
    """Unikalne etykiety — duplikaty ``Opis materiału`` → ``Opis materiału (2)``."""

    seen: dict[str, int] = {}
    labels: list[str] = []
    for idx, raw in enumerate(headers):
        base = str(raw).strip() if raw is not None else f"Kolumna {idx + 1}"
        if not base:
            base = f"Kolumna {idx + 1}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        labels.append(base if count == 1 else f"{base} ({count})")
    return labels


def _header_index(headers: list[Any]) -> dict[str, int]:
    """Mapuje znormalizowaną nazwę kolumny → indeks (z obsługą duplikatów)."""

    labels = _unique_header_labels(headers)
    out: dict[str, int] = {}
    for idx, label in enumerate(labels):
        key = _norm(label)
        if key and key not in out:
            out[key] = idx
        base = _norm(re.sub(r"\s*\(\d+\)$", "", label))
        if base and base not in out:
            out[base] = idx
    return out


def _serialize_cell(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        return value.strip()
    return value


def _row_dict(headers: list[Any], row: tuple[Any, ...]) -> dict[str, Any]:
    labels = _unique_header_labels(headers)
    data: dict[str, Any] = {}
    for idx, label in enumerate(labels):
        val = row[idx] if idx < len(row) else None
        data[label] = _serialize_cell(val)
    return data


def build_excel_fields(
    headers: list[Any],
    row: tuple[Any, ...],
    *,
    skip_first: bool = True,
) -> list[dict[str, Any]]:
    """Wszystkie kolumny Excela (domyślnie bez pierwszej = stanowisko)."""

    labels = _unique_header_labels(headers)
    start = 1 if skip_first and labels else 0
    fields: list[dict[str, Any]] = []
    for idx in range(start, len(labels)):
        label = labels[idx]
        val = row[idx] if idx < len(row) else None
        fields.append(
            {
                "key": _norm(label) or f"col_{idx}",
                "label": label,
                "value": _serialize_cell(val),
            }
        )
    return fields


def parse_plan_fields(import_meta: str | None) -> list[dict[str, Any]]:
    """Odczytuje uporządkowane pola z ``import_meta`` (nowy i stary format)."""

    if not import_meta:
        return []
    try:
        data = json.loads(import_meta)
    except (TypeError, json.JSONDecodeError):
        return []
    if isinstance(data, dict) and isinstance(data.get("fields"), list):
        out = []
        for item in data["fields"]:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or item.get("key") or "").strip()
            if not label or _norm(label) == "stanowisko robocze":
                continue
            out.append(
                {
                    "key": str(item.get("key") or _norm(label)),
                    "label": label,
                    "value": item.get("value"),
                }
            )
        return out
    if isinstance(data, dict):
        out = []
        for label, value in data.items():
            if _norm(str(label)) == "stanowisko robocze":
                continue
            out.append({"key": _norm(label), "label": str(label), "value": value})
        return out
    return []


def ensure_plan_import_schema(cur, execute=None) -> None:
    """Dodaje tabele/kolumny pod pełny import planu (idempotentnie)."""

    from db_compat import is_postgres

    def _ex(sql, params=None):
        if execute is not None:
            if params is None:
                execute(cur, sql)
            else:
                execute(cur, sql, params)
        elif params is None:
            cur.execute(sql)
        else:
            cur.execute(sql, params)

    pk = "SERIAL PRIMARY KEY" if is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    _ex(
        f"""
        CREATE TABLE IF NOT EXISTS plan_import_batches (
            id {pk},
            filename TEXT,
            sheet_name TEXT,
            imported_by TEXT,
            summary TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cols = [
        ("import_meta", "TEXT"),
        ("material_number", "TEXT"),
        ("material_status", "TEXT"),
        ("parent_number", "TEXT"),
        ("workstation", "TEXT"),
        ("setup_start", "TEXT"),
        ("import_batch_id", "INTEGER"),
        ("pdf_match_status", "TEXT NOT NULL DEFAULT 'missing'"),
        ("priority_text", "TEXT"),
        ("foil", "TEXT"),
        ("web", "TEXT"),
        ("web_stock", "TEXT"),
        ("print_360", "TEXT"),
        ("remain_qty", "INTEGER"),
        ("slit_width", "TEXT"),
        ("impressions", "TEXT"),
        ("raw_web_used", "TEXT"),
        ("diametre_web", "TEXT"),
        ("wbpr_qty", "TEXT"),
        ("typ", "TEXT"),
        ("earliest_mad", "TEXT"),
        ("customer_name", "TEXT"),
        ("material_desc_alt", "TEXT"),
        ("sales_dept", "TEXT"),
        ("color_count_plan", "INTEGER"),
    ]
    if is_postgres():
        for name, typ in cols:
            _ex(
                f"""
                SELECT 1 FROM information_schema.columns
                WHERE table_schema='public' AND table_name='production_plans'
                  AND column_name='{name}'
                """
            )
            if not cur.fetchone():
                _ex(f"ALTER TABLE production_plans ADD COLUMN {name} {typ}")
        _ensure_unique_order_number_index(cur, _ex)
        return
    _ex("PRAGMA table_info(production_plans)")
    existing = {row[1] for row in cur.fetchall()}
    for name, typ in cols:
        if name not in existing:
            _ex(f"ALTER TABLE production_plans ADD COLUMN {name} {typ}")

    _ensure_unique_order_number_index(cur, _ex)


def _ensure_unique_order_number_index(cur, execute) -> None:
    execute(
        """
        SELECT TRIM(order_number) AS order_key, COUNT(*) AS count
        FROM production_plans
        WHERE order_number IS NOT NULL AND TRIM(order_number) <> ''
        GROUP BY TRIM(order_number)
        HAVING COUNT(*) > 1
        LIMIT 5
        """,
    )
    duplicates = cur.fetchall()
    if duplicates:
        samples = ", ".join(
            str(row["order_key"] if hasattr(row, "keys") else row[0])
            for row in duplicates
        )
        raise RuntimeError(
            "Nie można dodać unikalności numeru zlecenia — istniejące duplikaty "
            f"w production_plans: {samples}. Dane nie zostały zmienione."
        )
    execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_production_plans_order_number
        ON production_plans(TRIM(order_number))
        WHERE order_number IS NOT NULL AND TRIM(order_number) <> ''
        """,
    )


def _append_plan_to_machine(
    cur,
    plan_id: int,
    target_machine: str,
    *,
    source_machine: str | None = None,
) -> None:
    """Przenosi planned na koniec kolejki, zachowując kolejność pozostałych pozycji."""

    cur.execute(
        "SELECT machine, status FROM production_plans WHERE id=?",
        (int(plan_id),),
    )
    row = cur.fetchone()
    if not row:
        return
    current_machine = (row["machine"] if hasattr(row, "keys") else row[0] or "").upper()
    source_machine = (source_machine or current_machine).upper()
    status = row["status"] if hasattr(row, "keys") else row[1]
    target_machine = (target_machine or "").upper()
    if status != "planned" or target_machine not in _ALL_MACHINES:
        return

    cur.execute(
        """
        SELECT id FROM production_plans
        WHERE machine=? AND status='planned' AND id<>?
        ORDER BY sort_order, id
        """,
        (source_machine, int(plan_id)),
    )
    source_ids = [
        int(item["id"] if hasattr(item, "keys") else item[0])
        for item in cur.fetchall()
    ]
    for index, source_id in enumerate(source_ids):
        cur.execute(
            "UPDATE production_plans SET sort_order=? WHERE id=?",
            (index, source_id),
        )

    cur.execute(
        "UPDATE production_plans SET machine=? WHERE id=? AND status='planned'",
        (target_machine, int(plan_id)),
    )
    cur.execute(
        """
        SELECT id FROM production_plans
        WHERE machine=? AND status='planned' AND id<>?
        ORDER BY sort_order, id
        """,
        (target_machine, int(plan_id)),
    )
    target_ids = [
        int(item["id"] if hasattr(item, "keys") else item[0])
        for item in cur.fetchall()
    ]
    target_ids.append(int(plan_id))
    for index, target_id in enumerate(target_ids):
        cur.execute(
            "UPDATE production_plans SET sort_order=? WHERE id=?",
            (index, target_id),
        )


def import_production_plan_bytes(
    cur,
    content: bytes,
    *,
    filename: str = "",
    imported_by: str = "",
    replace_planned: bool = False,
) -> ProductionPlanImportReport:
    """Imports by stable order number; ``replace_planned`` is kept for old callers."""

    if load_workbook is None:
        r = ProductionPlanImportReport()
        r.errors.append("Brak openpyxl")
        return r
    wb = load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows_iter = ws.iter_rows(values_only=True)
            try:
                headers = list(next(rows_iter) or ())
            except StopIteration:
                continue
            if not is_production_plan_headers(headers):
                continue
            data_rows = [tuple(r) for r in rows_iter]
            return _import_sheet(
                cur,
                headers,
                data_rows,
                sheet_name=sheet_name,
                filename=filename,
                imported_by=imported_by,
                replace_planned=replace_planned,
            )
        r = ProductionPlanImportReport()
        r.errors.append(
            "Nie znaleziono arkusza planu produkcyjnego "
            "(wymagane: Stanowisko robocze, Zlecenie, Artwork Number)."
        )
        return r
    finally:
        wb.close()


def import_simple_plan_rows(
    cur,
    headers: list[Any],
    rows: list[tuple[Any, ...]],
    mapping: dict[str, int],
    *,
    sheet_name: str,
    filename: str = "",
    imported_by: str = "",
) -> ProductionPlanImportReport:
    """Importuje prosty arkusz bezpośrednio do kolejek maszynowych."""

    ensure_plan_import_schema(cur)
    report = ProductionPlanImportReport(sheet=sheet_name)
    labels = _unique_header_labels(headers)
    report.column_count = len(labels)
    report.batch_id = None
    cur.execute(
        """
        INSERT INTO plan_import_batches (filename, sheet_name, imported_by, summary)
        VALUES (?, ?, ?, ?)
        """,
        (filename or "", sheet_name, imported_by or "", "in-progress"),
    )
    batch_id = int(cur.lastrowid)
    report.batch_id = batch_id

    sort_counters = {machine: 0 for machine in _ALL_MACHINES}
    cur.execute(
        """
        SELECT machine, COALESCE(MAX(sort_order), -1) AS max_order
        FROM production_plans
        WHERE status IN ('planned', 'in_progress')
        GROUP BY machine
        """
    )
    for row in cur.fetchall():
        machine = (row["machine"] if hasattr(row, "keys") else row[0] or "").upper()
        if machine in sort_counters:
            maximum = row["max_order"] if hasattr(row, "keys") else row[1]
            sort_counters[machine] = int(maximum if maximum is not None else -1) + 1

    seen_orders: set[str] = set()
    processed_ids: set[int] = set()
    display_labels = [
        label for label in labels
        if _norm(label) not in {"machine", "maszyna", "drukarka", "press", "linia", "tor"}
    ]

    def value(row: tuple[Any, ...], key: str) -> str:
        index = mapping.get(key)
        return _cell_str(row[index]) if index is not None and index < len(row) else ""

    for row in rows:
        if not row or all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        report.rows_read += 1
        order_number = value(row, "order")
        if not order_number:
            report.skipped += 1
            report.errors.append(
                f"Arkusz {sheet_name}, wiersz {report.rows_read + 1}: brak numeru zlecenia."
            )
            continue
        order_key = order_number.strip()
        if order_key.casefold() in seen_orders:
            report.duplicates += 1
            report.skipped += 1
            continue
        seen_orders.add(order_key.casefold())

        raw_machine = value(row, "machine")
        machine = map_workstation(raw_machine)
        if not machine or machine not in _ALL_MACHINES:
            report.skipped += 1
            report.errors.append(
                f"Arkusz {sheet_name}, wiersz {report.rows_read + 1}: "
                f"nieznana maszyna „{raw_machine or '—'}” dla zlecenia {order_number}."
            )
            continue

        artwork = value(row, "artwork")
        order_name = value(row, "name")
        fields = build_excel_fields(headers, row, skip_first=False)
        meta_json = json.dumps(
            {
                "fields": fields,
                "raw": _row_dict(headers, row),
                "column_labels": labels,
            },
            ensure_ascii=False,
            default=str,
        )
        from services.planner.job_link import find_color_job_id, keys_from_text

        color_job_id = find_color_job_id(
            cur,
            order_number=order_number,
            artwork_number=artwork or None,
            extra_keys=keys_from_text(order_number, artwork, order_name),
        )

        cur.execute(
            """
            SELECT id, status, machine FROM production_plans
            WHERE TRIM(order_number)=?
            ORDER BY CASE status
                WHEN 'in_progress' THEN 0
                WHEN 'planned' THEN 1
                WHEN 'import_inactive' THEN 2
                ELSE 3
            END, id DESC
            LIMIT 1
            """,
            (order_key,),
        )
        existing = cur.fetchone()
        if existing:
            plan_id = int(existing["id"] if hasattr(existing, "keys") else existing[0])
            status = existing["status"] if hasattr(existing, "keys") else existing[1]
            old_machine = (
                existing["machine"] if hasattr(existing, "keys") else existing[2] or ""
            ).upper()
            if status == "completed":
                report.completed_skipped += 1
                report.skipped += 1
                continue
            if status == "in_progress" and old_machine != machine:
                report.machine_conflicts += 1
                report.errors.append(
                    f"Zlecenie {order_number} jest w toku na {old_machine}; "
                    f"pozostawiono maszynę mimo zmiany w Excelu na {machine}."
                )
            cur.execute(
                """
                UPDATE production_plans SET
                    machine=CASE WHEN status IN ('planned', 'import_inactive') THEN ? ELSE machine END,
                    status=CASE WHEN status='import_inactive' THEN 'planned' ELSE status END,
                    artwork_number=COALESCE(NULLIF(?, ''), artwork_number),
                    order_name=COALESCE(NULLIF(?, ''), order_name),
                    color_job_id=COALESCE(color_job_id, ?),
                    import_meta=?,
                    import_batch_id=?
                WHERE id=?
                """,
                (machine, artwork, order_name, color_job_id, meta_json, batch_id, plan_id),
            )
            if status in ("planned", "import_inactive") and (
                old_machine != machine or status == "import_inactive"
            ):
                _append_plan_to_machine(
                    cur, plan_id, machine, source_machine=old_machine
                )
            final_machine = old_machine if status == "in_progress" else machine
            report.updated += 1
        else:
            sort_order = sort_counters.get(machine, 0)
            sort_counters[machine] = sort_order + 1
            cur.execute(
                """
                INSERT INTO production_plans
                    (machine, order_number, artwork_number, order_name, status,
                     color_job_id, sort_order, import_meta, import_batch_id)
                VALUES (?, ?, ?, ?, 'planned', ?, ?, ?, ?)
                """,
                (
                    machine,
                    order_number,
                    artwork or None,
                    order_name or None,
                    color_job_id,
                    sort_order,
                    meta_json,
                    batch_id,
                ),
            )
            plan_id = int(cur.lastrowid)
            processed_ids.add(plan_id)
            final_machine = machine
            report.created += 1

        processed_ids.add(plan_id)
        report.by_machine[final_machine] = report.by_machine.get(final_machine, 0) + 1

    link_production_plans(cur)
    if processed_ids:
        placeholders = ",".join("?" for _ in processed_ids)
        cur.execute(
            f"""
            SELECT COUNT(*) AS n FROM production_plans
            WHERE id IN ({placeholders}) AND color_job_id IS NOT NULL
            """,
            tuple(sorted(processed_ids)),
        )
        linked_row = cur.fetchone()
        report.linked_pdf = int(
            linked_row["n"] if hasattr(linked_row, "keys") else linked_row[0]
        )
        report.unlinked_pdf = len(processed_ids) - report.linked_pdf

    from services.planner.lub_import import link_artworks_to_lub
    from services.planner.settings import set_planner_setting

    link_artworks_to_lub(cur)
    set_planner_setting(
        cur,
        "plan_excel_columns",
        json.dumps(display_labels, ensure_ascii=False),
    )
    cur.execute(
        "UPDATE plan_import_batches SET summary=? WHERE id=?",
        (report.as_text(), batch_id),
    )
    return report


def _extra_field_values(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Wyciąga dodatkowe kolumny typed z listy pól Excela."""

    by_key = {f["key"]: f.get("value") for f in fields}

    def g(*keys: str) -> Any:
        for key in keys:
            if key in by_key and by_key[key] not in (None, ""):
                return by_key[key]
        return None

    return {
        "web_stock": _cell_str(g("web stock")),
        "print_360": _cell_str(g("print 360")),
        "remain_qty": _cell_num(g("remain to produce")),
        "slit_width": _cell_str(g("slit width")),
        "impressions": _cell_str(g("no of impressions")),
        "raw_web_used": _cell_str(g("raw web used")),
        "diametre_web": _cell_str(g("diametre web")),
        "wbpr_qty": _cell_str(g("wbpr order qty un")),
        "typ": _cell_str(g("typ")),
        "earliest_mad": _cell_str(g("earliest mad")),
        "customer_name": _cell_str(g("nazwa 1")),
        "material_desc_alt": _cell_str(g("opis materiału (2)")),
        "sales_dept": _cell_str(g("dział sprz.")),
    }


def _import_sheet(
    cur,
    headers: list[Any],
    rows: list[tuple[Any, ...]],
    *,
    sheet_name: str,
    filename: str,
    imported_by: str,
    replace_planned: bool,
) -> ProductionPlanImportReport:
    ensure_plan_import_schema(cur)
    report = ProductionPlanImportReport(sheet=sheet_name)
    idx = _header_index(headers)
    display_labels = [f["label"] for f in build_excel_fields(headers, tuple(), skip_first=True)]
    report.column_count = len(display_labels)

    seen_orders: set[str] = set()

    cur.execute(
        """
        INSERT INTO plan_import_batches (filename, sheet_name, imported_by, summary)
        VALUES (?, ?, ?, ?)
        """,
        (filename or "", sheet_name, imported_by or "", "in-progress"),
    )
    batch_id = cur.lastrowid
    report.batch_id = int(batch_id)

    sort_counters = {m: 0 for m in _ALL_MACHINES}
    cur.execute(
        """
        SELECT machine, COALESCE(MAX(sort_order), -1) AS m
        FROM production_plans
        WHERE status IN ('planned', 'in_progress')
        GROUP BY machine
        """
    )
    for row in cur.fetchall():
        machine = (row["machine"] if hasattr(row, "keys") else row[0] or "").upper()
        if machine in sort_counters:
            sort_counters[machine] = int((row["m"] if hasattr(row, "keys") else row[1]) or -1) + 1

    processed_plan_ids: set[int] = set()

    for row in rows:
        if not row or all(c is None or str(c).strip() == "" for c in row):
            continue
        report.rows_read += 1
        raw = _row_dict(headers, row)
        fields = build_excel_fields(headers, row, skip_first=True)

        def col(*names: str) -> Any:
            for name_key in names:
                if name_key in idx:
                    i = idx[name_key]
                    if i < len(row):
                        return row[i]
            return None

        workstation = _cell_str(col("stanowisko robocze"))
        fixed_source_layout = (
            len(headers) > _ORDER_NAME_COLUMN
            and _norm(headers[_ORDER_NUMBER_COLUMN]) == "zlecenie"
        )
        order_number = _cell_str(
            row[_ORDER_NUMBER_COLUMN] if fixed_source_layout else col("zlecenie")
        )
        artwork = _cell_str(
            row[_ARTWORK_NUMBER_COLUMN]
            if fixed_source_layout
            else col("artwork number", "artwork")
        )
        order_name = _cell_str(row[_ORDER_NAME_COLUMN]) if fixed_source_layout else ""

        if not workstation and not order_number:
            report.comments += 1
            report.skipped += 1
            continue
        if not order_number:
            report.skipped += 1
            report.errors.append(f"Arkusz {sheet_name}, wiersz {report.rows_read + 1}: brak numeru zlecenia.")
            continue

        machine = map_workstation(workstation)
        if not machine or machine not in _ALL_MACHINES:
            report.skipped += 1
            report.errors.append(
                f"Arkusz {sheet_name}, wiersz {report.rows_read + 1}: "
                f"nieznana maszyna „{workstation or '—'}” dla zlecenia {order_number}."
            )
            continue
        order_key = order_number.strip()
        if order_key.casefold() in seen_orders:
            report.duplicates += 1
            report.skipped += 1
            continue
        seen_orders.add(order_key.casefold())
        material = _cell_str(col("materiał", "material"))
        material_status = _cell_str(col("status materiału"))
        parent = _cell_str(col("parent"))
        lub = _cell_str(col("numer wzorca"))
        if not lub:
            from services.planner.lub_import import lookup_lub

            lub = lookup_lub(cur, artwork, order_number) or ""
        name = (
            order_name
            if fixed_source_layout
            else _cell_str(col("opis materiału")) or _cell_str(col("nazwa 1"))
        )

        setup_date = col("setup start date")
        setup_time = col("setup start time")
        planned_date = None
        setup_start = ""
        if isinstance(setup_date, datetime):
            planned_date = setup_date.date().isoformat()
            setup_start = setup_date.isoformat(timespec="seconds")
        elif isinstance(setup_date, date):
            planned_date = setup_date.isoformat()
            setup_start = planned_date
        if isinstance(setup_time, time):
            setup_start = f"{planned_date or ''}T{setup_time.strftime('%H:%M:%S')}".strip("T")
        elif setup_time:
            setup_start = f"{planned_date or ''} {_cell_str(setup_time)}".strip()

        length = _cell_float(col("lenght", "length"))
        meters = int(round(length)) if length is not None else None
        pieces = _cell_num(col("production order qty"))
        remain = _cell_num(col("remain to produce"))
        if pieces is None:
            pieces = remain
        foil = _cell_str(col("foil"))
        web = _cell_str(col("web"))
        priority = _cell_str(col("priority text"))
        color_count_plan = _cell_num(col("liczba kolorow"))
        laminate = web or foil or None
        extras = _extra_field_values(fields)

        meta_json = json.dumps(
            {
                "fields": fields,
                "raw": raw,
                "column_labels": display_labels,
            },
            ensure_ascii=False,
            default=str,
        )

        cur.execute(
            """
            SELECT id, status, machine FROM production_plans
            WHERE TRIM(order_number)=?
            ORDER BY CASE status
                WHEN 'in_progress' THEN 0
                WHEN 'planned' THEN 1
                WHEN 'import_inactive' THEN 2
                ELSE 3
            END, id DESC
            LIMIT 1
            """,
            (order_key,),
        )
        existing = cur.fetchone()
        if existing:
            eid = int(existing["id"] if hasattr(existing, "keys") else existing[0])
            estatus = existing["status"] if hasattr(existing, "keys") else existing[1]
            old_machine = (
                existing["machine"] if hasattr(existing, "keys") else existing[2] or ""
            ).upper()
            if estatus == "completed":
                report.completed_skipped += 1
                report.skipped += 1
                continue

            final_machine = old_machine if estatus == "in_progress" else machine
            if estatus == "in_progress" and old_machine != machine:
                report.machine_conflicts += 1
                report.errors.append(
                    f"Zlecenie {order_number} jest w toku na {old_machine}; "
                    f"pozostawiono maszynę mimo zmiany w Excelu na {machine}."
                )

            processed_plan_ids.add(eid)
            cur.execute(
                """
                UPDATE production_plans SET
                    machine=CASE WHEN status IN ('planned', 'import_inactive') THEN ? ELSE machine END,
                    status=CASE WHEN status='import_inactive' THEN 'planned' ELSE status END,
                    artwork_number=?,
                    lub_number=?,
                    order_name=?,
                    laminate=?,
                    meters=?,
                    pieces=?,
                    planned_date=?,
                    color_job_id=COALESCE(color_job_id, ?),
                    import_meta=?,
                    material_number=?,
                    material_status=?,
                    parent_number=?,
                    workstation=?,
                    setup_start=?,
                    import_batch_id=?,
                    priority_text=?,
                    foil=?,
                    web=?,
                    web_stock=?,
                    print_360=?,
                    remain_qty=?,
                    slit_width=?,
                    impressions=?,
                    raw_web_used=?,
                    diametre_web=?,
                    wbpr_qty=?,
                    typ=?,
                    earliest_mad=?,
                    customer_name=?,
                    material_desc_alt=?,
                    sales_dept=?,
                    color_count_plan=?
                WHERE id=?
                """,
                (
                    machine,
                    artwork or None,
                    lub or None,
                    name or None,
                    laminate,
                    meters,
                    pieces,
                    planned_date,
                    None,
                    meta_json,
                    material or None,
                    material_status or None,
                    parent or None,
                    workstation or None,
                    setup_start or None,
                    batch_id,
                    priority or None,
                    foil or None,
                    web or None,
                    extras["web_stock"] or None,
                    extras["print_360"] or None,
                    extras["remain_qty"],
                    extras["slit_width"] or None,
                    extras["impressions"] or None,
                    extras["raw_web_used"] or None,
                    extras["diametre_web"] or None,
                    extras["wbpr_qty"] or None,
                    extras["typ"] or None,
                    extras["earliest_mad"] or None,
                    extras["customer_name"] or None,
                    extras["material_desc_alt"] or None,
                    extras["sales_dept"] or None,
                    color_count_plan,
                    eid,
                ),
            )
            if estatus in ("planned", "import_inactive") and (
                old_machine != machine or estatus == "import_inactive"
            ):
                _append_plan_to_machine(cur, eid, machine, source_machine=old_machine)
            report.updated += 1
        else:
            sort_order = sort_counters.get(machine, 0)
            sort_counters[machine] = sort_order + 1
            cur.execute(
                """
                INSERT INTO production_plans (
                    machine, order_number, artwork_number, lub_number, order_name,
                    laminate, meters, pieces, planned_date, status,
                    assortment_prep_status, farby_prep_status, polimery_prep_status,
                    color_job_id, sort_order,
                    import_meta, material_number, material_status, parent_number,
                    workstation, setup_start, import_batch_id, priority_text, foil, web,
                    web_stock, print_360, remain_qty, slit_width, impressions,
                    raw_web_used, diametre_web, wbpr_qty, typ, earliest_mad,
                    customer_name, material_desc_alt, sales_dept, color_count_plan
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, 'planned',
                    'pending', 'pending', 'pending',
                    ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    machine,
                    order_number or artwork,
                    artwork or None,
                    lub or None,
                    name or None,
                    laminate,
                    meters,
                    pieces,
                    planned_date,
                    None,
                    sort_order,
                    meta_json,
                    material or None,
                    material_status or None,
                    parent or None,
                    workstation or None,
                    setup_start or None,
                    batch_id,
                    priority or None,
                    foil or None,
                    web or None,
                    extras["web_stock"] or None,
                    extras["print_360"] or None,
                    extras["remain_qty"],
                    extras["slit_width"] or None,
                    extras["impressions"] or None,
                    extras["raw_web_used"] or None,
                    extras["diametre_web"] or None,
                    extras["wbpr_qty"] or None,
                    extras["typ"] or None,
                    extras["earliest_mad"] or None,
                    extras["customer_name"] or None,
                    extras["material_desc_alt"] or None,
                    extras["sales_dept"] or None,
                    color_count_plan,
                ),
            )
            eid = int(cur.lastrowid)
            processed_plan_ids.add(eid)
            final_machine = machine
            report.created += 1

        report.by_machine[final_machine] = report.by_machine.get(final_machine, 0) + 1

    link_production_plans(cur)
    if processed_plan_ids:
        placeholders = ",".join("?" for _ in processed_plan_ids)
        cur.execute(
            f"""
            SELECT COUNT(*) AS n FROM production_plans
            WHERE id IN ({placeholders}) AND color_job_id IS NOT NULL
            """,
            tuple(sorted(processed_plan_ids)),
        )
        linked_row = cur.fetchone()
        report.linked_pdf = int(
            linked_row["n"] if hasattr(linked_row, "keys") else linked_row[0]
        )
        report.unlinked_pdf = len(processed_plan_ids) - report.linked_pdf

    from services.planner.lub_import import link_artworks_to_lub
    from services.planner.settings import set_planner_setting

    link_artworks_to_lub(cur)
    set_planner_setting(
        cur,
        "plan_excel_columns",
        json.dumps(display_labels, ensure_ascii=False),
    )

    summary = report.as_text()
    cur.execute(
        "UPDATE plan_import_batches SET summary=? WHERE id=?",
        (summary, batch_id),
    )
    return report
