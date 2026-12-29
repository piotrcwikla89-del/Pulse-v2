"""Podobieństwo receptur v2: warstwy, ten sam zestaw składników, cache."""

from __future__ import annotations

import sqlite3

from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import (
    pair_layer,
    rebuild_similarity,
    relative_violation,
    set_layer_thresholds,
    similarity_view,
)
from services.recipes.simple_import import import_files

THR = {"substitute": 99.5, "similar": 98.5}

CATALOG = (
    # identyczne składy, różne artworki
    '1,"CG10 1111111","A","YFA1-0001","YELLOW",60.000,0\n'
    '2,"CG10 1111111","A","YFA8-0001","BLACK",40.000,0\n'
    '1,"CG10 2222222","A","YFA1-0001","YELLOW",60.000,0\n'
    '2,"CG10 2222222","A","YFA8-0001","BLACK",40.000,0\n'
    # zamienne: różnica 0,4 p.p.
    '1,"P100 3333333","B","YFA1-0001","YELLOW",60.400,0\n'
    '2,"P100 3333333","B","YFA8-0001","BLACK",39.600,0\n'
    # podobne: różnica 1,2 p.p. względem CG10
    '1,"P200 4444444","C","YFA1-0001","YELLOW",61.200,0\n'
    '2,"P200 4444444","C","YFA8-0001","BLACK",38.800,0\n'
    # wspólna baza 97%, inne pigmenty — nie może wejść do żadnej warstwy
    '1,"P656 5555555","D","YFA0-0001","TRANSP.W",97.000,0\n'
    '2,"P656 5555555","D","YFA5-0001","BLUE",3.000,0\n'
    '1,"P7401 6666666","D","YFA0-0001","TRANSP.W",97.000,0\n'
    '2,"P7401 6666666","D","YFA2-0001","ORANGE",3.000,0\n'
).encode()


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


def test_pair_layer_requires_same_ingredient_set():
    left = {"TRANSP": 97.0, "BLUE": 3.0}
    right = {"TRANSP": 97.0, "ORANGE": 3.0}
    score, layer = pair_layer(left, right, THR)
    assert score == 97.0
    assert layer is None


def test_pair_layer_layers_and_relative_tolerance():
    assert pair_layer({"A": 60.0, "B": 40.0}, {"A": 60.0, "B": 40.0}, THR)[1] == "identical"
    assert pair_layer({"A": 60.0, "B": 40.0}, {"A": 60.4, "B": 39.6}, THR)[1] == "substitute"
    assert pair_layer({"A": 60.0, "B": 40.0}, {"A": 61.2, "B": 38.8}, THR)[1] == "similar"
    assert pair_layer({"A": 60.0, "B": 40.0}, {"A": 62.0, "B": 38.0}, THR)[1] is None
    # Składnik śladowy rośnie ponad dwukrotnie: TV 99,7%, ale nie „zamienne”.
    left = {"A": 99.8, "B": 0.2}
    right = {"A": 99.5, "B": 0.5}
    assert relative_violation(left, right) is True
    score, layer = pair_layer(left, right, THR)
    assert score >= 99.5
    assert layer == "similar"


def test_rebuild_after_import_and_cache_view():
    conn = _db()
    cur = conn.cursor()
    summary = import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    # Przeliczenie po imporcie, bez otwierania widoku.
    sim = summary["similarity"]
    assert sim["layers"]["identical"]["groups"] == 1
    assert sim["layers"]["identical"]["recipes"] == 2
    assert sim["layers"]["substitute"]["groups"] == 1
    assert sim["layers"]["similar"]["groups"] == 1
    assert sim["pairs_compared"] < 15  # blokowanie po zestawie składników

    view = similarity_view(cur, layer="identical")
    assert view["computed_at"]
    assert view["counts"]["identical"]["groups"] == 1
    group = view["groups"][0]
    assert group["size"] == 2
    assert group["min_score"] == 100.0
    # Para na wspólnej bazie nie występuje w żadnej warstwie.
    for layer in ("identical", "substitute", "similar"):
        names = {
            m["source_name"]
            for g in similarity_view(cur, layer=layer)["groups"]
            for m in g["members"]
        }
        assert "P656 5555555" not in names
        assert "P7401 6666666" not in names
    # Różnice składu względem odniesienia w warstwie „podobne”.
    similar = similarity_view(cur, layer="similar")["groups"][0]
    diffs = [d for m in similar["members"] for d in m["diffs"]]
    assert any(d["name"] == "YELLOW" and d["ref_pct"] == 60.0 for d in diffs)


