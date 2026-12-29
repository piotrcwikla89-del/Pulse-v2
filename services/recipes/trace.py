"""Traceability pozycji magazynowej: receptura, dozowanie, plany, ruchy magazynu."""

from __future__ import annotations

import json
from typing import Any

from services.recipes.dbutil import row_dict, row_get, rows_dict
from services.recipes.identity import artwork_tokens, exact_name, warehouse_artwork_tokens
from services.recipes.matching import (
    active_link_for_farba,
    candidates_for_farba,
    rebuild_candidates_for_farba,
)
from services.recipes.queries import recipe_detail
from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import substitutes_for_farba


def _plan_artwork_tokens(plan: dict[str, Any]) -> set[str]:
    tokens = set(artwork_tokens(plan.get("artwork_number"), plan.get("order_name"), plan.get("order_number")))
    raw = exact_name(plan.get("artwork_number") or "").strip()
    if raw:
        tokens.add(raw)
    return tokens


def related_plans(cur, farba: dict[str, Any], recipe: dict[str, Any] | None) -> list[dict[str, Any]]:
    tokens = set(warehouse_artwork_tokens(farba.get("artwork")))
    reasons_base = []
    if farba.get("artwork"):
        reasons_base.append("artwork z kolumny magazynu")
    if recipe:
        for ident in recipe.get("identifiers") or []:
            if ident.get("kind") == "artwork_token":
                tokens.add(ident.get("value"))
        if recipe.get("source_name"):
            tokens.update(artwork_tokens(recipe.get("source_name"), recipe.get("description")))

    lubs = set()
    if farba.get("lub"):
        lubs.add(str(farba.get("lub")))
    try:
        cur.execute("SELECT lub_number, plan_id FROM farba_lub_assignments WHERE farba_id=?", (farba["id"],))
        assignments = rows_dict(cur.fetchall())
    except Exception:
        assignments = []
    for row in assignments:
        if row.get("lub_number"):
            lubs.add(str(row.get("lub_number")))

    cur.execute(
        """
        SELECT id, machine, order_number, artwork_number, lub_number, order_name, status, planned_date
        FROM production_plans
        ORDER BY id DESC
        """
    )
    plans = rows_dict(cur.fetchall())
    matched = []
    assigned_plan_ids = {row.get("plan_id") for row in assignments if row.get("plan_id")}
    for plan in plans:
        reasons = []
        plan_tokens = _plan_artwork_tokens(plan)
        overlap = sorted(tokens & plan_tokens)
        if overlap:
            if farba.get("artwork") and set(warehouse_artwork_tokens(farba.get("artwork"))) & plan_tokens:
                reasons.append("artwork magazynu = artwork planu")
            else:
                reasons.append("artwork z nazwy receptury = artwork planu")
        lub = str(plan.get("lub_number") or "")
        if lub and lub in lubs:
            reasons.append("LUB pozycji magazynowej")
        if plan.get("id") in assigned_plan_ids:
            reasons.append("ręczne przypisanie farby do zlecenia")
        if not reasons:
            continue
        item = dict(plan)
        item["reasons"] = reasons
        matched.append(item)
    return matched


def warehouse_operations(cur, farba: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        cur.execute(
            """
            SELECT * FROM operacje
            WHERE farba_id=? OR farba=?
            ORDER BY id DESC
            """,
            (farba["id"], farba.get("pantone")),
        )
        return rows_dict(cur.fetchall())
    except Exception:
        return []


def _lub_family(cur, farba):
    try:
        from services.magazyn_lub import lub_family_for_farba

        return lub_family_for_farba(cur, farba)
    except Exception:  # noqa: BLE001
        return {"lub": [], "artworks": [], "others_on_stock": [], "others_total": 0,
                "conflict": False, "ambiguous": False, "from_wykaz": False}


def farba_trace(cur, farba_id: int, *, refresh_candidates: bool = False) -> dict[str, Any] | None:
    ensure_recipe_tables(cur)
    cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
    row = cur.fetchone()
    if not row:
        return None
    farba = row_dict(row)
    if refresh_candidates:
        cur.execute("SELECT COUNT(*) FROM recipe_warehouse_candidates WHERE farba_id=?", (farba_id,))
        if int(cur.fetchone()[0] or 0) == 0:
            rebuild_candidates_for_farba(cur, farba_id)
    link = active_link_for_farba(cur, farba_id)
    recipe = recipe_detail(cur, link["recipe_id"]) if link else None
    candidates = candidates_for_farba(cur, farba_id)
    if not candidates:
        rebuild_candidates_for_farba(cur, farba_id)
        candidates = candidates_for_farba(cur, farba_id)
        link = active_link_for_farba(cur, farba_id)
        recipe = recipe_detail(cur, link["recipe_id"]) if link else None

    history = (recipe or {}).get("history") or []
    versions = (recipe or {}).get("versions") or []
    recent_uses = []
    for batch in history:
        recent_uses.append(
            {
                "started_at": batch.get("started_at"),
                "ended_at": batch.get("ended_at"),
                "source_batch_id": batch.get("source_batch_id"),
                "correction": bool(batch.get("is_correction")),
                "parent_source_batch_id": batch.get("parent_source_batch_id"),
                "operator": batch.get("operator"),
                "mix_events": batch.get("mix_events") or [],
                "components": [
                    {
                        "code": line.get("ingredient_code"),
                        "lot": line.get("ingredient_lot"),
                        "qty_target": line.get("qty_target"),
                        "qty_actual": line.get("qty_actual"),
                    }
                    for line in (batch.get("lines") or [])
                ],
            }
        )
    modifications = [
        {
            "version_no": v.get("version_no"),
            "source_kind": v.get("source_kind"),
            "source_file": v.get("source_file"),
            "created_at": v.get("created_at"),
            "completeness": v.get("completeness"),
            "component_count": v.get("component_count"),
            "percent_sum": v.get("percent_sum"),
            "batch_id": v.get("source_batch_id"),
        }
        for v in versions
    ]
    return {
        "farba": farba,
        "link": link,
        "recipe": recipe,
        "candidates": candidates,
        "history": history,
        "recent_uses": recent_uses,
        "modifications": modifications,
        "plans": related_plans(cur, farba, recipe),
        "operations": warehouse_operations(cur, farba),
        "composition_available": bool(link and recipe and recipe.get("current_version")),
        "link_status": (link or {}).get("status") or "unlinked",
        "substitutes": substitutes_for_farba(cur, farba_id),
        "lub_family": _lub_family(cur, farba),
    }
