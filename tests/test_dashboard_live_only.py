"""Dashboard magazynu pokazuje wyłącznie żywy magazyn.

Regresja po PR #9: panel wymienności był czysty, ale reszta dashboardu
(KPI, struktura stanu, przyczyny utylizacji, aktywność, snapshoty)
nadal pokazywała pozycje zutylizowane, a liczniki stanu obejmowały
pozycje zerowej wagi.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from helpers import render_template
from services.magazyn_dashboard import build_magazyn_dashboard

ROOT = Path(__file__).resolve().parent.parent


def _db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE farby (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pantone TEXT NOT NULL, lub TEXT, artwork TEXT, polka TEXT,
            waga REAL NOT NULL, status TEXT NOT NULL DEFAULT 'dostepna',
            data_produkcji TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE operacje (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TEXT, typ TEXT, farba TEXT, ilosc TEXT, polka TEXT, uwagi TEXT
        )
        """
    )
    return conn


def _seed(cur):
    cur.executemany(
        "INSERT INTO farby (pantone, polka, waga, status, data_produkcji) VALUES (?, ?, ?, ?, ?)",
        [
            ("ZYWA-A", "P01", 5.0, "dostepna", "2026-12-01"),
            ("ZYWA-B", "P01", 3.0, "w_uzyciu", "2026-12-01"),
            # Pozycje spoza stanu: zutylizowana, zerowa waga, inny status.
            ("MARTWA-ZUTYLIZOWANA", "P02", 9.0, "zutylizowana", "2020-01-01"),
            ("ZEROWA-WAGA", "P02", 0.0, "dostepna", "2020-01-01"),
            ("ZEROWA-W-UZYCIU", "P03", 0.0, "w_uzyciu", "2020-01-01"),
        ],
    )
    cur.execute(
        "INSERT INTO operacje (data, typ, farba, ilosc, uwagi) "
        "VALUES (date('now'), 'utylizacja', 'MARTWA-ZUTYLIZOWANA', '9', 'przeterminowana')"
    )


def test_dashboard_stats_count_only_live_stock():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    stats = build_magazyn_dashboard(cur)
    assert stats["dostepna"] == 1
    assert stats["w_uzyciu"] == 1
    assert stats["live_total"] == 2
    assert stats["masa_kg"] == 8.0
    # Kondycja liczona tylko z żywego stanu (stare daty martwych pozycji
    # nie robią przeterminowanych ani najstarszej farby).
    assert stats["przeterminowane"] == 0
    assert stats["najstarsza_nazwa"] in ("ZYWA-A", "ZYWA-B")
    # Półki: tylko żywe pozycje z wagą > 0.
    used = {s["polka"]: s["used"] for s in stats["polki"]}
    assert used.get("P02", 0) == 0
    assert used.get("P03", 0) == 0


def test_dashboard_template_has_no_disposed_sections():
    html = (ROOT / "templates" / "magazyn_dashboard.html").read_text(encoding="utf-8")
    # Poza przyciskiem-linkiem do raportu utylizacji dashboard nie może
    # pokazywać zutylizowanych ani sekcji utylizacyjnych.
    for forbidden in (
        "stats.zutylizowana",
        "h.zutylizowana",
        "Przyczyny utylizacji",
        "chartScrap",
        "data.activity.utyl",
        "'Zutylizowane'",
        ">Utyliz.<",
    ):
        assert forbidden not in html, forbidden
    assert "Razem na stanie" in html
    assert "Historia aktywności magazynu" in html


def test_dashboard_render_with_disposed_items_shows_only_live():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    stats = build_magazyn_dashboard(cur)
    charts = {
        "status": [stats["dostepna"], stats["w_uzyciu"]],
        "activity": {"labels": [], "wydania": [], "zwroty": []},
        "shelves": {"labels": [], "fill": [], "used": [], "max": []},
        "history": [], "top": {"labels": [], "counts": []},
    }
    similarity = {
        "has_cache": False, "computed_at": None,
        "live_total": stats["live_total"], "live_linked": 0, "live_unlinked": 2,
        "groups_with_stock": 0, "with_substitute_pct": 0,
        "total_with_substitute": {"items": 0, "kg": 0},
        "with_substitute": {
            layer: {"items": 0, "kg": 0}
            for layer in ("identical", "substitute", "similar")
        },
        "layer_short_labels": {
            "identical": "Identyczne", "substitute": "Zamienne", "similar": "Podobne",
        },
        "consolidation_kg": 0,
    }
    response = render_template(
        "magazyn_dashboard.html",
        {
            "stats": stats, "history": [], "top_farby": [], "charts": charts,
            "similarity": similarity,
            "user": {"username": "admin", "role": "admin"},
        },
    )
    html = response.body.decode("utf-8")
    assert "MARTWA-ZUTYLIZOWANA" not in html
    assert "ZEROWA-WAGA" not in html
    assert "Razem na stanie" in html
    assert "Przyczyny utylizacji" not in html
