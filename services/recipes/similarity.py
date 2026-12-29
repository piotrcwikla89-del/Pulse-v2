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


# --- żywy magazyn: panel dashboardu i podkarta podobieństw -------------------
#
# Zasada Piotrka (2026-12-29): liczby „na stanie” liczą wyłącznie żywy
# magazyn (status dostepna/w_uzyciu i waga > 0). Grupy bez żadnej żywej
# pozycji oraz pozycje zutylizowane nie mieszają się do panelu dashboardu;
# zutylizowane z zamiennikiem żyją wyłącznie w osobnej zakładce podkarty.


def _similarity_computed_at(cur) -> str | None:
    cur.execute("SELECT value FROM recipe_settings WHERE key=?", ("similarity_computed_at",))
    row = cur.fetchone()
    return row_get(row, "value") if row else None


def _deduped_cache_groups(cur) -> list[dict[str, Any]]:
    """Grupy z cache, zagnieżdżone zestawy receptur raz — najsilniejszą warstwą."""
    cur.execute(
        "SELECT id, layer, min_score, member_count FROM recipe_similarity_groups"
    )
    group_rows = rows_dict(cur.fetchall())
    if not group_rows:
        return []
    cur.execute(
        """
        SELECT group_id, recipe_id, source_name, is_reference, diffs_json
        FROM recipe_similarity_members
        ORDER BY group_id, is_reference DESC, source_name, recipe_id
        """
    )
    members_by_group: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for m in rows_dict(cur.fetchall()):
        try:
            diffs = json.loads(m.get("diffs_json") or "[]")
        except (TypeError, ValueError):
            diffs = []
        members_by_group[int(m["group_id"])].append(
            {
                "recipe_id": int(m["recipe_id"]),
                "name": m["source_name"],
                "is_reference": bool(m["is_reference"]),
                "diffs": diffs,
            }
        )
    deduped: dict[frozenset, dict[str, Any]] = {}
    for grow in group_rows:
        members = members_by_group.get(int(grow["id"]), [])
        if len(members) < 2:
            continue
        key = frozenset(m["recipe_id"] for m in members)
        current = deduped.get(key)
        if current is None or _LAYER_RANK[grow["layer"]] > _LAYER_RANK[current["layer"]]:
            deduped[key] = {
                "id": int(grow["id"]),
                "layer": grow["layer"],
                "min_score": round(float(grow["min_score"]), 2),
                "members": members,
            }
    return list(deduped.values())


def _items_by_recipe(cur, recipe_ids: set[int]) -> dict[int, list[dict[str, Any]]]:
    """Pozycje magazynowe powiązane z recepturami — jedno zapytanie wsadowe."""
    items_by_recipe: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if not recipe_ids:
        return items_by_recipe
    marks = ",".join("?" for _ in recipe_ids)
    try:
        cur.execute(
            f"""
            SELECT l.recipe_id, f.id AS farba_id, f.pantone, f.artwork, f.polka,
                   f.waga, f.status
            FROM recipe_warehouse_links l
            JOIN farby f ON f.id = l.farba_id
            WHERE l.status = 'active' AND l.recipe_id IN ({marks})
            """,
            tuple(sorted(recipe_ids)),
        )
    except Exception:
        return items_by_recipe
    seen: set[tuple[int, int]] = set()
    for item in rows_dict(cur.fetchall()):
        pair = (int(item["recipe_id"]), int(item["farba_id"]))
        if pair in seen:
            continue
        seen.add(pair)
        items_by_recipe[pair[0]].append(item)
    return items_by_recipe


def _is_live(item: dict[str, Any]) -> bool:
    return item.get("status") in ("dostepna", "w_uzyciu") and float(item.get("waga") or 0) > 0


def _live_item_view(item: dict[str, Any], recipe_name: str = "") -> dict[str, Any]:
    return {
        "farba_id": int(item["farba_id"]),
        "pantone": item.get("pantone") or "",
        "artwork": item.get("artwork") or "",
        "polka": item.get("polka") or "",
        "waga": round(float(item.get("waga") or 0), 3),
        "status": item.get("status") or "",
        "recipe_id": int(item["recipe_id"]),
        "recipe_name": recipe_name,
    }


