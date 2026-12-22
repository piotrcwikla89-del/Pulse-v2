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
