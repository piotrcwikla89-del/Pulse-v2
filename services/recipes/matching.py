"""Kandydaci powiązań receptura ↔ partia magazynowa. Sugestia nigdy nie aktywuje linku."""

from __future__ import annotations

import json
from typing import Any

from services.recipes.dbutil import bulk_execute, row_get, rows_dict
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


_SEPS = str.maketrans({"-": " ", "_": " ", "/": " ", ".": " "})


def _grams(value: str) -> list[str]:
    if not value:
        return []
    size = 2 if len(value) < 6 else 3
    if len(value) < size:
        return [value]
    return [value[i : i + size] for i in range(len(value) - size + 1)]


def _sep_key(value: str) -> str:
    folded = whitespace_fold(value).casefold()
    return " ".join(folded.translate(_SEPS).split())


def _build_recipe_index(cur) -> dict[str, Any]:
    cur.execute("SELECT id, source_name, description FROM recipes")
    recipes = rows_dict(cur.fetchall())
    cur.execute("SELECT recipe_id, value FROM recipe_identifiers WHERE kind='artwork_token'")
    tokens_by_recipe: dict[int, list[str]] = {}
    for row in cur.fetchall():
        tokens_by_recipe.setdefault(row_get(row, "recipe_id"), []).append(row_get(row, "value"))

    by_id = {recipe["id"]: recipe for recipe in recipes}
    by_exact: dict[str, list[int]] = {}
    by_case: dict[str, list[int]] = {}
    by_fold: dict[str, list[int]] = {}
    by_sep: dict[str, list[int]] = {}
    by_artwork: dict[str, list[int]] = {}
    by_prefix: dict[str, list[int]] = {}
    by_gram: dict[str, list[int]] = {}
    folded_names: list[tuple[int, str, int]] = []
    for recipe in recipes:
        recipe_id = recipe["id"]
        name = exact_name(recipe.get("source_name"))
        by_exact.setdefault(name, []).append(recipe_id)
        by_case.setdefault(name.casefold(), []).append(recipe_id)
        folded = whitespace_fold(name).casefold()
        by_fold.setdefault(folded, []).append(recipe_id)
        by_sep.setdefault(_sep_key(name), []).append(recipe_id)
        folded_names.append((recipe_id, folded, len(folded)))
        for gram in _grams(folded):
            by_gram.setdefault(gram, []).append(recipe_id)
        for i in range(1, len(folded) + 1):
            by_prefix.setdefault(folded[:i], []).append(recipe_id)
        tokens = list(
            dict.fromkeys(
                [
                    *tokens_by_recipe.get(recipe_id, []),
                    *artwork_tokens(name, recipe.get("description")),
                ]
            )
        )
        recipe["_tokens"] = tokens
        recipe["_folded"] = folded
        for token in tokens:
            by_artwork.setdefault(token, []).append(recipe_id)
            stripped = token.strip()
            if stripped != token:
                by_artwork.setdefault(stripped, []).append(recipe_id)
    return {
        "recipes": recipes,
        "by_id": by_id,
        "by_exact": by_exact,
        "by_case": by_case,
        "by_fold": by_fold,
        "by_sep": by_sep,
        "by_artwork": by_artwork,
        "folded_names": folded_names,
        "by_prefix": by_prefix,
        "by_gram": by_gram,
        "tokens_by_recipe": tokens_by_recipe,
    }


def _candidate_recipe_ids(paint_name: str, paint_artwork: str, index: dict[str, Any]) -> set[int]:
    ids: set[int] = set()
    ids.update(index["by_exact"].get(paint_name, []))
    ids.update(index["by_case"].get(paint_name.casefold(), []))
    folded = whitespace_fold(paint_name).casefold()
    ids.update(index["by_fold"].get(folded, []))
    ids.update(index["by_sep"].get(_sep_key(paint_name), []))
    for token in warehouse_artwork_tokens(paint_artwork):
        ids.update(index["by_artwork"].get(token, []))
        ids.update(index["by_artwork"].get(token.strip(), []))
    if folded:
        ids.update(index["by_prefix"].get(folded, []))
        for i in range(1, len(folded)):
            ids.update(index["by_fold"].get(folded[:i], []))
        gram_hits: dict[int, int] = {}
        seen_grams = set()
        grams = _grams(folded)
        for gram in grams:
            if gram in seen_grams:
                continue
            seen_grams.add(gram)
            for recipe_id in index["by_gram"].get(gram, []):
                gram_hits[recipe_id] = gram_hits.get(recipe_id, 0) + 1
        min_hits = 1 if len(grams) <= 2 else 2
        ids.update(recipe_id for recipe_id, hits in gram_hits.items() if hits >= min_hits)
    return ids


