"""Testy przezbrojeń i sugestii umiejscowienia."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.planner.changeover import (
    changeover_between,
    changeover_placement_suggestions,
    changeovers_for_queue,
    placement_suggestions,
)


def test_changeover_counts():
    a = ["Cyan", "Magenta", "Yellow", "Black"]
    b = ["Cyan", "Magenta", "White", "Gold"]
    r = changeover_between(a, b)
    assert r["ok"] is True
    assert r["shared_count"] == 2
    assert r["remove_count"] == 2  # Yellow, Black
    assert r["add_count"] == 2  # White, Gold
    assert "Cyan" in r["shared"]
    assert r["label"] == "2 kolory zostają · 2 do wymiany"


def test_changeover_missing_data():
    r = changeover_between([], ["Cyan"])
    assert r["ok"] is False
    assert "Brak danych" in r["message"]


def test_changeovers_for_queue_order():
    items = [
        {"id": 1, "colors": ["A", "B"]},
        {"id": 2, "colors": ["B", "C"]},
        {"id": 3, "colors": ["C"]},
    ]
    cos = changeovers_for_queue(items)
    assert len(cos) == 2
    assert cos[0]["shared_count"] == 1
    assert cos[1]["shared_count"] == 1


def test_placement_suggestions_picks_best_similarity_per_machine():
    machines = {
        "D6": [
            {"position": 0, "plan_id": 1, "order_number": "X", "match": {"coverage_percent": 25, "similarity_percent": 20}},
            {"position": 2, "plan_id": 3, "order_number": "Y", "match": {"coverage_percent": 80, "similarity_percent": 60}},
        ],
        "D8": [
            {"position": 1, "plan_id": 5, "order_number": "Z", "match": {"coverage_percent": 55, "similarity_percent": 50}},
        ],
    }
    hints = placement_suggestions(machines, min_similarity=40)
    assert len(hints) == 2
    assert hints[0]["machine"] == "D6"
    assert hints[0]["position"] == 3
    assert hints[0]["similarity_percent"] == 60


def test_changeover_placement_suggestions_prefers_position_with_fewer_changes():
    queues = {
        "D6": [
            {"position": 0, "plan_id": 1, "order_number": "A", "colors": ["A"], "match": {}},
            {"position": 1, "plan_id": 2, "order_number": "B", "colors": ["B"], "match": {}},
        ],
    }

    hints = changeover_placement_suggestions(["A", "B"], queues)

    assert len(hints) == 1
    assert hints[0]["machine"] == "D6"
    assert hints[0]["position"] == 2
    assert hints[0]["changeover_delta"] == -1


def test_changeover_placement_suggestions_skips_incomplete_queue_color_data():
    hints = changeover_placement_suggestions(
        ["Cyan"],
        {"D6": [{"position": 0, "colors": [], "match": {}}]},
    )
    assert hints == []
