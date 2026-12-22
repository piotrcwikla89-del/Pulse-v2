"""Parsery plików receptur i logów dozowania. Typ z struktury, nie z nazwy pliku."""

from __future__ import annotations

import csv
import hashlib
import io
from dataclasses import dataclass, field
from typing import Any

from services.recipes.identity import composition_hash, exact_name, fingerprint


COMPOSITION_TYPES = {"recipe_catalog", "recipe_mod"}
HISTORY_TYPES = {"dispense_components", "mix_complete"}
IGNORED_TYPES = {"dispense_refill", "dispense_adjust"}
REQUIRED_TYPES = {"dispense_components", "mix_complete"}


@dataclass
class ParsedFile:
    filename: str
    detected_type: str
    sha256: str
    byte_size: int
    encoding: str
    records: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ignored: bool = False

    @property
    def records_read(self) -> int:
        return len(self.records)


@dataclass
class CompositionGroup:
    source_name: str
    description: str
    source_kind: str
    source_file: str
    source_order: int
    components: list[dict[str, Any]]
    percent_sum: float
    composition_hash: str
    completeness: str


def decode_bytes(raw: bytes) -> tuple[str, str]:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as exc:
        raise ValueError("Nieprawidłowe kodowanie — oczekiwano UTF-8") from exc


def parse_csv_line(line: str) -> list[str]:
    return next(csv.reader([line]))


def _code_score(value: str) -> int:
    text = value.strip()
    if not text:
        return -5
    score = 0
    if any(ch.isdigit() for ch in text):
        score += 2
    if "-" in text:
        score += 1
    if " " in text and not any(ch.isdigit() for ch in text):
        score -= 2
    return score


def split_component_fields(field_a: str, field_b: str) -> tuple[str, str, bool]:
    a = field_a.strip()
    b = field_b.strip()
    swapped = _code_score(b) > _code_score(a)
    if swapped:
        return b, a, True
    return a, b, False


def detect_type(rows: list[list[str]]) -> str:
    if not rows:
        return "unknown"
    widths = {len(r) for r in rows}
    if widths == {7}:
        last_values = {r[6] for r in rows[:20]}
        if any("." in v for v in last_values):
            return "recipe_catalog"
        return "recipe_mod"
    if widths == {15}:
        kinds = {r[0] for r in rows}
        if kinds == {"10"}:
            return "dispense_components"
        if kinds == {"40"}:
            return "mix_complete"
        if kinds == {"11"}:
            return "dispense_refill"
        if kinds == {"12"}:
            return "dispense_adjust"
    return "unknown"


