"""Matching magazyn ↔ receptura v2: scoring, auto-link, kolejka niepewnych z sugestiami.

Progi z pomiaru na żywym magazynie (84,1% auto-link):
- >=80 pkt i przewaga >=10, zgodny kolor i artwork -> auto-link pewny,
- 70 pkt bez artworku, unikalny kolor+opis -> link oznaczony jako niepewny (widoczny w kolejce),
- konflikt artworku/koloru i remisy -> nigdy auto, kolejka z sugestiami,
- ręczna decyzja zapisana jako alias (kolor+artwork -> receptura / brak receptury)
  i nigdy nie nadpisywana przez przeliczenie ani import.
"""

from __future__ import annotations

import json
import re
from typing import Any

from services.recipes.dbutil import bulk_execute, row_get, rows_dict
from services.recipes.identity import (
    artwork_tokens,
    color_code,
    normalize_name,
    variant_tokens,
    warehouse_key,
)
from services.recipes.links import approve_link, fill_warehouse_artwork, unlink
from services.recipes.schema import ensure_recipe_tables
from time_utils import local_datetime_str

STOP_TOKENS = {"c", "pantone"}
_ART_RE = re.compile(r"^\d{6,8}$")


def _tokens(text: str | None) -> list[str]:
    return [t.strip(".,;()") for t in normalize_name(text).split() if t.strip(".,;()")]


def _opis_tokens(name: str | None, description: str | None = "") -> set[str]:
    """Tokeny opisowe (marka/produkt/wariant) bez kodu koloru i numerów artworku."""
    toks = _tokens(name) + _tokens(description)
    code = color_code(name)
    out = set()
    for tok in toks:
        if tok == code or tok in STOP_TOKENS or _ART_RE.match(tok):
            continue
        out.add(tok)
    return out


class _RecipeFeat:
    __slots__ = ("id", "name", "description", "norm", "code", "artworks", "opis", "variants", "status", "source_summary")

    def __init__(self, row: dict[str, Any], artworks: list[str]):
        self.id = int(row["id"])
        self.name = row.get("source_name") or ""
        self.description = row.get("description") or ""
        self.norm = normalize_name(self.name)
        self.code = (row.get("color_code") or color_code(self.name)).casefold()
        self.artworks = set(artworks) | set(artwork_tokens(self.name, self.description))
        self.opis = _opis_tokens(self.name, self.description)
        self.variants = variant_tokens(self.name) | variant_tokens(self.description)
        self.status = row.get("status") or ""
        self.source_summary = row.get("source_summary") or ""


def _load_recipes(cur) -> list[_RecipeFeat]:
    cur.execute("SELECT id, source_name, description, color_code, status, source_summary FROM recipes")
    rows = rows_dict(cur.fetchall())
    cur.execute("SELECT recipe_id, value FROM recipe_identifiers WHERE kind='artwork_token'")
    arts: dict[int, list[str]] = {}
    for row in cur.fetchall():
        arts.setdefault(int(row_get(row, "recipe_id")), []).append(str(row_get(row, "value")).strip())
    return [_RecipeFeat(r, arts.get(int(r["id"]), [])) for r in rows]


