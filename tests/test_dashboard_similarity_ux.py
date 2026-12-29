"""Dashboard magazynu: nowoczesna sekcja podobieństw z filtrami."""

from __future__ import annotations

from pathlib import Path

from helpers import render_template
from services.recipes.similarity import similarity_dashboard, similarity_live_summary
from tests.test_recipe_substitutes import _db, _seed


def test_dashboard_kpi_and_groups_payload():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    dash = similarity_dashboard(cur)
    kpi = dash["kpi"]
    assert kpi["groups_with_stock"] == 3
    assert kpi["identical_kg"] == 12.0
    assert kpi["identical_buckets"] == 3
    assert kpi["consolidation_kg"] == 7.0
    # Jedna zutylizowana pozycja (9 kg) ma zamiennik na stanie.
    assert kpi["disposed_with_substitute"] == 1
    assert kpi["disposed_with_substitute_kg"] == 9.0
    assert kpi["disposed_total"] == 1
    assert dash["payload"] == {
        "groups_total": 3,
        "groups_shown": 3,
        "disposed_total": 1,
        "disposed_shown": 1,
    }
    layers = {g["layer"] for g in dash["groups"]}
    assert layers == {"identical", "substitute", "similar"}
    similar = next(g for g in dash["groups"] if g["layer"] == "similar")
    assert similar["has_stock"] is True
    assert similar["has_disposed_substitute"] is True
    assert similar["in_use_buckets"] == 1
    assert similar["disposed_kg"] == 9.0
    assert similar["max_deviation"]["ingredient"] == "YELLOW"
    assert similar["max_deviation"]["pp"] == 1.2
    assert "p03" in similar["search"]
    assert "2222222" in similar["search"]


def test_dashboard_disposed_with_substitute_list():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    dash = similarity_dashboard(cur)
    assert len(dash["disposed"]) == 1
    entry = dash["disposed"][0]
    assert entry["status"] == "zutylizowana"
    assert entry["waga"] == 9.0
    assert entry["layer"] == "identical"
    assert entry["score"] == 100.0
    # Najlepszy zamiennik: identyczny skład na stanie, z półką.
    assert entry["substitute"]["polka"] in ("P01", "P03", "P07")
    assert entry["substitute"]["status"] in ("dostepna", "w_uzyciu")


def test_dashboard_group_limit_keeps_kpi_full():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    dash = similarity_dashboard(cur, group_limit=10)
    assert dash["payload"]["groups_shown"] == 3
    assert dash["kpi"]["disposed_with_substitute"] == 1


def test_dashboard_empty_cache_payload():
    conn = _db()
    cur = conn.cursor()
    dash = similarity_dashboard(cur)
    assert dash["has_cache"] is False
    assert dash["groups"] == []
    assert dash["disposed"] == []
    assert dash["kpi"]["disposed_with_substitute"] == 0


def test_dashboard_template_renders_similarity_section():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    dash = similarity_live_summary(cur)
    stats = {
        "report_date": "2026-12-29",
        "dostepna": 4,
        "w_uzyciu": 1,
        "zutylizowana": 1, "live_total": 5,
        "masa_kg": 15.5,
        "sredni_wiek": 10,
        "najstarsza": 30,
        "najstarsza_nazwa": "CG10",
        "przeterminowane": 0,
        "blisko_terminu": 0,
        "srednie_zapelnienie": 50,
        "wolne_miejsca": 10,
        "polki": [],
        "przyczyny_30d": [],
    }
    charts = {
        "status": [4, 1],
        "activity": {"labels": [], "wydania": [], "zwroty": [], "utyl": []},
        "shelves": {"labels": [], "fill": [], "used": [], "max": []},
        "scrap": {"labels": [], "counts": [], "masa": []},
        "history": [],
        "top": {"labels": [], "counts": []},
    }
    response = render_template(
        "magazyn_dashboard.html",
        {
            "stats": stats,
            "history": [],
            "top_farby": [],
            "charts": charts,
            "similarity": dash,
            "user": {"username": "admin", "role": "admin"},
        },
    )
    html = response.body.decode("utf-8")
    # Dashboard ma tylko prosty panel wymienności żywego magazynu
    # z dużym przyciskiem do podkarty; filtry/grupy/zutylizowane
    # przeniosły się na /magazyn/podobienstwa.
    assert "Wymienność farb (żywy magazyn)" in html
    assert 'href="/magazyn/podobienstwa"' in html
    assert "btn btn-primary btn-lg sim-panel-cta" in html
    assert "Otwórz podobieństwa" in html
    assert 'id="sim-data"' not in html
    assert 'id="sim-search"' not in html
    assert "data-sim-tab" not in html
    assert "Zutylizowane z zamiennikiem" not in html


def test_dashboard_css_present():
    root = Path(__file__).resolve().parents[1]
    css = (root / "static" / "app-modern.css").read_text(encoding="utf-8")
    for cls in (".sim-layers", ".sim-grid", ".sim-group-identical", ".sim-flow",
                ".sim-panel-main", ".sim-comp-row", ".sim-item-chip"):
        assert cls in css
