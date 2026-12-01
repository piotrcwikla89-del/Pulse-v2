"""Color Matching — propozycje podobnych wzorów z aktywnych kolejek."""

from __future__ import annotations

from services.planner.color_match import (
    compare_color_sets,
    match_selected_against_queues,
)


def suggest_similar(
    cur,
    color_job_id: int,
    *,
    limit: int = 15,
    min_score: float = 0.0,
) -> list[dict]:
    """Zwraca najlepszy kolorystycznie wzór na każdej maszynie."""

    payload = match_selected_against_queues(cur, color_job_id)
    if not payload.get("ok"):
        return []
    suggestions = payload.get("placement_hints") or []
    filtered = [
        item
        for item in suggestions
        if float(item.get("similarity_percent") or 0) >= float(min_score)
    ]
    return filtered[: max(0, int(limit))]


__all__ = [
    "compare_color_sets",
    "match_selected_against_queues",
    "suggest_similar",
]