def _live_items(cur) -> list[dict[str, Any]]:
    """Wszystkie żywe pozycje magazynu; powiązana receptura = najnowsze
    aktywne powiązanie (jak w substitutes_for_farba)."""
    try:
        cur.execute(
            """
            SELECT f.id AS farba_id, f.pantone, f.artwork, f.polka, f.waga,
                   f.status, l.id AS link_id, l.recipe_id
            FROM farby f
            LEFT JOIN recipe_warehouse_links l
                   ON l.farba_id = f.id AND l.status = 'active'
            WHERE f.status IN ('dostepna', 'w_uzyciu') AND f.waga > 0
            """
        )
    except Exception:
        return []
    by_farba: dict[int, dict[str, Any]] = {}
    for row in rows_dict(cur.fetchall()):
        fid = int(row["farba_id"])
        current = by_farba.get(fid)
        if current is None or (row.get("link_id") or 0) > (current.get("link_id") or 0):
            by_farba[fid] = row
    return list(by_farba.values())


def similarity_live_summary(cur) -> dict[str, Any]:
    """Prosty panel dashboardu: wymienność wyłącznie w żywym magazynie.

    Dla każdej żywej pozycji powiązanej z recepturą najlepsza warstwa
    zamiennika na stanie (inna żywa pozycja; ta sama receptura = identical).
    Kandydaci pochodzą z cache grup, dokładna warstwa liczona tylko dla par
    receptur z grup, które obie mają żywy stan; składy jednym zapytaniem.
    Zutylizowane i grupy bez stanu nie wchodzą do żadnych liczb panelu.
    """
    ensure_recipe_tables(cur)
    computed_at = _similarity_computed_at(cur)
    groups = _deduped_cache_groups(cur)
    live = _live_items(cur)

    live_by_recipe: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in live:
        if item.get("recipe_id"):
            live_by_recipe[int(item["recipe_id"])].append(item)

    # Dokładne warstwy par receptur z grup, gdy obie strony mają żywy stan.
    pair_layers: dict[tuple[int, int], str] = {}
    candidate_recipes: dict[int, set[int]] = defaultdict(set)
    involved: set[int] = set()
    group_member_ids: list[list[int]] = []
    for group in groups:
        member_ids = [m["recipe_id"] for m in group["members"]]
        group_member_ids.append(member_ids)
        stocked = [rid for rid in member_ids if live_by_recipe.get(rid)]
        for rid in stocked:
            candidate_recipes[rid].update(x for x in stocked if x != rid)
            involved.add(rid)
    compositions = _compositions_for_recipes(cur, sorted(involved))
    thresholds = get_layer_thresholds(cur)
    for group, member_ids in zip(groups, group_member_ids):
        stocked = sorted(rid for rid in member_ids if live_by_recipe.get(rid))
        for a, b in combinations(stocked, 2):
            if (a, b) in pair_layers:
                continue
            _score, layer = pair_layer(
                compositions.get(a, {}), compositions.get(b, {}), thresholds
            )
            if layer is not None:
                pair_layers[(a, b)] = layer

    with_substitute = {
        layer: {"items": 0, "kg": 0.0, "buckets": 0} for layer in LAYERS
    }
    for item in live:
        rid = int(item["recipe_id"]) if item.get("recipe_id") else None
        if rid is None:
            continue
        best: str | None = None
        if len(live_by_recipe.get(rid, [])) > 1:
            best = "identical"  # ta sama receptura na stanie
        else:
            for other in candidate_recipes.get(rid, ()):
                layer = pair_layers.get((min(rid, other), max(rid, other)))
                if layer and (best is None or _LAYER_RANK[layer] > _LAYER_RANK[best]):
                    best = layer
                    if best == "identical":
                        break
        if best is None:
            continue
        bucket = with_substitute[best]
        bucket["items"] += 1
        bucket["buckets"] += 1
        bucket["kg"] = round(bucket["kg"] + float(item.get("waga") or 0), 3)

    total_with = {
        "items": sum(v["items"] for v in with_substitute.values()),
        "kg": round(sum(v["kg"] for v in with_substitute.values()), 3),
        "buckets": sum(v["buckets"] for v in with_substitute.values()),
    }

    groups_with_stock = 0
    consolidation_kg = 0.0
    counted_farby: set[int] = set()
    identical_stocked = []
    for group, member_ids in zip(groups, group_member_ids):
        stocked_items: dict[int, dict[str, Any]] = {}
        for rid in member_ids:
            for item in live_by_recipe.get(rid, []):
                stocked_items[int(item["farba_id"])] = item
        if not stocked_items:
            continue
        groups_with_stock += 1
        if group["layer"] == "identical":
            identical_stocked.append(stocked_items)
    for stocked_items in sorted(
        identical_stocked,
        key=lambda items: -sum(float(i.get("waga") or 0) for i in items.values()),
    ):
        weights = sorted(
            (
                float(i.get("waga") or 0)
                for fid, i in stocked_items.items()
                if fid not in counted_farby
            ),
            reverse=True,
        )
        counted_farby.update(stocked_items)
        if len(weights) > 1:
            consolidation_kg += sum(weights[1:])

    live_linked = sum(1 for i in live if i.get("recipe_id"))
    return {
        "has_cache": bool(computed_at) or bool(groups),
        "computed_at": computed_at,
        "live_total": len(live),
        "live_linked": live_linked,
        "live_unlinked": len(live) - live_linked,
        "live_kg": round(sum(float(i.get("waga") or 0) for i in live), 3),
        "with_substitute": with_substitute,
        "total_with_substitute": total_with,
        "with_substitute_total": total_with,
        "with_substitute_pct": round(100.0 * total_with["items"] / len(live), 1)
        if live
        else 0.0,
        "consolidation_kg": round(consolidation_kg, 3),
        "groups_with_stock": groups_with_stock,
        "layer_labels": LAYER_LABELS,
        "layer_short_labels": LAYER_SHORT_LABELS,
    }


