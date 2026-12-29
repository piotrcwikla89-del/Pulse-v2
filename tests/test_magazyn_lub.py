"""Powiązanie magazynu farb z wykazem LUB."""

from __future__ import annotations

import sqlite3

from helpers import filtruj_farby
from services.magazyn_lub import (
    enrich_farby_lub,
    link_warehouse_lub,
    lub_family_for_farba,
    parse_lubs,
)
from services.planner.lub_import import ensure_lub_schema
from services.planner.job_link import normalize_key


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
    cur.execute(
        """CREATE TABLE farba_lub_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, farba_id INTEGER NOT NULL,
            lub_number TEXT NOT NULL, plan_id INTEGER, assigned_by TEXT NOT NULL)"""
    )
    cur.execute(
        "CREATE TABLE planner_settings (key TEXT PRIMARY KEY, value TEXT)"
    )
    ensure_lub_schema(cur)
    return conn


def _map(cur, lub, art):
    cur.execute(
        "INSERT INTO lub_artwork_map (lub_number, artwork_number, artwork_key) VALUES (?, ?, ?)",
        (lub, art, normalize_key(art)),
    )


def _farba(cur, pantone, lub="", artwork="", polka="1", waga=2.0, status="dostepna"):
    cur.execute(
        "INSERT INTO farby (pantone, lub, artwork, polka, waga, status, data_produkcji) "
        "VALUES (?, ?, ?, ?, ?, ?, '2026-01-01')",
        (pantone, lub, artwork, polka, waga, status),
    )
    return cur.lastrowid


def test_parse_lubs_formats():
    assert parse_lubs("4129") == ["LUB4129"]
    assert parse_lubs("LUB4129") == ["LUB4129"]
    assert parse_lubs("lub 4129") == ["LUB4129"]
    assert parse_lubs("3995, 3141, 1741") == ["LUB3995", "LUB3141", "LUB1741"]
    assert parse_lubs("") == []


def test_fill_lub_from_artwork_and_artwork_from_unique_lub():
    conn = _db(); cur = conn.cursor()
    _map(cur, "LUB4129", "1455530")
    _map(cur, "LUB4129", "1455531")
    _map(cur, "LUB809", "1191385")
    a = _farba(cur, "A", artwork="1455530 SOUPLESSE")
    b = _farba(cur, "B", lub="809")
    stats = link_warehouse_lub(cur)
    assert stats["lub_filled"] == 1 and stats["artwork_filled"] == 1
    cur.execute("SELECT lub, artwork FROM farby WHERE id=?", (a,))
    assert cur.fetchone()["lub"] == "LUB4129"
    cur.execute("SELECT lub, artwork FROM farby WHERE id=?", (b,))
    row = cur.fetchone()
    assert row["lub"] == "809" and row["artwork"] == "1191385"  # bez nadpisywania formatu


def test_ambiguous_family_no_guessing():
    conn = _db(); cur = conn.cursor()
    _map(cur, "LUB4129", "1455530")
    _map(cur, "LUB4129", "1455531")
    a = _farba(cur, "A", lub="LUB 4129")
    stats = link_warehouse_lub(cur)
    assert stats["artwork_filled"] == 0 and stats["ambiguous_count"] == 1
    assert stats["ambiguous"][0]["artworks"] == ["1455530", "1455531"]
    cur.execute("SELECT artwork FROM farby WHERE id=?", (a,))
    assert not cur.fetchone()["artwork"]


def test_conflict_no_overwrite():
    conn = _db(); cur = conn.cursor()
    _map(cur, "LUB4129", "1455530")
    a = _farba(cur, "A", lub="9999", artwork="1455530")
    stats = link_warehouse_lub(cur)
    assert stats["conflicts_count"] == 1
    assert stats["conflicts"][0]["lub_magazyn"] == ["LUB9999"]
    assert stats["conflicts"][0]["lub_wykaz"] == ["LUB4129"]
    cur.execute("SELECT lub FROM farby WHERE id=?", (a,))
    assert cur.fetchone()["lub"] == "9999"


def test_family_panel_and_search():
    conn = _db(); cur = conn.cursor()
    _map(cur, "LUB4129", "1455530")
    _map(cur, "LUB4129", "1455531")
    a = _farba(cur, "A", artwork="1455530", polka="3")
    _farba(cur, "B", lub="4129", artwork="1455531", polka="7")
    _farba(cur, "C", lub="4129", artwork="1455531", polka="8", status="zutylizowana")
    cur.execute("SELECT * FROM farby WHERE id=?", (a,))
    fam = lub_family_for_farba(cur, dict(cur.fetchone()))
    assert fam["lub"] == ["LUB4129"] and fam["from_wykaz"]
    assert fam["artworks"] == ["1455530", "1455531"]
    assert [o["pantone"] for o in fam["others_on_stock"]] == ["B"]

    cur.execute("SELECT * FROM farby")
    dane = enrich_farby_lub(cur, [dict(r) for r in cur.fetchall()])
    found, *_ = filtruj_farby(dane, "lub", "4129", "", "")
    assert {f["pantone"] for f in found} == {"A", "B", "C"}
    found2, *_ = filtruj_farby(dane, "lub", "LUB4129", "", "")
    assert {f["pantone"] for f in found2} == {"A", "B", "C"}


def test_template_has_lub_section_and_button():
    from pathlib import Path

    html = Path("templates/magazyn.html").read_text(encoding="utf-8")
    assert "Rodzina kolorystyczna LUB" in html
    assert "/magazyn/przelicz-lub" in html
    assert "konflikt LUB" in html
