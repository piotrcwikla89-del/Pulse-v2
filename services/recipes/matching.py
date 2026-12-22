"""Kandydaci powiązań receptura ↔ partia magazynowa. Sugestia nigdy nie aktywuje linku."""

from __future__ import annotations

import json
from typing import Any

from services.recipes.dbutil import row_get, rows_dict
from services.recipes.identity import (
    artwork_tokens,
    exact_name,
    warehouse_artwork_tokens,
    whitespace_fold,
)
from services.recipes.schema import ensure_recipe_tables


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        cur = [i]
        for j, cb in enumerate(b, start=1):
            ins = cur[j - 1] + 1
            delete = prev[j] + 1
            sub = prev[j - 1] + (ca != cb)
            cur.append(min(ins, delete, sub))
        prev = cur
    return prev[-1]


def name_signals(warehouse_name: str, recipe_name: str) -> list[str]:
    reasons = []
    if warehouse_name == recipe_name:
        reasons.append("dokładna zgodność nazwy znak w znak")
        return reasons
    if warehouse_name.casefold() == recipe_name.casefold() and warehouse_name != recipe_name:
        reasons.append("różnica wyłącznie w wielkości liter")
    if whitespace_fold(warehouse_name) == whitespace_fold(recipe_name) and warehouse_name != recipe_name:
        reasons.append("różnica wyłącznie w spacjach")
    folded_w = whitespace_fold(warehouse_name).casefold()
    folded_r = whitespace_fold(recipe_name).casefold()
    if folded_w and folded_r and folded_w != folded_r:
        dist = _levenshtein(folded_w, folded_r)
        limit = 1 if min(len(folded_w), len(folded_r)) < 8 else 2
        if dist <= limit:
            reasons.append(f"podobna nazwa, odległość edycyjna {dist}")
        if folded_w.startswith(folded_r) or folded_r.startswith(folded_w):
            reasons.append("różnica prefiksu lub sufiksu")
        seps = str.maketrans({"-": " ", "_": " ", "/": " ", ".": " "})
        if " ".join(folded_w.translate(seps).split()) == " ".join(folded_r.translate(seps).split()):
            reasons.append("różnica separatorów")
    return reasons


def artwork_signals(warehouse_artwork: str, recipe_name: str, recipe_description: str, recipe_tokens: list[str]) -> tuple[str, list[str]]:
    wh = warehouse_artwork_tokens(warehouse_artwork)
    recipe = list(dict.fromkeys([*recipe_tokens, *artwork_tokens(recipe_name, recipe_description)]))
    if not wh and not recipe:
        return "both_missing", ["brak artwork w magazynie i w recepturze"]
    if not wh:
        return "warehouse_missing", ["magazyn nie ma artwork; tokeny receptury pochodzą z nazwy/opisu"]
    if not recipe:
        return "recipe_missing", ["receptura nie ma tokenu artwork w nazwie ani opisie"]
    overlap = [t for t in wh if t in recipe or t.strip() in recipe]
    if overlap:
        reasons = [f"zgodność artwork {', '.join(overlap)} (kolumna magazynu vs token w nazwie receptury)"]
        return "match", reasons
    return "conflict", [
        "artwork magazynu nie występuje w nazwie/opisie receptury",
        f"magazyn: {warehouse_artwork}",
        f"receptura: {', '.join(recipe) or '—'}",
    ]


def classify(name_reasons: list[str], artwork_state: str) -> str:
    exact = any(r.startswith("dokładna") for r in name_reasons)
    probable_name = bool(name_reasons) and not exact
    if exact and artwork_state in ("match", "both_missing", "warehouse_missing", "recipe_missing"):
        if artwork_state == "match" or artwork_state == "both_missing":
            return "exact"
        return "probable"
    if exact and artwork_state == "conflict":
        return "conflict"
    if probable_name and artwork_state == "match":
        return "probable"
    if probable_name:
        return "probable"
    if artwork_state == "match":
        return "probable"
    return "none"