def similarity_live_page(
    cur, *, group_limit: int = 500, disposed_limit: int = 300
) -> dict[str, Any]:
    """Dane podkarty /magazyn/podobienstwa.

    Grupy wyłącznie z co najmniej jedną żywą pozycją (has_stock), po dedupe
    zagnieżdżonych najsilniejszą warstwą; przy recepturze tylko jej żywe
    pozycje z półką/artworkiem. Zutylizowane z zamiennikiem na stanie to
    osobna lista `disposed` (najlepszy zamiennik per pozycja, jak w
    dotychczasowym dashboardzie) — nigdy nie miesza się z grupami.
    """
    ensure_recipe_tables(cur)
    group_limit = max(10, min(1000, int(group_limit or 500)))
    disposed_limit = max(10, min(1000, int(disposed_limit or 300)))
    summary = similarity_live_summary(cur)
    groups = _deduped_cache_groups(cur)
    all_recipe_ids = {m["recipe_id"] for g in groups for m in g["members"]}
    items_by_recipe = _items_by_recipe(cur, all_recipe_ids)

    group_views: list[dict[str, Any]] = []
    disposed_sources: list[tuple[dict[str, Any], list[dict], list[dict]]] = []
    for group in groups:
        members_out = []
        stock_items: list[dict[str, Any]] = []
        disposed_items: list[dict[str, Any]] = []
        max_deviation = {"pp": 0.0, "ingredient": ""}
        reference_id = None
        for m in group["members"]:
            rid = m["recipe_id"]
            if m["is_reference"]:
                reference_id = rid
            for d in m["diffs"]:
                if abs(float(d.get("diff") or 0)) > max_deviation["pp"]:
                    max_deviation = {
                        "pp": round(abs(float(d["diff"])), 3),
                        "ingredient": d.get("name") or d.get("code") or "",
                    }
            m_stock = [
                _live_item_view(i, m["name"])
                for i in items_by_recipe.get(rid, [])
                if _is_live(i)
            ]
            m_stock.sort(key=lambda i: (i["polka"], -i["waga"], i["farba_id"]))
            m_disposed = [
                _live_item_view(i, m["name"])
                for i in items_by_recipe.get(rid, [])
                if i.get("status") == "zutylizowana"
            ]
            stock_items.extend(m_stock)
            disposed_items.extend(m_disposed)
            members_out.append(
                {
                    "recipe_id": rid,
                    "name": m["name"],
                    "is_reference": m["is_reference"],
                    "kg": round(sum(i["waga"] for i in m_stock), 3),
                    "buckets": len(m_stock),
                    "items": m_stock,
                }
            )
        stock_items = list({i["farba_id"]: i for i in stock_items}.values())
        disposed_items = list({i["farba_id"]: i for i in disposed_items}.values())
        if not stock_items:
            continue  # grupa bez żywego stanu nie trafia na podkartę
        weights = sorted((i["waga"] for i in stock_items), reverse=True)
        search_parts = [m["name"] for m in members_out]
        search_parts += [
            f"{i['pantone']} {i['artwork']} {i['polka']}" for i in stock_items
        ]
        view = {
            "id": group["id"],
            "layer": group["layer"],
            "layer_label": LAYER_SHORT_LABELS[group["layer"]],
            "min_score": group["min_score"],
            "size": len(members_out),
            "reference_recipe_id": reference_id,
            "members": members_out,
            "kg": round(sum(i["waga"] for i in stock_items), 3),
            "buckets": len(stock_items),
            "in_use_buckets": sum(1 for i in stock_items if i["status"] == "w_uzyciu"),
            "in_use_kg": round(
                sum(i["waga"] for i in stock_items if i["status"] == "w_uzyciu"), 3
            ),
            "shelves": sorted({i["polka"] or "—" for i in stock_items}),
            "consolidation_kg": round(sum(weights[1:]), 3) if len(weights) > 1 else 0.0,
            "max_deviation": max_deviation,
            "has_stock": True,
            "search": " ".join(search_parts).lower(),
        }
        group_views.append(view)
        if disposed_items:
            disposed_sources.append((view, disposed_items, stock_items))

    # Zutylizowane z zamiennikiem: najlepszy zamiennik na stanie per pozycja.
    thresholds = get_layer_thresholds(cur)
    involved: set[int] = set()
    for _view, disp_items, stock_items in disposed_sources:
        for disp in disp_items:
            for stock in stock_items:
                if stock["farba_id"] != disp["farba_id"]:
                    involved.add(disp["recipe_id"])
                    involved.add(stock["recipe_id"])
    compositions = _compositions_for_recipes(cur, sorted(involved))
    disposed_candidates: dict[int, dict[str, Any]] = {}
    for view, disp_items, stock_items in disposed_sources:
        for disp in disp_items:
            for stock in stock_items:
                if stock["farba_id"] == disp["farba_id"]:
                    continue
                if stock["recipe_id"] == disp["recipe_id"]:
                    score, layer = 100.0, "identical"
                else:
                    score, layer = pair_layer(
                        compositions.get(disp["recipe_id"], {}),
                        compositions.get(stock["recipe_id"], {}),
                        thresholds,
                    )
                    if layer is None:
                        continue
                candidate = {
                    **disp,
                    "layer": layer,
                    "layer_label": LAYER_SHORT_LABELS[layer],
                    "score": round(float(score), 2),
                    "substitute": stock,
                    "group_id": view["id"],
                    "search": (
                        f"{disp['pantone']} {disp['artwork']} {disp['polka']} "
                        f"{disp['recipe_name']} {stock['pantone']} {stock['artwork']} "
                        f"{stock['polka']} {stock['recipe_name']}"
                    ).lower(),
                }
                rank = (_LAYER_RANK[layer], score, stock["waga"])
                current = disposed_candidates.get(disp["farba_id"])
                if current is None or rank > current["_rank"]:
                    candidate["_rank"] = rank
                    disposed_candidates[disp["farba_id"]] = candidate
    disposed = sorted(
        disposed_candidates.values(),
        key=lambda d: (-_LAYER_RANK[d["layer"]], -d["score"], -d["waga"], d["farba_id"]),
    )
    for entry in disposed:
        entry.pop("_rank", None)

    group_views.sort(key=lambda g: (-g["kg"], -g["min_score"], g["id"]))
    shown_groups = group_views[:group_limit]
    return {
        "has_cache": summary["has_cache"],
        "computed_at": summary["computed_at"],
        "summary": summary,
        "kpi": summary,
        "layer_labels": LAYER_LABELS,
        "layer_short_labels": LAYER_SHORT_LABELS,
        "groups": shown_groups,
        "disposed": disposed[:disposed_limit],
        "payload": {
            "groups_total": len(group_views),
            "groups_shown": len(shown_groups),
            "disposed_total": len(disposed),
            "disposed_shown": min(len(disposed), disposed_limit),
        },
    }


