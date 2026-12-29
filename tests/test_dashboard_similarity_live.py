"""Żywy magazyn: panel wymienności, podkarta podobieństw, skład receptury.

Zasada: liczby „na stanie” liczą wyłącznie pozycje dostepna/w_uzyciu
z wagą > 0; grupy bez żywego stanu i pozycje zutylizowane nie mieszają
się do panelu dashboardu (zutylizowane tylko osobna lista podkarty).
"""

from __future__ import annotations

import json

from helpers import render_template
from services.recipes.similarity import (
    rebuild_similarity,
    recipe_composition,
    similarity_live_page,
    similarity_live_summary,
)
from services.recipes.simple_import import import_files
from tests.test_recipe_substitutes import _db, _seed

# Identyczna para bez żadnej pozycji na stanie (+ jedna zutylizowana).
NO_STOCK_CATALOG = (
    '1,"NS1 7777777","E","YFA1-0001","YELLOW",50.000,0\n'
    '2,"NS1 7777777","E","YFA8-0001","BLACK",50.000,0\n'
    '1,"NS2 8888888","E","YFA1-0001","YELLOW",50.000,0\n'
    '2,"NS2 8888888","E","YFA8-0001","BLACK",50.000,0\n'
).encode()


def _seed_with_no_stock_group(cur):
    farba_ids = _seed(cur)
    import_files(cur, [("Recipe2.txt", NO_STOCK_CATALOG)], actor="admin")
    recipes = {
        r["source_name"]: r["id"]
        for r in cur.execute("SELECT id, source_name FROM recipes").fetchall()
    }
    cur.execute(
        "INSERT INTO farby (pantone, artwork, polka, waga, status, data_produkcji) "
        "VALUES ('NS1', '7777777', 'P21', 7.0, 'zutylizowana', '2026-12-01')"
    )
    cur.execute(
        "INSERT INTO recipe_warehouse_links (recipe_id, farba_id, status, link_origin) "
        "VALUES (?, ?, 'active', 'manual')",
        (recipes["NS1 7777777"], cur.lastrowid),
    )
    rebuild_similarity(cur)
    return farba_ids, recipes


def test_summary_counts_only_live_stock():
    conn = _db()
    cur = conn.cursor()
    _seed_with_no_stock_group(cur)
    summary = similarity_live_summary(cur)
    assert summary["has_cache"] is True
    assert summary["computed_at"]
    # Żywy magazyn: 5 powiązanych + 1 bez receptury; zutylizowane
    # (9 kg i 7 kg) oraz zerowa waga nie wchodzą do liczb.
    assert summary["live_total"] == 6
    assert summary["live_linked"] == 5
    assert summary["live_unlinked"] == 1
    assert summary["live_kg"] == 16.5
    # Najlepsza warstwa zamiennika per pozycja na stanie.
    assert summary["with_substitute"]["identical"] == {"items": 3, "kg": 12.0, "buckets": 3}
    assert summary["with_substitute"]["substitute"] == {"items": 1, "kg": 2.0, "buckets": 1}
    assert summary["with_substitute"]["similar"] == {"items": 1, "kg": 1.5, "buckets": 1}
    assert summary["total_with_substitute"] == {"items": 5, "kg": 15.5, "buckets": 5}
    # Konsolidacja grup identycznych na stanie: 12 kg poza wiadrem 5 kg.
    assert summary["consolidation_kg"] == 7.0
    # Grupa NS1/NS2 bez stanu nie jest grupą z zapasem.
    assert summary["groups_with_stock"] == 3


def test_summary_empty_cache():
    conn = _db()
    cur = conn.cursor()
    summary = similarity_live_summary(cur)
    assert summary["has_cache"] is False
    assert summary["computed_at"] is None
    assert summary["live_total"] == 0
    assert summary["total_with_substitute"]["items"] == 0