def _score_paint(paint: dict[str, Any], index: dict[str, Any]) -> list[tuple]:
    wh_name = exact_name(paint.get("pantone"))
    wh_art = exact_name(paint.get("artwork") or "")
    scored = []
    for recipe_id in _candidate_recipe_ids(wh_name, wh_art, index):
        recipe = index["by_id"][recipe_id]
        r_name = exact_name(recipe.get("source_name"))
        n_reasons = name_signals(wh_name, r_name)
        art_state, art_reasons = artwork_signals(
            wh_art,
            r_name,
            exact_name(recipe.get("description") or ""),
            index["tokens_by_recipe"].get(recipe_id, []),
        )
        match_class = classify(n_reasons, art_state)
        if match_class == "none":
            continue
        scored.append((recipe, match_class, n_reasons, art_state, art_reasons, wh_name, wh_art))
    return scored


def _candidate_rows(paint: dict[str, Any], scored: list[tuple], index: dict[str, Any]) -> list[tuple]:
    multi = len(scored) > 1
    rows = []
    for recipe, match_class, n_reasons, art_state, art_reasons, wh_name, wh_art in scored:
        final_class = "ambiguous" if multi and match_class in ("exact", "probable") else match_class
        if multi and match_class == "conflict":
            final_class = "conflict"
        reasons = n_reasons + art_reasons
        if multi:
            reasons.append(f"wielu kandydatów: {len(scored)}")
        rows.append(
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
                ", ".join(index["tokens_by_recipe"].get(recipe["id"], [])),
            )
        )
    return rows


_CANDIDATE_INSERT = """
INSERT INTO recipe_warehouse_candidates (
    farba_id, recipe_id, match_class, name_score, artwork_match, reasons_json,
    warehouse_name, warehouse_artwork, recipe_name, recipe_artwork
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def rebuild_candidates(cur, progress=None) -> int:
    ensure_recipe_tables(cur)
    cur.execute("DELETE FROM recipe_warehouse_candidates")
    cur.execute("SELECT id, pantone, artwork FROM farby")
    paints = rows_dict(cur.fetchall())
    index = _build_recipe_index(cur)
    total = max(len(paints), 1)
    pending: list[tuple] = []
    inserted = 0
    for i, paint in enumerate(paints, start=1):
        pending.extend(_candidate_rows(paint, _score_paint(paint, index), index))
        if len(pending) >= 400:
            bulk_execute(cur, _CANDIDATE_INSERT, pending)
            inserted += len(pending)
            pending = []
        if progress is not None and (i == 1 or i % 25 == 0 or i == len(paints)):
            progress("magazyn", f"Dopasowanie magazynu {i}/{len(paints)}", i, total)
    if pending:
        bulk_execute(cur, _CANDIDATE_INSERT, pending)
        inserted += len(pending)
    _refresh_link_warehouse_state(cur)
    return inserted


def rebuild_candidates_for_farba(cur, farba_id: int) -> int:
    """Przelicza kandydatów tylko dla jednej pozycji magazynu."""

    ensure_recipe_tables(cur)
    cur.execute("SELECT id, pantone, artwork FROM farby WHERE id=?", (farba_id,))
    row = cur.fetchone()
    if not row:
        return 0
    paint = rows_dict([row])[0]
    cur.execute("DELETE FROM recipe_warehouse_candidates WHERE farba_id=?", (farba_id,))
    index = _build_recipe_index(cur)
    rows = _candidate_rows(paint, _score_paint(paint, index), index)
    bulk_execute(cur, _CANDIDATE_INSERT, rows)
    return len(rows)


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