def recipe_composition(
    cur, recipe_id: int, reference_id: int | None = None
) -> dict[str, Any] | None:
    """Skład bieżącej wersji receptury do rozwijanych szczegółów podkarty.

    Lista składników malejąco po procencie; nazwa z opisu przy składniku
    wersji, potem ze słownika recipe_ingredients, na końcu kod. Gdy podano
    referencję, diff_pp to różnica w punktach procentowych względem niej
    (składniki występujące tylko w referencji pokazują 0%). Zwraca None,
    gdy receptury nie ma albo nie ma składu.
    """
    ensure_recipe_tables(cur)
    recipe_id = int(recipe_id)
    wanted = [recipe_id]
    if reference_id and int(reference_id) != recipe_id:
        wanted.append(int(reference_id))
    marks = ",".join("?" for _ in wanted)
    cur.execute(
        f"""
        SELECT r.id AS recipe_id, r.source_name, c.ingredient_code,
               c.ingredient_description, ri.description AS dict_description,
               c.percent
        FROM recipes r
        LEFT JOIN recipe_version_components c ON c.version_id = r.current_version_id
        LEFT JOIN recipe_ingredients ri ON ri.code = c.ingredient_code
        WHERE r.id IN ({marks})
        """,
        tuple(wanted),
    )
    recipes: dict[int, dict[str, Any]] = {}
    for row in rows_dict(cur.fetchall()):
        rec = recipes.setdefault(
            int(row["recipe_id"]), {"name": row["source_name"], "comp": {}}
        )
        code = row.get("ingredient_code")
        if not code:
            continue
        entry = rec["comp"].setdefault(code, {"percent": 0.0, "name": ""})
        entry["percent"] += float(row.get("percent") or 0)
        if not entry["name"]:
            entry["name"] = (
                row.get("ingredient_description") or row.get("dict_description") or ""
            )
    main = recipes.get(recipe_id)
    if main is None or not main["comp"]:
        return None
    reference = recipes.get(int(reference_id)) if len(wanted) > 1 else None
    if reference is not None and not reference["comp"]:
        reference = None
    ref_comp = reference["comp"] if reference else {}
    ingredients = []
    for code in set(main["comp"]) | set(ref_comp):
        entry = main["comp"].get(code)
        percent = round(entry["percent"], 3) if entry else 0.0
        name = (entry or {}).get("name") or ref_comp.get(code, {}).get("name") or code
        ingredients.append(
            {
                "code": code,
                "name": name,
                "percent": percent,
                "diff_pp": round(percent - ref_comp.get(code, {}).get("percent", 0.0), 3)
                if reference
                else None,
            }
        )
    ingredients.sort(key=lambda i: (-i["percent"], i["code"]))
    return {
        "recipe_id": recipe_id,
        "name": main["name"],
        "reference_id": int(reference_id) if reference else None,
        "reference_name": reference["name"] if reference else None,
        "total_percent": round(sum(e["percent"] for e in main["comp"].values()), 3),
        "ingredients": ingredients,
    }


