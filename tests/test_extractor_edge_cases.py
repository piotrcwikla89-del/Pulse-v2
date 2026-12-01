from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import fitz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pdf_extractor_core.extraction.document_source import _overlaps_non_numeric_word
from pdf_extractor_core.extraction.profiles.flexo_spec import (
    _coverage_right_of,
    _ocr_color_coverage_separations,
)
from pdf_extractor_core.extraction.word_box import WordBox


def _w(text: str, x0: float, y0: float = 10, *, width: float = 40) -> WordBox:
    return WordBox(text, x0, y0, x0 + width, y0 + 8, 0)


def test_badge_glyph_overlapping_text_marker_is_not_a_station_number():
    rect = fitz.Rect(40, 10, 48, 18)
    assert _overlaps_non_numeric_word(rect, (_w("F", 39),))
    assert not _overlaps_non_numeric_word(rect, (_w("5", 39),))


def test_ocr_coverage_prefers_valid_percentage_after_malformed_screen_token():
    line = [
        _w("Cyan", 0),
        _w("133.0/7.513.72%", 50),
        _w("3.72%", 80),
    ]

    coverage, raw_coverage, _words = _coverage_right_of(line, line[0])

    assert coverage == Decimal("3.72")
    assert raw_coverage == "3.72%"


def test_ocr_coverage_rejects_out_of_range_percentages():
    line = [_w("Cyan", 0), _w("513.72%", 50)]

    coverage, raw_coverage, _words = _coverage_right_of(line, line[0])

    assert coverage is None
    assert raw_coverage is None


def test_ocr_pairs_color_with_coverage_on_nearby_text_baseline():
    words = (
        _w("Datamatrix", 100, 7),
        _w("Magenta", 369, 10),
        _w("133.0", 420, 12, width=15),
        _w("167.51", 435, 12, width=18),
        _w("1.40%", 454, 12, width=15),
    )

    rows = _ocr_color_coverage_separations(words)

    assert [(row.color_name, row.coverage) for row in rows] == [("Magenta", Decimal("1.40"))]
