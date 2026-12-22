"""Ręczny import zestawu plików receptur: podgląd, zatwierdzenie, wersje."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from helpers import get_base_path
from services.recipes.dbutil import row_dict, row_get, rows_dict
from services.recipes.identity import (
    artwork_tokens,
    exact_name,
    sap_tokens,
    whitespace_fold,
)
from services.recipes.parse import (
    COMPOSITION_TYPES,
    group_compositions,
    parse_upload_set,
)
from services.recipes.schema import ensure_recipe_tables
from time_utils import local_datetime_str


def staging_root() -> Path:
    path = Path(get_base_path()) / "data" / "recipe_imports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


def _loads(text: str | None, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return default


def _history_dt(date_raw: str, time_raw: str) -> str:
    date_raw = (date_raw or "").strip()
    time_raw = (time_raw or "").strip().zfill(4)
    if len(date_raw) != 8 or not date_raw.isdigit():
        return ""
    return f"{date_raw[0:4]}-{date_raw[4:6]}-{date_raw[6:8]} {time_raw[0:2]}:{time_raw[2:4]}"


def _float(value: str) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def create_preview(cur, files: list[tuple[str, bytes]], *, created_by: str) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    analysis = parse_upload_set(files)
    summary = build_preview_summary(cur, analysis)
    cur.execute(
        """
        INSERT INTO recipe_import_batches (
            created_by, source_kind, status, file_count, records_read,
            records_new, records_updated, records_skipped, error_count, warning_count,
            summary_json, report_json
        ) VALUES (?, 'manual_upload', 'preview', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            created_by,
            len(files),
            analysis["records_read"],
            summary["recipes_new"],
            summary["recipes_updated"],
            summary["records_skipped"],
            len(analysis["errors"]),
            len(analysis["warnings"]) + len(summary["warnings"]),
            _json(summary),
            _json({"errors": analysis["errors"], "warnings": analysis["warnings"] + summary["warnings"]}),
        ),
    )
    batch_id = int(cur.lastrowid)
    batch_dir = staging_root() / str(batch_id)
    batch_dir.mkdir(parents=True, exist_ok=True)
    for (filename, raw), parsed in zip(files, analysis["files"]):
        safe_name = Path(filename).name or "upload.bin"
        stored = batch_dir / safe_name
        stored.write_bytes(raw)
        cur.execute(
            """
            INSERT INTO recipe_import_files (
                batch_id, filename, detected_type, sha256, byte_size, records_read, stored_path, ignored
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                safe_name,
                parsed.detected_type,
                parsed.sha256,
                parsed.byte_size,
                parsed.records_read,
                str(stored),
                1 if parsed.ignored else 0,
            ),
        )
    summary["batch_id"] = batch_id
    summary["status"] = "preview"
    summary["can_commit"] = bool(analysis["complete"])
    cur.execute(
        "UPDATE recipe_import_batches SET summary_json=? WHERE id=?",
        (_json(summary), batch_id),
    )
    return summary


def load_batch_files(cur, batch_id: int) -> list[tuple[str, bytes]]:
    cur.execute(
        "SELECT filename, stored_path FROM recipe_import_files WHERE batch_id=? ORDER BY id",
        (batch_id,),
    )
    files = []
    for row in cur.fetchall():
        path = Path(row_get(row, "stored_path") or "")
        files.append((row_get(row, "filename") or path.name, path.read_bytes()))
    return files


def build_preview_summary(cur, analysis: dict[str, Any]) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    existing = {
        row_get(r, "source_name"): row_dict(r)
        for r in _fetchall(cur, "SELECT id, source_name, current_version_id, description FROM recipes")
    }
    existing_hashes = {}
    for rec in existing.values():
        vid = rec.get("current_version_id")
        if vid:
            cur.execute("SELECT composition_hash FROM recipe_versions WHERE id=?", (vid,))
            row = cur.fetchone()
            existing_hashes[rec["source_name"]] = row_get(row, "composition_hash")

    catalog_groups = []
    mod_groups = []
    type10 = []
    type40 = []
    ignored = []
    for parsed in analysis["files"]:
        if parsed.ignored:
            ignored.append(parsed.filename)
            continue
        if parsed.detected_type in COMPOSITION_TYPES:
            groups = group_compositions(parsed)
            if parsed.detected_type == "recipe_catalog":
                catalog_groups.extend(groups)
            else:
                mod_groups.extend(groups)
        elif parsed.detected_type == "dispense_components":
            type10.extend(parsed.records)
        elif parsed.detected_type == "mix_complete":
            type40.extend(parsed.records)

    warnings: list[str] = []
    names_in_import: set[str] = set()
    fold_map: dict[str, set[str]] = defaultdict(set)

    def remember(name: str) -> None:
        names_in_import.add(name)
        fold_map[whitespace_fold(name)].add(name)

    identity_conflicts = []
    catalog_by_name: dict[str, list] = defaultdict(list)
    for group in catalog_groups:
        remember(group.source_name)
        catalog_by_name[group.source_name].append(group)
    for name, groups in catalog_by_name.items():
        hashes = {g.composition_hash for g in groups}
        if len(groups) > 1 and len(hashes) > 1:
            identity_conflicts.append(
                {
                    "source_name": name,
                    "reason": "Ta sama dokładna nazwa występuje wielokrotnie z różnym składem",
                    "variants": len(groups),
                }
            )

    for group in mod_groups:
        remember(group.source_name)

    unnamed_history = 0
    history_names = set()
    for item in type10:
        fields = item["fields"]
        name = exact_name(fields[6]) if len(fields) > 6 else ""
        if name == "":
            unnamed_history += 1
        else:
            remember(name)
            history_names.add(name)
    for item in type40:
        fields = item["fields"]
        name = exact_name(fields[6]) if len(fields) > 6 else ""
        if name:
            remember(name)
            history_names.add(name)

    for folded, originals in fold_map.items():
        if folded and len(originals) > 1:
            warnings.append(
                "Nazwy różniące się tylko spacjami pozostają osobnymi recepturami: "
                + " | ".join(repr(n) for n in sorted(originals))
            )

    recipes_new = 0
    recipes_updated = 0
    composition_changes = 0
    for name in names_in_import:
        if name not in existing:
            recipes_new += 1
        else:
            recipes_updated += 1
    for group in catalog_groups + mod_groups:
        prev = existing_hashes.get(group.source_name)
        if prev and prev != group.composition_hash:
            composition_changes += 1

    existing_batches = {
        row_get(r, "source_batch_id")
        for r in _fetchall(cur, "SELECT source_batch_id FROM dispense_batches")
    }
    incoming_batches = {item["fields"][7] for item in type10 if len(item["fields"]) == 15}
    new_batches = len(incoming_batches - existing_batches)
    skipped_batches = len(incoming_batches & existing_batches)

    catalog_names = {g.source_name for g in catalog_groups}
    absent = []
    if catalog_groups:
        for name, rec in existing.items():
            if name not in catalog_names and rec.get("status") != "absent_in_latest_export":
                absent.append(name)

    unmatched_history = sorted(n for n in history_names if n not in catalog_names and n not in {g.source_name for g in mod_groups})

    return {
        "files": [
            {
                "filename": pf.filename,
                "detected_type": pf.detected_type,
                "sha256": pf.sha256,
                "records_read": pf.records_read,
                "ignored": pf.ignored,
                "errors": pf.errors,
                "warnings": pf.warnings,
            }
            for pf in analysis["files"]
        ],
        "missing": analysis["missing"],
        "errors": analysis["errors"],
        "warnings": warnings,
        "recipes_new": recipes_new,
        "recipes_updated": recipes_updated,
        "composition_changes": composition_changes,
        "history_batches_new": new_batches,
        "history_batches_skipped": skipped_batches,
        "unnamed_history_rows": unnamed_history,
        "unmatched_history_names": unmatched_history[:50],
        "unmatched_history_count": len(unmatched_history),
        "absent_in_export": absent[:50],
        "absent_count": len(absent),
        "identity_conflicts": identity_conflicts,
        "ignored_files": ignored,
        "records_skipped": skipped_batches,
        "catalog_recipes": len(catalog_by_name),
        "mod_snapshots": len(mod_groups),
        "dispense_rows": len(type10),
        "mix_rows": len(type40),
        "can_commit": bool(analysis["complete"]),
    }


def commit_batch(cur, batch_id: int, *, actor: str) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    cur.execute("SELECT * FROM recipe_import_batches WHERE id=?", (batch_id,))
    batch = cur.fetchone()
    if not batch:
        raise ValueError("Nie znaleziono importu")
    status = row_get(batch, "status")
    if status == "committed":
        return _loads(row_get(batch, "report_json"), {"batch_id": batch_id, "status": "committed"})
    if status != "preview":
        raise ValueError("Ten import nie oczekuje na zatwierdzenie")

    files = load_batch_files(cur, batch_id)
    analysis = parse_upload_set(files)
    if not analysis["complete"]:
        raise ValueError("Zestaw jest niekompletny albo zawiera błędy — import wstrzymany")

    stats = {
        "recipes_new": 0,
        "recipes_updated": 0,
        "versions_new": 0,
        "history_new": 0,
        "history_skipped": 0,
        "mix_new": 0,
        "mix_skipped": 0,
        "ingredients_new": 0,
        "conflicts": 0,
        "absent": 0,
    }

    file_ids = {}
    cur.execute("SELECT id, filename FROM recipe_import_files WHERE batch_id=?", (batch_id,))
    for row in cur.fetchall():
        file_ids[row_get(row, "filename")] = row_get(row, "id")

    source_ids: dict[tuple[str, int], int] = {}
    for parsed in analysis["files"]:
        file_id = file_ids.get(parsed.filename)
        for item in parsed.records:
            fp = item.get("fingerprint") or f"{parsed.sha256}:{item['line_no']}"
            cur.execute(
                """
                INSERT INTO recipe_source_records (batch_id, file_id, line_no, record_type, fingerprint, raw_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (batch_id, file_id, item["line_no"], parsed.detected_type, fp, _json(item["fields"])),
            )
            source_ids[(parsed.filename, item["line_no"])] = int(cur.lastrowid)

    catalog_groups = []
    mod_groups = []
    type10_files = []
    type40_files = []
    for parsed in analysis["files"]:
        if parsed.ignored:
            continue
        if parsed.detected_type == "recipe_catalog":
            catalog_groups.extend(group_compositions(parsed))
        elif parsed.detected_type == "recipe_mod":
            mod_groups.extend(group_compositions(parsed))
        elif parsed.detected_type == "dispense_components":
            type10_files.append(parsed)
        elif parsed.detected_type == "mix_complete":
            type40_files.append(parsed)

    catalog_by_name: dict[str, list] = defaultdict(list)
    for group in catalog_groups:
        catalog_by_name[group.source_name].append(group)

    conflicted_names = set()
    for name, groups in catalog_by_name.items():
        hashes = {g.composition_hash for g in groups}
        if len(groups) > 1 and len(hashes) > 1:
            conflicted_names.add(name)
            cur.execute(
                """
                INSERT INTO recipe_identity_conflicts (source_name, batch_id, details_json, status)
                VALUES (?, ?, ?, 'open')
                """,
                (name, batch_id, _json({"variants": [
                    {"hash": g.composition_hash, "description": g.description, "order": g.source_order}
                    for g in groups
                ]})),
            )
            stats["conflicts"] += 1

    for name, groups in catalog_by_name.items():
        group = groups[-1]
        created = _ensure_recipe(cur, name, group.description, batch_id, "catalog")
        stats["recipes_new" if created else "recipes_updated"] += 1
        _store_identifiers(cur, name, group.description)
        for component in group.components:
            if _ensure_ingredient(cur, component["code"], component["description"], batch_id):
                stats["ingredients_new"] += 1
        if name in conflicted_names:
            _set_recipe_status(cur, name, "identity_conflict", "incomplete")
            continue
        if _append_version(cur, name, group, batch_id):
            stats["versions_new"] += 1

    for group in mod_groups:
        created = _ensure_recipe(cur, group.source_name, group.description, batch_id, "mod")
        if created:
            stats["recipes_new"] += 1
        _store_identifiers(cur, group.source_name, group.description)
        for component in group.components:
            if _ensure_ingredient(cur, component["code"], component["description"], batch_id):
                stats["ingredients_new"] += 1
        if group.source_name in conflicted_names:
            continue
        if _append_version(cur, group.source_name, group, batch_id):
            stats["versions_new"] += 1

    recipe_ids = {
        row_get(r, "source_name"): row_get(r, "id")
        for r in _fetchall(cur, "SELECT id, source_name FROM recipes")
    }

    pending_mix: list[dict[str, Any]] = []
    for parsed in type10_files:
        for item in parsed.records:
            fields = item["fields"]
            name = exact_name(fields[6])
            if name:
                created = _ensure_recipe(cur, name, "", batch_id, "history")
                if created:
                    stats["recipes_new"] += 1
                    recipe_ids[name] = _recipe_id(cur, name)
                _store_identifiers(cur, name, "")
            if _ensure_ingredient(cur, fields[9].strip(), "", batch_id):
                stats["ingredients_new"] += 1
            inserted = _upsert_dispense_line(
                cur,
                fields,
                item,
                recipe_ids.get(name),
                source_ids.get((parsed.filename, item["line_no"])),
                batch_id,
            )
            if inserted:
                stats["history_new"] += 1
            else:
                stats["history_skipped"] += 1

    for parsed in type40_files:
        for item in parsed.records:
            fields = item["fields"]
            name = exact_name(fields[6])
            if name:
                created = _ensure_recipe(cur, name, "", batch_id, "history")
                if created:
                    stats["recipes_new"] += 1
                    recipe_ids[name] = _recipe_id(cur, name)
            pending_mix.append(
                {
                    "fields": fields,
                    "fingerprint": item.get("fingerprint"),
                    "recipe_id": recipe_ids.get(name),
                    "source_record_id": source_ids.get((parsed.filename, item["line_no"])),
                }
            )

    _link_mix_events(cur, pending_mix, stats)
    _refresh_history_counts(cur)

    if catalog_groups:
        catalog_names = set(catalog_by_name)
        cur.execute("SELECT id, source_name, status FROM recipes")
        for row in cur.fetchall():
            name = row_get(row, "source_name")
            if name not in catalog_names and row_get(row, "status") != "identity_conflict":
                cur.execute(
                    "UPDATE recipes SET status=?, last_updated_at=? WHERE id=?",
                    ("absent_in_latest_export", local_datetime_str(), row_get(row, "id")),
                )
                stats["absent"] += 1
            elif name in catalog_names and row_get(row, "status") == "absent_in_latest_export":
                cur.execute(
                    "UPDATE recipes SET status=? WHERE id=?",
                    ("active", row_get(row, "id")),
                )

    _mark_links_for_reverification(cur)

    report = {
        "batch_id": batch_id,
        "status": "committed",
        "actor": actor,
        "committed_at": local_datetime_str(),
        "stats": stats,
        "errors": analysis["errors"],
        "warnings": analysis["warnings"],
    }
    cur.execute(
        """
        UPDATE recipe_import_batches
        SET status='committed', committed_at=?, records_new=?, records_updated=?,
            records_skipped=?, report_json=?
        WHERE id=?
        """,
        (
            local_datetime_str(),
            stats["recipes_new"] + stats["history_new"] + stats["versions_new"],
            stats["recipes_updated"],
            stats["history_skipped"] + stats["mix_skipped"],
            _json(report),
            batch_id,
        ),
    )
    return report


def _fetchall(cur, sql: str, params: tuple = ()):
    cur.execute(sql, params)
    return cur.fetchall()


def _recipe_id(cur, name: str) -> int | None:
    cur.execute("SELECT id FROM recipes WHERE source_name=?", (name,))
    row = cur.fetchone()
    return row_get(row, "id") if row else None


def _ensure_recipe(cur, name: str, description: str, batch_id: int, source: str) -> bool:
    cur.execute("SELECT id, description, source_summary FROM recipes WHERE source_name=?", (name,))
    row = cur.fetchone()
    now = local_datetime_str()
    if row:
        desc = description if description.strip() else row_get(row, "description")
        summary = row_get(row, "source_summary") or ""
        if source not in summary.split(","):
            summary = ",".join([p for p in [summary, source] if p])
        cur.execute(
            """
            UPDATE recipes
            SET description=?, last_seen_batch_id=?, last_updated_at=?, source_summary=?
            WHERE id=?
            """,
            (desc, batch_id, now, summary, row_get(row, "id")),
        )
        return False
    cur.execute(
        """
        INSERT INTO recipes (
            source_name, description, status, completeness, first_seen_batch_id,
            last_seen_batch_id, first_seen_at, last_updated_at, source_summary
        ) VALUES (?, ?, 'active', 'incomplete', ?, ?, ?, ?, ?)
        """,
        (name, description, batch_id, batch_id, now, now, source),
    )
    return True


def _set_recipe_status(cur, name: str, status: str, completeness: str) -> None:
    cur.execute(
        "UPDATE recipes SET status=?, completeness=? WHERE source_name=?",
        (status, completeness, name),
    )


def _store_identifiers(cur, name: str, description: str) -> None:
    recipe_id = _recipe_id(cur, name)
    if not recipe_id:
        return
    pairs = [("source_name", name, "source_name")]
    for token in artwork_tokens(name):
        pairs.append(("artwork_token", token, "recipe_name"))
    for token in artwork_tokens(description):
        pairs.append(("artwork_token", token, "recipe_description"))
    for token in sap_tokens(description, name):
        pairs.append(("sap_token", token, "recipe_description"))
    for kind, value, source in pairs:
        cur.execute(
            """
            SELECT id FROM recipe_identifiers
            WHERE recipe_id=? AND kind=? AND value=? AND source=?
            """,
            (recipe_id, kind, value, source),
        )
        if not cur.fetchone():
            cur.execute(
                """
                INSERT INTO recipe_identifiers (recipe_id, kind, value, source, confirmed)
                VALUES (?, ?, ?, ?, 0)
                """,
                (recipe_id, kind, value, source),
            )


def _ensure_ingredient(cur, code: str, description: str, batch_id: int) -> bool:
    code = (code or "").strip()
    if not code:
        return False
    cur.execute("SELECT id, description FROM recipe_ingredients WHERE code=?", (code,))
    row = cur.fetchone()
    now = local_datetime_str()
    if row:
        desc = description.strip() or row_get(row, "description")
        cur.execute(
            """
            UPDATE recipe_ingredients
            SET description=?, last_seen_batch_id=?, last_seen_at=?
            WHERE id=?
            """,
            (desc, batch_id, now, row_get(row, "id")),
        )
        return False
    cur.execute(
        """
        INSERT INTO recipe_ingredients (code, description, first_seen_batch_id, last_seen_batch_id)
        VALUES (?, ?, ?, ?)
        """,
        (code, description.strip(), batch_id, batch_id),
    )
    return True


def _append_version(cur, name: str, group, batch_id: int) -> bool:
    recipe_id = _recipe_id(cur, name)
    if not recipe_id:
        return False
    cur.execute(
        """
        SELECT id, composition_hash, version_no FROM recipe_versions
        WHERE recipe_id=? ORDER BY version_no DESC
        """,
        (recipe_id,),
    )
    rows = cur.fetchall()
    if rows and row_get(rows[0], "composition_hash") == group.composition_hash:
        cur.execute(
            "UPDATE recipes SET current_version_id=?, completeness=? WHERE id=?",
            (row_get(rows[0], "id"), group.completeness, recipe_id),
        )
        return False
    version_no = (row_get(rows[0], "version_no") + 1) if rows else 1
    cur.execute(
        """
        INSERT INTO recipe_versions (
            recipe_id, version_no, composition_hash, source_kind, source_batch_id,
            source_file, source_order, percent_sum, component_count, completeness
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            recipe_id,
            version_no,
            group.composition_hash,
            group.source_kind,
            batch_id,
            group.source_file,
            group.source_order,
            group.percent_sum,
            len(group.components),
            group.completeness,
        ),
    )
    version_id = int(cur.lastrowid)
    for component in group.components:
        cur.execute(
            """
            INSERT INTO recipe_version_components (
                version_id, seq, ingredient_code, ingredient_description, percent,
                raw_field_a, raw_field_b, swapped
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                component["seq"],
                component["code"],
                component["description"],
                component["percent"],
                component["raw_field_a"],
                component["raw_field_b"],
                1 if component["swapped"] else 0,
            ),
        )
    cur.execute(
        """
        UPDATE recipes
        SET current_version_id=?, completeness=?, last_updated_at=?
        WHERE id=?
        """,
        (version_id, group.completeness, local_datetime_str(), recipe_id),
    )
    return True


def _upsert_dispense_line(cur, fields, item, recipe_id, source_record_id, batch_id) -> bool:
    fp = item.get("fingerprint")
    cur.execute("SELECT id FROM dispense_lines WHERE fingerprint=?", (fp,))
    if cur.fetchone():
        return False
    source_batch_id = fields[7]
    cur.execute("SELECT id FROM dispense_batches WHERE source_batch_id=?", (source_batch_id,))
    batch_row = cur.fetchone()
    occurred = _history_dt(fields[1], fields[2])
    parent = fields[5] if fields[5] not in ("", "0") else None
    if not batch_row:
        cur.execute(
            """
            INSERT INTO dispense_batches (
                source_batch_id, recipe_id, recipe_name, parent_source_batch_id, is_correction,
                started_at, ended_at, operator, line_count, first_batch_id, last_batch_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                source_batch_id,
                recipe_id,
                exact_name(fields[6]),
                parent,
                1 if parent else 0,
                occurred,
                occurred,
                fields[14],
                batch_id,
                batch_id,
            ),
        )
        dispense_batch_id = int(cur.lastrowid)
    else:
        dispense_batch_id = row_get(batch_row, "id")
        cur.execute(
            """
            UPDATE dispense_batches
            SET ended_at=?, last_batch_id=?, recipe_id=COALESCE(recipe_id, ?),
                recipe_name=CASE WHEN recipe_name IS NULL OR recipe_name='' THEN ? ELSE recipe_name END
            WHERE id=?
            """,
            (occurred, batch_id, recipe_id, exact_name(fields[6]), dispense_batch_id),
        )
    cur.execute(
        """
        INSERT INTO dispense_lines (
            dispense_batch_id, recipe_id, fingerprint, dispensed_at, ingredient_code,
            ingredient_lot, qty_target, qty_actual, operator, source_record_id, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            dispense_batch_id,
            recipe_id,
            fp,
            occurred,
            fields[9].strip(),
            fields[10].strip(),
            _float(fields[11]),
            _float(fields[12]),
            fields[14],
            source_record_id,
            _json(fields),
        ),
    )
    cur.execute(
        "UPDATE dispense_batches SET line_count = line_count + 1 WHERE id=?",
        (dispense_batch_id,),
    )
    return True


def _link_mix_events(cur, pending_mix: list[dict[str, Any]], stats: dict[str, int]) -> None:
    cur.execute(
        "SELECT id, source_batch_id, recipe_name, started_at, ended_at, parent_source_batch_id FROM dispense_batches"
    )
    batches = rows_dict(cur.fetchall())
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_source = {b["source_batch_id"]: b for b in batches}
    for batch in batches:
        by_name[exact_name(batch.get("recipe_name"))].append(batch)

    used_batch_ids: set[int] = set()
    for event in pending_mix:
        fp = event["fingerprint"]
        cur.execute("SELECT id FROM mix_events WHERE fingerprint=?", (fp,))
        if cur.fetchone():
            stats["mix_skipped"] += 1
            continue
        fields = event["fields"]
        name = exact_name(fields[6])
        occurred = _history_dt(fields[1], fields[2])
        parent = fields[5] if fields[5] not in ("", "0") else None
        linked = None
        quality = "unlinked"
        if parent and parent in by_source:
            linked = by_source[parent]
            quality = "parent_batch"
        else:
            candidates = []
            for batch in by_name.get(name, []):
                if batch["id"] in used_batch_ids:
                    continue
                end = batch.get("ended_at") or batch.get("started_at") or ""
                if end and occurred and end[:10] == occurred[:10] and end <= occurred:
                    candidates.append(batch)
            candidates.sort(key=lambda b: b.get("ended_at") or "")
            if len(candidates) == 1:
                linked = candidates[0]
                quality = "name_time"
            elif len(candidates) > 1:
                linked = candidates[-1]
                quality = "name_time_ambiguous"
        dispense_batch_id = linked["id"] if linked else None
        if linked:
            used_batch_ids.add(linked["id"])
        cur.execute(
            """
            INSERT INTO mix_events (
                fingerprint, recipe_id, recipe_name, dispense_batch_id, parent_source_batch_id,
                occurred_at, container, status_code, extra_value, operator, link_quality,
                source_record_id, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fp,
                event["recipe_id"],
                name,
                dispense_batch_id,
                parent,
                occurred,
                fields[7],
                fields[11],
                fields[12],
                fields[14],
                quality,
                event["source_record_id"],
                _json(fields),
            ),
        )
        stats["mix_new"] += 1


def _refresh_history_counts(cur) -> None:
    cur.execute(
        """
        UPDATE recipes SET history_count = (
            SELECT COUNT(*) FROM dispense_batches WHERE dispense_batches.recipe_id = recipes.id
        )
        """
    )


def _mark_links_for_reverification(cur) -> None:
    cur.execute(
        """
        SELECT l.id, l.recipe_id, l.recipe_version_id, r.current_version_id
        FROM recipe_warehouse_links l
        JOIN recipes r ON r.id = l.recipe_id
        WHERE l.status='active'
        """
    )
    for row in cur.fetchall():
        if row_get(row, "recipe_version_id") != row_get(row, "current_version_id"):
            cur.execute(
                "UPDATE recipe_warehouse_links SET status=? WHERE id=?",
                ("needs_reverification", row_get(row, "id")),
            )


def list_batches(cur, limit: int = 30) -> list[dict[str, Any]]:
    ensure_recipe_tables(cur)
    cur.execute(
        """
        SELECT * FROM recipe_import_batches
        ORDER BY id DESC LIMIT ?
        """,
        (limit,),
    )
    out = []
    for row in cur.fetchall():
        item = row_dict(row)
        item["summary"] = _loads(item.get("summary_json"), {})
        item["report"] = _loads(item.get("report_json"), {})
        out.append(item)
    return out


def get_batch(cur, batch_id: int) -> dict[str, Any] | None:
    ensure_recipe_tables(cur)
    cur.execute("SELECT * FROM recipe_import_batches WHERE id=?", (batch_id,))
    row = cur.fetchone()
    if not row:
        return None
    item = row_dict(row)
    item["summary"] = _loads(item.get("summary_json"), {})
    item["report"] = _loads(item.get("report_json"), {})
    cur.execute("SELECT * FROM recipe_import_files WHERE batch_id=? ORDER BY id", (batch_id,))
    item["files"] = rows_dict(cur.fetchall())
    return item