def score_candidate(paint: dict[str, Any], rec: _RecipeFeat) -> tuple[int, list[str], str]:
    """Zwraca (punkty, powody, stan artworku: match/missing/conflict)."""
    wh_name = paint.get("pantone") or ""
    wh_art = (paint.get("artwork") or "").strip()
    wh_norm = normalize_name(wh_name)
    wh_code = color_code(wh_name)
    wh_opis = _opis_tokens(wh_name)
    wh_variants = variant_tokens(wh_name)
    wh_arts = set(artwork_tokens(wh_art)) | ({wh_art} if wh_art else set())

    score = 0
    reasons: list[str] = []

    art_match = bool(wh_arts & rec.artworks)
    if wh_art and rec.artworks and not art_match:
        art_state = "conflict"
    elif art_match:
        art_state = "match"
    else:
        art_state = "missing"

    exact = wh_norm == rec.norm and bool(wh_norm)
    if exact:
        score += 40
        reasons.append("dokładna nazwa receptury")
    if wh_code and wh_code == rec.code:
        score += 30
        reasons.append(f"zgodny kolor {wh_code.upper()}")
    if art_match:
        score += 50
        reasons.append(f"zgodny artwork {sorted(wh_arts & rec.artworks)[0]}")
    # Opis (marka/produkt) — magazyn trzyma KOLOR+OPIS, dyspenser opis w description.
    if wh_opis and rec.opis:
        overlap = wh_opis & rec.opis
        if overlap:
            ratio = len(overlap) / max(len(wh_opis), 1)
            pts = 40 if ratio >= 0.99 else (25 if ratio >= 0.5 else 15)
            score += pts
            reasons.append("zgodny opis: " + ", ".join(sorted(overlap)[:4]))
    elif not wh_opis and not rec.opis and wh_code == rec.code and wh_code:
        score += 10
        reasons.append("sam kolor, bez opisu po obu stronach")
    # Warianty LINE/TONE, RASTER/SOLID, -1/-2 itd.
    if wh_variants and rec.variants:
        if wh_variants & rec.variants:
            score += 10
            reasons.append("zgodny wariant " + ", ".join(sorted(wh_variants & rec.variants)))
        else:
            score -= 10
            reasons.append("inny wariant receptury")
    if art_state == "conflict":
        reasons.append("artwork magazynu nie występuje w recepturze (konflikt)")
    return score, reasons, art_state


def _candidates_for(paint, by_art, by_code, by_norm, by_opis):
    ids: set[int] = set()
    wh_art = (paint.get("artwork") or "").strip()
    for tok in set(artwork_tokens(wh_art)) | ({wh_art} if wh_art else set()):
        ids.update(by_art.get(tok, []))
    ids.update(by_code.get(color_code(paint.get("pantone")), []))
    ids.update(by_norm.get(normalize_name(paint.get("pantone")), []))
    for tok in _opis_tokens(paint.get("pantone")):
        ids.update(by_opis.get(tok, []))
    return ids


