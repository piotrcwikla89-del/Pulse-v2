"""Przezbrojenia kolorystyczne między sąsiadującymi pracami w kolejce.

Porównanie wyłącznie po znormalizowanych nazwach farb (bez Lab/Delta E/czasu).
"""

from __future__ import annotations

from typing import Any, Sequence

from services.planner.color_match import compare_color_sets, unique_color_map


def changeover_between(
    prev_colors: Sequence[str],
    next_colors: Sequence[str],
) -> dict[str, Any]:
    """Porównanie FARBY A → FARBY B dla sąsiadów w kolejce.

    - wspólne = farby pozostające
    - only_next = do dodania / zmiany na B
    - only_prev = schodzące z A
    """

    if not prev_colors and not next_colors:
        return {
            "ok": False,
            "message": "Brak danych kolorystycznych dla obu prac",
            "shared_count": 0,
            "remove_count": 0,
            "add_count": 0,
            "shared": [],
            "only_prev": [],
            "only_next": [],
            "label": "brak danych",
        }

    if not prev_colors or not next_colors:
        return {
            "ok": False,
            "message": "Brak danych kolorystycznych jednej z prac",
            "shared_count": 0,
            "remove_count": len(unique_color_map(prev_colors)),
            "add_count": len(unique_color_map(next_colors)),
            "shared": [],
            "only_prev": list(unique_color_map(prev_colors).values()),
            "only_next": list(unique_color_map(next_colors).values()),
            "label": "brak danych",
        }

    cmp = compare_color_sets(prev_colors, next_colors)
    # compare_color_sets: only_selected = tylko A, only_other = tylko B
    stay = cmp["shared_count"]
    leave = len(cmp["only_selected"])
    add = len(cmp["only_other"])
    shared_label = _shared_color_label(stay)
    return {
        "ok": True,
        "message": "",
        "shared_count": stay,
        "remove_count": leave,
        "add_count": add,
        "shared": cmp["shared"],
        "only_prev": cmp["only_selected"],
        "only_next": cmp["only_other"],
        "label": f"{shared_label} · {add} do wymiany",
    }


def changeovers_for_queue(
    items: Sequence[dict[str, Any]],
    *,
    colors_key: str = "colors",
) -> list[dict[str, Any]]:
    """Lista przezbrojeń między kolejnymi pozycjami (len = n-1)."""

    out: list[dict[str, Any]] = []
    for i in range(len(items) - 1):
        a = items[i]
        b = items[i + 1]
        info = changeover_between(a.get(colors_key) or [], b.get(colors_key) or [])
        info["from_index"] = i
        info["to_index"] = i + 1
        info["from_id"] = a.get("id") or a.get("plan_id") or a.get("item_id")
        info["to_id"] = b.get("id") or b.get("plan_id") or b.get("item_id")
        out.append(info)
    return out


def placement_suggestions(
    match_machines: dict[str, list[dict[str, Any]]],
    *,
    min_similarity: float = 40.0,
) -> list[dict[str, Any]]:
    """Rankuje najbliższy kolorystycznie wzór na każdej maszynie.

    Wynik Jaccarda jest symetryczny; sugestie nie zmieniają kolejności kolejek.
    """

    hints: list[dict[str, Any]] = []
    for machine, entries in (match_machines or {}).items():
        best = None
        for entry in entries:
            match = entry.get("match")
            if not match or match.get("same_job"):
                continue
            similarity = float(match.get("similarity_percent") or 0)
            if similarity < min_similarity:
                continue
            coverage = float(match.get("coverage_percent") or 0)
            pos = int(entry.get("position") or 0) + 1
            cand = {
                "machine": machine,
                "position": pos,
                "plan_id": entry.get("plan_id"),
                "order_number": entry.get("order_number") or "",
                "order_name": entry.get("order_name") or "",
                "shared": list(match.get("shared") or []),
                "shared_count": int(match.get("shared_count") or 0),
                "selected_count": int(match.get("selected_count") or 0),
                "other_count": int(match.get("other_count") or 0),
                "coverage_percent": coverage,
                "similarity_percent": similarity,
                "similarity_band": match.get("similarity_band") or "low",
                "label": match.get("label") or f"{coverage}%",
                "similarity_label": match.get("similarity_label") or f"{int(round(similarity))}%",
            }
            if best is None or similarity > best["similarity_percent"]:
                best = cand
        if best:
            hints.append(best)

    hints.sort(key=lambda h: (-h["similarity_percent"], h["machine"]))
    return hints


