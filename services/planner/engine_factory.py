"""Konfiguracja silnika ekstrakcji jak w PDF Color Extractor (TEXT + OCR)."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pdf_extractor_core.models.config import EngineConfig, ProcessOptions
from pdf_extractor_core.services.engine import ExtractorEngine


def _discover_tesseract() -> str | None:
    env = (os.environ.get("TESSERACT_CMD") or "").strip()
    if env and Path(env).is_file():
        return env
    from pdf_extractor_core.ocr.tesseract_engine import resolve_tesseract

    return resolve_tesseract(EngineConfig())


@lru_cache(maxsize=1)
def build_engine() -> ExtractorEngine:
    tesseract = _discover_tesseract()
    tessdata = None
    if tesseract:
        sibling = Path(tesseract).parent / "tessdata"
        if sibling.is_dir():
            tessdata = str(sibling)
    config = EngineConfig(
        tesseract_cmd=tesseract,
        tessdata_dir=tessdata,
        ocr_languages="eng+pol",
        ocr_dpi=300,
        # Skanowane legendy Flexmar mają niski confidence — nie kasuj trafionych farb.
        ocr_confidence_threshold=35,
    )
    return ExtractorEngine(config=config)


def ocr_available() -> bool:
    """OCR tylko gdy jest tesseract i OpenCV; bez nich ekstraktor działa na tekście/wnętrzu PDF."""
    env = (os.environ.get("PULSE_OCR_ENABLED") or "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return _discover_tesseract() is not None
    # Domyślnie: na Renderze OCR wyłączony (limit CPU/RAM startera), lokalnie włączony gdy dostępny.
    from services.runtime_env import is_render

    if is_render():
        return False
    if _discover_tesseract() is None:
        return False
    try:
        import cv2  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def default_process_options(*, force: bool = False) -> ProcessOptions:
    return ProcessOptions(force=force, ocr_enabled=ocr_available())