def rebuild_links(cur) -> dict[str, int]:
    """Przelicz powiązania całego magazynu. Ręczne/aliasowe decyzje są nietykalne."""
    ensure_recipe_tables(cur)
    recipes = _load_recipes(cur)
    by_id = {r.id: r for r in recipes}
    by_art: dict[str, list[int]] = {}
    by_code: dict[str, list[int]] = {}
    by_norm: dict[str, list[int]] = {}
    by_opis: dict[str, list[int]] = {}
    for r in recipes:
        for a in r.artworks:
            by_art.setdefault(a, []).append(r.id)
        if r.code:
            by_code.setdefault(r.code, []).append(r.id)
        by_norm.setdefault(r.norm, []).append(r.id)
        for tok in r.opis:
            by_opis.setdefault(tok, []).append(r.id)

    cur.execute("SELECT warehouse_key, recipe_id, decision FROM recipe_aliases")
    aliases = {row_get(r, "warehouse_key"): row_dict_alias(r) for r in cur.fetchall()}

    cur.execute("SELECT * FROM farby ORDER BY id")
    paints = rows_dict(cur.fetchall())

    # Istniejące linki ręczne/aliasowe zostają; auto przeliczamy od zera.
    cur.execute(
        "SELECT id, farba_id, recipe_id, link_origin FROM recipe_warehouse_links "
        "WHERE status IN ('active','needs_reverification')"
    )
    existing = {int(row_get(r, "farba_id")): row_dict_alias(r) for r in cur.fetchall() if row_get(r, "farba_id")}
    manual_farby = {
        fid for fid, l in existing.items()
        if (l.get("link_origin") or "") in ("manual", "alias", "suggestion")
    }
    cur.execute(
        "UPDATE recipe_warehouse_links SET status='replaced' "
        "WHERE status IN ('active','needs_reverification') AND link_origin IN ('auto','auto_no_artwork')"
    )
    cur.execute("DELETE FROM recipe_warehouse_candidates")

    stats = {"auto": 0, "uncertain": 0, "unlinked": 0, "manual": 0, "rejected": 0, "candidates": 0, "artwork_filled": 0}
    cand_rows: list[tuple] = []
    link_rows: list[tuple] = []
    now = local_datetime_str()

    for paint in paints:
        fid = int(paint["id"])
        key = warehouse_key(paint.get("pantone"), paint.get("artwork"))
        alias = aliases.get(key)
        if fid in manual_farby:
            # Wstecznie: już powiązana ręcznie pozycja bez artworku dostaje
            # artwork receptury (tylko puste pole, tylko jednoznaczny artwork).
            rid = existing[fid].get("recipe_id")
            if rid and fill_warehouse_artwork(cur, farba_id=fid, recipe_id=int(rid)):
                stats["artwork_filled"] += 1
            stats["manual"] += 1
            continue
        if alias and alias.get("decision") == "rejected":
            stats["rejected"] += 1
            stats["unlinked"] += 1
            continue
        if alias and alias.get("recipe_id"):
            filled = fill_warehouse_artwork(cur, farba_id=fid, recipe_id=int(alias["recipe_id"]))
            if filled:
                paint["artwork"] = filled
                stats["artwork_filled"] += 1
                # Klucz aliasu podąża za uzupełnionym artworkiem pozycji.
                cur.execute(
                    "UPDATE recipe_aliases SET warehouse_key=?, warehouse_artwork=? WHERE warehouse_key=?",
                    (warehouse_key(paint.get("pantone"), filled), filled, key),
                )
            link_rows.append(_link_row(paint, int(alias["recipe_id"]), "alias", "alias z ręcznej decyzji", now))
            stats["manual"] += 1
            continue

        scored = []
        for rid in _candidates_for(paint, by_art, by_code, by_norm, by_opis):
            rec = by_id[rid]
            score, reasons, art_state = score_candidate(paint, rec)
            if score >= 30 or art_state == "match":
                scored.append((score, rec, reasons, art_state))
        scored.sort(key=lambda x: (-x[0], x[1].norm))
        top = scored[:5]
        for score, rec, reasons, art_state in top:
            cand_rows.append((
                fid, rec.id,
                "conflict" if art_state == "conflict" else ("auto" if score >= 80 else "suggestion"),
                float(score), art_state, json.dumps(reasons, ensure_ascii=False),
                paint.get("pantone"), paint.get("artwork") or "",
                rec.name, ", ".join(sorted(rec.artworks)),
            ))
        stats["candidates"] += len(top)

        if not scored:
            stats["unlinked"] += 1
            continue
        best_score, best, best_reasons, best_art = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0
        margin = best_score - second
        wh_art = (paint.get("artwork") or "").strip()
        color_ok = color_code(paint.get("pantone")) == best.code and bool(best.code)

        if best_art == "match" and color_ok and best_score >= 80 and margin >= 10:
            filled = fill_warehouse_artwork(cur, farba_id=fid, recipe_id=best.id)
            if filled:
                paint["artwork"] = filled
                stats["artwork_filled"] += 1
            link_rows.append(_link_row(paint, best.id, "auto", "; ".join(best_reasons), now))
            stats["auto"] += 1
        elif not wh_art and best_art != "conflict" and color_ok and best_score >= 70 and margin >= 10:
            filled = fill_warehouse_artwork(cur, farba_id=fid, recipe_id=best.id)
            if filled:
                paint["artwork"] = filled
                stats["artwork_filled"] += 1
            link_rows.append(_link_row(paint, best.id, "auto_no_artwork", "bez artworku: " + "; ".join(best_reasons), now))
            stats["uncertain"] += 1
        elif best_score >= 30:
            stats["uncertain"] += 1
        else:
            stats["unlinked"] += 1

    bulk_execute(cur, _CAND_INSERT, cand_rows)
    bulk_execute(cur, _LINK_INSERT, link_rows)
    return stats


