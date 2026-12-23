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

SORT_LABELS = {
    "name": "Nazwa A–Z",
    "name_desc": "Nazwa Z–A",
    "newest": "Ostatnio dodane",
}
CATALOG_LETTERS = ["0-9", *list("ABCDEFGHIJKLMNOPQRSTUVWXYZ"), "#"]
_FIRST_CHAR = "UPPER(SUBSTR(LTRIM(source_name), 1, 1))"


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


def _normalize_letter(letter: str) -> str:
    value = (letter or "").strip().upper()
    if value in CATALOG_LETTERS:
        return value
    return ""


def _normalize_sort(sort: str) -> str:
    return sort if sort in SORT_LABELS else "name"


def _order_sql(sort: str) -> str:
    if sort == "name_desc":
        return "LTRIM(source_name) DESC, source_name DESC, id DESC"
    if sort == "newest":
        return "id DESC"
    return "LTRIM(source_name), source_name, id"


def _filter_sql(*, q: str, letter: str) -> tuple[str, list[Any]]:
    sql = " WHERE 1=1"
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
    if letter == "0-9":
        sql += f" AND {_FIRST_CHAR} >= '0' AND {_FIRST_CHAR} <= '9'"
    elif letter == "#":
        sql += (
            f" AND NOT (({_FIRST_CHAR} >= '0' AND {_FIRST_CHAR} <= '9')"
            f" OR ({_FIRST_CHAR} >= 'A' AND {_FIRST_CHAR} <= 'Z'))"
        )
    elif letter:
        sql += f" AND {_FIRST_CHAR} = ?"
        params.append(letter)
    return sql, params


def _placeholders(count: int) -> str:
    return ",".join("?" for _ in range(count))


def _status_from_maps(
    rec: dict[str, Any],
    links_by_recipe: dict[int, list[dict[str, Any]]],
    classes_by_recipe: dict[int, set[str]],
) -> dict[str, Any]:
    recipe_id = int(rec["id"])
    links = links_by_recipe.get(recipe_id, [])
    if any(item.get("status") == "needs_reverification" for item in links):
        key = "needs_reverification"
    elif links:
        origin = links[0].get("link_origin")
        key = "manual" if origin == "manual" else "approved_suggestion"
    else:
        classes = classes_by_recipe.get(recipe_id, set())
        if "conflict" in classes or "ambiguous" in classes:
            key = "conflict"
        elif "exact" in classes:
            key = "exact_pending"
        elif "probable" in classes:
            key = "suggested"
        elif rec.get("completeness") != "complete":
            key = "incomplete"
        else:
            key = "unlinked"
    warehouse_names = [item.get("warehouse_name") for item in links if item.get("warehouse_name")]
    return {
        "status_key": key,
        "status_label": STATUS_LABELS[key],
        "warehouse_names": warehouse_names,
        "links": links,
    }