def parse_file(filename: str, raw: bytes) -> ParsedFile:
    sha = hashlib.sha256(raw).hexdigest()
    parsed = ParsedFile(
        filename=filename,
        detected_type="unknown",
        sha256=sha,
        byte_size=len(raw),
        encoding="",
    )
    try:
        text, encoding = decode_bytes(raw)
    except ValueError as exc:
        parsed.errors.append(str(exc))
        return parsed
    parsed.encoding = encoding
    rows: list[list[str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rec = parse_csv_line(line)
        except Exception:
            parsed.errors.append(f"{filename}:{line_no}: uszkodzony rekord CSV")
            continue
        rec = [exact_name(x) for x in rec]
        rows.append(rec)
        parsed.records.append({"line_no": line_no, "fields": rec, "raw": line})
    parsed.detected_type = detect_type(rows)
    if parsed.detected_type == "unknown":
        parsed.errors.append(f"{filename}: nierozpoznana struktura pliku")
        return parsed
    if parsed.detected_type in IGNORED_TYPES:
        parsed.ignored = True
        parsed.warnings.append(
            f"{filename}: plik {parsed.detected_type} rozpoznany, pominięty w tej fazie importu"
        )
        return parsed
    expected = 7 if parsed.detected_type in COMPOSITION_TYPES else 15
    for item in parsed.records:
        if len(item["fields"]) != expected:
            parsed.errors.append(
                f"{filename}:{item['line_no']}: oczekiwano {expected} pól, jest {len(item['fields'])}"
            )
    if parsed.detected_type in COMPOSITION_TYPES:
        _validate_composition(parsed)
    elif parsed.detected_type == "dispense_components":
        _validate_type10(parsed)
    elif parsed.detected_type == "mix_complete":
        _validate_type40(parsed)
    return parsed


def _validate_composition(parsed: ParsedFile) -> None:
    current_name = None
    expected_seq = 1
    for item in parsed.records:
        fields = item["fields"]
        if len(fields) != 7:
            continue
        try:
            seq = int(fields[0])
        except ValueError:
            parsed.errors.append(f"{parsed.filename}:{item['line_no']}: nieprawidłowa kolejność składnika")
            continue
        name = exact_name(fields[1])
        if seq == 1:
            current_name = name
            expected_seq = 1
        elif current_name is None:
            parsed.errors.append(f"{parsed.filename}:{item['line_no']}: składnik bez początku receptury")
        elif name != current_name:
            parsed.warnings.append(
                f"{parsed.filename}:{item['line_no']}: nazwa składnika różni się od nagłówka receptury"
            )
        if seq != expected_seq:
            parsed.warnings.append(
                f"{parsed.filename}:{item['line_no']}: oczekiwana kolejność {expected_seq}, jest {seq}"
            )
        expected_seq = seq + 1
        try:
            float(fields[5])
        except ValueError:
            parsed.errors.append(f"{parsed.filename}:{item['line_no']}: nieprawidłowy udział procentowy")


def _validate_type10(parsed: ParsedFile) -> None:
    for item in parsed.records:
        fields = item["fields"]
        if len(fields) != 15:
            continue
        if not fields[7]:
            parsed.errors.append(f"{parsed.filename}:{item['line_no']}: brak identyfikatora partii")
        if not fields[1].isdigit() or len(fields[1]) != 8:
            parsed.errors.append(f"{parsed.filename}:{item['line_no']}: nieprawidłowa data")
        for idx, label in ((11, "ilość docelowa"), (12, "ilość rzeczywista")):
            try:
                float(fields[idx] or 0)
            except ValueError:
                parsed.errors.append(f"{parsed.filename}:{item['line_no']}: nieprawidłowa {label}")


def _validate_type40(parsed: ParsedFile) -> None:
    for item in parsed.records:
        fields = item["fields"]
        if len(fields) != 15:
            continue
        if not fields[1].isdigit() or len(fields[1]) != 8:
            parsed.errors.append(f"{parsed.filename}:{item['line_no']}: nieprawidłowa data")


def group_compositions(parsed: ParsedFile) -> list[CompositionGroup]:
    groups: list[CompositionGroup] = []
    current: CompositionGroup | None = None
    order = 0
    source_kind = "catalog" if parsed.detected_type == "recipe_catalog" else "mod"
    for item in parsed.records:
        fields = item["fields"]
        if len(fields) != 7:
            continue
        seq = int(fields[0]) if fields[0].isdigit() else 0
        if seq == 1 or current is None:
            if current is not None:
                groups.append(_finalize_group(current))
            order += 1
            current = CompositionGroup(
                source_name=exact_name(fields[1]),
                description=exact_name(fields[2]),
                source_kind=source_kind,
                source_file=parsed.filename,
                source_order=order,
                components=[],
                percent_sum=0.0,
                composition_hash="",
                completeness="complete",
            )
        code, desc, swapped = split_component_fields(fields[3], fields[4])
        try:
            percent = float(fields[5])
        except ValueError:
            percent = 0.0
        current.components.append(
            {
                "seq": seq,
                "code": code,
                "description": desc,
                "percent": percent,
                "raw_field_a": fields[3],
                "raw_field_b": fields[4],
                "swapped": swapped,
                "line_no": item["line_no"],
            }
        )
    if current is not None:
        groups.append(_finalize_group(current))
    return groups


def _finalize_group(group: CompositionGroup) -> CompositionGroup:
    group.percent_sum = round(sum(c["percent"] for c in group.components), 4)
    group.composition_hash = composition_hash((c["code"], c["percent"]) for c in group.components)
    if not group.components or abs(group.percent_sum - 100) > 0.05 or any(not c["code"] for c in group.components):
        group.completeness = "incomplete"
    else:
        group.completeness = "complete"
    return group


def stamp_history_fingerprints(parsed: ParsedFile) -> None:
    seen: dict[str, int] = {}
    for item in parsed.records:
        fields = item["fields"]
        base = fingerprint(parsed.detected_type, *fields)
        occ = seen.get(base, 0)
        seen[base] = occ + 1
        item["fingerprint"] = fingerprint(base, occ)


def parse_upload_set(files: list[tuple[str, bytes]]) -> dict[str, Any]:
    parsed_files = [parse_file(name, raw) for name, raw in files]
    for pf in parsed_files:
        if pf.detected_type in HISTORY_TYPES:
            stamp_history_fingerprints(pf)
    types = [pf.detected_type for pf in parsed_files if not pf.errors or pf.detected_type != "unknown"]
    present = set(types)
    missing = []
    if not (present & COMPOSITION_TYPES):
        missing.append("plik składów receptur (katalog albo MOD)")
    if "dispense_components" not in present:
        missing.append("type10 / dozowanie składników")
    if "mix_complete" not in present:
        missing.append("type40 / zakończenie mieszania")
    errors = [e for pf in parsed_files for e in pf.errors]
    warnings = [w for pf in parsed_files for w in pf.warnings]
    if missing:
        warnings.append("Brakujące pliki: " + ", ".join(missing))
    duplicates = {}
    for pf in parsed_files:
        duplicates.setdefault(pf.detected_type, []).append(pf.filename)
    for detected, names in duplicates.items():
        if detected != "unknown" and len(names) > 1:
            warnings.append(f"Więcej niż jeden plik typu {detected}: {', '.join(names)}")
    return {
        "files": parsed_files,
        "missing": missing,
        "errors": errors,
        "warnings": warnings,
        "complete": not missing and not errors,
        "records_read": sum(pf.records_read for pf in parsed_files),
    }