def changeover_placement_suggestions(
    selected_colors: Sequence[str],
    match_machines: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Wskazuje najlepszą pozycję pracy na każdej maszynie wg kosztu zmian farb."""

    selected = list(unique_color_map(selected_colors).values())
    if not selected:
        return []

    suggestions: list[dict[str, Any]] = []
    for machine, entries in (match_machines or {}).items():
        original_colors = [list(entry.get("colors") or []) for entry in entries]
        queue = [
            entry
            for entry in entries
            if not (entry.get("match") or {}).get("same_job")
        ]
        if not queue and not entries:
            continue
        queue_colors = [list(entry.get("colors") or []) for entry in queue]
        queue_cost = _queue_change_cost(queue_colors)
        if queue_cost is None:
            continue
        current_cost = _queue_change_cost(original_colors)
        if current_cost is None:
            continue
        already_in_queue = len(queue) != len(entries)
        append_cost = _transition_cost(queue_colors[-1], selected) if queue_colors else 0
        baseline_cost = (
            current_cost
            if already_in_queue
            else (queue_cost + append_cost if append_cost is not None else None)
        )
        if baseline_cost is None:
            continue

        candidates: list[dict[str, Any]] = []
        for index in range(len(queue) + 1):
            previous = queue_colors[index - 1] if index else None
            following = queue_colors[index] if index < len(queue_colors) else None
            removed_cost = (
                _transition_cost(previous, following)
                if previous is not None and following is not None
                else 0
            )
            previous_cost = _transition_cost(previous, selected) if previous is not None else 0
            following_cost = _transition_cost(selected, following) if following is not None else 0
            if removed_cost is None or previous_cost is None or following_cost is None:
                continue
            total_cost = queue_cost - removed_cost + previous_cost + following_cost
            next_entry = queue[index] if index < len(queue) else None
            candidates.append(
                {
                    "machine": machine,
                    "position": index + 1,
                    "before_order_number": (next_entry or {}).get("order_number") or "",
                    "before_plan_id": (next_entry or {}).get("plan_id"),
                    "changeover_cost": total_cost,
                    "changeover_delta": total_cost - baseline_cost,
                    "already_in_queue": already_in_queue,
                }
            )

        if candidates:
            # On ties, append at the end to avoid disturbing the existing sequence.
            best = min(candidates, key=lambda item: (item["changeover_cost"], -item["position"]))
            suggestions.append(best)

    suggestions.sort(
        key=lambda item: (
            item["changeover_delta"],
            item["changeover_cost"],
            item["machine"],
        )
    )
    return suggestions


def _queue_change_cost(colors: Sequence[Sequence[str]]) -> int | None:
    total = 0
    for previous, following in zip(colors, colors[1:]):
        cost = _transition_cost(previous, following)
        if cost is None:
            return None
        total += cost
    return total


def _transition_cost(previous: Sequence[str], following: Sequence[str]) -> int | None:
    transition = changeover_between(previous, following)
    if not transition["ok"]:
        return None
    return int(transition["add_count"])


def _shared_color_label(count: int) -> str:
    last_two = count % 100
    last = count % 10
    if count == 1:
        return "1 kolor zostaje"
    if 2 <= last <= 4 and not 12 <= last_two <= 14:
        return f"{count} kolory zostają"
    return f"{count} kolorów zostaje"