def _enrich_recipes(cur, recipes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not recipes:
        return recipes
    if len(recipes) > 400:
        enriched: list[dict[str, Any]] = []
        for index in range(0, len(recipes), 400):
            enriched.extend(_enrich_recipes(cur, recipes[index : index + 400]))
        return enriched
    ids = [int(rec["id"]) for rec in recipes]
    marks = _placeholders(len(ids))
    tokens: dict[int, list[str]] = {recipe_id: [] for recipe_id in ids}
    cur.execute(
        f"SELECT recipe_id, value FROM recipe_identifiers WHERE kind='artwork_token' AND recipe_id IN ({marks}) ORDER BY value",
        tuple(ids),
    )
    for row in cur.fetchall():
        tokens[int(row_get(row, "recipe_id"))].append(row_get(row, "value"))

    version_ids = [int(rec["current_version_id"]) for rec in recipes if rec.get("current_version_id")]
    versions: dict[int, dict[str, Any]] = {}
    if version_ids:
        cur.execute(
            f"SELECT id, component_count, completeness, version_no, source_kind FROM recipe_versions WHERE id IN ({_placeholders(len(version_ids))})",
            tuple(version_ids),
        )
        versions = {int(row_get(row, "id")): row_dict(row) for row in cur.fetchall()}

    links_by_recipe: dict[int, list[dict[str, Any]]] = {recipe_id: [] for recipe_id in ids}
    cur.execute(
        f"""
        SELECT * FROM recipe_warehouse_links
        WHERE recipe_id IN ({marks}) AND status IN ('active', 'needs_reverification')
        ORDER BY id DESC
        """,
        tuple(ids),
    )
    for row in rows_dict(cur.fetchall()):
        links_by_recipe[int(row["recipe_id"])].append(row)

    classes_by_recipe: dict[int, set[str]] = {recipe_id: set() for recipe_id in ids}
    cur.execute(
        f"SELECT recipe_id, match_class FROM recipe_warehouse_candidates WHERE recipe_id IN ({marks})",
        tuple(ids),
    )
    for row in cur.fetchall():
        classes_by_recipe[int(row_get(row, "recipe_id"))].add(row_get(row, "match_class"))

    for rec in recipes:
        recipe_id = int(rec["id"])
        rec["artwork_tokens"] = tokens.get(recipe_id, [])
        rec["component_count"] = 0
        version = versions.get(int(rec["current_version_id"])) if rec.get("current_version_id") else None
        if version:
            rec["component_count"] = version.get("component_count") or 0
            rec["version_no"] = version.get("version_no")
            rec["version_source"] = version.get("source_kind")
        rec.update(_status_from_maps(rec, links_by_recipe, classes_by_recipe))
    return recipes


def _letter_counts(cur, q: str) -> dict[str, int]:
    where, params = _filter_sql(q=q, letter="")
    cur.execute(
        f"""
        SELECT
            CASE
                WHEN {_FIRST_CHAR} >= '0' AND {_FIRST_CHAR} <= '9' THEN '0-9'
                WHEN {_FIRST_CHAR} >= 'A' AND {_FIRST_CHAR} <= 'Z' THEN {_FIRST_CHAR}
                ELSE '#'
            END AS bucket,
            COUNT(*) AS n
        FROM recipes
        {where}
        GROUP BY 1
        """,
        tuple(params),
    )
    counts = {letter: 0 for letter in CATALOG_LETTERS}
    for row in cur.fetchall():
        bucket = str(row_get(row, "bucket") or "#")
        counts[bucket] = int(row_get(row, "n") or 0)
    return counts


def list_recipes(
    cur,
    *,
    q: str = "",
    status: str = "",
    letter: str = "",
    sort: str = "name",
    page: int = 1,
    page_size: int = 60,
    limit: int | None = None,
    offset: int | None = None,
) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    cur.execute("SELECT COUNT(*) FROM recipes")
    total = int(cur.fetchone()[0] or 0)
    letter = _normalize_letter(letter)
    sort = _normalize_sort(sort)
    page_size = max(1, min(int(limit or page_size or 60), 200))
    if offset is not None:
        page = int(offset) // page_size + 1
    page = max(1, int(page or 1))

    where, params = _filter_sql(q=q, letter=letter)
    order_sql = _order_sql(sort)
    cur.execute(f"SELECT COUNT(*) FROM recipes{where}", tuple(params))
    matched = int(cur.fetchone()[0] or 0)

    if status:
        cur.execute(f"SELECT * FROM recipes{where} ORDER BY {order_sql}", tuple(params))
        enriched = _enrich_recipes(cur, rows_dict(cur.fetchall()))
        filtered = [rec for rec in enriched if rec.get("status_key") == status]
        matched = len(filtered)
        pages = max(1, (matched + page_size - 1) // page_size) if matched else 1
        page = min(page, pages)
        start = (page - 1) * page_size
        items = filtered[start : start + page_size]
    else:
        pages = max(1, (matched + page_size - 1) // page_size) if matched else 1
        page = min(page, pages)
        start = (page - 1) * page_size
        cur.execute(
            f"SELECT * FROM recipes{where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            tuple([*params, page_size, start]),
        )
        items = _enrich_recipes(cur, rows_dict(cur.fetchall()))

    shown_from = start + 1 if items else 0
    shown_to = start + len(items)
    return {
        "total": total,
        "matched": matched,
        "items": items,
        "empty": total == 0,
        "page": page,
        "pages": pages,
        "page_size": page_size,
        "shown_from": shown_from,
        "shown_to": shown_to,
        "letter": letter,
        "sort": sort,
        "letter_counts": _letter_counts(cur, q),
        "letters": CATALOG_LETTERS,
    }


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
