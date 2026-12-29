"""Weryfikacja fizyczna poza główną kolejką, uzupełnianie artworku, wyszukiwarka."""

from __future__ import annotations

from services.recipes.automatch import (
    bulk_decide,
    decide,
    mark_physical,
    match_counts,
    physical_queue,
    rebuild_links,
    resolve_physical,
    search_recipes,
    uncertain_queue,
    unmark_physical,
)
from services.recipes.simple_import import import_files
from tests.test_recipe_import_v2 import CATALOG, _db, _paint
from tests.test_recipe_queue_bulk import _recipe_id, _setup


def _artwork(cur, farba_id):
    cur.execute("SELECT artwork FROM farby WHERE id=?", (farba_id,))
    return cur.fetchone()["artwork"]


def test_marked_physical_disappears_from_main_queue_and_returns():
    conn, cur = _setup()
    f1 = _paint(cur, "P279 CONTINENTE", "")
    f2 = _paint(cur, "P8143 SOUPLESSE", "")
    rebuild_links(cur)
    assert {p["id"] for p in uncertain_queue(cur)} == {f1, f2}
    counts_before = match_counts(cur)
    assert counts_before["physical"] == 0
    assert counts_before["uncertain"] == 2

    mark_physical(cur, farba_id=f1, recipe_id=None, actor="admin")
    # Znika z głównej kolejki, jest tylko na liście weryfikacji.
    assert {p["id"] for p in uncertain_queue(cur)} == {f2}
    assert [p["id"] for p in physical_queue(cur)] == [f1]
    counts = match_counts(cur)
    assert counts["physical"] == 1
    assert counts["uncertain"] == 1

    # Zdjęcie znacznika wraca do kolejki; rozstrzygnięcie usuwa z obu.
    assert unmark_physical(cur, farba_id=f1, actor="admin") is True
    assert {p["id"] for p in uncertain_queue(cur)} == {f1, f2}
    mark_physical(cur, farba_id=f1, recipe_id=None, actor="admin")
    resolve_physical(cur, farba_id=f1, recipe_id=_recipe_id(cur, "p279 1111111"), note="etykieta", actor="admin")
    assert f1 not in {p["id"] for p in uncertain_queue(cur)}
    assert physical_queue(cur) == []
    assert match_counts(cur)["physical"] == 0


def test_auto_link_fills_empty_artwork_and_never_overwrites():
    conn, cur = _setup()
    f1 = _paint(cur, "P8143 SOUPLESSE", "")
    f2 = _paint(cur, "P1245 SENSODYNE", "9999999")
    stats = rebuild_links(cur)
    # Auto bez artworku uzupełnia artwork receptury.
    assert _artwork(cur, f1) == "1277660"
    assert stats["artwork_filled"] >= 1
    # Istniejący (nawet konfliktowy) artwork nie jest nadpisywany.
    assert _artwork(cur, f2) == "9999999"
    # Po uzupełnieniu kolejne przeliczenie widzi zgodny artwork.
    rebuild_links(cur)
    assert f1 not in {p["id"] for p in uncertain_queue(cur)}


def test_manual_and_bulk_decide_fill_artwork_alias_follows():
    conn, cur = _setup()
    f1 = _paint(cur, "P279 CONTINENTE", "")
    f2 = _paint(cur, "P8143 SOUPLESSE", "  ")
    r1 = _recipe_id(cur, "p279 1111111")
    r2 = _recipe_id(cur, "p8143 1277660")
    result = decide(cur, farba_id=f1, recipe_id=r1, actor="admin")
    assert result["artwork_filled"] == "1111111"
    assert _artwork(cur, f1) == "1111111"
    bulk = bulk_decide(cur, pairs=[(f2, r2)], action="approve", actor="admin")
    assert bulk["saved"] == 1 and bulk["artwork_filled"] == 1
    assert _artwork(cur, f2) == "1277660"
    # Alias rozpoznaje pozycję po uzupełnionym artworku przy przeliczeniu.
    rebuild_links(cur)
    cur.execute(
        "SELECT COUNT(*) AS n FROM recipe_warehouse_links WHERE farba_id IN (?, ?) "
        "AND status='active' AND link_origin IN ('manual','alias')",
        (f1, f2),
    )
    assert cur.fetchone()["n"] == 2


def test_backfill_artwork_for_already_linked_on_rematch():
    conn, cur = _setup()
    f1 = _paint(cur, "P8143 SOUPLESSE", "")
    r1 = _recipe_id(cur, "p8143 1277660")
    decide(cur, farba_id=f1, recipe_id=r1, actor="admin")
    # Symulacja starego powiązania sprzed uzupełniania artworku.
    cur.execute("UPDATE farby SET artwork='' WHERE id=?", (f1,))
    stats = rebuild_links(cur)
    assert stats["artwork_filled"] == 1
    assert _artwork(cur, f1) == "1277660"


def test_search_recipes_by_name_artwork_and_limit():
    conn, cur = _setup()
    by_artwork = search_recipes(cur, query="1277660")
    assert [r["name"] for r in by_artwork] == ["P8143 1277660"]
    assert by_artwork[0]["artworks"] == ["1277660"]
    by_name = search_recipes(cur, query="p279 continente")
    assert {r["name"] for r in by_name} == {"P279 1111111", "P279 2222222"}
    by_desc = search_recipes(cur, query="sensodyne")
    assert len(by_desc) == 1 and by_desc[0]["color_code"] == "P1245"
    assert search_recipes(cur, query="nieistniejaca fraza xyz") == []
    assert search_recipes(cur, query="") == []
    assert len(search_recipes(cur, query="p", limit=2)) <= 2
    assert len(search_recipes(cur, query="p", limit=999)) <= 50


def test_manual_assign_from_physical_resolves_and_fills():
    conn, cur = _setup()
    f1 = _paint(cur, "P279 CONTINENTE", "")
    rebuild_links(cur)
    mark_physical(cur, farba_id=f1, recipe_id=None, actor="admin")
    # Piotrek znajduje recepturę w wyszukiwarce po artworku z etykiety.
    found = search_recipes(cur, query="2222222")
    assert len(found) == 1
    result = resolve_physical(
        cur, farba_id=f1, recipe_id=found[0]["id"], note="z etykiety 2222222", actor="admin"
    )
    assert result["artwork_filled"] == "2222222"
    assert _artwork(cur, f1) == "2222222"
    assert physical_queue(cur) == []
    cur.execute("SELECT decision, recipe_id FROM recipe_aliases")
    alias = cur.fetchone()
    assert alias["decision"] == "linked" and alias["recipe_id"] == found[0]["id"]


def test_physical_template_has_manual_search():
    from pathlib import Path

    html = Path("templates/admin_recipe_physical.html").read_text(encoding="utf-8")
    assert "Przypisz ręcznie" in html
    assert "/api/receptury/szukaj" in html
    assert "/admin/receptury/physical/assign" in html