def test_live_page_excludes_groups_without_stock_and_separates_disposed():
    conn = _db()
    cur = conn.cursor()
    _seed_with_no_stock_group(cur)
    page = similarity_live_page(cur)
    assert page["payload"]["groups_total"] == 3
    assert all(g["has_stock"] for g in page["groups"])
    member_names = {m["name"] for g in page["groups"] for m in g["members"]}
    assert "NS1 7777777" not in member_names
    assert "NS2 8888888" not in member_names
    # Przy recepturach tylko żywe pozycje: bez zutylizowanej P11
    # i bez zerowej wagi P13; wyszukiwarka grup też ich nie widzi.
    shelves = {
        i["polka"] for g in page["groups"] for m in g["members"] for i in m["items"]
    }
    assert shelves == {"P01", "P03", "P05", "P07", "P09"}
    assert all("p11" not in g["search"] and "p21" not in g["search"] for g in page["groups"])
    identical = next(g for g in page["groups"] if g["layer"] == "identical")
    assert identical["kg"] == 12.0
    assert identical["buckets"] == 3
    assert identical["shelves"] == ["P01", "P03", "P07"]
    assert identical["reference_recipe_id"] is not None
    # Zutylizowane wyłącznie osobna lista; NS1 bez zamiennika na stanie
    # nie występuje, CG10 z zamiennikiem tak.
    assert page["payload"]["disposed_total"] == 1
    assert len(page["disposed"]) == 1
    entry = page["disposed"][0]
    assert entry["status"] == "zutylizowana"
    assert entry["polka"] == "P11"
    assert entry["layer"] == "identical"
    assert entry["substitute"]["status"] in ("dostepna", "w_uzyciu")
    assert entry["substitute"]["waga"] > 0


def test_recipe_composition_with_diff_and_name_fallbacks():
    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    recipes = {
        r["source_name"]: r["id"]
        for r in cur.execute("SELECT id, source_name FROM recipes").fetchall()
    }
    comp = recipe_composition(cur, recipes["P100 3333333"], recipes["CG10 1111111"])
    assert comp["name"] == "P100 3333333"
    assert comp["reference_name"] == "CG10 1111111"
    assert comp["total_percent"] == 100.0
    # Malejąco po procencie, różnica w p.p. względem referencji.
    assert [(i["code"], i["name"], i["percent"], i["diff_pp"]) for i in comp["ingredients"]] == [
        ("YFA1-0001", "YELLOW", 60.4, 0.4),
        ("YFA8-0001", "BLACK", 39.6, -0.4),
    ]
    # Bez referencji diff jest pusty.
    plain = recipe_composition(cur, recipes["P100 3333333"])
    assert all(i["diff_pp"] is None for i in plain["ingredients"])
    # Nazwa ze słownika, gdy brak opisu przy składniku wersji; kod na końcu.
    cur.execute(
        "UPDATE recipe_version_components SET ingredient_description=NULL "
        "WHERE ingredient_code='YFA8-0001'"
    )
    cur.execute(
        "UPDATE recipe_ingredients SET description='BLACK DICT' WHERE code='YFA8-0001'"
    )
    comp = recipe_composition(cur, recipes["P100 3333333"])
    assert comp["ingredients"][1]["name"] == "BLACK DICT"
    cur.execute("UPDATE recipe_ingredients SET description=NULL WHERE code='YFA8-0001'")
    comp = recipe_composition(cur, recipes["P100 3333333"])
    assert comp["ingredients"][1]["name"] == "YFA8-0001"
    # Brak receptury / brak składu -> None (endpoint zwraca 404).
    assert recipe_composition(cur, 999999) is None


def _dashboard_html(similarity):
    stats = {
        "report_date": "2026-12-29", "dostepna": 4, "w_uzyciu": 1,
        "zutylizowana": 1, "live_total": 5, "masa_kg": 15.5, "sredni_wiek": 10,
        "najstarsza": 30, "najstarsza_nazwa": "CG10", "przeterminowane": 0,
        "blisko_terminu": 0, "srednie_zapelnienie": 50, "wolne_miejsca": 10,
        "polki": [], "przyczyny_30d": [],
    }
    charts = {
        "status": [4, 1],
        "activity": {"labels": [], "wydania": [], "zwroty": [], "utyl": []},
        "shelves": {"labels": [], "fill": [], "used": [], "max": []},
        "scrap": {"labels": [], "counts": [], "masa": []},
        "history": [], "top": {"labels": [], "counts": []},
    }
    response = render_template(
        "magazyn_dashboard.html",
        {
            "stats": stats, "history": [], "top_farby": [], "charts": charts,
            "similarity": similarity,
            "user": {"username": "admin", "role": "admin"},
        },
    )
    return response.body.decode("utf-8")


