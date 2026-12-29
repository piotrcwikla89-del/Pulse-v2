"""Podobieństwo składów receptur — model warstwowy v2.

Miara Total Variation na kodach składników, ale pary liczone są wyłącznie
przy identycznym zestawie kodów składników (blokowanie po sygnaturze
zestawu: ~154 tys. porównań zamiast 29,6 mln przy 7,7 tys. receptur).
Warstwy: identyczne (100%) / praktycznie zamienne (>= 99,5%) / podobne
(>= 98,5%). Składnik <= 2% zmieniający się więcej niż dwukrotnie wypada
z warstwy „zamienne” (zostaje „podobne”).

Przeliczenie (rebuild_similarity) działa po imporcie v2, po przeliczeniu
powiązań magazynu i z przycisku w widoku; wynik ląduje w tabelach cache
recipe_similarity_groups/members. Widok GET tylko czyta cache.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from itertools import combinations
from typing import Any

from services.recipes.dbutil import bulk_execute, row_get, rows_dict
from services.recipes.schema import ensure_recipe_tables
from time_utils import local_datetime_str

LAYERS = ("identical", "substitute", "similar")
LAYER_LABELS = {
    "identical": "Identyczne (100%)",
    "substitute": "Praktycznie zamienne (≥ 99,5%)",
    "similar": "Podobne (≥ 98,5%)",
}
DEFAULT_THRESHOLDS = {"substitute": 99.5, "similar": 98.5}
_SETTING_KEYS = {
    "substitute": "similarity_layer_substitute",
    "similar": "similarity_layer_similar",
}


def tv_similarity(left: dict[str, float], right: dict[str, float]) -> float:
    keys = set(left) | set(right)
    total = sum(abs(left.get(k, 0.0) - right.get(k, 0.0)) for k in keys)
    return round(100.0 - 0.5 * total, 4)


def aggregated_composition(cur, version_id: int) -> dict[str, float]:
    cur.execute(
        "SELECT ingredient_code, percent FROM recipe_version_components WHERE version_id=?",
        (version_id,),
    )
    grouped: dict[str, float] = defaultdict(float)
    for row in cur.fetchall():
        grouped[row_get(row, "ingredient_code")] += float(row_get(row, "percent") or 0)
    return dict(grouped)


# --- ustawienia warstw -------------------------------------------------------


def get_layer_thresholds(cur) -> dict[str, float]:
    ensure_recipe_tables(cur)
    out = dict(DEFAULT_THRESHOLDS)
    for layer, key in _SETTING_KEYS.items():
        cur.execute("SELECT value FROM recipe_settings WHERE key=?", (key,))
        row = cur.fetchone()
        try:
            value = float(row_get(row, "value"))
        except (TypeError, ValueError):
            continue
        if 0 < value <= 100:
            out[layer] = value
    # Warstwa „podobne” nie może być ostrzejsza niż „zamienne”.
    out["similar"] = min(out["similar"], out["substitute"])
    return out


def set_layer_thresholds(cur, *, substitute: float, similar: float) -> dict[str, float]:
    ensure_recipe_tables(cur)
    values = {
        "substitute": max(0.0, min(100.0, float(substitute))),
        "similar": max(0.0, min(100.0, float(similar))),
    }
    values["similar"] = min(values["similar"], values["substitute"])
    for layer, key in _SETTING_KEYS.items():
        cur.execute("SELECT key FROM recipe_settings WHERE key=?", (key,))
        if cur.fetchone():
            cur.execute("UPDATE recipe_settings SET value=? WHERE key=?", (str(values[layer]), key))
        else:
            cur.execute("INSERT INTO recipe_settings (key, value) VALUES (?, ?)", (key, str(values[layer])))
    return values


# --- reguły par --------------------------------------------------------------


def relative_violation(left: dict[str, float], right: dict[str, float]) -> bool:
    """Składnik <= 2% zmienia się więcej niż dwukrotnie (tolerancja względna)."""
    for code in set(left) | set(right):
        lo = min(left.get(code, 0.0), right.get(code, 0.0))
        hi = max(left.get(code, 0.0), right.get(code, 0.0))
        if lo <= 2.0 and hi > 2.0 * lo and hi - lo > 0.001:
            return True
    return False


def pair_layer(
    left: dict[str, float], right: dict[str, float], thresholds: dict[str, float]
) -> tuple[float, str | None]:
    """(podobieństwo TV, warstwa) — None, gdy zestawy składników się różnią
    albo podobieństwo jest poniżej warstwy „podobne”."""
    if set(left) != set(right):
        return tv_similarity(left, right), None
    score = tv_similarity(left, right)
    if score >= 100.0:
        return score, "identical"
    if score >= thresholds["substitute"] and not relative_violation(left, right):
        return score, "substitute"
    if score >= thresholds["similar"]:
        return score, "similar"
    return score, None


_LAYER_RANK = {"identical": 3, "substitute": 2, "similar": 1}


def _qualifies(layer: str | None, wanted: str) -> bool:
    return layer is not None and _LAYER_RANK[layer] >= _LAYER_RANK[wanted]


def complete_linkage_groups(items: list[dict[str, Any]], threshold: float, score_fn) -> list[list[dict[str, Any]]]:
    """Deterministyczne complete-linkage: krawędzie od najlepszej pary,
    scalanie tylko gdy każda para między grupami spełnia próg."""
    ordered = sorted(items, key=lambda it: (str(it.get("source_name") or ""), int(it.get("id") or 0)))
    edges = []
    for a, b in combinations(ordered, 2):
        score = score_fn(a, b)
        if score >= threshold:
            edges.append((score, a, b))
    edges.sort(key=lambda e: (-e[0], str(e[1].get("source_name") or ""), str(e[2].get("source_name") or "")))
    scores = {(id(a), id(b)): s for s, a, b in edges}
    groups: list[list[dict[str, Any]]] = [[item] for item in ordered]
    owner = {id(item): i for i, item in enumerate(ordered)}
    alive = [True] * len(groups)
    for _score, a, b in edges:
        ga, gb = owner[id(a)], owner[id(b)]
        if ga == gb:
            continue
        ok = all(
            scores.get((id(x), id(y)) if id(x) < id(y) else (id(y), id(x)), 0) >= threshold
            or score_fn(x, y) >= threshold
            for x in groups[ga]
            for y in groups[gb]
        )
        if not ok:
            continue
        for item in groups[gb]:
            owner[id(item)] = ga
        groups[ga] = groups[ga] + groups[gb]
        groups[gb] = []
        alive[gb] = False
    return [g for g, keep in zip(groups, alive) if keep and len(g) > 1]


# --- przeliczenie i cache ----------------------------------------------------


def _load_recipes(cur) -> list[dict[str, Any]]:
    cur.execute(
        """
        SELECT r.id, r.source_name, c.ingredient_code, c.ingredient_description, c.percent
        FROM recipes r
        JOIN recipe_version_components c ON c.version_id = r.current_version_id
        WHERE r.current_version_id IS NOT NULL
        ORDER BY r.source_name, r.id
        """
    )
    recipes: dict[int, dict[str, Any]] = {}
    for row in rows_dict(cur.fetchall()):
        rec = recipes.setdefault(
            int(row["id"]),
            {"id": int(row["id"]), "source_name": row["source_name"], "comp": defaultdict(float), "names": {}},
        )
        code = row["ingredient_code"]
        rec["comp"][code] += float(row["percent"] or 0)
        if row.get("ingredient_description"):
            rec["names"].setdefault(code, row["ingredient_description"])
    out = []
    for rec in recipes.values():
        rec["comp"] = dict(rec["comp"])
        out.append(rec)
    out.sort(key=lambda r: (str(r["source_name"]), r["id"]))
    return out


def _warehouse_stock(cur) -> dict[int, tuple[float, int]]:
    try:
        cur.execute(
            """
            SELECT l.recipe_id, COUNT(DISTINCT f.id) AS buckets, COALESCE(SUM(f.waga), 0) AS kg
            FROM recipe_warehouse_links l
            JOIN farby f ON f.id = l.farba_id
            WHERE l.status = 'active' AND f.status IN ('dostepna', 'w_uzyciu') AND f.waga > 0
            GROUP BY l.recipe_id
            """
        )
    except Exception:
        return {}
    return {
        int(row_get(r, "recipe_id")): (float(row_get(r, "kg") or 0), int(row_get(r, "buckets") or 0))
        for r in cur.fetchall()
    }


def _layer_groups(recipes: list[dict[str, Any]], pairs: list[dict[str, Any]], layer: str) -> list[list[int]]:
    """Complete-linkage na krawędziach spełniających warstwę, najlepsza para
    najpierw, remisy rozstrzygane nazwami — wynik niezależny od kolejności z bazy."""
    edges = [p for p in pairs if _qualifies(p["layer"], layer)]
    edges.sort(key=lambda p: (-p["score"], p["a_name"], p["b_name"]))
    pair_layer_map = {(p["a"], p["b"]): p["layer"] for p in pairs}
    parent: dict[int, int] = {}
    members: dict[int, set[int]] = {}

    def find(x: int) -> int:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for edge in edges:
        ra, rb = find(edge["a"]), find(edge["b"])
        if ra == rb:
            continue
        ma = members.get(ra) or {edge["a"]}
        mb = members.get(rb) or {edge["b"]}
        ok = all(
            _qualifies(pair_layer_map.get((min(x, y), max(x, y))), layer)
            for x in ma
            for y in mb
        )
        if not ok:
            continue
        parent[rb] = ra
        members[ra] = ma | mb
        members.pop(rb, None)
    groups = [sorted(m) for m in members.values() if len(m) > 1]
    by_id = {r["id"]: r for r in recipes}
    groups.sort(key=lambda g: tuple(by_id[i]["source_name"] for i in g))
    return groups


def rebuild_similarity(cur) -> dict[str, Any]:
    """Przelicz grupy podobieństwa i zapisz do cache. Zwraca statystyki."""
    started = time.perf_counter()
    ensure_recipe_tables(cur)
    thresholds = get_layer_thresholds(cur)
    recipes = _load_recipes(cur)
    by_id = {r["id"]: r for r in recipes}
    stock = _warehouse_stock(cur)

    blocks: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for rec in recipes:
        blocks[tuple(sorted(rec["comp"]))].append(rec)

    pairs: list[dict[str, Any]] = []
    compared = 0
    for signature in sorted(blocks):
        block = blocks[signature]
        for a, b in combinations(block, 2):
            compared += 1
            score, layer = pair_layer(a["comp"], b["comp"], thresholds)
            if layer is None:
                continue
            pairs.append(
                {
                    "a": min(a["id"], b["id"]),
                    "b": max(a["id"], b["id"]),
                    "a_name": a["source_name"] if a["id"] < b["id"] else b["source_name"],
                    "b_name": b["source_name"] if a["id"] < b["id"] else a["source_name"],
                    "score": score,
                    "layer": layer,
                }
            )
    pair_scores = {(p["a"], p["b"]): p["score"] for p in pairs}

    computed_at = local_datetime_str()
    cur.execute("DELETE FROM recipe_similarity_members")
    cur.execute("DELETE FROM recipe_similarity_groups")

    stats: dict[str, Any] = {
        "computed_at": computed_at,
        "thresholds": thresholds,
        "recipes": len(recipes),
        "pairs_compared": compared,
        "pairs_qualified": len(pairs),
        "layers": {},
    }
    for layer in LAYERS:
        groups = _layer_groups(recipes, pairs, layer)
        layer_recipes: set[int] = set()
        layer_kg = 0.0
        for group in groups:
            members = sorted((by_id[i] for i in group), key=lambda r: (str(r["source_name"]), r["id"]))
            reference = members[0]
            min_score = min(
                pair_scores[(min(x, y), max(x, y))]
                for x, y in combinations(sorted(group), 2)
            )
            kg = round(sum(stock.get(r["id"], (0.0, 0))[0] for r in members), 3)
            buckets = sum(stock.get(r["id"], (0.0, 0))[1] for r in members)
            cur.execute(
                """
                INSERT INTO recipe_similarity_groups
                    (layer, min_score, member_count, warehouse_kg, warehouse_buckets, computed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (layer, min_score, len(members), kg, buckets, computed_at),
            )
            group_id = int(cur.lastrowid)
            rows = []
            for rec in members:
                layer_recipes.add(rec["id"])
                rkg, rbuckets = stock.get(rec["id"], (0.0, 0))
                diffs = []
                if rec["id"] != reference["id"]:
                    for code in sorted(rec["comp"]):
                        ref_pct = reference["comp"].get(code, 0.0)
                        pct = rec["comp"].get(code, 0.0)
                        if abs(pct - ref_pct) > 0.001:
                            diffs.append(
                                {
                                    "code": code,
                                    "name": rec["names"].get(code) or reference["names"].get(code) or code,
                                    "ref_pct": round(ref_pct, 3),
                                    "pct": round(pct, 3),
                                    "diff": round(pct - ref_pct, 3),
                                }
                            )
                    diffs.sort(key=lambda d: -abs(d["diff"]))
                rows.append(
                    (
                        group_id,
                        rec["id"],
                        rec["source_name"],
                        1 if rec["id"] == reference["id"] else 0,
                        round(rkg, 3),
                        rbuckets,
                        json.dumps(diffs, ensure_ascii=False),
                    )
                )
            bulk_execute(
                cur,
                """
                INSERT INTO recipe_similarity_members
                    (group_id, recipe_id, source_name, is_reference, warehouse_kg, warehouse_buckets, diffs_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            layer_kg += kg
        stats["layers"][layer] = {
            "groups": len(groups),
            "recipes": len(layer_recipes),
            "warehouse_kg": round(layer_kg, 3),
        }

    stats["duration_s"] = round(time.perf_counter() - started, 3)
    for key, value in (
        ("similarity_computed_at", computed_at),
        ("similarity_stats_json", json.dumps(stats, ensure_ascii=False)),
    ):
        cur.execute("SELECT key FROM recipe_settings WHERE key=?", (key,))
        if cur.fetchone():
            cur.execute("UPDATE recipe_settings SET value=? WHERE key=?", (value, key))
        else:
            cur.execute("INSERT INTO recipe_settings (key, value) VALUES (?, ?)", (key, value))
    return stats


LAYER_SHORT_LABELS = {
    "identical": "Identyczny skład",
    "substitute": "Praktycznie zamienny",
    "similar": "Podobny — wymaga korekty",
}


def _compositions_for_recipes(cur, recipe_ids: list[int]) -> dict[int, dict[str, float]]:
    """Składy bieżących wersji receptur jednym zapytaniem (bez N+1)."""
    if not recipe_ids:
        return {}
    marks = ",".join("?" for _ in recipe_ids)
    cur.execute(
        f"""
        SELECT r.id AS recipe_id, c.ingredient_code, c.percent
        FROM recipes r
        JOIN recipe_version_components c ON c.version_id = r.current_version_id
        WHERE r.id IN ({marks})
        """,
        tuple(recipe_ids),
    )
    compositions: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for row in cur.fetchall():
        compositions[int(row_get(row, "recipe_id"))][row_get(row, "ingredient_code")] += float(
            row_get(row, "percent") or 0
        )
    return {rid: dict(comp) for rid, comp in compositions.items()}


def substitutes_for_farba(cur, farba_id: int, *, limit: int = 10) -> dict[str, Any]:
    """Potencjalne zamienniki pozycji magazynowej, posortowane po podobieństwie.

    Kandydaci pochodzą z cache grup podobieństwa (receptury z tych samych
    grup co receptura pozycji) plus ta sama receptura na innej półce (100%).
    Wynik punktowany jest dokładnym podobieństwem pary receptur; zapytania
    są wsadowe, a funkcja wywoływana leniwie przy rozwinięciu panelu pozycji
    (endpoint trace), więc lista magazynu nie płaci za sugestie.
    """
    ensure_recipe_tables(cur)
    limit = max(1, min(50, int(limit or 10)))
    cur.execute(
        """
        SELECT recipe_id FROM recipe_warehouse_links
        WHERE farba_id = ? AND status = 'active'
        ORDER BY id DESC LIMIT 1
        """,
        (farba_id,),
    )
    row = cur.fetchone()
    if not row:
        return {"linked": False, "items": [], "total": 0, "omitted": 0}
    recipe_id = int(row_get(row, "recipe_id"))

    cur.execute(
        """
        SELECT DISTINCT m.recipe_id
        FROM recipe_similarity_members m
        WHERE m.group_id IN (
            SELECT group_id FROM recipe_similarity_members WHERE recipe_id = ?
        )
        """,
        (recipe_id,),
    )
    candidate_recipes = {int(row_get(r, "recipe_id")) for r in cur.fetchall()}
    candidate_recipes.add(recipe_id)

    marks = ",".join("?" for _ in candidate_recipes)
    cur.execute(
        f"""
        SELECT f.id AS farba_id, f.pantone, f.artwork, f.polka, f.waga, f.status,
               l.recipe_id, r.source_name AS recipe_name
        FROM recipe_warehouse_links l
        JOIN farby f ON f.id = l.farba_id
        JOIN recipes r ON r.id = l.recipe_id
        WHERE l.status = 'active' AND l.recipe_id IN ({marks})
          AND f.id != ? AND f.status IN ('dostepna', 'w_uzyciu') AND f.waga > 0
        """,
        (*sorted(candidate_recipes), farba_id),
    )
    items = rows_dict(cur.fetchall())
    if not items:
        return {"linked": True, "items": [], "total": 0, "omitted": 0}

    compositions = _compositions_for_recipes(
        cur, sorted({recipe_id} | {int(i["recipe_id"]) for i in items})
    )
    thresholds = get_layer_thresholds(cur)
    base = compositions.get(recipe_id, {})
    scored = []
    seen_farby = set()
    for item in items:
        fid = int(item["farba_id"])
        if fid in seen_farby:
            continue
        seen_farby.add(fid)
        rid = int(item["recipe_id"])
        if rid == recipe_id:
            score, layer, same_recipe = 100.0, "identical", True
        else:
            score, layer = pair_layer(base, compositions.get(rid, {}), thresholds)
            same_recipe = False
            if layer is None:
                continue
        scored.append(
            {
                "farba_id": fid,
                "pantone": item.get("pantone") or "",
                "artwork": item.get("artwork") or "",
                "polka": item.get("polka") or "",
                "waga": round(float(item.get("waga") or 0), 3),
                "status": item.get("status") or "",
                "recipe_id": rid,
                "recipe_name": item.get("recipe_name") or "",
                "score": round(float(score), 2),
                "layer": layer,
                "layer_label": LAYER_SHORT_LABELS[layer],
                "same_recipe": same_recipe,
            }
        )
    scored.sort(
        key=lambda s: (
            -s["score"],
            not s["same_recipe"],
            -_LAYER_RANK[s["layer"]],
            -s["waga"],
            s["polka"],
            s["farba_id"],
        )
    )
    return {
        "linked": True,
        "items": scored[:limit],
        "total": len(scored),
        "omitted": max(0, len(scored) - limit),
    }


def similarity_dashboard(cur, *, top_groups: int = 5) -> dict[str, Any]:
    """Podsumowanie podobieństw dla dashboardu magazynu — tylko cache grup."""
    ensure_recipe_tables(cur)
    counts: dict[str, dict[str, Any]] = {}
    for name in LAYERS:
        cur.execute(
            """
            SELECT COUNT(*) AS groups_n, COALESCE(SUM(member_count), 0) AS members_n,
                   COALESCE(SUM(warehouse_kg), 0) AS kg,
                   COALESCE(SUM(warehouse_buckets), 0) AS buckets
            FROM recipe_similarity_groups WHERE layer = ?
            """,
            (name,),
        )
        row = cur.fetchone()
        counts[name] = {
            "groups": int(row_get(row, "groups_n") or 0),
            "members": int(row_get(row, "members_n") or 0),
            "kg": round(float(row_get(row, "kg") or 0), 3),
            "buckets": int(row_get(row, "buckets") or 0),
        }
    cur.execute("SELECT value FROM recipe_settings WHERE key=?", ("similarity_computed_at",))
    row = cur.fetchone()
    computed_at = row_get(row, "value") if row else None

    # Najważniejsze grupy identycznych składów z zapasem: półki i potencjał
    # konsolidacji (masa poza największym wiadrem grupy).
    cur.execute(
        """
        SELECT id, member_count, warehouse_kg, warehouse_buckets
        FROM recipe_similarity_groups
        WHERE layer = 'identical' AND warehouse_buckets > 1
        ORDER BY warehouse_kg DESC, id ASC LIMIT ?
        """,
        (max(1, min(20, int(top_groups or 5))),),
    )
    top = []
    for grow in rows_dict(cur.fetchall()):
        cur.execute(
            """
            SELECT m.recipe_id, m.source_name
            FROM recipe_similarity_members m WHERE m.group_id = ?
            ORDER BY m.is_reference DESC, m.source_name, m.recipe_id
            """,
            (grow["id"],),
        )
        members = rows_dict(cur.fetchall())
        recipe_ids = [int(m["recipe_id"]) for m in members]
        shelves: list[str] = []
        consolidation_kg = 0.0
        if recipe_ids:
            marks = ",".join("?" for _ in recipe_ids)
            cur.execute(
                f"""
                SELECT f.polka, f.waga
                FROM recipe_warehouse_links l
                JOIN farby f ON f.id = l.farba_id
                WHERE l.status = 'active' AND l.recipe_id IN ({marks})
                  AND f.status IN ('dostepna', 'w_uzyciu') AND f.waga > 0
                """,
                tuple(recipe_ids),
            )
            stock = rows_dict(cur.fetchall())
            shelves = sorted({(s.get("polka") or "—") for s in stock})
            weights = sorted((float(s.get("waga") or 0) for s in stock), reverse=True)
            if len(weights) > 1:
                consolidation_kg = round(sum(weights[1:]), 3)
        top.append(
            {
                "id": int(grow["id"]),
                "members": [m["source_name"] for m in members],
                "size": int(grow["member_count"]),
                "kg": round(float(grow["warehouse_kg"] or 0), 3),
                "buckets": int(grow["warehouse_buckets"] or 0),
                "shelves": shelves,
                "consolidation_kg": consolidation_kg,
            }
        )
    return {
        "counts": counts,
        "layer_labels": LAYER_LABELS,
        "computed_at": computed_at,
        "has_cache": any(c["groups"] for c in counts.values()),
        "top_identical": top,
        "consolidation_kg": round(sum(g["consolidation_kg"] for g in top), 3),
    }


def similarity_view(
    cur,
    *,
    warehouse_only: bool = False,
    layer: str = "identical",
    page: int = 1,
    per_page: int = 50,
) -> dict[str, Any]:
    """Odczyt cache grup — nigdy nie liczy podobieństw."""
    ensure_recipe_tables(cur)
    if layer not in LAYERS:
        layer = "identical"
    page = max(1, int(page or 1))
    per_page = max(1, min(200, int(per_page or 50)))
    stock_filter = " AND warehouse_buckets > 0" if warehouse_only else ""

    counts: dict[str, dict[str, Any]] = {}
    for name in LAYERS:
        cur.execute(
            f"""
            SELECT COUNT(*) AS groups_n, COALESCE(SUM(member_count), 0) AS members_n,
                   COALESCE(SUM(warehouse_kg), 0) AS kg, COALESCE(SUM(warehouse_buckets), 0) AS buckets
            FROM recipe_similarity_groups WHERE layer = ?{stock_filter}
            """,
            (name,),
        )
        row = cur.fetchone()
        counts[name] = {
            "groups": int(row_get(row, "groups_n") or 0),
            "members": int(row_get(row, "members_n") or 0),
            "kg": round(float(row_get(row, "kg") or 0), 3),
            "buckets": int(row_get(row, "buckets") or 0),
        }

    total = counts[layer]["groups"]
    offset = (page - 1) * per_page
    cur.execute(
        f"""
        SELECT id, layer, min_score, member_count, warehouse_kg, warehouse_buckets, computed_at
        FROM recipe_similarity_groups
        WHERE layer = ?{stock_filter}
        ORDER BY warehouse_kg DESC, member_count DESC, id ASC
        LIMIT ? OFFSET ?
        """,
        (layer, per_page, offset),
    )
    group_rows = rows_dict(cur.fetchall())
    groups = []
    for grow in group_rows:
        cur.execute(
            """
            SELECT recipe_id, source_name, is_reference, warehouse_kg, warehouse_buckets, diffs_json
            FROM recipe_similarity_members WHERE group_id = ?
            ORDER BY is_reference DESC, source_name, recipe_id
            """,
            (grow["id"],),
        )
        members = []
        for m in rows_dict(cur.fetchall()):
            try:
                diffs = json.loads(m.get("diffs_json") or "[]")
            except (TypeError, ValueError):
                diffs = []
            members.append(
                {
                    "recipe_id": int(m["recipe_id"]),
                    "source_name": m["source_name"],
                    "is_reference": bool(m["is_reference"]),
                    "kg": round(float(m["warehouse_kg"] or 0), 3),
                    "buckets": int(m["warehouse_buckets"] or 0),
                    "diffs": diffs,
                }
            )
        groups.append(
            {
                "id": int(grow["id"]),
                "layer": grow["layer"],
                "min_score": float(grow["min_score"]),
                "size": int(grow["member_count"]),
                "kg": round(float(grow["warehouse_kg"] or 0), 3),
                "buckets": int(grow["warehouse_buckets"] or 0),
                "members": members,
                "reference_name": members[0]["source_name"] if members else "",
            }
        )

    cur.execute("SELECT value FROM recipe_settings WHERE key=?", ("similarity_computed_at",))
    row = cur.fetchone()
    computed_at = row_get(row, "value") if row else None
    shown_to = min(offset + len(groups), total)
    return {
        "thresholds": get_layer_thresholds(cur),
        "layer_labels": LAYER_LABELS,
        "counts": counts,
        "layer": layer,
        "warehouse_only": warehouse_only,
        "groups": groups,
        "group_count": total,
        "page": page,
        "per_page": per_page,
        "shown_from": offset + 1 if groups else 0,
        "shown_to": shown_to,
        "omitted": max(0, total - shown_to),
        "has_prev": page > 1,
        "has_next": shown_to < total,
        "computed_at": computed_at,
    }


def build_groups(cur, *, warehouse_only: bool = False) -> dict[str, Any]:
    """Zgodność wsteczna: odczyt cache warstwy „podobne”, bez liczenia."""
    return similarity_view(cur, warehouse_only=warehouse_only, layer="similar")
