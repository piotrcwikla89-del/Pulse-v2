"""Zatwierdzanie zbiorcze kolejki i weryfikacja fizyczna przy magazynie."""

from __future__ import annotations

import sqlite3

from services.recipes.automatch import (
    bulk_decide,
    decide,
    mark_physical,
    match_counts,
    parse_pairs,
    physical_queue,
    rebuild_links,
    resolve_physical,
    save_physical_note,
    uncertain_queue,
    unmark_physical,
)
from services.recipes.schema import ensure_recipe_tables
from services.recipes.simple_import import import_files
from tests.test_recipe_import_v2 import CATALOG, _db, _paint


def _setup():
    conn = _db()
    cur = conn.cursor()
    import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    return conn, cur


def _recipe_id(cur, normalized):
    cur.execute("SELECT id FROM recipes WHERE normalized_name=?", (normalized,))
    return int(cur.fetchone()["id"])


def test_bulk_approve_several_pairs_at_once():
    conn, cur = _setup()
    f1 = _paint(cur, "P279 CONTINENTE", "")
    f2 = _paint(cur, "P8143 SOUPLESSE", "")
    f3 = _paint(cur, "P1245 SENSODYNE", "")
    rebuild_links(cur)
    r1 = _recipe_id(cur, "p279 1111111")
    r2 = _recipe_id(cur, "p8143 1277660")
    result = bulk_decide(cur, pairs=[(f1, r1), (f2, r2)], action="approve", actor="admin")
    assert result["saved"] == 2 and result["skipped"] == 0 and result["reasons"] == []
    queue_ids = {p["id"] for p in uncertain_queue(cur)}
    assert f1 not in queue_ids and f2 not in queue_ids and f3 in queue_ids
    # Decyzje zbiorcze to aliasy — przeliczenie ich nie nadpisuje.
    rebuild_links(cur)
    cur.execute(
        "SELECT COUNT(*) AS n FROM recipe_warehouse_links WHERE farba_id IN (?, ?) "
        "AND status='active' AND link_origin IN ('manual','alias')",
        (f1, f2),
    )
    assert cur.fetchone()["n"] == 2


def test_bulk_skips_bad_pairs_with_reasons():
    conn, cur = _setup()
    f1 = _paint(cur, "P279 CONTINENTE", "")
    r1 = _recipe_id(cur, "p279 1111111")
    result = bulk_decide(
        cur,
        pairs=[(f1, r1), (f1, r1), (999999, r1), (f1 + 100, 999999)],
        action="approve",
        actor="admin",
    )
    assert result["saved"] == 1
    assert result["skipped"] == 3
    assert any("więcej niż raz" in r for r in result["reasons"])
    assert any("nie istnieje" in r for r in result["reasons"])
    # Para bez receptury przy approve jest pomijana, nie wywala całości.
    f2 = _paint(cur, "ZZZ UNKNOWN", "")
    result2 = bulk_decide(cur, pairs=[(f2, 0)], action="approve", actor="admin")
    assert result2["saved"] == 0 and result2["skipped"] == 1
    # Zbiorcze „brak receptury” działa dla zaznaczonych pozycji.
    result3 = bulk_decide(cur, pairs=[(f2, 0)], action="reject", actor="admin")
    assert result3["saved"] == 1


def test_bulk_does_not_overwrite_manual_decision():
    conn, cur = _setup()
    f1 = _paint(cur, "P279 CONTINENTE", "")
    r1 = _recipe_id(cur, "p279 1111111")
    r2 = _recipe_id(cur, "p279 2222222")
    decide(cur, farba_id=f1, recipe_id=r1, actor="admin")
    result = bulk_decide(cur, pairs=[(f1, r2)], action="approve", actor="admin")
    assert result["saved"] == 0 and result["skipped"] == 1
    cur.execute(
        "SELECT recipe_id FROM recipe_warehouse_links WHERE farba_id=? AND status='active'", (f1,)
    )
    assert cur.fetchone()["recipe_id"] == r1