def similarity_dashboard(
    cur, *, top_groups: int = 5, group_limit: int = 500, disposed_limit: int = 300
) -> dict[str, Any]:
    """Dane sekcji podobieństw dashboardu magazynu — tylko cache grup.

    Zwraca KPI, listę grup (z recepturami, pozycjami na stanie i
    zutylizowanymi, półkami, konsolidacją i maks. odchyleniem składnika)
    oraz listę pozycji zutylizowanych, które mają zamiennik na stanie.
    Zapytania są wsadowe (grupy, członkowie, pozycje — po jednym), a
    payload do filtracji po stronie klienta jest ograniczony limitem grup
    o największej masie na stanie / z zamiennikiem dla zutylizowanych.
    Podobieństw nie liczy — czyta wyłącznie cache recipe_similarity_*.
    """
    ensure_recipe_tables(cur)
    group_limit = max(10, min(1000, int(group_limit or 500)))
    disposed_limit = max(10, min(1000, int(disposed_limit or 300)))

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
    has_cache = any(c["groups"] for c in counts.values())
    empty_kpi = {
        "groups_with_stock": 0,
        "identical_kg": 0.0,
        "identical_buckets": 0,
        "consolidation_kg": 0.0,
        "disposed_with_substitute": 0,
        "disposed_with_substitute_kg": 0.0,
        "disposed_total": 0,
        "disposed_total_kg": 0.0,
    }
    if not has_cache:
        return {
            "counts": counts,
            "layer_labels": LAYER_LABELS,
            "layer_short_labels": LAYER_SHORT_LABELS,
            "computed_at": computed_at,
            "has_cache": False,
            "top_identical": [],
            "consolidation_kg": 0.0,
            "kpi": empty_kpi,
            "groups": [],
            "disposed": [],
            "payload": {"groups_total": 0, "groups_shown": 0, "disposed_total": 0, "disposed_shown": 0},
        }

    # Grupy wszystkich warstw; ten sam zestaw receptur występuje w warstwach
    # zagnieżdżonych — zostawiamy najsilniejszą warstwę dla danego zestawu.
    cur.execute(
        """
        SELECT id, layer, min_score, member_count, warehouse_kg, warehouse_buckets
        FROM recipe_similarity_groups
        """
    )
    group_rows = rows_dict(cur.fetchall())
    cur.execute(
        """
        SELECT group_id, recipe_id, source_name, is_reference, diffs_json
        FROM recipe_similarity_members
        ORDER BY group_id, is_reference DESC, source_name, recipe_id
        """
    )
    members_by_group: dict[int, list[dict[str, Any]]] = defaultdict(list)
    all_recipe_ids: set[int] = set()
    for m in rows_dict(cur.fetchall()):
        members_by_group[int(m["group_id"])].append(m)
        all_recipe_ids.add(int(m["recipe_id"]))

    deduped: dict[frozenset, dict[str, Any]] = {}
    for grow in group_rows:
        members = members_by_group.get(int(grow["id"]), [])
        if len(members) < 2:
            continue
        key = frozenset(int(m["recipe_id"]) for m in members)
        current = deduped.get(key)
        if current is None or _LAYER_RANK[grow["layer"]] > _LAYER_RANK[current["layer"]]:
            deduped[key] = {**grow, "members": members}

    # Pozycje magazynowe powiązane z recepturami grup — jedno zapytanie.
    items_by_recipe: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if all_recipe_ids:
        marks = ",".join("?" for _ in all_recipe_ids)
        try:
            cur.execute(
                f"""
                SELECT l.recipe_id, f.id AS farba_id, f.pantone, f.artwork, f.polka,
                       f.waga, f.status
                FROM recipe_warehouse_links l
                JOIN farby f ON f.id = l.farba_id
                WHERE l.status = 'active' AND l.recipe_id IN ({marks})
                """,
                tuple(sorted(all_recipe_ids)),
            )
            seen: set[tuple[int, int]] = set()
            for item in rows_dict(cur.fetchall()):
                pair = (int(item["recipe_id"]), int(item["farba_id"]))
                if pair in seen:
                    continue
                seen.add(pair)
                items_by_recipe[pair[0]].append(item)
        except Exception:
            items_by_recipe = defaultdict(list)

    def _item_view(item: dict[str, Any], recipe_name: str) -> dict[str, Any]:
        return {
            "farba_id": int(item["farba_id"]),
            "pantone": item.get("pantone") or "",
            "artwork": item.get("artwork") or "",
            "polka": item.get("polka") or "",
            "waga": round(float(item.get("waga") or 0), 3),
            "status": item.get("status") or "",
            "recipe_id": int(item["recipe_id"]),
            "recipe_name": recipe_name,
        }

    groups: list[dict[str, Any]] = []
    for grow in deduped.values():
        members_out = []
        stock_items: list[dict[str, Any]] = []
        disposed_items: list[dict[str, Any]] = []
        max_deviation = {"pp": 0.0, "ingredient": ""}
        for m in grow["members"]:
            rid = int(m["recipe_id"])
            try:
                diffs = json.loads(m.get("diffs_json") or "[]")
            except (TypeError, ValueError):
                diffs = []
            for d in diffs:
                if abs(float(d.get("diff") or 0)) > max_deviation["pp"]:
                    max_deviation = {
                        "pp": round(abs(float(d["diff"])), 3),
                        "ingredient": d.get("name") or d.get("code") or "",
                    }
            m_stock = [
                _item_view(i, m["source_name"])
                for i in items_by_recipe.get(rid, [])
                if i.get("status") in ("dostepna", "w_uzyciu") and float(i.get("waga") or 0) > 0
            ]
            m_disposed = [
                _item_view(i, m["source_name"])
                for i in items_by_recipe.get(rid, [])
                if i.get("status") == "zutylizowana"
            ]
            stock_items.extend(m_stock)
            disposed_items.extend(m_disposed)
            members_out.append(
                {
                    "recipe_id": rid,
                    "name": m["source_name"],
                    "is_reference": bool(m["is_reference"]),
                    "kg": round(sum(i["waga"] for i in m_stock), 3),
                    "buckets": len(m_stock),
                    "disposed_kg": round(sum(i["waga"] for i in m_disposed), 3),
                    "disposed_buckets": len(m_disposed),
                }
            )
        # Pozycja powiązana z kilkoma recepturami grupy liczy się raz.
        stock_items = list({i["farba_id"]: i for i in stock_items}.values())
        disposed_items = list({i["farba_id"]: i for i in disposed_items}.values())
        stock_kg = round(sum(i["waga"] for i in stock_items), 3)
        disposed_kg = round(sum(i["waga"] for i in disposed_items), 3)
        weights = sorted((i["waga"] for i in stock_items), reverse=True)
        consolidation_kg = round(sum(weights[1:]), 3) if len(weights) > 1 else 0.0
        search_parts = [m["name"] for m in members_out]
        search_parts += [
            f"{i['pantone']} {i['artwork']} {i['polka']}" for i in stock_items + disposed_items
        ]
        groups.append(
            {
                "id": int(grow["id"]),
                "layer": grow["layer"],
                "layer_label": LAYER_SHORT_LABELS[grow["layer"]],
                "min_score": round(float(grow["min_score"]), 2),
                "size": len(members_out),
                "members": members_out,
                "kg": stock_kg,
                "buckets": len(stock_items),
                "in_use_buckets": sum(1 for i in stock_items if i["status"] == "w_uzyciu"),
                "in_use_kg": round(
                    sum(i["waga"] for i in stock_items if i["status"] == "w_uzyciu"), 3
                ),
                "disposed_kg": disposed_kg,
                "disposed_buckets": len(disposed_items),
                "shelves": sorted({i["polka"] or "—" for i in stock_items}),
                "disposed_shelves": sorted({i["polka"] or "—" for i in disposed_items}),
                "consolidation_kg": consolidation_kg,
                "max_deviation": max_deviation,
                "has_stock": bool(stock_items),
                "has_disposed_substitute": bool(stock_items and disposed_items),
                "search": " ".join(search_parts).lower(),
                "_stock_items": stock_items,
                "_disposed_items": disposed_items,
            }
        )

    # Zutylizowane z zamiennikiem na stanie: najlepszy zamiennik per pozycja.
    thresholds = get_layer_thresholds(cur)
    disposed_candidates: dict[int, dict[str, Any]] = {}
    involved_recipes: set[int] = set()
    for group in groups:
        if not group["has_disposed_substitute"]:
            continue
        for disp in group["_disposed_items"]:
            for stock in group["_stock_items"]:
                if stock["farba_id"] == disp["farba_id"]:
                    continue
                involved_recipes.add(disp["recipe_id"])
                involved_recipes.add(stock["recipe_id"])
    compositions = _compositions_for_recipes(cur, sorted(involved_recipes))
    for group in groups:
        if not group["has_disposed_substitute"]:
            continue
        for disp in group["_disposed_items"]:
            for stock in group["_stock_items"]:
                if stock["farba_id"] == disp["farba_id"]:
                    continue
                if stock["recipe_id"] == disp["recipe_id"]:
                    score, layer = 100.0, "identical"
                else:
                    score, layer = pair_layer(
                        compositions.get(disp["recipe_id"], {}),
                        compositions.get(stock["recipe_id"], {}),
                        thresholds,
                    )
                    if layer is None:
                        continue
                candidate = {
                    **disp,
                    "layer": layer,
                    "layer_label": LAYER_SHORT_LABELS[layer],
                    "score": round(float(score), 2),
                    "substitute": stock,
                    "group_id": group["id"],
                    "search": (
                        f"{disp['pantone']} {disp['artwork']} {disp['polka']} "
                        f"{disp['recipe_name']} {stock['pantone']} {stock['artwork']} "
                        f"{stock['polka']} {stock['recipe_name']}"
                    ).lower(),
                }
                current = disposed_candidates.get(disp["farba_id"])
                rank = (_LAYER_RANK[layer], score, stock["waga"])
                if current is None or rank > current["_rank"]:
                    candidate["_rank"] = rank
                    disposed_candidates[disp["farba_id"]] = candidate
    disposed = sorted(
        disposed_candidates.values(),
        key=lambda d: (-_LAYER_RANK[d["layer"]], -d["score"], -d["waga"], d["farba_id"]),
    )
    for entry in disposed:
        entry.pop("_rank", None)

    # KPI liczone na pełnym zbiorze, przed ograniczeniem payloadu.
    identical_groups = [g for g in groups if g["layer"] == "identical"]
    try:
        cur.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(waga), 0) AS kg FROM farby "
            "WHERE status = 'zutylizowana'"
        )
        drow = cur.fetchone()
        disposed_total = int(row_get(drow, "n") or 0)
        disposed_total_kg = round(float(row_get(drow, "kg") or 0), 3)
    except Exception:
        disposed_total, disposed_total_kg = 0, 0.0
    kpi = {
        "groups_with_stock": sum(1 for g in groups if g["has_stock"]),
        "identical_kg": round(sum(g["kg"] for g in identical_groups), 3),
        "identical_buckets": sum(g["buckets"] for g in identical_groups),
        "consolidation_kg": round(sum(g["consolidation_kg"] for g in identical_groups), 3),
        "disposed_with_substitute": len(disposed),
        "disposed_with_substitute_kg": round(sum(d["waga"] for d in disposed), 3),
        "disposed_total": disposed_total,
        "disposed_total_kg": disposed_total_kg,
    }

    # Payload: najpierw grupy z zapasem / zamiennikiem dla zutylizowanych,
    # potem największa masa; reszta tylko jako liczba w payload.
    groups_total = len(groups)
    groups.sort(
        key=lambda g: (
            not g["has_stock"],
            not g["has_disposed_substitute"],
            -g["kg"],
            -g["disposed_kg"],
            -g["min_score"],
            g["id"],
        )
    )
    shown_groups = groups[:group_limit]
    for group in shown_groups:
        group.pop("_stock_items", None)
        group.pop("_disposed_items", None)

    # Zgodność wsteczna: top grup identycznych na kilku półkach.
    top_identical = [
        {
            "id": g["id"],
            "members": [m["name"] for m in g["members"]],
            "size": g["size"],
            "kg": g["kg"],
            "buckets": g["buckets"],
            "shelves": g["shelves"],
            "consolidation_kg": g["consolidation_kg"],
        }
        for g in sorted(
            (g for g in identical_groups if g["buckets"] > 1),
            key=lambda g: (-g["kg"], g["id"]),
        )[: max(1, min(20, int(top_groups or 5)))]
    ]
    return {
        "counts": counts,
        "layer_labels": LAYER_LABELS,
        "layer_short_labels": LAYER_SHORT_LABELS,
        "computed_at": computed_at,
        "has_cache": True,
        "top_identical": top_identical,
        "consolidation_kg": round(sum(g["consolidation_kg"] for g in top_identical), 3),
        "kpi": kpi,
        "groups": shown_groups,
        "disposed": disposed[:disposed_limit],
        "payload": {
            "groups_total": groups_total,
            "groups_shown": len(shown_groups),
            "disposed_total": len(disposed),
            "disposed_shown": min(len(disposed), disposed_limit),
        },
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