def test_view_reads_cache_without_recomputing():
    conn = _db()
    cur = conn.cursor()
    import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    # Usuń recepturę po przeliczeniu — widok nadal pokazuje cache.
    cur.execute("DELETE FROM recipes WHERE source_name LIKE 'CG10 2222222%'")
    view = similarity_view(cur, layer="identical")
    assert view["counts"]["identical"]["groups"] == 1
    # Dopiero przeliczenie odświeża cache.
    rebuild_similarity(cur)
    assert similarity_view(cur, layer="identical")["counts"]["identical"]["groups"] == 0


def _insert_recipe(cur, name, comp):
    cur.execute("INSERT INTO recipes (source_name) VALUES (?)", (name,))
    recipe_id = int(cur.lastrowid)
    cur.execute(
        "INSERT INTO recipe_versions (recipe_id, version_no, composition_hash, source_kind) "
        "VALUES (?, 1, ?, 'catalog')",
        (recipe_id, name),
    )
    version_id = int(cur.lastrowid)
    cur.execute("UPDATE recipes SET current_version_id=? WHERE id=?", (version_id, recipe_id))
    for seq, (code, pct) in enumerate(sorted(comp.items()), start=1):
        cur.execute(
            "INSERT INTO recipe_version_components (version_id, seq, ingredient_code, percent) "
            "VALUES (?, ?, ?, ?)",
            (version_id, seq, code, pct),
        )


def test_deterministic_groups_regardless_of_insert_order():
    data = [
        ("CG10 1111111", {"Y": 60.0, "B": 40.0}),
        ("CG10 2222222", {"Y": 60.0, "B": 40.0}),
        ("P100 3333333", {"Y": 60.4, "B": 39.6}),
        ("P200 4444444", {"Y": 61.2, "B": 38.8}),
    ]
    results = []
    for rows in (data, list(reversed(data))):
        conn = _db()
        cur = conn.cursor()
        for name, comp in rows:
            _insert_recipe(cur, name, comp)
        rebuild_similarity(cur)
        groups = {
            layer: sorted(
                tuple(sorted(m["source_name"] for m in g["members"]))
                for g in similarity_view(cur, layer=layer, per_page=200)["groups"]
            )
            for layer in ("identical", "substitute", "similar")
        }
        results.append(groups)
    assert results[0] == results[1]


def test_thresholds_settings_and_warehouse_filter():
    conn = _db()
    cur = conn.cursor()
    import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    # Wiadro powiązane z jedną recepturą z grupy identycznej.
    cur.execute(
        "INSERT INTO farby (pantone, artwork, polka, waga, status, data_produkcji) "
        "VALUES ('CG10', '1111111', 'P01', 3.5, 'dostepna', '2026-12-01')"
    )
    farba_id = int(cur.lastrowid)
    cur.execute("SELECT id FROM recipes WHERE source_name LIKE 'CG10 1111111%'")
    recipe_id = int(cur.fetchone()["id"])
    cur.execute(
        "INSERT INTO recipe_warehouse_links (recipe_id, farba_id, status, link_origin) "
        "VALUES (?, ?, 'active', 'manual')",
        (recipe_id, farba_id),
    )
    rebuild_similarity(cur)
    view = similarity_view(cur, layer="identical", warehouse_only=True)
    assert view["counts"]["identical"]["groups"] == 1
    assert view["groups"][0]["kg"] == 3.5
    assert view["groups"][0]["buckets"] == 1
    # Podniesienie progu „podobne” powyżej różnicy usuwa grupę podobnych.
    set_layer_thresholds(cur, substitute=99.9, similar=99.0)
    stats = rebuild_similarity(cur)
    assert stats["thresholds"] == {"substitute": 99.9, "similar": 99.0}
    assert stats["layers"]["similar"]["groups"] == 1  # identyczne nadal w warstwie
    assert stats["layers"]["substitute"]["groups"] == 1
