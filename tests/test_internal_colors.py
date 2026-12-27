"""Testy uzgadniania legendy z wnętrzem PDF (separacje malowane).

Dane syntetyczne: żaden test nie używa artworków klienta.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pdf_extractor_core.extraction import internal_colors as ic
from pdf_extractor_core.models.enums import ExtractionMethod, ValidationStatus
from pdf_extractor_core.models.extraction import ExtractionResult
from pdf_extractor_core.models.separation import SeparationDraft
from pdf_extractor_core.version import CORE_VERSION, RESULT_CONTRACT_VERSION


def test_normalize_variants_match():
    assert ic._keys_match("PANTONE 288 C", "P288")
    assert ic._keys_match("PANTONE Reflex Blue C", "PReflexBlue")
    assert ic._keys_match("ReflexBlue", "PReflex Blue")
    assert ic._keys_match("PG 0874", "PG0874")
    assert ic._keys_match("P438C", "P438")
    assert ic._keys_match("Printed White 1", "White1")
    assert ic._keys_match("varnish_gloss", "Gloss Varnish")
    assert ic._keys_match("lakier", "Varnish")
    assert ic._keys_match("PANTONE Cool Gray 6 C", "PCool Gray 6")
    assert ic._keys_match("PReﬂex Blue_raster", "PReflex Blue_raster")


def test_normalize_batch238_aliases():
    # Aliasy wykryte w pełnym wsadzie 238 artworków (2026-12-27).
    assert ic._keys_match("PANTONE Yellow 012 C", "P012")
    assert ic._keys_match("PANTONE Orange 021 C", "P021")
    assert ic._keys_match("PANTONE metalico 10291", "P10291")
    assert ic._keys_match("folia holo", "Holographic Foil")
    assert ic._keys_match("White F Solid", "White Flexo Solid")
    assert ic._keys_match("White F Screen", "White Flexo Screen")
    assert ic._keys_match("Biel", "White")
    assert ic._keys_match("biel3", "White3")
    # Cool Gray / Reflex Blue to nazwy słowne, nie kod numeryczny.
    assert not ic._keys_match("PANTONE Cool Gray 6 C", "P6")


def test_classify_batch238_technical_and_polish():
    for name in ("Dimensions", "tabelka", "ciecie", "Substrate_Do Not Print",
                 "Silver Substrate", "non-varnished-area"):
        assert ic.classify_colorant(name) == "technical", name
    assert ic.classify_colorant("Biel") == "white"
    assert ic.classify_colorant("biel3") == "white"
    assert ic.classify_colorant("folia holo") == "foil"
    assert ic.classify_colorant("Lakier") == "varnish"
    # Soczewka i UVEyemark bywają prawdziwymi stacjami w legendzie.
    assert ic.classify_colorant("Soczewka") == "print"
    assert ic.classify_colorant("UVEyemark") == "print"


def test_normalize_keeps_solid_raster_and_tone_line_distinct():
    assert not ic._keys_match("PReflex Blue_solid", "PReflex Blue_raster")
    assert not ic._keys_match("P281 TONE", "P281 LINE")
    assert not ic._keys_match("White1", "White2")


def test_classify_technical_and_finish():
    assert ic.classify_colorant("TechInk-Black") == "technical"
    assert ic.classify_colorant("cut") == "technical"
    assert ic.classify_colorant("siatka") == "technical"
    assert ic.classify_colorant("All") == "technical"
    assert ic.classify_colorant("-          ") == "technical"
    assert ic.classify_colorant("Unmapped 1") == "technical"
    assert ic.classify_colorant("Matt varnish") == "varnish"
    assert ic.classify_colorant("Cold Foil") == "foil"
    assert ic.classify_colorant("Primer") == "primer"
    assert ic.classify_colorant("White1") == "white"
    assert ic.classify_colorant("cyan") == "process"
    assert ic.classify_colorant("P288") == "print"


def _color(name, pages):
    c = ic.InternalColor(name=name)
    c.pages = set(pages)
    c.paints = 10
    return c


def test_process_template_noise_needs_legend_or_separation_page():
    cyan = _color("Cyan", [0, 1, 2])  # tylko kompozyt = szum szablonu
    assert not ic._is_print_color(cyan, [])
    assert ic._is_print_color(cyan, ["Cyan"])
    cyan_sep = _color("Cyan", [0, 1, 2, 4])  # własna strona separacji
    assert ic._is_print_color(cyan_sep, [])
    # Małe litery Esko to prawdziwy proces.
    assert ic._is_print_color(_color("cyan", [0, 1]), [])
    # Czarny tylko na stronach separacji = podgląd separacji, nie farba.
    assert not ic._is_print_color(_color("Black", [3, 4, 5]), ["Black"])
    # Czerwony szablonu Flexmar.
    assert not ic._is_print_color(_color("PANTONE 186 C", [0, 1, 2]), [])
    assert ic._is_print_color(_color("PANTONE 186 C", [0, 1, 2]), ["P186"])


def _result(rows):
    return ExtractionResult(
        contract_version=RESULT_CONTRACT_VERSION,
        core_version=CORE_VERSION,
        source_filename="1234567.pdf",
        source_path="1234567.pdf",
        file_hash="",
        file_size=1,
        page_count=10,
        page_index=0,
        extraction_method=ExtractionMethod.TEXT,
        profile_id="test",
        order_number="1234567",
        order_number_raw="1234567",
        filename_order_hint="1234567",
        document_revision=None,
        job_name="JOB",
        production_date=None,
        production_date_raw=None,
        separations=tuple(rows),
        status=ValidationStatus.SUCCESS,
        issues=(),
        error=None,
    )


def _row(no, station, name, coverage=None):
    return SeparationDraft(
        line_no=no,
        separation_number=station,
        color_name=name,
        coverage=Decimal(coverage) if coverage else None,
        raw_coverage=f"{coverage}%" if coverage else None,
        extraction_method=ExtractionMethod.TEXT,
        validation_status=ValidationStatus.SUCCESS,
    )


def test_reconcile_adds_missing_and_removes_false(monkeypatch, tmp_path):
    internal = [
        _color("cyan", [0, 1]),
        _color("PReflex Blue_raster", [0, 1]),
        _color("PReflex Blue_solid", [0, 1]),
        _color("Matt varnish", [1]),
        _color("TechInk-Black", [0, 1, 2]),
        _color("Cyan", [0, 1, 2]),  # szum szablonu obok prawdziwego cyan
    ]
    monkeypatch.setattr(ic, "scan_internal_colors", lambda path: internal)
    words = [
        ic._Word("cyan", 451, 646, 480, 656),
        ic._Word("3.16%", 451, 656, 475, 666),
        ic._Word("PReflex", 451, 695, 482, 705),
        ic._Word("Blue_raster", 482, 695, 530, 705),
        ic._Word("8.10%", 451, 705, 475, 715),
        ic._Word("PReflex", 451, 744, 482, 754),
        ic._Word("Blue_solid", 482, 744, 530, 754),
        ic._Word("4.53%", 451, 754, 475, 764),
        ic._Word("Matt", 451, 795, 471, 805),
        ic._Word("varnish", 471, 795, 505, 805),
        ic._Word("71.12%", 451, 805, 480, 815),
    ]
    monkeypatch.setattr(ic, "_legend_words", lambda path, i: (words, 595.0, 842.0))
    result = _result([
        _row(1, "1", "Cyan", "3.16"),
        _row(2, None, "EAN", "85"),
        _row(3, "10", "Matt Varnish", "71.12"),
    ])
    out = ic.reconcile_result(result, tmp_path / "x.pdf")
    names = [r.color_name for r in out.separations]
    assert names == ["Cyan", "PReflex Blue_raster", "PReflex Blue_solid", "Matt Varnish"]
    stations = [r.separation_number for r in out.separations]
    assert stations == ["1", "4", "7", "10"]
    coverages = [str(r.coverage) for r in out.separations]
    assert coverages == ["3.16", "8.10", "4.53", "71.12"]
    # Rozbieżność legenda/wnętrze zawsze wymaga weryfikacji.
    assert out.status is ValidationStatus.REVIEW
    codes = {i.code for i in out.issues}
    assert "COLOR_NOT_IN_PDF" in codes
    assert "COLOR_MISSING_IN_LEGEND" in codes


def test_reconcile_no_internal_colors_keeps_result(monkeypatch, tmp_path):
    monkeypatch.setattr(ic, "scan_internal_colors", lambda path: [_color("TechInk-Red", [0])])
    result = _result([_row(1, "1", "Cyan", "3.16")])
    out = ic.reconcile_result(result, tmp_path / "x.pdf")
    assert out is result


def test_scan_synthetic_pdf_with_separation(tmp_path):
    """Syntetyczny PDF z przestrzenią Separation malowaną w content streamie."""
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # Obiekt przestrzeni kolorów Separation /P288 oraz /TechInk-Black.
    cs_spot = doc.get_new_xref()
    doc.update_object(
        cs_spot,
        "[ /Separation /P288 /DeviceCMYK << /FunctionType 2 /Domain [0 1] "
        "/C0 [0 0 0 0] /C1 [1 0.5 0 0.2] /N 1 >> ]",
    )
    cs_tech = doc.get_new_xref()
    doc.update_object(
        cs_tech,
        "[ /Separation /TechInk-Black /DeviceCMYK << /FunctionType 2 "
        "/Domain [0 1] /C0 [0 0 0 0] /C1 [0 0 0 1] /N 1 >> ]",
    )
    doc.xref_set_key(
        page.xref,
        "Resources",
        f"<< /ColorSpace << /CS1 {cs_spot} 0 R /CS2 {cs_tech} 0 R >> >>",
    )
    content = (
        b"q /CS1 cs 1 scn 100 100 200 200 re f Q\n"
        b"q /CS2 cs 1 scn 100 400 200 50 re f Q\n"
        b"q 0 0 0 1 k 100 500 200 50 re f Q\n"
    )
    stream_xref = doc.get_new_xref()
    doc.update_object(stream_xref, "<<>>")
    doc.update_stream(stream_xref, content)
    doc.xref_set_key(page.xref, "Contents", f"{stream_xref} 0 R")
    path = tmp_path / "synthetic.pdf"
    doc.save(path)
    doc.close()

    colors = {c.name: c for c in ic.scan_internal_colors(path)}
    assert "P288" in colors and colors["P288"].pages == {0}
    assert colors["P288"].classification == "print"
    assert colors["TechInk-Black"].classification == "technical"
    assert "Black" in colors  # operator k (DeviceCMYK)
