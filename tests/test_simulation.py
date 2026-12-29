"""Testy symulacji ruchu: bramki bezpieczeństwa, dobór zleceń, plik wsadowy."""
import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location(
    "simulate", ROOT / "tools" / "simulation" / "simulate.py")
sim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sim)


def test_guard_blocks_production_env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgres://example")
    with pytest.raises(SystemExit):
        sim.guard(tmp_path / "sim_pulse.db")


def test_guard_blocks_render_and_non_sim_db(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("RENDER", "true")
    with pytest.raises(SystemExit):
        sim.guard(tmp_path / "sim_pulse.db")
    monkeypatch.delenv("RENDER")
    with pytest.raises(SystemExit):
        sim.guard(tmp_path / "database.db")
    sim.guard(tmp_path / "sim_pulse.db")  # nie rzuca


def test_color_code():
    assert sim.color_code("P288 SOMETHING") == "P288"
    assert sim.color_code("P 485 FD") == "P485"
    assert sim.color_code("Varnish") is None


def test_select_orders_sim_prefix_and_problems():
    warehouse = sim.load_warehouse()
    artworks = sim.load_artworks()
    orders = sim.select_orders(warehouse, artworks, per_machine=2, seed=1)
    assert orders
    assert all(o["order"].startswith("SIM-") for o in orders)
    assert {o["machine"] for o in orders} <= {"D6", "D8", "D10"}
    problems = [o for o in orders if o["problem"]]
    assert {o["problem"] for o in problems} == {"brak_farb", "brak_polimerow"}


def test_batch_xlsx_erp_headers(tmp_path):
    warehouse = sim.load_warehouse()
    artworks = sim.load_artworks()
    orders = sim.select_orders(warehouse, artworks, per_machine=1, seed=2)
    path = tmp_path / "plan.xlsx"
    sim.build_batch_xlsx(orders, [], path)
    from openpyxl import load_workbook
    ws = load_workbook(path).active
    headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    assert "Stanowisko robocze" in headers
    assert "Zlecenie" in headers
    assert "Artwork Number" in headers
    assert "Numer wzorca" in headers


def test_lub_families_from_warehouse_export():
    warehouse = sim.load_warehouse()
    art2lub, pairs, source = sim.load_lub_families(warehouse)
    assert pairs and art2lub
    assert "eksportu magazynu" in source
    # każda para: artwork -> LUB w formacie LUBnnnn
    assert all(lub.startswith("LUB") for _, lub in pairs)


def test_lub_families_from_wykaz_file(tmp_path):
    wykaz = tmp_path / "wykaz_lub.csv"
    wykaz.write_text("\ufefflub;artwork\nLUB4129;1400001\nLUB4129;1400002\n",
                     encoding="utf-8")
    art2lub, pairs, source = sim.load_lub_families([], wykaz)
    assert art2lub == {"1400001": {"LUB4129"}, "1400002": {"LUB4129"}}
    assert len(pairs) == 2
    assert "wykaz" in source


def test_coverage_report_counts():
    warehouse = sim.load_warehouse()
    artworks = sim.load_artworks()
    art2lub, _, _ = sim.load_lub_families(warehouse)
    cov = sim.coverage_report(warehouse, artworks, art2lub)
    assert cov["artworkow_pdf"] == len(artworks)
    total = cov["bezposrednio"] + cov["przez_lub"] + cov["tylko_kod"] + cov["brak"]
    assert total == cov["z_kodami_spot"]


def test_select_orders_uses_real_lub_when_known():
    warehouse = sim.load_warehouse()
    artworks = sim.load_artworks()
    art2lub, _, _ = sim.load_lub_families(warehouse)
    orders = sim.select_orders(warehouse, artworks, per_machine=2, seed=1,
                               art2lub=art2lub)
    for o in orders:
        if o["lub_real"]:
            assert f"LUB{o['lub']}" in art2lub[o["art"]["artwork"]]