def row_dict_alias(row) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    return {k: row[k] for k in row.keys()}


_CAND_INSERT = """
INSERT INTO recipe_warehouse_candidates (
    farba_id, recipe_id, match_class, name_score, artwork_match, reasons_json,
    warehouse_name, warehouse_artwork, recipe_name, recipe_artwork
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_LINK_INSERT = """
INSERT INTO recipe_warehouse_links (
    recipe_id, farba_id, status, link_origin, recipe_version_id,
    warehouse_name, warehouse_artwork, warehouse_polka, warehouse_lub,
    warehouse_waga, warehouse_data, approved_by, approved_at, note
) VALUES (?, ?, 'active', ?, NULL, ?, ?, ?, ?, ?, ?, 'auto', ?, ?)
"""


def _link_row(paint, recipe_id, origin, note, now):
    return (
        recipe_id, int(paint["id"]), origin,
        paint.get("pantone"), paint.get("artwork") or "", paint.get("polka") or "",
        paint.get("lub") or "", paint.get("waga"), paint.get("data_produkcji") or "",
        now, note[:500],
    )


def match_counts(cur) -> dict[str, int]:
    """Liczniki do UI. Pozycje do weryfikacji fizycznej liczą się osobno
    i nie wchodzą do kolejki niepewnych ani bez powiązania."""
    ensure_recipe_tables(cur)
    cur.execute("SELECT id FROM farby WHERE COALESCE(status,'') != 'zutylizowana'")
    active_ids = {int(row_get(r, "id")) for r in cur.fetchall()}
    cur.execute(
        "SELECT farba_id, link_origin FROM recipe_warehouse_links "
        "WHERE status IN ('active','needs_reverification') AND farba_id IS NOT NULL"
    )
    links = {int(row_get(r, "farba_id")): row_get(r, "link_origin") for r in cur.fetchall()}
    cur.execute("SELECT DISTINCT farba_id FROM recipe_warehouse_candidates")
    cand_ids = {int(row_get(r, "farba_id")) for r in cur.fetchall()}
    cur.execute("SELECT farba_id FROM recipe_physical_checks WHERE status='pending'")
    physical_ids = {int(row_get(r, "farba_id")) for r in cur.fetchall()} & active_ids

    auto = sum(1 for fid in active_ids if links.get(fid) == "auto")
    manual = sum(
        1 for fid in active_ids
        if links.get(fid) not in (None, "auto", "auto_no_artwork")
    )
    # Kolejka główna = niepewne bez oznaczonych do weryfikacji.
    uncertain = sum(
        1 for fid in active_ids - physical_ids
        if links.get(fid) == "auto_no_artwork"
        or (fid not in links and fid in cand_ids)
    )
    unlinked = sum(
        1 for fid in active_ids - physical_ids
        if fid not in links and fid not in cand_ids
    )
    return {
        "active": len(active_ids),
        "auto": auto,
        "uncertain": uncertain,
        "manual": manual,
        "physical": len(physical_ids),
        "unlinked": unlinked,
    }


def uncertain_queue(cur, *, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
    """Niepowiązane i niepewne aktywne pozycje wraz z sugestiami (najlepsze kandydatury)."""
    ensure_recipe_tables(cur)
    cur.execute(
        """
        SELECT f.* FROM farby f
        WHERE COALESCE(f.status,'') != 'zutylizowana'
          AND NOT EXISTS (
              SELECT 1 FROM recipe_physical_checks c
              WHERE c.farba_id = f.id AND c.status='pending')
          AND NOT EXISTS (
              SELECT 1 FROM recipe_warehouse_links l
              WHERE l.farba_id = f.id AND l.status IN ('active','needs_reverification')
                AND l.link_origin IN ('auto','manual','alias','suggestion'))
        ORDER BY f.pantone, f.id
        LIMIT ? OFFSET ?
        """,
        (limit, offset),
    )
    paints = rows_dict(cur.fetchall())
    if not paints:
        return []
    ids = [int(p["id"]) for p in paints]
    marks = ",".join("?" for _ in ids)
    cur.execute(
        f"SELECT * FROM recipe_warehouse_candidates WHERE farba_id IN ({marks}) "
        "ORDER BY farba_id, name_score DESC, id",
        tuple(ids),
    )
    cands: dict[int, list[dict[str, Any]]] = {}
    for row in rows_dict(cur.fetchall()):
        row["reasons"] = json.loads(row.get("reasons_json") or "[]")
        row["score"] = int(row.get("name_score") or 0)
        cands.setdefault(int(row["farba_id"]), []).append(row)
    cur.execute(
        f"SELECT * FROM recipe_warehouse_links WHERE farba_id IN ({marks}) "
        "AND status IN ('active','needs_reverification')",
        tuple(ids),
    )
    links = {int(r["farba_id"]): r for r in rows_dict(cur.fetchall()) if r.get("farba_id")}
    cur.execute(
        f"SELECT * FROM recipe_physical_checks WHERE farba_id IN ({marks}) AND status='pending'",
        tuple(ids),
    )
    checks = {int(r["farba_id"]): r for r in rows_dict(cur.fetchall())}
    for paint in paints:
        paint["suggestions"] = cands.get(int(paint["id"]), [])[:5]
        paint["current_link"] = links.get(int(paint["id"]))
        paint["physical_check"] = checks.get(int(paint["id"]))
        paint["uncertain_reason"] = _uncertain_reason(paint)
    return paints


def _uncertain_reason(paint: dict[str, Any]) -> str:
    if paint.get("current_link"):
        return "powiązana bez artworku — do potwierdzenia"
    sugg = paint.get("suggestions") or []
    if not sugg:
        return "brak kandydatury w recepturach"
    if any(s.get("artwork_match") == "conflict" for s in sugg[:1]):
        return "konflikt artworku/koloru"
    if not (paint.get("artwork") or "").strip():
        return "brak artworku w magazynie"
    if len(sugg) > 1 and sugg[0]["score"] - sugg[1]["score"] < 10:
        return "kilku kandydatów o zbliżonej punktacji"
    return "niepewne dopasowanie"


def decide(cur, *, farba_id: int, recipe_id: int | None, actor: str) -> dict[str, Any]:
    """Ręczna decyzja z kolejki: zatwierdź/wybierz recepturę albo oznacz brak receptury.

    Zapisuje alias, więc przeliczenie i kolejne importy decyzji nie nadpiszą.
    """
    ensure_recipe_tables(cur)
    cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
    farba = cur.fetchone()
    if not farba:
        raise ValueError("Nie znaleziono pozycji magazynowej")
    paint = row_dict_alias(farba)
    old_key = warehouse_key(paint.get("pantone"), paint.get("artwork"))
    now = local_datetime_str()
    if recipe_id:
        # approve_link uzupełnia pusty artwork pozycji artworkiem receptury.
        result = approve_link(cur, recipe_id=recipe_id, farba_id=farba_id, actor=actor, origin="manual", reason="decyzja z kolejki niepewnych")
        decision = "linked"
        paint = _farba_row(cur, farba_id) or paint
    else:
        try:
            unlink(cur, farba_id=farba_id, actor=actor, reason="brak receptury — decyzja z kolejki")
        except ValueError:
            pass
        result = {"farba_id": farba_id, "recipe_id": None, "artwork_filled": ""}
        decision = "rejected"
    # Klucz aliasu liczony po ewentualnym uzupełnieniu artworku, żeby
    # przeliczenie rozpoznawało pozycję w jej nowym stanie.
    key = warehouse_key(paint.get("pantone"), paint.get("artwork"))
    cur.execute(
        "SELECT id, warehouse_key FROM recipe_aliases WHERE warehouse_key IN (?, ?)",
        (key, old_key),
    )
    existing = cur.fetchone()
    if existing:
        cur.execute(
            "UPDATE recipe_aliases SET warehouse_key=?, warehouse_artwork=?, recipe_id=?, decision=?, actor=?, updated_at=? WHERE id=?",
            (key, paint.get("artwork") or "", recipe_id, decision, actor, now, row_get(existing, "id")),
        )
    else:
        cur.execute(
            "INSERT INTO recipe_aliases (warehouse_key, warehouse_name, warehouse_artwork, recipe_id, decision, actor, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (key, paint.get("pantone"), paint.get("artwork") or "", recipe_id, decision, actor, now, now),
        )
    # Rozstrzygnięta pozycja znika z listy weryfikacji fizycznej (notatka zostaje w historii).
    cur.execute(
        "UPDATE recipe_physical_checks SET status='resolved', resolved_at=?, resolved_recipe_id=?, updated_at=? "
        "WHERE farba_id=? AND status='pending'",
        (now, recipe_id, now, farba_id),
    )
    return result


# -- zatwierdzanie zbiorcze i weryfikacja fizyczna --------------------------

def parse_pairs(values: list[str]) -> list[tuple[int, int]]:
    """Parsuj wartości checkboxów 'farba_id:recipe_id' (recipe_id 0 = sama pozycja)."""
    pairs: list[tuple[int, int]] = []
    for value in values or []:
        try:
            farba_raw, _, recipe_raw = str(value).partition(":")
            pairs.append((int(farba_raw), int(recipe_raw or 0)))
        except (TypeError, ValueError):
            continue
    return pairs


def _farba_row(cur, farba_id: int) -> dict[str, Any] | None:
    cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
    row = cur.fetchone()
    return row_dict_alias(row) if row else None


def _recipe_exists(cur, recipe_id: int) -> bool:
    cur.execute("SELECT id FROM recipes WHERE id=?", (recipe_id,))
    return cur.fetchone() is not None


def mark_physical(cur, *, farba_id: int, recipe_id: int | None, actor: str) -> dict[str, Any]:
    """Oznacz pozycję (opcjonalnie z sugerowaną recepturą) do fizycznej weryfikacji."""
    ensure_recipe_tables(cur)
    paint = _farba_row(cur, farba_id)
    if not paint:
        raise ValueError("Nie znaleziono pozycji magazynowej")
    if recipe_id and not _recipe_exists(cur, recipe_id):
        raise ValueError("Nie znaleziono receptury")
    now = local_datetime_str()
    cur.execute(
        "SELECT id, recipe_id FROM recipe_physical_checks WHERE farba_id=? AND status='pending'",
        (farba_id,),
    )
    existing = cur.fetchone()
    if existing:
        check_id = int(row_get(existing, "id"))
        cur.execute(
            "UPDATE recipe_physical_checks SET recipe_id=?, actor=?, updated_at=? WHERE id=?",
            (recipe_id or row_get(existing, "recipe_id"), actor, now, check_id),
        )
        return {"farba_id": farba_id, "check_id": check_id, "already": True}
    cur.execute(
        "INSERT INTO recipe_physical_checks (farba_id, recipe_id, status, actor, created_at, updated_at) "
        "VALUES (?, ?, 'pending', ?, ?, ?)",
        (farba_id, recipe_id, actor, now, now),
    )
    return {"farba_id": farba_id, "check_id": int(cur.lastrowid), "already": False}


def unmark_physical(cur, *, farba_id: int, actor: str) -> bool:
    """Zdejmij znacznik weryfikacji fizycznej bez rozstrzygania powiązania."""
    ensure_recipe_tables(cur)
    cur.execute(
        "UPDATE recipe_physical_checks SET status='removed', actor=?, updated_at=? "
        "WHERE farba_id=? AND status='pending'",
        (actor, local_datetime_str(), farba_id),
    )
    return bool(cur.rowcount)


def save_physical_note(cur, *, farba_id: int, note: str, actor: str) -> bool:
    """Zapisz notatkę z etykiety wiadra przy pozycji do weryfikacji."""
    ensure_recipe_tables(cur)
    cur.execute(
        "UPDATE recipe_physical_checks SET note=?, actor=?, updated_at=? "
        "WHERE farba_id=? AND status='pending'",
        ((note or "").strip()[:1000], actor, local_datetime_str(), farba_id),
    )
    return bool(cur.rowcount)


def resolve_physical(cur, *, farba_id: int, recipe_id: int | None, note: str, actor: str) -> dict[str, Any]:
    """Rozstrzygnij pozycję z listy weryfikacji: decyzja jako alias + zdjęcie z listy."""
    if (note or "").strip():
        save_physical_note(cur, farba_id=farba_id, note=note, actor=actor)
    return decide(cur, farba_id=farba_id, recipe_id=recipe_id, actor=actor)


def _shelf_key(paint: dict[str, Any]) -> tuple:
    """Sortowanie naturalne po półce: P2 przed P10, liczby jako liczby."""
    shelf = str(paint.get("polka") or "")
    parts = [int(p) if p.isdigit() else p.casefold() for p in re.split(r"(\d+)", shelf) if p != ""]
    return (0 if shelf else 1, parts, normalize_name(paint.get("pantone")), int(paint.get("id") or 0))


def physical_queue(cur) -> list[dict[str, Any]]:
    """Pozycje do fizycznej weryfikacji, posortowane po półce (do chodzenia po magazynie)."""
    ensure_recipe_tables(cur)
    cur.execute(
        """
        SELECT f.*, c.id AS check_id, c.recipe_id AS marked_recipe_id, c.note AS check_note,
               c.created_at AS marked_at, r.source_name AS marked_recipe_name
        FROM recipe_physical_checks c
        JOIN farby f ON f.id = c.farba_id
        LEFT JOIN recipes r ON r.id = c.recipe_id
        WHERE c.status='pending' AND COALESCE(f.status,'') != 'zutylizowana'
        """
    )
    paints = rows_dict(cur.fetchall())
    if not paints:
        return []
    ids = [int(p["id"]) for p in paints]
    marks = ",".join("?" for _ in ids)
    cur.execute(
        f"SELECT * FROM recipe_warehouse_candidates WHERE farba_id IN ({marks}) "
        "ORDER BY farba_id, name_score DESC, id",
        tuple(ids),
    )
    cands: dict[int, list[dict[str, Any]]] = {}
    for row in rows_dict(cur.fetchall()):
        row["reasons"] = json.loads(row.get("reasons_json") or "[]")
        row["score"] = int(row.get("name_score") or 0)
        cands.setdefault(int(row["farba_id"]), []).append(row)
    for paint in paints:
        paint["suggestions"] = cands.get(int(paint["id"]), [])[:5]
    paints.sort(key=_shelf_key)
    return paints


def bulk_decide(cur, *, pairs: list[tuple[int, int]], action: str, actor: str) -> dict[str, Any]:
    """Zbiorcza akcja na zaznaczonych parach w jednej transakcji (commit robi wywołujący).

    action: 'approve' (zatwierdź pary), 'reject' (brak receptury dla pozycji),
    'physical' (oznacz do weryfikacji fizycznej). Błędne pary są pomijane
    z powodem, reszta zapisuje się normalnie.
    """
    ensure_recipe_tables(cur)
    if action not in ("approve", "reject", "physical"):
        raise ValueError(f"Nieznana akcja zbiorcza: {action}")
    saved = 0
    artwork_filled = 0
    skipped: list[str] = []
    seen: set[int] = set()
    for farba_id, recipe_id in pairs:
        if farba_id in seen:
            skipped.append(f"pozycja #{farba_id}: zaznaczona więcej niż raz")
            continue
        seen.add(farba_id)
        paint = _farba_row(cur, farba_id)
        if not paint:
            skipped.append(f"pozycja #{farba_id}: nie istnieje w magazynie")
            continue
        if (paint.get("status") or "") == "zutylizowana":
            skipped.append(f"{paint.get('pantone')}: pozycja zutylizowana")
            continue
        if action == "approve" and not recipe_id:
            skipped.append(f"{paint.get('pantone')}: brak wybranej receptury")
            continue
        if recipe_id and not _recipe_exists(cur, recipe_id):
            skipped.append(f"{paint.get('pantone')}: receptura #{recipe_id} nie istnieje")
            continue
        if action == "physical":
            mark_physical(cur, farba_id=farba_id, recipe_id=recipe_id or None, actor=actor)
            saved += 1
            continue
        # Ręczna decyzja z wcześniejszego rozstrzygnięcia jest nietykalna.
        cur.execute(
            "SELECT recipe_id, link_origin FROM recipe_warehouse_links "
            "WHERE farba_id=? AND status IN ('active','needs_reverification')",
            (farba_id,),
        )
        link = cur.fetchone()
        if link and (row_get(link, "link_origin") or "") in ("manual", "alias", "suggestion"):
            if action == "approve" and int(row_get(link, "recipe_id")) == recipe_id:
                skipped.append(f"{paint.get('pantone')}: już powiązana ręcznie z tą recepturą")
            else:
                skipped.append(f"{paint.get('pantone')}: ma już ręczną decyzję, pominięta")
            continue
        result = decide(cur, farba_id=farba_id, recipe_id=recipe_id if action == "approve" else None, actor=actor)
        if result.get("artwork_filled"):
            artwork_filled += 1
        saved += 1
    return {"saved": saved, "skipped": len(skipped), "reasons": skipped, "artwork_filled": artwork_filled}


def search_recipes(cur, *, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Mini-wyszukiwarka receptur z dyspensera do ręcznego przypisania.

    Szuka po nazwie, opisie, kodzie koloru i artworku; wszystkie słowa frazy
    muszą wystąpić. Wyniki: najpierw dokładny artwork/kolor, potem trafienia
    w nazwie, na końcu ostatnio dozowane. Limit twardo ograniczony.
    """
    ensure_recipe_tables(cur)
    q = normalize_name(query)
    if not q:
        return []
    limit = max(1, min(int(limit or 20), 50))
    tokens = q.split()
    cur.execute(
        "SELECT id, source_name, description, color_code, status, source_summary, "
        "last_dispensed_at FROM recipes"
    )
    rows = rows_dict(cur.fetchall())
    cur.execute("SELECT recipe_id, value FROM recipe_identifiers WHERE kind='artwork_token'")
    arts: dict[int, list[str]] = {}
    for row in cur.fetchall():
        value = str(row_get(row, "value") or "").strip()
        if value:
            arts.setdefault(int(row_get(row, "recipe_id")), []).append(value)

    scored: list[tuple[int, str, str, dict[str, Any]]] = []
    for row in rows:
        rid = int(row["id"])
        artworks = sorted(set(arts.get(rid, [])) | set(artwork_tokens(row.get("source_name"), row.get("description"))))
        name_n = normalize_name(row.get("source_name"))
        desc_n = normalize_name(row.get("description"))
        code = (row.get("color_code") or color_code(row.get("source_name"))).casefold()
        haystack = " ".join([name_n, desc_n, code, " ".join(artworks)])
        if not all(tok in haystack for tok in tokens):
            continue
        score = 0
        if q in artworks:
            score += 100
        if q == code:
            score += 80
        if name_n.startswith(q):
            score += 60
        elif q in name_n:
            score += 40
        if q in desc_n:
            score += 20
        score += sum(5 for tok in tokens if tok in name_n)
        scored.append((score, str(row.get("last_dispensed_at") or ""), name_n, {
            "id": rid,
            "name": row.get("source_name") or "",
            "description": row.get("description") or "",
            "color_code": code.upper(),
            "artworks": artworks,
            "last_dispensed_at": row.get("last_dispensed_at") or "",
            "source_summary": row.get("source_summary") or "",
            "status": row.get("status") or "",
        }))
    # Przy równej punktacji ostatnio dozowane wyżej (sortowanie stabilne).
    scored.sort(key=lambda x: x[2])
    scored.sort(key=lambda x: x[1], reverse=True)
    scored.sort(key=lambda x: -x[0])
    return [item for _, _, _, item in scored[:limit]]
