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
from services.recipes.links import approve_link, unlink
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

    stats = {"auto": 0, "uncertain": 0, "unlinked": 0, "manual": 0, "rejected": 0, "candidates": 0}
    cand_rows: list[tuple] = []
    link_rows: list[tuple] = []
    now = local_datetime_str()

    for paint in paints:
        fid = int(paint["id"])
        key = warehouse_key(paint.get("pantone"), paint.get("artwork"))
        alias = aliases.get(key)
        if fid in manual_farby:
            stats["manual"] += 1
            continue
        if alias and alias.get("decision") == "rejected":
            stats["rejected"] += 1
            stats["unlinked"] += 1
            continue
        if alias and alias.get("recipe_id"):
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
            link_rows.append(_link_row(paint, best.id, "auto", "; ".join(best_reasons), now))
            stats["auto"] += 1
        elif not wh_art and best_art != "conflict" and color_ok and best_score >= 70 and margin >= 10:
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
    """Liczniki do UI: auto pewne, niepewne z sugestiami, niepowiązane, ręczne."""
    ensure_recipe_tables(cur)
    cur.execute("SELECT COUNT(*) AS n FROM farby WHERE COALESCE(status,'') != 'zutylizowana'")
    active = int(row_get(cur.fetchone(), "n") or 0)
    cur.execute(
        "SELECT link_origin, COUNT(*) AS n FROM recipe_warehouse_links l "
        "JOIN farby f ON f.id = l.farba_id "
        "WHERE l.status IN ('active','needs_reverification') AND COALESCE(f.status,'') != 'zutylizowana' "
        "GROUP BY link_origin"
    )
    by_origin = {row_get(r, "link_origin"): int(row_get(r, "n")) for r in cur.fetchall()}
    cur.execute(
        "SELECT COUNT(DISTINCT f.id) AS n FROM farby f "
        "JOIN recipe_warehouse_candidates c ON c.farba_id = f.id "
        "WHERE COALESCE(f.status,'') != 'zutylizowana' AND f.id NOT IN ("
        "  SELECT farba_id FROM recipe_warehouse_links WHERE status IN ('active','needs_reverification') AND farba_id IS NOT NULL)"
    )
    uncertain_no_link = int(row_get(cur.fetchone(), "n") or 0)
    auto = by_origin.get("auto", 0)
    uncertain = by_origin.get("auto_no_artwork", 0) + uncertain_no_link
    manual = sum(v for k, v in by_origin.items() if k not in ("auto", "auto_no_artwork"))
    linked = auto + by_origin.get("auto_no_artwork", 0) + manual
    return {
        "active": active,
        "auto": auto,
        "uncertain": uncertain,
        "manual": manual,
        "unlinked": max(active - linked - uncertain_no_link, 0),
    }


def uncertain_queue(cur, *, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
    """Niepowiązane i niepewne aktywne pozycje wraz z sugestiami (najlepsze kandydatury)."""
    ensure_recipe_tables(cur)
    cur.execute(
        """
        SELECT f.* FROM farby f
        WHERE COALESCE(f.status,'') != 'zutylizowana'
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
    for paint in paints:
        paint["suggestions"] = cands.get(int(paint["id"]), [])[:5]
        paint["current_link"] = links.get(int(paint["id"]))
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
    key = warehouse_key(paint.get("pantone"), paint.get("artwork"))
    now = local_datetime_str()
    cur.execute("SELECT id FROM recipe_aliases WHERE warehouse_key=?", (key,))
    existing = cur.fetchone()
    if recipe_id:
        result = approve_link(cur, recipe_id=recipe_id, farba_id=farba_id, actor=actor, origin="manual", reason="decyzja z kolejki niepewnych")
        decision = "linked"
    else:
        try:
            unlink(cur, farba_id=farba_id, actor=actor, reason="brak receptury — decyzja z kolejki")
        except ValueError:
            pass
        result = {"farba_id": farba_id, "recipe_id": None}
        decision = "rejected"
    if existing:
        cur.execute(
            "UPDATE recipe_aliases SET recipe_id=?, decision=?, actor=?, updated_at=? WHERE warehouse_key=?",
            (recipe_id, decision, actor, now, key),
        )
    else:
        cur.execute(
            "INSERT INTO recipe_aliases (warehouse_key, warehouse_name, warehouse_artwork, recipe_id, decision, actor, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (key, paint.get("pantone"), paint.get("artwork") or "", recipe_id, decision, actor, now, now),
        )
    return result
