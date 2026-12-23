from __future__ import annotations

import sqlite3

from services.recipes.identity import exact_name, whitespace_fold
from services.recipes.importer import commit_batch, create_preview, load_batch_files
from services.recipes.jobs import enqueue_commit, get_job
from services.recipes.matching import rebuild_candidates_for_farba
from services.recipes.links import approve_link, unlink
from services.recipes.matching import artwork_signals, classify, name_signals, rebuild_candidates
from services.recipes.parse import parse_file, parse_upload_set
from services.recipes.dbutil import json_safe
from services.recipes.queries import list_recipes, registry_counts
from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import complete_linkage_groups, tv_similarity
from services.recipes.trace import farba_trace


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE farby (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pantone TEXT NOT NULL,
            lub TEXT,
            artwork TEXT,
            polka TEXT,
            waga REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'dostepna',
            data_produkcji TEXT NOT NULL
        );
        CREATE TABLE production_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT,
            order_number TEXT,
            artwork_number TEXT,
            lub_number TEXT,
            order_name TEXT,
            status TEXT,
            planned_date TEXT
        );
        CREATE TABLE farba_lub_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            farba_id INTEGER,
            lub_number TEXT,
            plan_id INTEGER,
            assigned_by TEXT
        );
        CREATE TABLE operacje (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TEXT,
            typ TEXT,
            farba TEXT,
            ilosc TEXT,
            polka TEXT,
            uwagi TEXT,
            farba_id INTEGER
        );
        """
    )
    ensure_recipe_tables(cur)
    return conn


CATALOG = (
    '1,"ALPHA 1111111","CLIENT A","YFA1-0001","YELLOW",60.000,0.00000\n'
    '2,"ALPHA 1111111","CLIENT A","YFA8-0001","BLACK",40.000,0.00000\n'
    '1," ALPHA 1111111","CLIENT A","YFA1-0001","YELLOW",50.000,0.00000\n'
    '2," ALPHA 1111111","CLIENT A","YFA8-0001","BLACK",50.000,0.00000\n'
    '1,"BETA 2222222","CLIENT B","ANCORA BLACK","YFA8-0001",100.000,0.00000\n'
).encode("utf-8")

MOD = (
    '1,"ALPHA 1111111","CLIENT A","YFA1-0001","YELLOW",70.000,0\n'
    '2,"ALPHA 1111111","CLIENT A","YFA8-0001","BLACK",30.000,0\n'
).encode("utf-8")

TYPE10 = (
    '10,20260514,2024,1,"",0,"ALPHA 1111111","90001",1,"YFA1-0001","LOT1",.60,.61,0,"ADMIN"\n'
    '10,20260514,2025,1,"",0,"ALPHA 1111111","90001",1,"YFA8-0001","LOT2",.40,.39,0,"ADMIN"\n'
    '10,20260514,2100,1,"",0,"GAMMA 3333333","90002",1,"YFA1-0001","LOT1",1.00,1.00,0,"ADMIN"\n'
).encode("utf-8")

TYPE40 = (
    '40,20260514,2026,1,"",0,"ALPHA 1111111","POJEMNIK 2 KG",0,"","",3,0,1,"ADMIN"\n'
    '40,20260514,2101,1,"",0,"GAMMA 3333333","POJEMNIK 2 KG",0,"","",3,0,1,"ADMIN"\n'
).encode("utf-8")

TYPE11 = '11,20260515,0413,1,"",0,"","",0,"YFA1-0001","LOT1",0,4.5,0,"ADMIN"\n'.encode("utf-8")


def _files(**overrides):
    data = {
        "Recipe.txt": CATALOG,
        "MOD.asc": MOD,
        "type10.asc": TYPE10,
        "type40.asc": TYPE40,
        "type11.asc": TYPE11,
    }
    data.update(overrides)
    return list(data.items())


def test_empty_register_has_no_seed_rows():
    conn = _db()
    counts = registry_counts(conn.cursor())
    assert counts["recipes"] == 0
    assert counts["ingredients"] == 0
    assert counts["dispense_batches"] == 0
    assert counts["links"] == 0


def test_parse_detects_types_and_ignores_type11():
    parsed = parse_file("whatever.asc", TYPE10)
    assert parsed.detected_type == "dispense_components"
    ignored = parse_file("type11.asc", TYPE11)
    assert ignored.ignored is True
    analysis = parse_upload_set(_files())
    assert analysis["complete"] is True
    missing = parse_upload_set([("Recipe.txt", CATALOG)])
    assert missing["complete"] is False
    assert missing["missing"]


def test_bad_encoding_is_error():
    parsed = parse_file("bad.asc", b"\xff\xfe\x00\x00")
    assert parsed.errors


def test_exact_names_keep_spaces_and_are_distinct():
    assert exact_name(" ALPHA") != exact_name("ALPHA")
    assert whitespace_fold(" ALPHA") == whitespace_fold("ALPHA")


def test_commit_builds_register_and_is_idempotent():
    conn = _db()
    cur = conn.cursor()
    preview = create_preview(cur, _files(), created_by="admin")
    assert preview["can_commit"] is True
    assert registry_counts(cur)["recipes"] == 0
    report = commit_batch(cur, preview["batch_id"], actor="admin")
    counts = registry_counts(cur)
    assert counts["recipes"] >= 3
    cur.execute("SELECT source_name FROM recipes")
    names = {r["source_name"] for r in cur.fetchall()}
    assert "ALPHA 1111111" in names
    assert " ALPHA 1111111" in names
    preview2 = create_preview(cur, _files(), created_by="admin")
    commit_batch(cur, preview2["batch_id"], actor="admin")
    counts2 = registry_counts(cur)
    assert counts2["recipes"] == counts["recipes"]
    assert counts2["dispense_batches"] == counts["dispense_batches"]
    assert report["status"] == "committed"


def test_mod_creates_new_composition_version():
    conn = _db()
    cur = conn.cursor()
    preview = create_preview(cur, _files(), created_by="admin")
    commit_batch(cur, preview["batch_id"], actor="admin")
    cur.execute("SELECT id FROM recipes WHERE source_name=?", ("ALPHA 1111111",))
    recipe_id = cur.fetchone()["id"]
    cur.execute("SELECT COUNT(*) FROM recipe_versions WHERE recipe_id=?", (recipe_id,))
    assert cur.fetchone()[0] >= 2


def test_absent_catalog_recipe_is_kept():
    conn = _db()
    cur = conn.cursor()
    preview = create_preview(cur, _files(), created_by="admin")
    commit_batch(cur, preview["batch_id"], actor="admin")
    smaller = (
        '1,"BETA 2222222","CLIENT B","YFA8-0001","BLACK",100.000,0.00000\n'
    ).encode("utf-8")
    preview2 = create_preview(
        cur,
        [("Recipe.txt", smaller), ("type10.asc", TYPE10), ("type40.asc", TYPE40)],
        created_by="admin",
    )
    commit_batch(cur, preview2["batch_id"], actor="admin")
    cur.execute("SELECT status FROM recipes WHERE source_name=?", ("ALPHA 1111111",))
    assert cur.fetchone()["status"] == "absent_in_latest_export"
    cur.execute("SELECT COUNT(*) FROM recipes WHERE source_name=?", ("ALPHA 1111111",))
    assert cur.fetchone()[0] == 1


def test_matching_uses_warehouse_artwork_column_and_recipe_name_token():
    reasons = name_signals("ALPHA 1111111", "ALPHA 1111111")
    assert any(r.startswith("dokładna") for r in reasons)
    state, art_reasons = artwork_signals("1111111", "ALPHA 1111111", "CLIENT A", ["1111111"])
    assert state == "match"
    assert classify(reasons, state) == "exact"
    state2, _ = artwork_signals("9999999", "ALPHA 1111111", "CLIENT A", ["1111111"])
    assert state2 == "conflict"
    assert classify(reasons, state2) == "conflict"


def test_manual_link_unlink_keeps_audit_and_trace_shows_plans():
    conn = _db()
    cur = conn.cursor()
    preview = create_preview(cur, _files(), created_by="admin")
    commit_batch(cur, preview["batch_id"], actor="admin")
    cur.execute(
        "INSERT INTO farby (pantone, lub, artwork, polka, waga, status, data_produkcji) VALUES (?,?,?,?,?,?,?)",
        ("ALPHA 1111111", "LUB1", "1111111", "A1", 2.5, "dostepna", "2026-05-01"),
    )
    farba_id = cur.lastrowid
    cur.execute(
        "INSERT INTO production_plans (machine, order_number, artwork_number, lub_number, order_name, status) VALUES (?,?,?,?,?,?)",
        ("D6", "Z1", "1111111", "LUB1", "CLIENT A", "planned"),
    )
    rebuild_candidates(cur)
    rebuild_candidates_for_farba(cur, farba_id)
    cur.execute("SELECT id FROM recipes WHERE source_name=?", ("ALPHA 1111111",))
    recipe_id = cur.fetchone()["id"]
    approve_link(cur, recipe_id=recipe_id, farba_id=farba_id, actor="admin", origin="manual", reason="test")
    trace = farba_trace(cur, farba_id)
    assert trace["composition_available"] is True
    assert trace["recipe"]["source_name"] == "ALPHA 1111111"
    assert trace["recent_uses"]
    assert any(p["order_number"] == "Z1" for p in trace["plans"])
    from datetime import datetime
    import json
    json.dumps(json_safe({**trace, "link": {**(trace["link"] or {}), "approved_at": datetime(2026, 12, 23, 11, 40, 1)}}))
    unlink(cur, farba_id=farba_id, actor="admin", reason="koniec")
    cur.execute("SELECT COUNT(*) FROM recipe_warehouse_link_events")
    assert cur.fetchone()[0] == 2
    trace2 = farba_trace(cur, farba_id)
    assert trace2["composition_available"] is False


def test_preview_stores_file_bytes_in_db():
    conn = _db()
    cur = conn.cursor()
    preview = create_preview(cur, _files(), created_by="admin")
    files = load_batch_files(cur, preview["batch_id"])
    names = {name for name, _raw in files}
    assert "Recipe.txt" in names
    assert all(raw for _name, raw in files)


def test_enqueue_commit_marks_batch_as_committing():
    conn = _db()
    cur = conn.cursor()
    preview = create_preview(cur, _files(), created_by="admin")
    job = enqueue_commit(cur, preview["batch_id"], actor="admin")
    assert job["status"] == "queued"
    assert job["kind"] == "commit_import"
    cur.execute("SELECT status FROM recipe_import_batches WHERE id=?", (preview["batch_id"],))
    assert cur.fetchone()["status"] == "committing"
    stored = get_job(cur, job["id"])
    assert stored["batch_id"] == preview["batch_id"]


def test_register_catalog_pages_and_sorts_by_name():
    conn = _db()
    cur = conn.cursor()
    preview = create_preview(cur, _files(), created_by="admin")
    commit_batch(cur, preview["batch_id"], actor="admin")
    for index in range(70):
        cur.execute(
            "INSERT INTO recipes (source_name, description, completeness) VALUES (?, ?, 'complete')",
            (f"YELLOW {index:03d}", "catalog"),
        )
    listing = list_recipes(cur, page=1, page_size=60)
    assert listing["total"] >= 73
    assert listing["matched"] == listing["total"]
    assert len(listing["items"]) == 60
    assert listing["pages"] >= 2
    names = [item["source_name"] for item in listing["items"]]
    assert names == sorted(names, key=lambda name: (name.lstrip(), name))
    yellow = list_recipes(cur, letter="Y", page=1, page_size=60)
    assert yellow["matched"] == 70
    assert all(item["source_name"].lstrip().upper().startswith("Y") for item in yellow["items"])
    newest = list_recipes(cur, sort="newest", page=1, page_size=5)
    assert newest["items"][0]["source_name"] == "YELLOW 069"
    page2 = list_recipes(cur, letter="Y", page=2, page_size=60)
    assert len(page2["items"]) == 10


def test_json_safe_converts_postgres_dates_and_decimals():
    from datetime import date, datetime
    from decimal import Decimal
    import json

    payload = json_safe(
        {
            "created_at": datetime(2026, 12, 23, 11, 40, 1),
            "planned_date": date(2026, 5, 14),
            "percent": Decimal("12.5"),
            "candidates": [{"created_at": datetime(2026, 12, 23, 11, 41, 0)}],
        }
    )
    encoded = json.dumps(payload)
    assert "2026-12-23 11:40:01" in encoded
    assert payload["planned_date"] == "2026-05-14"
    assert payload["percent"] == 12.5


def test_tv_similarity_missing_component_and_complete_linkage():
    left = {"A": 50.0, "B": 50.0}
    right = {"A": 50.0, "C": 50.0}
    score = tv_similarity(left, right)
    assert score == 50.0
    identical = tv_similarity({"A": 60.0, "B": 40.0}, {"B": 40.0, "A": 60.0})
    assert identical == 100.0
    items = [
        {"id": 1, "v": {"A": 100.0}},
        {"id": 2, "v": {"A": 99.0, "B": 1.0}},
        {"id": 3, "v": {"A": 96.0, "B": 4.0}},
    ]

    def score_fn(a, b):
        return tv_similarity(a["v"], b["v"])

    groups = complete_linkage_groups(items, 97.0, score_fn)
    assert all(len(g) >= 2 for g in groups)
    for group in groups:
        ids = {item["id"] for item in group}
        assert not ({1, 3} <= ids)
