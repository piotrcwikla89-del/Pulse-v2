"""Powiązanie magazynu farb z wykazem LUB (rodziny kolorystyczne).

Wykaz ``lub_artwork_map`` wiąże artwork z rodziną LUB. Magazyn ma kolumny
``lub`` i ``artwork`` — to powiązanie uzupełnia wyłącznie puste pola:

- artwork bez LUB  → LUB z wykazu,
- LUB bez artworku → artwork tylko, gdy rodzina ma dokładnie jeden artwork,
- konflikt (LUB pozycji sprzeczny z wykazem dla jej artworku) i rodziny
  niejednoznaczne trafiają na listę do weryfikacji, bez automatycznej zmiany.

Uzupełniony artwork pomaga matchingowi receptur przy najbliższym
przeliczeniu powiązań (ten sam sygnał co ręcznie wpisany artwork, progi
bez zmian); ręczne decyzje i aliasy nie są ruszane.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from services.planner.job_link import normalize_key
from services.planner.lub_import import ensure_lub_schema, normalize_artwork, normalize_lub
from services.recipes.dbutil import row_dict, rows_dict
from services.recipes.identity import artwork_tokens

_LUB_IN_TEXT = re.compile(r"(?i)\bLUB\s*-?\s*(\d{3,6})\b|(?<!\d)(\d{3,6})(?!\d)")


def parse_lubs(value: Any) -> list[str]:
    """Wszystkie LUB z pola magazynu: ``4129``, ``LUB4129``, ``3995, 3141``."""
    if value is None:
        return []
    out: list[str] = []
    for match in _LUB_IN_TEXT.finditer(str(value)):
        lub = normalize_lub(match.group(1) or match.group(2))
        if lub and lub not in out:
            out.append(lub)
    return out


def artwork_keys(value: Any) -> list[str]:
    """Klucze artworku z pola magazynu: numer w tekście i cała wartość."""
    keys: list[str] = []
    for token in artwork_tokens(str(value or "")):
        key = normalize_key(token)
        if key and key not in keys:
            keys.append(key)
    whole = normalize_key(normalize_artwork(value) or "")
    if whole and whole not in keys:
        keys.append(whole)
    return keys


def _load_map(cur) -> tuple[dict[str, str], dict[str, list[str]]]:
    ensure_lub_schema(cur)
    cur.execute("SELECT lub_number, artwork_number, artwork_key FROM lub_artwork_map")
    by_art: dict[str, str] = {}
    by_lub: dict[str, list[str]] = defaultdict(list)
    for row in rows_dict(cur.fetchall()):
        lub = normalize_lub(row.get("lub_number")) or str(row.get("lub_number") or "")
        art = str(row.get("artwork_number") or "")
        key = str(row.get("artwork_key") or normalize_key(art))
        if not lub or not art:
            continue
        by_art[key] = lub
        if art not in by_lub[lub]:
            by_lub[lub].append(art)
    for lub in by_lub:
        by_lub[lub].sort()
    return by_art, dict(by_lub)


def _assignments(cur) -> dict[int, list[str]]:
    out: dict[int, list[str]] = defaultdict(list)
    try:
        cur.execute("SELECT farba_id, lub_number FROM farba_lub_assignments")
        for row in rows_dict(cur.fetchall()):
            for lub in parse_lubs(row.get("lub_number")):
                if lub not in out[int(row["farba_id"])]:
                    out[int(row["farba_id"])].append(lub)
    except Exception:  # noqa: BLE001 - brak tabeli przypisań nie blokuje powiązania
        pass
    return dict(out)


def _position_lubs(farba: dict, assignments: dict[int, list[str]]) -> list[str]:
    lubs = parse_lubs(farba.get("lub"))
    for lub in assignments.get(int(farba["id"]), []):
        if lub not in lubs:
            lubs.append(lub)
    return lubs


def link_warehouse_lub(cur) -> dict[str, Any]:
    """Uzupełnij puste LUB/artwork w magazynie z wykazu; zwróć podsumowanie."""
    by_art, by_lub = _load_map(cur)
    assignments = _assignments(cur)
    cur.execute("SELECT id, pantone, lub, artwork, polka, status FROM farby ORDER BY id")
    farby = rows_dict(cur.fetchall())

    stats = {
        "map_artworks": len(by_art),
        "map_lubs": len(by_lub),
        "positions": len(farby),
        "lub_filled": 0,
        "artwork_filled": 0,
        "already_linked": 0,
        "conflicts": [],
        "ambiguous": [],
        "unknown_lub": 0,
        "unknown_artwork": 0,
        "no_data": 0,
    }
    for farba in farby:
        existing = _position_lubs(farba, assignments)
        keys = artwork_keys(farba.get("artwork"))
        mapped = []
        for key in keys:
            lub = by_art.get(key)
            if lub and lub not in mapped:
                mapped.append(lub)

        if existing and mapped and not (set(existing) & set(mapped)):
            stats["conflicts"].append({
                "farba_id": farba["id"], "pantone": farba.get("pantone"),
                "polka": farba.get("polka"), "artwork": farba.get("artwork"),
                "lub_magazyn": existing, "lub_wykaz": mapped,
            })
            continue

        changed = False
        if not existing and mapped:
            if len(mapped) == 1:
                cur.execute(
                    "UPDATE farby SET lub=? WHERE id=? AND (lub IS NULL OR TRIM(lub)='')",
                    (mapped[0], farba["id"]),
                )
                if cur.rowcount:
                    stats["lub_filled"] += 1
                    existing = mapped
                    changed = True
            else:
                stats["ambiguous"].append({
                    "farba_id": farba["id"], "pantone": farba.get("pantone"),
                    "polka": farba.get("polka"), "artwork": farba.get("artwork"),
                    "lub": mapped, "artworks": [],
                    "reason": "artworki pozycji należą do kilku rodzin LUB",
                })
                continue

        if existing and not str(farba.get("artwork") or "").strip():
            family_arts: list[str] = []
            for lub in existing:
                for art in by_lub.get(lub, []):
                    if art not in family_arts:
                        family_arts.append(art)
            if len(family_arts) == 1:
                cur.execute(
                    "UPDATE farby SET artwork=? WHERE id=? AND (artwork IS NULL OR TRIM(artwork)='')",
                    (family_arts[0], farba["id"]),
                )
                if cur.rowcount:
                    stats["artwork_filled"] += 1
                    changed = True
            elif len(family_arts) > 1:
                stats["ambiguous"].append({
                    "farba_id": farba["id"], "pantone": farba.get("pantone"),
                    "polka": farba.get("polka"), "artwork": farba.get("artwork"),
                    "lub": existing, "artworks": family_arts,
                    "reason": "rodzina LUB ma wiele artworków — nie zgadujemy",
                })
                continue
            else:
                stats["unknown_lub"] += 1
                continue

        if changed:
            continue
        if existing and keys:
            if mapped:
                stats["already_linked"] += 1
            else:
                stats["unknown_artwork"] += 1
        elif keys and not mapped:
            stats["unknown_artwork"] += 1
        elif not existing and not keys:
            stats["no_data"] += 1
    stats["conflicts_count"] = len(stats["conflicts"])
    stats["ambiguous_count"] = len(stats["ambiguous"])
    return stats


def lub_link_summary(stats: dict[str, Any]) -> str:
    return (
        f"Powiązanie LUB: uzupełniono LUB {stats.get('lub_filled', 0)}, "
        f"artwork {stats.get('artwork_filled', 0)}, "
        f"konflikty do weryfikacji {stats.get('conflicts_count', 0)}, "
        f"rodziny niejednoznaczne {stats.get('ambiguous_count', 0)}"
    )


def enrich_farby_lub(cur, farby: list[dict]) -> list[dict]:
    """Doklej do pozycji rodzinę LUB z wykazu i tekst do wyszukiwania po LUB."""
    if not farby:
        return farby
    by_art, by_lub = _load_map(cur)
    assignments = _assignments(cur)
    for farba in farby:
        existing = _position_lubs(farba, assignments)
        mapped = []
        for key in artwork_keys(farba.get("artwork")):
            lub = by_art.get(key)
            if lub and lub not in mapped:
                mapped.append(lub)
        family = existing or mapped
        family_arts: list[str] = []
        for lub in family:
            for art in by_lub.get(lub, []):
                if art not in family_arts:
                    family_arts.append(art)
        farba["lub_family"] = family
        farba["lub_family_artworks"] = family_arts
        farba["lub_from_wykaz"] = bool(mapped and not existing)
        farba["lub_conflict"] = bool(existing and mapped and not (set(existing) & set(mapped)))
        farba["_lub_search"] = " ".join(
            [str(farba.get("lub") or ""), *existing, *mapped, *family_arts]
        )
    return farby


def lub_family_for_farba(cur, farba: dict) -> dict[str, Any]:
    """Sekcja panelu pozycji: rodzina LUB, artworki i pozycje rodziny na stanie."""
    by_art, by_lub = _load_map(cur)
    assignments = _assignments(cur)
    existing = _position_lubs(farba, assignments)
    mapped = []
    for key in artwork_keys(farba.get("artwork")):
        lub = by_art.get(key)
        if lub and lub not in mapped:
            mapped.append(lub)
    family = existing or mapped
    family_arts: list[str] = []
    for lub in family:
        for art in by_lub.get(lub, []):
            if art not in family_arts:
                family_arts.append(art)

    others: list[dict] = []
    if family:
        cur.execute(
            "SELECT id, pantone, lub, artwork, polka, waga, status FROM farby "
            "WHERE status IN ('dostepna', 'w_uzyciu') AND waga > 0 AND id != ? ORDER BY polka, pantone",
            (farba["id"],),
        )
        for other in rows_dict(cur.fetchall()):
            other_lubs = _position_lubs(other, assignments)
            if not other_lubs:
                for key in artwork_keys(other.get("artwork")):
                    lub = by_art.get(key)
                    if lub and lub not in other_lubs:
                        other_lubs.append(lub)
            if set(other_lubs) & set(family):
                others.append({**other, "lub_family": other_lubs})
    return {
        "lub": family,
        "lub_magazyn": existing,
        "lub_wykaz": mapped,
        "from_wykaz": bool(mapped and not existing),
        "conflict": bool(existing and mapped and not (set(existing) & set(mapped))),
        "artworks": family_arts,
        "ambiguous": len(family_arts) > 1 and not str(farba.get("artwork") or "").strip(),
        "others_on_stock": others[:20],
        "others_total": len(others),
    }
