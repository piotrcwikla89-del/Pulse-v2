"""Eksport stanu magazynu farb do CSV."""

from __future__ import annotations

import csv
import io
import sqlite3

from services.magazyn_export import HEADER, build_magazyn_csv


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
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
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE farba_lub_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            farba_id INTEGER NOT NULL,
            lub_number TEXT NOT NULL,
            plan_id INTEGER,
            assigned_by TEXT NOT NULL
        )
        """
    )
    return conn


def _rows(content: str):
    assert content.startswith("\ufeff")
    return list(csv.DictReader(io.StringIO(content.lstrip("\ufeff")), delimiter=";"))


def test_export_header_and_rows():
    conn = _db()
    cur = conn.cursor()
    cur.executemany(
        "INSERT INTO farby (pantone, lub, artwork, polka, waga, status, data_produkcji) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("P8143", "1277660", "1277660", "P03", 4.5, "dostepna", "2026-12-01"),
            ("GOLD V2 LM", "", "1170450 SOUPLESSE", "P01", 2.0, "w_uzyciu", "2026-11-15"),
        ],
    )
    cur.execute(
        "INSERT INTO farba_lub_assignments (farba_id, lub_number, assigned_by) VALUES (1, '9999999', 'admin')"
    )
    rows = _rows(build_magazyn_csv(cur))
    assert list(rows[0].keys()) == HEADER
    assert len(rows) == 2
    # sortowanie po półce: P01 przed P03
    assert rows[0]["pantone"] == "GOLD V2 LM"
    assert rows[0]["artwork"] == "1170450 SOUPLESSE"
    assert rows[1]["pantone"] == "P8143"
    assert rows[1]["lub"] == "1277660"
    assert rows[1]["dodatkowe_lub"] == "9999999"
    assert rows[1]["waga_kg"] == "4.5"


def test_export_empty_warehouse():
    conn = _db()
    rows = _rows(build_magazyn_csv(conn.cursor()))
    assert rows == []
