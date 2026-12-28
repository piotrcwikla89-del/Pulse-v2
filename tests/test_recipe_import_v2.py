"""Import v2 dyspensera + auto-matching magazynu z kolejką niepewnych."""

from __future__ import annotations

import sqlite3

from services.recipes.automatch import decide, match_counts, rebuild_links, uncertain_queue
from services.recipes.schema import ensure_recipe_tables
from services.recipes.simple_import import import_files

CATALOG = (
    '1,"P8143 1277660","SOUPLESSE","YFA1-0001","YELLOW",60.000,0.00000\n'
    '2,"P8143 1277660","SOUPLESSE","YFA8-0001","BLACK",40.000,0.00000\n'
    '1," P1245 1520707","SENSODYNE","YFA1-0001","YELLOW",100.000,0.00000\n'
    '1,"P1245 1520707","SENSODYNE","YFA1-0001","YELLOW",90.000,0.00000\n'
    '2,"P1245 1520707","SENSODYNE","YFA8-0001","BLACK",10.000,0.00000\n'
    '1,"P279 1111111","CONTINENTE","YFA1-0001","YELLOW",100.000,0.00000\n'
    '1,"P279 2222222","CONTINENTE","YFA1-0001","YELLOW",100.000,0.00000\n'
).encode()

MOD = (
    '1,"P8143 1277660","SOUPLESSE","YFA1-0001","YELLOW",70.000,0\n'
    '2,"P8143 1277660","SOUPLESSE","YFA8-0001","BLACK",30.000,0\n'
).encode()

TYPE10 = (
    '10,20261210,2024,1,"",0,"GAMMA 3333333","90002",1,"YFA1-0001","LOT1",.60,.61,0,"ADMIN"\n'
    '10,20261210,2025,1,"",0,"GAMMA 3333333","90002",1,"YFA8-0001","LOT2",.40,.39,0,"ADMIN"\n'
).encode()

TYPE11 = '11,20260515,0413,1,"",0,"","",0,"YFA1-0001","LOT1",0,4.5,0,"ADMIN"\n'.encode()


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


def _paint(cur, pantone, artwork=""):
    cur.execute(
        "INSERT INTO farby (pantone, artwork, polka, waga, status, data_produkcji) VALUES (?, ?, 'P01', 2.0, 'dostepna', '2026-12-01')",
        (pantone, artwork),
    )
    return int(cur.lastrowid)


def test_import_any_single_file_and_idempotent():
    conn = _db()
    cur = conn.cursor()
    summary = import_files(cur, [("type11.asc", TYPE11)], actor="admin")
    assert summary["files"][0]["label"].startswith("uzupełnianie")
    summary = import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    # Normalizacja: " P1245..." i "P1245..." to jedna receptura.
    cur.execute("SELECT COUNT(*) AS n FROM recipes")
    assert cur.fetchone()["n"] == 4
    assert summary["recipes_new"] == 4
    again = import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    assert again["files"][0]["skipped"] is True
    assert again["recipes_new"] == 0 and again["versions_new"] == 0
    # Bez blobów plików w bazie.
    cur.execute("SELECT COUNT(*) AS n FROM recipe_import_files WHERE content IS NOT NULL")
    assert cur.fetchone()["n"] == 0


def test_mod_adds_version_without_overwriting_catalog():
    conn = _db()
    cur = conn.cursor()
    import_files(cur, [("Recipe.txt", CATALOG), ("MOD.asc", MOD)], actor="admin")
    cur.execute(
        "SELECT v.source_kind FROM recipes r JOIN recipe_versions v ON v.id = r.current_version_id "
        "WHERE r.normalized_name = 'p8143 1277660'"
    )
    assert cur.fetchone()["source_kind"] == "catalog"
    cur.execute(
        "SELECT COUNT(*) AS n FROM recipe_versions v JOIN recipes r ON r.id = v.recipe_id "
        "WHERE r.normalized_name = 'p8143 1277660'"
    )
    assert cur.fetchone()["n"] == 2


def test_recipe_only_from_history_created_with_observed_composition():
    conn = _db()
    cur = conn.cursor()
    summary = import_files(cur, [("type10.asc", TYPE10)], actor="admin")
    assert summary["recipes_from_history"] == 1
    cur.execute("SELECT * FROM recipes WHERE normalized_name='gamma 3333333'")
    rec = cur.fetchone()
    assert rec["last_dispensed_at"] == "2026-12-10 20:25"
    assert rec["current_version_id"] is not None
    cur.execute("SELECT source_kind, source_date FROM recipe_versions WHERE id=?", (rec["current_version_id"],))
    ver = cur.fetchone()
    assert ver["source_kind"] == "history" and ver["source_date"] == "2026-12-10"
    again = import_files(cur, [("type10.asc", TYPE10)], actor="admin")
    assert again["history_new"] == 0


def test_auto_match_uncertain_queue_and_conflict():
    conn = _db()
    cur = conn.cursor()
    sure = _paint(cur, "P8143 SOUPLESSE", "1277660")
    no_art = _paint(cur, "P8143 SOUPLESSE", "")
    ambiguous = _paint(cur, "P279 CONTINENTE", "")
    conflict = _paint(cur, "P999 CONTINENTE", "1277660")
    unknown = _paint(cur, "ZZZ UNKNOWN", "9999999")
    summary = import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    counts = match_counts(cur)
    assert counts["auto"] == 1
    cur.execute("SELECT link_origin FROM recipe_warehouse_links WHERE farba_id=? AND status='active'", (sure,))
    assert cur.fetchone()["link_origin"] == "auto"
    queue = {p["id"]: p for p in uncertain_queue(cur)}
    assert no_art in queue and queue[no_art]["suggestions"]
    assert ambiguous in queue and len(queue[ambiguous]["suggestions"]) >= 2
    assert conflict in queue  # konflikt nigdy auto
    assert unknown in queue and not queue[unknown]["suggestions"]
    assert sure not in queue
    assert summary["matching"]["auto"] == 1


def test_manual_decision_alias_survives_rematch_and_reimport():
    conn = _db()
    cur = conn.cursor()
    fid = _paint(cur, "P279 CONTINENTE", "")
    import_files(cur, [("Recipe.txt", CATALOG)], actor="admin")
    queue = uncertain_queue(cur)
    chosen = queue[0]["suggestions"][0]["recipe_id"]
    decide(cur, farba_id=fid, recipe_id=chosen, actor="admin")
    rebuild_links(cur)
    cur.execute(
        "SELECT recipe_id, link_origin FROM recipe_warehouse_links WHERE farba_id=? AND status='active'", (fid,)
    )
    row = cur.fetchone()
    assert row["recipe_id"] == chosen and row["link_origin"] in ("manual", "alias")
    assert fid not in {p["id"] for p in uncertain_queue(cur)}
    # Odrzucenie też jest trwałe.
    fid2 = _paint(cur, "P279 CONTINENTE", "5555555")
    decide(cur, farba_id=fid2, recipe_id=None, actor="admin")
    rebuild_links(cur)
    cur.execute(
        "SELECT COUNT(*) AS n FROM recipe_warehouse_links WHERE farba_id=? AND status='active'", (fid2,)
    )
    assert cur.fetchone()["n"] == 0
