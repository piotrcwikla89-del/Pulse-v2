from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pdf_extractor_core.extraction.pipeline import _ocr_page_candidates


def test_ocr_candidates_prioritize_likely_pages_and_scan_more_than_five():
    assert _ocr_page_candidates([8], 12) == [0, 1, 8, 2, 3, 4, 5, 6]


def test_ocr_candidates_ignore_invalid_and_duplicate_pages():
    assert _ocr_page_candidates([2, 2, -1, 20], 4) == [0, 1, 2, 3]