def test_physical_mark_unmark_and_counts():
    conn, cur = _setup()
    f1 = _paint(cur, "P279 CONTINENTE", "")
    f2 = _paint(cur, "P8143 SOUPLESSE", "")
    r1 = _recipe_id(cur, "p279 1111111")
    rebuild_links(cur)
    # Zbiorcze oznaczenie do weryfikacji.
    result = bulk_decide(cur, pairs=[(f1, r1), (f2, 0)], action="physical", actor="admin")
    assert result["saved"] == 2
    assert match_counts(cur)["physical"] == 2
    # Oznaczone pozycje znikają z głównej kolejki — są tylko na liście weryfikacji.
    queue_ids = {p["id"] for p in uncertain_queue(cur)}
    assert f1 not in queue_ids and f2 not in queue_ids
    marked = {p["id"]: p for p in physical_queue(cur)}
    assert marked[f1]["marked_recipe_id"] == r1
    # Ponowne oznaczenie nie dubluje.
    mark_physical(cur, farba_id=f1, recipe_id=r1, actor="admin")
    assert match_counts(cur)["physical"] == 2
    # Zdjęcie znacznika.
    assert unmark_physical(cur, farba_id=f2, actor="admin") is True
    assert match_counts(cur)["physical"] == 1
    assert [p["id"] for p in physical_queue(cur)] == [f1]


def test_physical_queue_sorted_by_shelf_and_resolve():
    conn, cur = _setup()
    shelves = {}
    for shelf in ("P10", "P2", "P1", ""):
        cur.execute(
            "INSERT INTO farby (pantone, artwork, polka, waga, status, data_produkcji) "
            "VALUES ('P279 CONTINENTE', '', ?, 2.0, 'dostepna', '2026-12-01')",
            (shelf,),
        )
        shelves[shelf] = int(cur.lastrowid)
    rebuild_links(cur)
    for fid in shelves.values():
        mark_physical(cur, farba_id=fid, recipe_id=None, actor="admin")
    queue = physical_queue(cur)
    assert [p["polka"] for p in queue] == ["P1", "P2", "P10", ""]
    assert queue[0]["suggestions"]
    # Notatka z etykiety i rozstrzygnięcie zdejmują pozycję z obu list.
    target = shelves["P2"]
    assert save_physical_note(cur, farba_id=target, note="etykieta: P279 2222222", actor="admin")
    r2 = _recipe_id(cur, "p279 2222222")
    resolve_physical(cur, farba_id=target, recipe_id=r2, note="", actor="admin")
    assert target not in {p["id"] for p in physical_queue(cur)}
    assert target not in {p["id"] for p in uncertain_queue(cur)}
    cur.execute(
        "SELECT status, note, resolved_recipe_id FROM recipe_physical_checks WHERE farba_id=?",
        (target,),
    )
    row = cur.fetchone()
    assert row["status"] == "resolved"
    assert row["note"] == "etykieta: P279 2222222"
    assert row["resolved_recipe_id"] == r2
    # Rozstrzygnięcie to alias — przeliczenie go nie rusza.
    rebuild_links(cur)
    cur.execute(
        "SELECT recipe_id FROM recipe_warehouse_links WHERE farba_id=? AND status='active'", (target,)
    )
    assert cur.fetchone()["recipe_id"] == r2


def test_parse_pairs():
    assert parse_pairs(["12:34", "5:0", "zle", "7"]) == [(12, 34), (5, 0), (7, 0)]


def test_templates_render():
    from helpers import render_template

    conn, cur = _setup()
    fid = _paint(cur, "P279 CONTINENTE", "")
    rebuild_links(cur)
    mark_physical(cur, farba_id=fid, recipe_id=None, actor="admin")
    html = render_template(
        "admin_recipe_physical.html",
        {"user": {"username": "admin", "role": "admin"}, "items": physical_queue(cur),
         "match_counts": match_counts(cur), "error": "", "success": ""},
    )
    body = html.body.decode() if hasattr(html, "body") else str(html)
    assert "Do weryfikacji fizycznej" in body
    assert "P279 CONTINENTE" in body
    assert "Co jest na etykiecie" in body
