"""Import v2 plików dyspensera: jeden dropzone, dowolny plik, dowolna kolejność.

- autodetekcja typu ze struktury (katalog / MOD / typ 10/11/12/40),
- żaden plik nie jest obowiązkowy, bez preview→commit,
- idempotencja: hash pliku (ponowny upload = 0 zmian) + fingerprint wiersza historii,
- bez blobów plików w bazie, wstawki partiami (lekkie dla Rendera),
- tożsamość receptury znormalizowana, wersje składu z datą i źródłem,
  MOD dokłada wersję, nie nadpisuje katalogu; receptury tylko z historii
  tworzone automatycznie jako robocze ze składem z ostatniej partii,
- po imporcie automatyczne przeliczenie powiązań magazynu.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from services.recipes.automatch import rebuild_links
from services.recipes.dbutil import bulk_execute, row_get, rows_dict
from services.recipes.identity import (
    artwork_tokens,
    color_code,
    composition_hash,
    fingerprint,
    normalize_name,
    sap_tokens,
)
from services.recipes.parse import COMPOSITION_TYPES, group_compositions, parse_file, stamp_history_fingerprints
from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import rebuild_similarity
from time_utils import local_datetime_str

TYPE_LABELS = {
    "recipe_catalog": "katalog receptur",
    "recipe_mod": "MOD (modyfikacje)",
    "dispense_components": "historia dozowania (typ 10)",
    "mix_complete": "zakończenie mieszania (typ 40)",
    "dispense_refill": "uzupełnianie składników (typ 11)",
    "dispense_adjust": "korekty (typ 12)",
    "unknown": "nierozpoznany",
}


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


class _Store:
    """Cache + wsadowe zapisy jednego importu."""

    def __init__(self, cur, batch_id: int):
        self.cur = cur
        self.batch_id = batch_id
        self.now = local_datetime_str()
        cur.execute(
            "SELECT id, source_name, normalized_name, description, source_summary, status, current_version_id FROM recipes"
        )
        self.recipes: dict[str, dict[str, Any]] = {}
        for row in rows_dict(cur.fetchall()):
            key = row.get("normalized_name") or normalize_name(row.get("source_name"))
            self.recipes.setdefault(key, row)
        cur.execute("SELECT recipe_id, composition_hash, version_no, source_kind FROM recipe_versions")
        self.version_hashes: dict[int, set[str]] = defaultdict(set)
        self.version_max: dict[int, int] = defaultdict(int)
        self.has_catalog_version: set[int] = set()
        for row in cur.fetchall():
            rid = int(row_get(row, "recipe_id"))
            self.version_hashes[rid].add(row_get(row, "composition_hash"))
            self.version_max[rid] = max(self.version_max[rid], int(row_get(row, "version_no") or 0))
            if row_get(row, "source_kind") == "catalog":
                self.has_catalog_version.add(rid)
        cur.execute("SELECT code FROM recipe_ingredients")
        self.ingredients = {row_get(r, "code") for r in cur.fetchall()}
        cur.execute("SELECT recipe_id, kind, value, source FROM recipe_identifiers")
        self.identifiers = {
            (int(row_get(r, "recipe_id")), row_get(r, "kind"), row_get(r, "value"), row_get(r, "source"))
            for r in cur.fetchall()
        }
        cur.execute("SELECT fingerprint FROM dispense_lines")
        self.line_fps = {row_get(r, "fingerprint") for r in cur.fetchall()}
        cur.execute("SELECT fingerprint FROM mix_events")
        self.mix_fps = {row_get(r, "fingerprint") for r in cur.fetchall()}
        cur.execute("SELECT id, source_batch_id FROM dispense_batches")
        self.dispense_batches = {row_get(r, "source_batch_id"): int(row_get(r, "id")) for r in cur.fetchall()}
        self.pending_identifiers: list[tuple] = []
        self.pending_ingredients: dict[str, str] = {}
        self.stats = defaultdict(int)

    # -- receptury ---------------------------------------------------------
    def ensure_recipe(self, name: str, description: str, source: str) -> dict[str, Any]:
        key = normalize_name(name)
        rec = self.recipes.get(key)
        if rec:
            summary = rec.get("source_summary") or ""
            if source not in summary.split(","):
                summary = ",".join([p for p in [summary, source] if p])
                rec["source_summary"] = summary
            desc = description.strip() or rec.get("description") or ""
            if desc != (rec.get("description") or "") or not rec.get("normalized_name"):
                rec["description"] = desc
                self.cur.execute(
                    "UPDATE recipes SET description=?, normalized_name=?, color_code=?, "
                    "source_summary=?, last_seen_batch_id=?, last_updated_at=? WHERE id=?",
                    (desc, key, color_code(name), summary, self.batch_id, self.now, rec["id"]),
                )
            return rec
        display = " ".join((name or "").split())
        self.cur.execute(
            """
            INSERT INTO recipes (
                source_name, normalized_name, color_code, description, status, completeness,
                first_seen_batch_id, last_seen_batch_id, first_seen_at, last_updated_at, source_summary
            ) VALUES (?, ?, ?, ?, 'active', 'incomplete', ?, ?, ?, ?, ?)
            """,
            (display, key, color_code(name), description.strip(), self.batch_id, self.batch_id,
             self.now, self.now, source),
        )
        rec = {
            "id": int(self.cur.lastrowid), "source_name": display, "normalized_name": key,
            "description": description.strip(), "source_summary": source,
            "status": "active", "current_version_id": None,
        }
        self.recipes[key] = rec
        self.stats["recipes_new"] += 1
        if source == "history":
            self.stats["recipes_from_history"] += 1
        return rec

    def store_identifiers(self, rec: dict[str, Any], name: str, description: str) -> None:
        rid = int(rec["id"])
        pairs = [("source_name", name, "source_name")]
        pairs += [("artwork_token", t, "recipe_name") for t in artwork_tokens(name)]
        pairs += [("artwork_token", t, "recipe_description") for t in artwork_tokens(description)]
        pairs += [("sap_token", t, "recipe_description") for t in sap_tokens(description, name)]
        for kind, value, source in pairs:
            key = (rid, kind, value, source)
            if key not in self.identifiers:
                self.identifiers.add(key)
                self.pending_identifiers.append((rid, kind, value, source))

    def ensure_ingredient(self, code: str, description: str) -> None:
        code = (code or "").strip()
        if code and code not in self.ingredients and code not in self.pending_ingredients:
            self.pending_ingredients[code] = (description or "").strip()
            self.stats["ingredients_new"] += 1

    def append_version(self, rec, group, *, source_date: str = "", make_current: bool) -> bool:
        rid = int(rec["id"])
        if group.composition_hash in self.version_hashes[rid]:
            return False
        self.version_hashes[rid].add(group.composition_hash)
        version_no = self.version_max[rid] + 1
        self.version_max[rid] = version_no
        self.cur.execute(
            """
            INSERT INTO recipe_versions (
                recipe_id, version_no, composition_hash, source_kind, source_batch_id,
                source_file, source_order, percent_sum, component_count, completeness, source_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (rid, version_no, group.composition_hash, group.source_kind, self.batch_id,
             group.source_file, group.source_order, group.percent_sum,
             len(group.components), group.completeness, source_date or None),
        )
        version_id = int(self.cur.lastrowid)
        bulk_execute(
            self.cur,
            """
            INSERT INTO recipe_version_components (
                version_id, seq, ingredient_code, ingredient_description, percent,
                raw_field_a, raw_field_b, swapped
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (version_id, c["seq"], c["code"], c["description"], c["percent"],
                 c["raw_field_a"], c["raw_field_b"], 1 if c["swapped"] else 0)
                for c in group.components
            ],
        )
        if group.source_kind == "catalog":
            self.has_catalog_version.add(rid)
        if make_current or not rec.get("current_version_id"):
            rec["current_version_id"] = version_id
            self.cur.execute(
                "UPDATE recipes SET current_version_id=?, completeness=?, last_updated_at=? WHERE id=?",
                (version_id, group.completeness, self.now, rid),
            )
        self.stats["versions_new"] += 1
        return True

    def flush_pending(self) -> None:
        if self.pending_ingredients:
            bulk_execute(
                self.cur,
                "INSERT INTO recipe_ingredients (code, description, first_seen_batch_id, last_seen_batch_id) VALUES (?, ?, ?, ?)",
                [(c, d, self.batch_id, self.batch_id) for c, d in self.pending_ingredients.items()],
            )
            self.ingredients.update(self.pending_ingredients)
            self.pending_ingredients = {}
        if self.pending_identifiers:
            bulk_execute(
                self.cur,
                "INSERT INTO recipe_identifiers (recipe_id, kind, value, source, confirmed) VALUES (?, ?, ?, ?, 0)",
                self.pending_identifiers,
            )
            self.pending_identifiers = []


class _Group:
    """Grupa składu zgodna z CompositionGroup (dla wersji z historii)."""

    def __init__(self, name, components, source_kind, source_file="historia"):
        self.source_name = name
        self.description = ""
        self.source_kind = source_kind
        self.source_file = source_file
        self.source_order = 0
        self.components = components
        self.percent_sum = round(sum(c["percent"] for c in components), 4)
        self.composition_hash = composition_hash((c["code"], c["percent"]) for c in components)
        self.completeness = "complete" if components and abs(self.percent_sum - 100) <= 1.0 else "incomplete"


def import_files(cur, files: list[tuple[str, bytes]], *, actor: str, rematch: bool = True) -> dict[str, Any]:
    """Importuj dowolne pliki dyspensera. Zwraca podsumowanie po polsku."""
    ensure_recipe_tables(cur)
    if not files:
        raise ValueError("Nie wybrano plików")
    cur.execute("SELECT sha256 FROM recipe_import_files")
    known_hashes = {row_get(r, "sha256") for r in cur.fetchall()}

    parsed_files = []
    results = []
    for filename, raw in files:
        parsed = parse_file(filename, raw)
        if parsed.sha256 in known_hashes:
            results.append({"filename": filename, "type": parsed.detected_type,
                            "label": TYPE_LABELS.get(parsed.detected_type, parsed.detected_type),
                            "records": parsed.records_read, "skipped": True,
                            "note": "ten sam plik był już importowany — bez zmian"})
            continue
        if parsed.detected_type == "unknown" or parsed.errors:
            results.append({"filename": filename, "type": parsed.detected_type,
                            "label": TYPE_LABELS.get(parsed.detected_type, parsed.detected_type),
                            "records": parsed.records_read, "skipped": True,
                            "note": "; ".join(parsed.errors[:3]) or "nierozpoznana struktura"})
            continue
        known_hashes.add(parsed.sha256)
        parsed_files.append(parsed)
        results.append({"filename": filename, "type": parsed.detected_type,
                        "label": TYPE_LABELS.get(parsed.detected_type, parsed.detected_type),
                        "records": parsed.records_read, "skipped": False, "note": ""})

    cur.execute(
        """
        INSERT INTO recipe_import_batches (
            created_by, source_kind, status, file_count, records_read, committed_at
        ) VALUES (?, 'simple_import', 'committed', ?, ?, ?)
        """,
        (actor, len(files), sum(p.records_read for p in parsed_files), local_datetime_str()),
    )
    batch_id = int(cur.lastrowid)
    for parsed in parsed_files:
        cur.execute(
            """
            INSERT INTO recipe_import_files (
                batch_id, filename, detected_type, sha256, byte_size, records_read, stored_path, ignored, content
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL)
            """,
            (batch_id, parsed.filename, parsed.detected_type, parsed.sha256,
             parsed.byte_size, parsed.records_read, 1 if parsed.ignored else 0),
        )

    store = _Store(cur, batch_id)
    # Kolejność: katalog -> MOD -> historia, niezależnie od kolejności uploadu.
    order = {"recipe_catalog": 0, "recipe_mod": 1, "dispense_components": 2, "mix_complete": 3}
    for parsed in sorted(parsed_files, key=lambda p: order.get(p.detected_type, 9)):
        if parsed.detected_type in COMPOSITION_TYPES:
            _import_composition(store, parsed)
        elif parsed.detected_type == "dispense_components":
            _import_type10(store, parsed)
        elif parsed.detected_type == "mix_complete":
            _import_type40(store, parsed)
        else:  # typ 11/12: rozpoznane, bez receptury — odkładamy z komunikatem
            store.stats["ignored_records"] += parsed.records_read
    store.flush_pending()
    _refresh_history(store)

    stats = dict(store.stats)
    summary = {
        "batch_id": batch_id,
        "files": results,
        "stats": stats,
        "recipes_new": stats.get("recipes_new", 0),
        "recipes_from_history": stats.get("recipes_from_history", 0),
        "versions_new": stats.get("versions_new", 0),
        "history_new": stats.get("history_new", 0),
        "history_skipped": stats.get("history_skipped", 0),
        "mix_new": stats.get("mix_new", 0),
    }
    if rematch:
        summary["matching"] = rebuild_links(cur)
        # Grupy podobieństwa liczymy tu (po imporcie), nie w widoku GET.
        summary["similarity"] = rebuild_similarity(cur)
    cur.execute(
        "UPDATE recipe_import_batches SET records_new=?, records_skipped=?, summary_json=?, report_json=? WHERE id=?",
        (summary["recipes_new"] + summary["versions_new"] + summary["history_new"],
         summary["history_skipped"], json.dumps(summary, ensure_ascii=False, default=str),
         json.dumps(summary, ensure_ascii=False, default=str), batch_id),
    )
    return summary


def _import_composition(store: _Store, parsed) -> None:
    is_catalog = parsed.detected_type == "recipe_catalog"
    # Dla katalogu ta sama nazwa może wystąpić kilka razy — ostatnia grupa wygrywa,
    # wcześniejsze warianty zapisujemy jako wersje tylko z MOD.
    groups = group_compositions(parsed)
    if is_catalog:
        last: dict[str, Any] = {}
        for group in groups:
            last[normalize_name(group.source_name)] = group
        groups = list(last.values())
    for group in groups:
        rec = store.ensure_recipe(group.source_name, group.description, group.source_kind)
        store.store_identifiers(rec, group.source_name, group.description)
        for comp in group.components:
            store.ensure_ingredient(comp["code"], comp["description"])
        # Katalog ustawia bieżący skład; MOD tylko dokłada wersję/wariant.
        store.append_version(rec, group, make_current=is_catalog)


def _import_type10(store: _Store, parsed) -> None:
    stamp_history_fingerprints(parsed)
    new_lines: list[tuple] = []
    new_batches: dict[str, tuple] = {}
    # Ostatnia partia per receptura -> skład obserwowany.
    latest_batch: dict[str, str] = {}
    batch_components: dict[str, list[dict[str, Any]]] = defaultdict(list)
    batch_recipe: dict[str, str] = {}
    last_seen: dict[str, str] = {}

    for item in parsed.records:
        fields = item["fields"]
        if len(fields) != 15:
            continue
        name = fields[6]
        occurred = _history_dt(fields[1], fields[2])
        rec = store.ensure_recipe(name, "", "history") if name.strip() else None
        if rec:
            store.store_identifiers(rec, name, "")
            key = normalize_name(name)
            if occurred > last_seen.get(key, ""):
                last_seen[key] = occurred
                latest_batch[key] = fields[7]
            batch_recipe[fields[7]] = name
        store.ensure_ingredient(fields[9], "")
        qty_target = _float(fields[11])
        if fields[9].strip():
            batch_components[fields[7]].append(
                {"code": fields[9].strip(), "qty": qty_target, "name": name}
            )
        fp = item.get("fingerprint") or fingerprint(parsed.detected_type, *fields)
        if fp in store.line_fps:
            store.stats["history_skipped"] += 1
            continue
        store.line_fps.add(fp)
        source_batch_id = fields[7]
        if source_batch_id not in store.dispense_batches and source_batch_id not in new_batches:
            parent = fields[5] if fields[5] not in ("", "0") else None
            new_batches[source_batch_id] = (
                source_batch_id, int(rec["id"]) if rec else None, name, parent,
                1 if parent else 0, occurred, occurred, fields[14], 0,
                store.batch_id, store.batch_id,
            )
        new_lines.append((source_batch_id, int(rec["id"]) if rec else None, fp, occurred,
                          fields[9].strip(), fields[10].strip(), qty_target,
                          _float(fields[12]), fields[14], None, json.dumps(fields, ensure_ascii=False)))
        store.stats["history_new"] += 1

    if new_batches:
        bulk_execute(
            store.cur,
            """
            INSERT INTO dispense_batches (
                source_batch_id, recipe_id, recipe_name, parent_source_batch_id, is_correction,
                started_at, ended_at, operator, line_count, first_batch_id, last_batch_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            list(new_batches.values()),
        )
        store.cur.execute("SELECT id, source_batch_id FROM dispense_batches")
        store.dispense_batches = {row_get(r, "source_batch_id"): int(row_get(r, "id")) for r in store.cur.fetchall()}
    if new_lines:
        bulk_execute(
            store.cur,
            """
            INSERT INTO dispense_lines (
                dispense_batch_id, recipe_id, fingerprint, dispensed_at, ingredient_code,
                ingredient_lot, qty_target, qty_actual, operator, source_record_id, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (store.dispense_batches.get(sb), rid, fp, occ, code, lot, qt, qa, op, srid, raw)
                for (sb, rid, fp, occ, code, lot, qt, qa, op, srid, raw) in new_lines
            ],
        )
    # Skład obserwowany z ostatniej partii + ostatnie dozowanie.
    for key, batch_id_src in latest_batch.items():
        rec = store.recipes.get(key)
        if not rec:
            continue
        comps_raw = batch_components.get(batch_id_src, [])
        total = sum(c["qty"] for c in comps_raw)
        if comps_raw and total > 0:
            components = [
                {"seq": i + 1, "code": c["code"], "description": "",
                 "percent": round(c["qty"] / total * 100, 4),
                 "raw_field_a": c["code"], "raw_field_b": "", "swapped": False}
                for i, c in enumerate(comps_raw)
            ]
            group = _Group(rec["source_name"], components, "history")
            # Historia nie nadpisuje składu katalogowego; dla receptur tylko
            # z historii staje się bieżącą wersją.
            store.append_version(
                rec, group, source_date=last_seen.get(key, "")[:10],
                make_current=int(rec["id"]) not in store.has_catalog_version,
            )
        store.cur.execute(
            "UPDATE recipes SET last_dispensed_at=? WHERE id=? AND COALESCE(last_dispensed_at,'') < ?",
            (last_seen[key], rec["id"], last_seen[key]),
        )


def _import_type40(store: _Store, parsed) -> None:
    stamp_history_fingerprints(parsed)
    rows = []
    for item in parsed.records:
        fields = item["fields"]
        if len(fields) != 15:
            continue
        name = fields[6]
        rec = store.ensure_recipe(name, "", "history") if name.strip() else None
        if rec:
            store.store_identifiers(rec, name, "")
        fp = item.get("fingerprint") or fingerprint(parsed.detected_type, *fields)
        if fp in store.mix_fps:
            store.stats["mix_skipped"] += 1
            continue
        store.mix_fps.add(fp)
        occurred = _history_dt(fields[1], fields[2])
        parent = fields[5] if fields[5] not in ("", "0") else None
        rows.append((
            fp, int(rec["id"]) if rec else None, name,
            store.dispense_batches.get(parent) if parent else None, parent,
            occurred, fields[7], fields[11], fields[12], fields[14],
            "parent_batch" if parent else "unlinked", None,
            json.dumps(fields, ensure_ascii=False),
        ))
        store.stats["mix_new"] += 1
        if rec and occurred:
            store.cur.execute(
                "UPDATE recipes SET last_dispensed_at=? WHERE id=? AND COALESCE(last_dispensed_at,'') < ?",
                (occurred, rec["id"], occurred),
            )
    bulk_execute(
        store.cur,
        """
        INSERT INTO mix_events (
            fingerprint, recipe_id, recipe_name, dispense_batch_id, parent_source_batch_id,
            occurred_at, container, status_code, extra_value, operator, link_quality,
            source_record_id, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _refresh_history(store: _Store) -> None:
    store.cur.execute(
        """
        UPDATE recipes SET history_count = (
            SELECT COUNT(*) FROM dispense_batches WHERE dispense_batches.recipe_id = recipes.id
        )
        """
    )
