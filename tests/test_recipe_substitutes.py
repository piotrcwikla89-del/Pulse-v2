"""Zamienniki w panelu pozycji magazynowej i podobieństwa na dashboardzie."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import (
    rebuild_similarity,
    similarity_dashboard,
    substitutes_for_farba,
)
from services.recipes.simple_import import import_files
from tests.test_recipe_similarity_v2 import CATALOG


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """CREATE TABLE farby (
            id INTEGER PRIMARY KEY AUTOINCREMENT, pantone TEXT NOT NULL, lub TEXT,
            artwork TEXT, polka TEXT, waga REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'dostepna', data_produkcji TEXT NOT NULL)"""
    )
    ensure_recipe_tables(cur)
    return conn


def _seed(cur):
    """Katalog + pozycje magazynowe powiązane z recepturami CG10/P100/P200."""
    import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    recipes = {
        r["source_name"]: r["id"]
        for r in cur.execute("SELECT id, source_name FROM recipes").fetchall()
    }
    items = [
        # (pantone, artwork, polka, waga, status, recipe)
        ("CG10", "1111111", "P01", 5.0, "dostepna", "CG10 1111111"),   # pozycja bazowa
        ("CG10", "1111111", "P07", 3.0, "dostepna", "CG10 1111111"),   # ta sama receptura
        ("CG10", "2222222", "P03", 4.0, "w_uzyciu", "CG10 2222222"),   # identyczny skład
        ("P100", "3333333", "P05", 2.0, "dostepna", "P100 3333333"),   # zamienny 99,6%
        ("P200", "4444444", "P09", 1.5, "dostepna", "P200 4444444"),   # podobny 98,8%
        ("CG10", "2222222", "P11", 9.0, "zutylizowana", "CG10 2222222"),  # wykluczona
        ("P100", "3333333", "P13", 0.0, "dostepna", "P100 3333333"),   # zerowa waga
        ("LUZEM", "", "P15", 1.0, "dostepna", None),                   # bez receptury
    ]
    farba_ids = []
    for pantone, artwork, polka, waga, status, recipe_name in items:
        cur.execute(
            "INSERT INTO farby (pantone, artwork, polka, waga, status, data_produkcji) "
            "VALUES (?, ?, ?, ?, ?, '2026-12-01')",
            (pantone, artwork, polka, waga, status),
        )
        farba_id = cur.lastrowid
        farba_ids.append(farba_id)
        if recipe_name:
            cur.execute(
                "INSERT INTO recipe_warehouse_links (recipe_id, farba_id, status, link_origin) "
                "VALUES (?, ?, 'active', 'manual')",
                (recipes[recipe_name], farba_id),
            )
    rebuild_similarity(cur)
    return farba_ids


def test_substitutes_sorted_by_similarity_with_shelves():
    conn = _db()
    cur = conn.cursor()
    farba_ids = _seed(cur)
    result = substitutes_for_farba(cur, farba_ids[0])
    assert result["linked"] is True
    items = result["items"]
    assert [i["polka"] for i in items] == ["P07", "P03", "P05", "P09"]
    assert [i["score"] for i in items] == [100.0, 100.0, 99.6, 98.8]
    # Ta sama receptura na innej półce oznaczona wyraźnie i pierwsza.
    assert items[0]["same_recipe"] is True
    assert items[0]["layer"] == "identical"
    assert items[1]["same_recipe"] is False
    assert items[1]["layer_label"] == "Identyczny skład"
    assert items[2]["layer"] == "substitute"
    assert items[3]["layer_label"] == "Podobny — wymaga korekty"
    # Zutylizowana i zerowa waga wykluczone, sama pozycja też.
    assert all(i["farba_id"] != farba_ids[0] for i in items)
    assert result["total"] == 4
    assert result["omitted"] == 0


def test_substitutes_limit_and_omitted():
    conn = _db()
    cur = conn.cursor()
    farba_ids = _seed(cur)
    result = substitutes_for_farba(cur, farba_ids[0], limit=2)
    assert len(result["items"]) == 2
    assert result["total"] == 4
    assert result["omitted"] == 2


def test_substitutes_without_recipe():
    conn = _db()
    cur = conn.cursor()
    farba_ids = _seed(cur)
    result = substitutes_for_farba(cur, farba_ids[-1])
    assert result == {"linked": False, "items": [], "total": 0, "omitted": 0}


def test_dashboard_summary_from_cache():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    dash = similarity_dashboard(cur)
    assert dash["has_cache"] is True
    assert dash["computed_at"]
    assert dash["counts"]["identical"]["groups"] == 1
    assert dash["counts"]["substitute"]["groups"] == 1
    assert dash["counts"]["similar"]["groups"] == 1
    top = dash["top_identical"][0]
    assert set(top["members"]) == {"CG10 1111111", "CG10 2222222"}
    assert top["shelves"] == ["P01", "P03", "P07"]
    assert top["buckets"] == 3
    assert top["kg"] == 12.0
    # Konsolidacja: masa poza największym wiadrem (5 kg).
    assert top["consolidation_kg"] == 7.0
    assert dash["consolidation_kg"] == 7.0


def test_dashboard_empty_cache():
    conn = _db()
    cur = conn.cursor()
    dash = similarity_dashboard(cur)
    assert dash["has_cache"] is False
    assert dash["top_identical"] == []


def test_templates_contain_similarity_sections():
    root = Path(__file__).resolve().parents[1]
    dashboard = (root / "templates" / "magazyn_dashboard.html").read_text(encoding="utf-8")
    assert "Wymienność farb (żywy magazyn)" in dashboard
    assert "/magazyn/podobienstwa" in dashboard
    magazyn = (root / "templates" / "magazyn.html").read_text(encoding="utf-8")
    assert "Potencjalne zamienniki" in magazyn
    assert "ta sama receptura" in magazyn
