"""Podobieństwo składów receptur: Total Variation na kodach składników."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from services.recipes.dbutil import row_get, rows_dict
from services.recipes.schema import ensure_recipe_tables


def aggregated_composition(cur, version_id: int) -> dict[str, float]:
    cur.execute(
        """
        SELECT ingredient_code, percent FROM recipe_version_components
        WHERE version_id=?
        """,
        (version_id,),
    )
    grouped: dict[str, float] = defaultdict(float)
    for row in cur.fetchall():
        grouped[row_get(row, "ingredient_code")] += float(row_get(row, "percent") or 0)
    return dict(grouped)


def tv_similarity(left: dict[str, float], right: dict[str, float]) -> float:
    keys = set(left) | set(right)
    total = sum(abs(left.get(k, 0.0) - right.get(k, 0.0)) for k in keys)
    return round(100.0 - 0.5 * total, 4)


def get_threshold(cur) -> float:
    ensure_recipe_tables(cur)
    cur.execute("SELECT value FROM recipe_settings WHERE key=?", ("similarity_threshold",))
    row = cur.fetchone()
    try:
        return float(row_get(row, "value", 97) or 97)
    except (TypeError, ValueError):
        return 97.0


def set_threshold(cur, value: float) -> None:
    ensure_recipe_tables(cur)
    cur.execute("SELECT key FROM recipe_settings WHERE key=?", ("similarity_threshold",))
    if cur.fetchone():
        cur.execute(
            "UPDATE recipe_settings SET value=? WHERE key=?",
            (str(value), "similarity_threshold"),
        )
    else:
        cur.execute(
            "INSERT INTO recipe_settings (key, value) VALUES (?, ?)",
            ("similarity_threshold", str(value)),
        )


def _pair_score(cur, left_id: int, right_id: int, left: dict[str, float], right: dict[str, float]) -> float:
    a, b = (left_id, right_id) if left_id < right_id else (right_id, left_id)
    cur.execute(
        "SELECT score FROM recipe_similarity_cache WHERE left_version_id=? AND right_version_id=?",
        (a, b),
    )
    row = cur.fetchone()
    if row:
        return float(row_get(row, "score"))
    score = tv_similarity(left, right)
    try:
        cur.execute(
            """
            INSERT INTO recipe_similarity_cache (left_version_id, right_version_id, score)
            VALUES (?, ?, ?)
            """,
            (a, b, score),
        )
    except Exception:
        pass
    return score


def complete_linkage_groups(items: list[dict[str, Any]], threshold: float, score_fn) -> list[list[dict[str, Any]]]:
    groups = [[item] for item in items]
    changed = True
    while changed:
        changed = False
        best = None
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                if _groups_compatible(groups[i], groups[j], threshold, score_fn):
                    best = (i, j)
                    break
            if best:
                break
        if best:
            i, j = best
            groups[i] = groups[i] + groups[j]
            del groups[j]
            changed = True
    return [g for g in groups if len(g) > 1]


def _groups_compatible(left, right, threshold, score_fn) -> bool:
    for a in left:
        for b in right:
            if score_fn(a, b) < threshold:
                return False
    return True


def build_groups(cur, *, warehouse_only: bool = False) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    threshold = get_threshold(cur)
    sql = """
        SELECT r.id, r.source_name, r.current_version_id
        FROM recipes r
        WHERE r.current_version_id IS NOT NULL
    """
    if warehouse_only:
        sql += """
            AND r.id IN (
                SELECT recipe_id FROM recipe_warehouse_links
                WHERE status='active' AND farba_id IN (
                    SELECT id FROM farby WHERE status IN ('dostepna', 'w_uzyciu') AND waga > 0
                )
            )
        """
    cur.execute(sql)
    recipes = rows_dict(cur.fetchall())
    compositions = {}
    for rec in recipes:
        compositions[rec["current_version_id"]] = aggregated_composition(cur, rec["current_version_id"])

    def score_fn(a, b):
        return _pair_score(
            cur,
            a["current_version_id"],
            b["current_version_id"],
            compositions[a["current_version_id"]],
            compositions[b["current_version_id"]],
        )

    groups = complete_linkage_groups(recipes, threshold, score_fn)
    result_groups = []
    warehouse_mass_total = 0.0
    if warehouse_only:
        cur.execute("SELECT COALESCE(SUM(waga),0) FROM farby WHERE status IN ('dostepna','w_uzyciu')")
        warehouse_mass_total = float(cur.fetchone()[0] or 0)
    for group in groups:
        members = []
        mass = 0.0
        batch_count = 0
        for rec in group:
            member = {"recipe_id": rec["id"], "source_name": rec["source_name"], "kg": 0.0, "batches": 0}
            if warehouse_only:
                cur.execute(
                    """
                    SELECT COUNT(*) AS n, COALESCE(SUM(f.waga),0) AS kg
                    FROM recipe_warehouse_links l
                    JOIN farby f ON f.id = l.farba_id
                    WHERE l.recipe_id=? AND l.status='active' AND f.status IN ('dostepna','w_uzyciu')
                    """,
                    (rec["id"],),
                )
                row = cur.fetchone()
                member["batches"] = int(row_get(row, "n") or 0)
                member["kg"] = float(row_get(row, "kg") or 0)
                mass += member["kg"]
                batch_count += member["batches"]
            members.append(member)
        result_groups.append(
            {
                "size": len(members),
                "members": members,
                "kg": round(mass, 3),
                "warehouse_batches": batch_count,
            }
        )
    result_groups.sort(key=lambda g: (g["kg"], g["size"]), reverse=True)
    covered = sum(g["kg"] for g in result_groups)
    return {
        "threshold": threshold,
        "warehouse_only": warehouse_only,
        "group_count": len(result_groups),
        "recipe_count": sum(g["size"] for g in result_groups),
        "groups": result_groups[:50],
        "warehouse_mass_total": warehouse_mass_total,
        "warehouse_mass_covered": covered,
        "warehouse_mass_pct": round((covered / warehouse_mass_total * 100), 2) if warehouse_mass_total else 0,
    }
