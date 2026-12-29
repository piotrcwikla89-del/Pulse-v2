"""Zatwierdzanie, rozpinanie i audyt powiązań. Bez automatycznej aktywacji sugestii."""

from __future__ import annotations

import json
from typing import Any

from services.recipes.dbutil import row_get
from services.recipes.identity import artwork_tokens
from services.recipes.schema import ensure_recipe_tables
from time_utils import local_datetime_str


def _snapshot(farba: Any) -> dict[str, Any]:
    return {
        "farba_id": row_get(farba, "id"),
        "warehouse_name": row_get(farba, "pantone"),
        "warehouse_artwork": row_get(farba, "artwork") or "",
        "warehouse_polka": row_get(farba, "polka") or "",
        "warehouse_lub": row_get(farba, "lub") or "",
        "warehouse_waga": row_get(farba, "waga"),
        "warehouse_data": row_get(farba, "data_produkcji") or "",
    }


def recipe_artworks(cur, recipe_id: int) -> list[str]:
    """Artworki receptury z identyfikatorów oraz nazwy/opisu (bez duplikatów)."""
    cur.execute("SELECT source_name, description FROM recipes WHERE id=?", (recipe_id,))
    recipe = cur.fetchone()
    if not recipe:
        return []
    found: list[str] = []
    cur.execute(
        "SELECT value FROM recipe_identifiers WHERE recipe_id=? AND kind='artwork_token' ORDER BY value",
        (recipe_id,),
    )
    for row in cur.fetchall():
        value = str(row_get(row, "value") or "").strip()
        if value and value not in found:
            found.append(value)
    for token in artwork_tokens(row_get(recipe, "source_name"), row_get(recipe, "description")):
        if token not in found:
            found.append(token)
    return found


def fill_warehouse_artwork(cur, *, farba_id: int, recipe_id: int) -> str:
    """Uzupełnij pusty artwork pozycji magazynowej artworkiem powiązanej receptury.

    Bezpiecznie: istniejącego artworku nigdy nie nadpisuje, a przy recepturze
    z kilkoma artworkami nie zgaduje — uzupełnia tylko, gdy receptura ma
    dokładnie jeden artwork. Zwraca wpisany artwork albo ''.
    """
    cur.execute("SELECT artwork FROM farby WHERE id=?", (farba_id,))
    farba = cur.fetchone()
    if not farba or (row_get(farba, "artwork") or "").strip():
        return ""
    artworks = recipe_artworks(cur, recipe_id)
    if len(artworks) != 1:
        return ""
    cur.execute(
        "UPDATE farby SET artwork=? WHERE id=? AND COALESCE(TRIM(artwork),'')=''",
        (artworks[0], farba_id),
    )
    return artworks[0] if cur.rowcount else ""


def approve_link(
    cur,
    *,
    recipe_id: int,
    farba_id: int,
    actor: str,
    origin: str,
    reason: str = "",
) -> dict[str, Any]:
    ensure_recipe_tables(cur)
    cur.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,))
    recipe = cur.fetchone()
    cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
    farba = cur.fetchone()
    if not recipe or not farba:
        raise ValueError("Nie znaleziono receptury albo pozycji magazynowej")
    # Sparowana pozycja bez artworku dostaje artwork receptury (tylko puste pole).
    artwork_filled = fill_warehouse_artwork(cur, farba_id=farba_id, recipe_id=recipe_id)
    if artwork_filled:
        cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
        farba = cur.fetchone()
    snap = _snapshot(farba)
    cur.execute(
        """
        SELECT * FROM recipe_warehouse_links
        WHERE farba_id=? AND status IN ('active', 'needs_reverification')
        """,
        (farba_id,),
    )
    previous = cur.fetchone()
    if previous:
        cur.execute(
            "UPDATE recipe_warehouse_links SET status=? WHERE id=?",
            ("replaced", row_get(previous, "id")),
        )
    cur.execute(
        """
        INSERT INTO recipe_warehouse_links (
            recipe_id, farba_id, status, link_origin, recipe_version_id,
            warehouse_name, warehouse_artwork, warehouse_polka, warehouse_lub,
            warehouse_waga, warehouse_data, approved_by, approved_at, note
        ) VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            recipe_id,
            farba_id,
            origin,
            row_get(recipe, "current_version_id"),
            snap["warehouse_name"],
            snap["warehouse_artwork"],
            snap["warehouse_polka"],
            snap["warehouse_lub"],
            snap["warehouse_waga"],
            snap["warehouse_data"],
            actor,
            local_datetime_str(),
            reason,
        ),
    )
    link_id = int(cur.lastrowid)
    operation = "approve_suggestion" if origin == "suggestion" else "manual_link"
    if previous:
        operation = "relink"
    cur.execute(
        """
        INSERT INTO recipe_warehouse_link_events (
            link_id, recipe_id, farba_id, previous_recipe_id, previous_farba_id,
            operation, actor, reason, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            link_id,
            recipe_id,
            farba_id,
            row_get(previous, "recipe_id") if previous else None,
            row_get(previous, "farba_id") if previous else None,
            operation,
            actor,
            reason,
            json.dumps(snap, ensure_ascii=False),
        ),
    )
    return {
        "link_id": link_id,
        "recipe_id": recipe_id,
        "farba_id": farba_id,
        "artwork_filled": artwork_filled,
    }


def unlink(cur, *, farba_id: int, actor: str, reason: str = "") -> dict[str, Any]:
    ensure_recipe_tables(cur)
    cur.execute(
        """
        SELECT * FROM recipe_warehouse_links
        WHERE farba_id=? AND status IN ('active', 'needs_reverification')
        """,
        (farba_id,),
    )
    previous = cur.fetchone()
    if not previous:
        raise ValueError("Ta pozycja nie ma aktywnego powiązania")
    cur.execute(
        "UPDATE recipe_warehouse_links SET status=? WHERE id=?",
        ("unlinked", row_get(previous, "id")),
    )
    cur.execute(
        """
        INSERT INTO recipe_warehouse_link_events (
            link_id, recipe_id, farba_id, previous_recipe_id, previous_farba_id,
            operation, actor, reason, payload_json
        ) VALUES (?, ?, ?, ?, ?, 'unlink', ?, ?, ?)
        """,
        (
            row_get(previous, "id"),
            row_get(previous, "recipe_id"),
            farba_id,
            row_get(previous, "recipe_id"),
            farba_id,
            actor,
            reason,
            json.dumps({"consequence": "Pozycja magazynowa traci dostęp do składu receptury"}, ensure_ascii=False),
        ),
    )
    return {"unlinked": True, "recipe_id": row_get(previous, "recipe_id")}


def link_history(cur, *, recipe_id: int | None = None, farba_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
    ensure_recipe_tables(cur)
    sql = "SELECT * FROM recipe_warehouse_link_events WHERE 1=1"
    params: list[Any] = []
    if recipe_id:
        sql += " AND recipe_id=?"
        params.append(recipe_id)
    if farba_id:
        sql += " AND farba_id=?"
        params.append(farba_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    cur.execute(sql, tuple(params))
    return [dict(r) if hasattr(r, "keys") else r for r in cur.fetchall()]