def rebuild_candidates(cur) -> int:
    ensure_recipe_tables(cur)
    cur.execute("DELETE FROM recipe_warehouse_candidates")
    cur.execute("SELECT id, pantone, artwork FROM farby")
    paints = rows_dict(cur.fetchall())
    cur.execute("SELECT id, source_name, description FROM recipes")
    recipes = rows_dict(cur.fetchall())
    cur.execute("SELECT recipe_id, value FROM recipe_identifiers WHERE kind='artwork_token'")
    tokens_by_recipe: dict[int, list[str]] = {}
    for row in cur.fetchall():
        tokens_by_recipe.setdefault(row_get(row, "recipe_id"), []).append(row_get(row, "value"))

    inserted = 0
    for paint in paints:
        wh_name = exact_name(paint.get("pantone"))
        wh_art = exact_name(paint.get("artwork") or "")
        scored = []
        for recipe in recipes:
            r_name = exact_name(recipe.get("source_name"))
            n_reasons = name_signals(wh_name, r_name)
            art_state, art_reasons = artwork_signals(
                wh_art,
                r_name,
                exact_name(recipe.get("description") or ""),
                tokens_by_recipe.get(recipe["id"], []),
            )
            match_class = classify(n_reasons, art_state)
            if match_class == "none":
                continue
            scored.append((recipe, match_class, n_reasons, art_state, art_reasons))
        classes = {item[1] for item in scored}
        multi = len(scored) > 1
        for recipe, match_class, n_reasons, art_state, art_reasons in scored:
            final_class = "ambiguous" if multi and match_class in ("exact", "probable") else match_class
            if multi and match_class == "conflict":
                final_class = "conflict"
            reasons = n_reasons + art_reasons
            if multi:
                reasons.append(f"wielu kandydatów: {len(scored)}")
            cur.execute(
                """
                INSERT INTO recipe_warehouse_candidates (
                    farba_id, recipe_id, match_class, name_score, artwork_match, reasons_json,
                    warehouse_name, warehouse_artwork, recipe_name, recipe_artwork
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paint["id"],
                    recipe["id"],
                    final_class,
                    100.0 if any(r.startswith("dokładna") for r in n_reasons) else 70.0,
                    art_state,
                    json.dumps(reasons, ensure_ascii=False),
                    wh_name,
                    wh_art,
                    recipe.get("source_name"),
                    ", ".join(tokens_by_recipe.get(recipe["id"], [])),
                ),
            )
            inserted += 1
    _refresh_link_warehouse_state(cur)
    return inserted


def _refresh_link_warehouse_state(cur) -> None:
    cur.execute("SELECT * FROM recipe_warehouse_links WHERE status IN ('active', 'needs_reverification')")
    links = rows_dict(cur.fetchall())
    for link in links:
        farba_id = link.get("farba_id")
        found = None
        if farba_id:
            cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
            found = cur.fetchone()
        if found:
            same = (
                exact_name(row_get(found, "pantone")) == exact_name(link.get("warehouse_name"))
                and exact_name(row_get(found, "artwork") or "") == exact_name(link.get("warehouse_artwork") or "")
            )
            if not same:
                cur.execute(
                    "UPDATE recipe_warehouse_links SET status=? WHERE id=?",
                    ("needs_reverification", link["id"]),
                )
            continue
        cur.execute(
            """
            SELECT id FROM farby
            WHERE pantone=? AND COALESCE(artwork,'')=? AND COALESCE(polka,'')=? AND COALESCE(data_produkcji,'')=?
            """,
            (
                link.get("warehouse_name"),
                link.get("warehouse_artwork") or "",
                link.get("warehouse_polka") or "",
                link.get("warehouse_data") or "",
            ),
        )
        matches = cur.fetchall()
        if len(matches) == 1:
            cur.execute(
                "UPDATE recipe_warehouse_links SET farba_id=?, status=? WHERE id=?",
                (row_get(matches[0], "id"), "needs_reverification", link["id"]),
            )
        else:
            cur.execute(
                "UPDATE recipe_warehouse_links SET status=? WHERE id=?",
                ("needs_reverification", link["id"]),
            )


def candidates_for_farba(cur, farba_id: int) -> list[dict[str, Any]]:
    ensure_recipe_tables(cur)
    cur.execute(
        """
        SELECT c.*, r.completeness, r.status AS recipe_status, r.history_count
        FROM recipe_warehouse_candidates c
        JOIN recipes r ON r.id = c.recipe_id
        WHERE c.farba_id=?
        ORDER BY CASE c.match_class
            WHEN 'exact' THEN 1 WHEN 'probable' THEN 2 WHEN 'ambiguous' THEN 3
            WHEN 'conflict' THEN 4 ELSE 5 END, c.id
        """,
        (farba_id,),
    )
    out = []
    for row in cur.fetchall():
        item = dict(row) if hasattr(row, "keys") else {}
        if not item:
            item = {k: row[k] for k in row.keys()}
        item["reasons"] = json.loads(item.get("reasons_json") or "[]")
        out.append(item)
    return out


def active_link_for_farba(cur, farba_id: int) -> dict[str, Any] | None:
    ensure_recipe_tables(cur)
    cur.execute(
        """
        SELECT * FROM recipe_warehouse_links
        WHERE farba_id=? AND status IN ('active', 'needs_reverification')
        ORDER BY id DESC
        """,
        (farba_id,),
    )
    row = cur.fetchone()
    return dict(row) if row and hasattr(row, "keys") else (None if not row else {k: row[k] for k in row.keys()})
