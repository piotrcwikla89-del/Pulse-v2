"""Odczyty rejestru receptur dla panelu administratora."""

from __future__ import annotations

import json
from typing import Any

from services.recipes.dbutil import row_dict, row_get, rows_dict
from services.recipes.matching import active_link_for_farba, candidates_for_farba
from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import aggregated_composition


STATUS_LABELS = {
    "unlinked": "Niepowiązana",
    "exact_pending": "Dokładne dopasowanie – oczekuje na zatwierdzenie",
    "suggested": "Sugerowane dopasowanie – wymaga weryfikacji",
    "manual": "Powiązana ręcznie",
    "approved_suggestion": "Powiązana po zatwierdzeniu sugestii",
    "conflict": "Konflikt dopasowania",
    "incomplete": "Dane niekompletne",
    "needs_reverification": "Powiązanie wymaga ponownej weryfikacji",
}


def recipe_link_status(cur, recipe_id: int) -> dict[str, Any]:
    cur.execute("SELECT completeness, status FROM recipes WHERE id=?", (recipe_id,))
    recipe = cur.fetchone()
    completeness = row_get(recipe, "completeness")
    cur.execute(
        """
        SELECT * FROM recipe_warehouse_links
        WHERE recipe_id=? AND status IN ('active', 'needs_reverification')
        ORDER BY id DESC
        """,
        (recipe_id,),
    )
    links = rows_dict(cur.fetchall())
    if any(l.get("status") == "needs_reverification" for l in links):
        key = "needs_reverification"
    elif links:
        origin = links[0].get("link_origin")
        key = "manual" if origin == "manual" else "approved_suggestion"
    else:
        cur.execute(
            "SELECT match_class FROM recipe_warehouse_candidates WHERE recipe_id=?",
            (recipe_id,),
        )
        classes = {row_get(r, "match_class") for r in cur.fetchall()}
        if "conflict" in classes or "ambiguous" in classes:
            key = "conflict"
        elif "exact" in classes:
            key = "exact_pending"
        elif "probable" in classes:
            key = "suggested"
        elif completeness != "complete":
            key = "incomplete"
        else:
            key = "unlinked"
    warehouse_names = [l.get("warehouse_name") for l in links if l.get("warehouse_name")]
    return {
        "status_key": key,
        "status_label": STATUS_LABELS[key],
        "warehouse_names": warehouse_names,
        "links": links,
    }


def list_recipes(
    cur,
    *,
    q: str = "",
    status: str = "",
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    cur.execute("SELECT COUNT(*) FROM recipes")
    total = int(cur.fetchone()[0] or 0)
    sql = "SELECT * FROM recipes WHERE 1=1"
    params: list[Any] = []
    if q:
        sql += """
            AND (
                source_name LIKE ?
                OR COALESCE(description,'') LIKE ?
                OR id IN (SELECT recipe_id FROM recipe_identifiers WHERE value LIKE ?)
            )
        """
        like = f"%{q}%"
        params.extend([like, like, like])
    sql += " ORDER BY source_name LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    cur.execute(sql, tuple(params))
    items = []
    for row in cur.fetchall():
        rec = row_dict(row)
        cur.execute(
            "SELECT value FROM recipe_identifiers WHERE recipe_id=? AND kind='artwork_token'",
            (rec["id"],),
        )
        rec["artwork_tokens"] = [row_get(r, "value") for r in cur.fetchall()]
        version_id = rec.get("current_version_id")
        rec["component_count"] = 0
        if version_id:
            cur.execute(
                "SELECT component_count, completeness, version_no, source_kind FROM recipe_versions WHERE id=?",
                (version_id,),
            )
            ver = cur.fetchone()
            rec["component_count"] = row_get(ver, "component_count") or 0
            rec["version_no"] = row_get(ver, "version_no")
            rec["version_source"] = row_get(ver, "source_kind")
        rec.update(recipe_link_status(cur, rec["id"]))
        if status and rec.get("status_key") != status:
            continue
        items.append(rec)
    return {"total": total, "items": items, "empty": total == 0}


def recipe_detail(cur, recipe_id: int) -> dict[str, Any] | None:
    ensure_recipe_tables(cur)
    cur.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,))
    row = cur.fetchone()
    if not row:
        return None
    rec = row_dict(row)
    rec.update(recipe_link_status(cur, recipe_id))
    cur.execute(
        "SELECT * FROM recipe_identifiers WHERE recipe_id=? ORDER BY kind, value",
        (recipe_id,),
    )
    rec["identifiers"] = rows_dict(cur.fetchall())
    cur.execute(
        "SELECT * FROM recipe_versions WHERE recipe_id=? ORDER BY version_no",
        (recipe_id,),
    )
    versions = rows_dict(cur.fetchall())
    for ver in versions:
        cur.execute(
            "SELECT * FROM recipe_version_components WHERE version_id=? ORDER BY seq, id",
            (ver["id"],),
        )
        ver["components"] = rows_dict(cur.fetchall())
        ver["aggregated"] = aggregated_composition(cur, ver["id"])
    rec["versions"] = versions
    current = next((v for v in versions if v["id"] == rec.get("current_version_id")), None)
    rec["current_version"] = current
    cur.execute(
        """
        SELECT * FROM dispense_batches
        WHERE recipe_id=?
        ORDER BY started_at DESC, id DESC
        LIMIT 100
        """,
        (recipe_id,),
    )
    batches = rows_dict(cur.fetchall())
    for batch in batches:
        cur.execute(
            "SELECT * FROM dispense_lines WHERE dispense_batch_id=? ORDER BY dispensed_at, id",
            (batch["id"],),
        )
        batch["lines"] = rows_dict(cur.fetchall())
        cur.execute(
            "SELECT * FROM mix_events WHERE dispense_batch_id=? ORDER BY occurred_at",
            (batch["id"],),
        )
        batch["mix_events"] = rows_dict(cur.fetchall())
    rec["history"] = batches
    cur.execute(
        "SELECT * FROM recipe_warehouse_candidates WHERE recipe_id=? ORDER BY id",
        (recipe_id,),
    )
    cands = rows_dict(cur.fetchall())
    for cand in cands:
        cand["reasons"] = json.loads(cand.get("reasons_json") or "[]")
    rec["candidates"] = cands
    return rec


def registry_counts(cur) -> dict[str, int]:
    ensure_recipe_tables(cur)
    def count(table: str) -> int:
        cur.execute(f"SELECT COUNT(*) FROM {table}")
        return int(cur.fetchone()[0] or 0)
    return {
        "recipes": count("recipes"),
        "ingredients": count("recipe_ingredients"),
        "versions": count("recipe_versions"),
        "dispense_batches": count("dispense_batches"),
        "links": count("recipe_warehouse_links"),
        "imports": count("recipe_import_batches"),
    }
