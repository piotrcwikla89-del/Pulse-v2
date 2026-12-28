"""Tożsamość receptury: dokładna nazwa źródłowa, bez normalizacji."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Iterable

ARTWORK_TOKEN_RE = re.compile(r"(?<!\d)(\d{6,8})(?!\d)")
SAP_RE = re.compile(r"SAP\s*([0-9/]+)", re.IGNORECASE)


def exact_name(value: str | None) -> str:
    """Klucz rejestru. Nie usuwa spacji, wielkości liter ani znaków."""
    return "" if value is None else str(value)


def whitespace_fold(value: str | None) -> str:
    """Wyłącznie do ostrzeżeń o możliwych duplikatach. Nie jest kluczem."""
    return " ".join(exact_name(value).split())


def artwork_tokens(*parts: str | None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for part in parts:
        for token in ARTWORK_TOKEN_RE.findall(exact_name(part)):
            if token not in seen:
                seen.add(token)
                found.append(token)
    return found


def sap_tokens(*parts: str | None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for part in parts:
        for token in SAP_RE.findall(exact_name(part)):
            if token not in seen:
                seen.add(token)
                found.append(token)
    return found


def warehouse_artwork_tokens(artwork: str | None) -> list[str]:
    raw = exact_name(artwork).strip()
    if not raw:
        return []
    tokens = artwork_tokens(raw)
    if raw not in tokens:
        tokens = [raw, *tokens]
    return tokens


def composition_hash(components: Iterable[tuple[str, float]]) -> str:
    grouped: dict[str, float] = {}
    for code, percent in components:
        grouped[code] = grouped.get(code, 0.0) + float(percent)
    payload = [[code, round(grouped[code], 4)] for code in sorted(grouped)]
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def fingerprint(*parts: object) -> str:
    blob = json.dumps(parts, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def normalize_name(value: str | None) -> str:
    """Klucz tożsamości v2: trim, jedna spacja, casefold. Spacje/wielkość liter nie dzielą receptur."""
    return " ".join(exact_name(value).split()).casefold()


_PANTONE_RE = re.compile(r"^pantone\s*(\d{3,5})\s*c?$", re.IGNORECASE)
_COLOR_TOKEN_RE = re.compile(r"^[A-Za-z]{1,4}\d[\w./-]*$|^[A-Za-z][\w./-]*-\d+$")


def color_code(name: str | None) -> str:
    """Kod koloru = pierwszy token nazwy (P8143, BLACK-1, CG11, APLA...), znormalizowany."""
    tokens = normalize_name(name).split()
    if not tokens:
        return ""
    if tokens[0] == "pantone" and len(tokens) > 1:
        return "p" + tokens[1].rstrip("c")
    m = _PANTONE_RE.match(" ".join(tokens[:2]))
    if m:
        return "p" + m.group(1)
    return tokens[0].strip(".,;")


VARIANT_ALIASES = {
    "line/tone": "l/t", "l/t": "l/t", "line": "line", "tone": "tone",
    "raster/solid": "r/s", "r/s": "r/s", "raster": "raster", "solid": "solid",
    "txt": "txt", "tx": "txt", "lm": "lm", "v2": "v2", "abl": "abl", "pbl": "pbl",
}


def variant_tokens(name: str | None) -> set[str]:
    out = set()
    for tok in normalize_name(name).replace(",", " ").split():
        if tok in VARIANT_ALIASES:
            out.add(VARIANT_ALIASES[tok])
        m = re.search(r"-(\d)$", tok)
        if m and tok not in ("-",):
            out.add("-" + m.group(1))
    return out


def warehouse_key(pantone: str | None, artwork: str | None) -> str:
    return normalize_name(pantone) + "|" + normalize_name(artwork)