def test_dashboard_panel_render_with_big_cta_and_no_old_section():
    conn = _db()
    cur = conn.cursor()
    _seed_with_no_stock_group(cur)
    html = _dashboard_html(similarity_live_summary(cur))
    assert "Wymienność farb (żywy magazyn)" in html
    assert "pozycji na stanie ma zamiennik" in html
    # Wyraźny, duży przycisk do podkarty z głębszą analizą.
    assert 'href="/magazyn/podobienstwa"' in html
    assert "btn btn-primary btn-lg sim-panel-cta" in html
    assert "Otwórz podobieństwa" in html
    # Stara duża sekcja filtrów/grup zniknęła z dashboardu.
    assert 'id="sim-search"' not in html
    assert 'id="sim-data"' not in html
    assert "data-sim-tab" not in html
    assert "Zutylizowane z zamiennikiem" not in html


def test_dashboard_panel_empty_cache_render():
    conn = _db()
    cur = conn.cursor()
    html = _dashboard_html(similarity_live_summary(cur))
    assert "Brak przeliczonych podobieństw" in html
    assert 'href="/admin/receptury/similarity"' in html
    assert 'href="/magazyn/podobienstwa"' in html


def test_live_page_render_with_back_link_tabs_and_composition():
    conn = _db()
    cur = conn.cursor()
    _seed_with_no_stock_group(cur)
    response = render_template(
        "magazyn_podobienstwa.html",
        {
            "data": similarity_live_page(cur),
            "user": {"username": "admin", "role": "admin"},
        },
    )
    html = response.body.decode("utf-8")
    # Droga powrotna do dashboardu magazynu.
    assert 'href="/magazyn/dashboard"' in html
    assert "Wróć do dashboardu" in html
    assert "Grupy na stanie" in html
    assert "Zutylizowane z zamiennikiem" in html
    assert 'id="sim-search"' in html
    # Rozwijany skład pobierany leniwie z endpointu JSON.
    assert "/api/magazyn/receptura/" in html
    assert "Skład" in html
    # Payload grup nie zawiera grupy bez stanu.
    assert "NS1 7777777" not in html


def test_sklad_endpoint_role_and_404():
    from routers.magazyn import magazyn_podobienstwa_view, magazyn_receptura_sklad

    conn = _db()
    cur = conn.cursor()
    _seed(cur)
    recipes = {
        r["source_name"]: r["id"]
        for r in cur.execute("SELECT id, source_name FROM recipes").fetchall()
    }
    admin = {"username": "admin", "role": "admin"}
    resp = magazyn_receptura_sklad(
        recipes["P100 3333333"], None,
        reference_id=recipes["CG10 1111111"], user=admin, conn=conn,
    )
    assert resp.status_code == 200
    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["ingredients"][0]["diff_pp"] == 0.4
    # Brak receptury -> 404, obca rola -> 403.
    resp = magazyn_receptura_sklad(999999, None, reference_id=0, user=admin, conn=conn)
    assert resp.status_code == 404
    resp = magazyn_receptura_sklad(
        recipes["P100 3333333"], None, reference_id=0,
        user={"username": "drukarz", "role": "operator"}, conn=conn,
    )
    assert resp.status_code == 403
    # Podkarta: rola magazynowa widzi stronę, obca wraca na dashboard.
    resp = magazyn_podobienstwa_view(None, user=admin, conn=conn)
    assert resp.status_code == 200
    assert "Wróć do dashboardu" in resp.body.decode("utf-8")
    resp = magazyn_podobienstwa_view(
        None, user={"username": "drukarz", "role": "operator"}, conn=conn
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/dashboard"
