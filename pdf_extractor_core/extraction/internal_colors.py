"""Niezależne źródło prawdy o separacjach: wnętrze pliku PDF.

Legenda na stronie specyfikacji bywa zamieniona na krzywe, źle sparsowana
albo zawiera fałszywe wiersze (EAN, kod profilu, nazwa produktu). Wnętrze
PDF-a natomiast wprost nazywa coloranty przestrzeni Separation/DeviceN,
które są faktycznie malowane w content streamach (wektor, tekst, obrazy,
cieniowania), wraz ze stronami, na których występują.

Moduł celowo używa wyłącznie PyMuPDF (już jest zależnością projektu):
czyta obiekty przez xref, zasoby stron/formularzy i tokenizuje content
streamy. Nie wymaga pikepdf/qpdf/ghostscripta na Renderze.

Klasyfikacja oddziela farby drukowe od kolorów technicznych szablonu
(TechInk, cut/siatka, All, kreski pustych stacji, Unmapped) oraz od szumu
CMYK szablonu Flexmar/Enfocus: procesowy Cyan/Magenta/Yellow/Black jest
uznawany za prawdziwy tylko, gdy potwierdza go legenda albo własna strona
separacji. Lakier, folia, primer i biel zostają separacjami (zajmują
stacje), ale są oznaczane własną klasą.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pdf_extractor_core.models.enums import ExtractionMethod, ValidationStatus
from pdf_extractor_core.models.extraction import ExtractionResult
from pdf_extractor_core.models.issues import ErrorCode, ValidationIssue
from pdf_extractor_core.models.separation import SeparationDraft
from pdf_extractor_core.validation.validator import validate_extraction

# ---------------------------------------------------------------------------
# Normalizacja nazw
# ---------------------------------------------------------------------------

_LIGATURES = {"ﬂ": "fl", "ﬁ": "fi", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl"}


def _clean(name: str) -> str:
    text = name.strip()
    for lig, rep in _LIGATURES.items():
        text = text.replace(lig, rep)
    return text


def normalize_color_key(name: str) -> str:
    """Klucz porównawczy nazwy farby, odporny na warianty zapisu producentów.

    PANTONE 288 C == P288, PANTONE Reflex Blue C == PReflexBlue,
    PG 0874 == PG0874, P438C == P438, Printed White 1 == White1,
    varnish_gloss == Gloss Varnish, lakier == Varnish.
    Rozróżnia natomiast _solid/_raster oraz tone/line (osobne stacje).
    """
    text = _clean(name).lower()
    text = text.replace("_", " ").replace("-", " ").replace("/", " ")
    tokens = [t for t in re.split(r"\s+", text) if t]
    # usuń sufiksy typu /1 /2 (P232 /1) — to numer wystąpienia, nie farby
    if len(tokens) >= 2 and tokens[-1] in {"1", "2"} and re.fullmatch(r"p\d+", tokens[0]):
        tokens = tokens[:-1]
    joined = "".join(tokens).replace("matte", "matt")
    # PANTONE Yellow 012 C == P012, PANTONE Orange 021 C == P021,
    # PANTONE metalico 10291 == P10291 (nazwa słowna + numer = kod P).
    m = re.fullmatch(r"pantone[a-z]+(\d+)c?", joined)
    if m and not joined.startswith("pantonecool") and not joined.startswith("pantonereflex"):
        joined = "p" + m.group(1)
    joined = re.sub(r"^pantone", "p", joined)
    # Polskie / skrócone aliasy spotykane w legendach Flexmar.
    if joined == "foliaholo":
        joined = "holographicfoil"
    joined = re.sub(r"^whitef(solid|screen)$", r"whiteflexo\1", joined)
    joined = re.sub(r"^biel(\d*)$", r"white\1", joined)
    joined = re.sub(r"^printed", "", joined)
    if joined in {"lakier", "varnisharea"}:
        joined = "varnish"
    joined = re.sub(r"varnisharea$", "varnish", joined)
    # P438C -> P438, P288C -> P288 (ale nie ruszaj nazw słownych)
    joined = re.sub(r"^(p\d+)c$", r"\1", joined)
    joined = re.sub(r"(\d)c$", r"\1", joined) if joined.startswith("p") else joined
    joined = re.sub(r"^(p[a-z]+)c$", r"\1", joined) if joined.startswith("pcool") or joined.startswith("preflex") else joined
    return joined


def color_keys(name: str) -> set[str]:
    """Zbiór kluczy równoważnych dla nazwy (warianty kolejności członów)."""
    key = normalize_color_key(name)
    keys = {key}
    # Parser legendy ucina "White Flexo Solid" do "White Flexo".
    if key == "whiteflexo":
        keys.add("whiteflexosolid")
    if key == "whiteflexosolid":
        keys.add("whiteflexo")
    # ReflexBlue == PReflexBlue
    if key.startswith("reflex"):
        keys.add("p" + key)
    if key.startswith("preflex"):
        keys.add(key[1:])
    # varnishgloss == glossvarnish, varnishmatt == mattvarnish
    for a, b in (("varnishgloss", "glossvarnish"), ("varnishmatt", "mattvarnish"),
                 ("varnishmatte", "mattevarnish")):
        if key == a:
            keys.add(b)
        if key == b:
            keys.add(a)
    # P431tone / P431-1 style duplicates handled by caller via prefix match
    return keys


def _keys_match(a: str, b: str) -> bool:
    return bool(color_keys(a) & color_keys(b))


# ---------------------------------------------------------------------------
# Klasyfikacja colorantów
# ---------------------------------------------------------------------------

_TECHNICAL_EXACT = {
    "all", "none", "cut", "cutter", "cutline", "siatka", "pattern",
    "registration", "dieline", "die", "eyemark", "eye mark",
    # Kolory konstrukcji karty specyfikacji Flexmar (nie stacje):
    # wymiary, tabelka legendy, linia cięcia, symulacja podłoża.
    "dimensions", "tabelka", "ciecie", "cięcie", "substrate",
}
_PROCESS = {"cyan", "magenta", "yellow", "black"}


def classify_colorant(name: str) -> str:
    """Klasa coloranta: print/process/white/varnish/foil/primer/technical."""
    raw = _clean(name)
    low = raw.lower().strip()
    key = normalize_color_key(raw)
    if not low or set(low) <= {"-", " "}:
        return "technical"
    if low.startswith("__") or low.startswith("techink") or "marks" in low:
        return "technical"
    if low.startswith("unmapped") or low.startswith("wymiary"):
        return "technical"
    if "do not print" in low or "non-varnished" in low or "non varnished" in low:
        return "technical"
    if "substrate" in low:
        return "technical"
    if key in _TECHNICAL_EXACT or low in _TECHNICAL_EXACT:
        return "technical"
    if "varnish" in low or "lakier" in low:
        return "varnish"
    if "foil" in low or "folia" in low:
        return "foil"
    if "primer" in low:
        return "primer"
    if "white" in low or key.startswith("white"):
        return "white"
    if key in _PROCESS:
        return "process"
    return "print"


@dataclass
class InternalColor:
    name: str
    pages: set[int] = field(default_factory=set)
    paints: int = 0
    max_tint: float = 0.0
    layers: set[str] = field(default_factory=set)
    kinds: set[str] = field(default_factory=set)

    @property
    def classification(self) -> str:
        return classify_colorant(self.name)

    @property
    def separation_page(self) -> int | None:
        """Pierwsza strona >=3 (0-based), na której kolor ma własną separację."""
        later = [p for p in self.pages if p >= 3]
        return min(later) if later else None

    @property
    def on_composite(self) -> bool:
        return any(p <= 2 for p in self.pages)


# ---------------------------------------------------------------------------
# Parser wnętrza PDF (PyMuPDF xref + tokenizacja content streamów)
# ---------------------------------------------------------------------------

_NAME_RE = re.compile(r"/([^\s<>\[\]{}/%()]+)")
_REF_RE = re.compile(r"/([^\s<>\[\]{}/%()]+)\s+(\d+)\s+\d+\s+R")
# Linie konstrukcji ścieżek i transformacji to >99% content streamów
# artworków; wycinamy je regexem w C przed tokenizacją w Pythonie.
_PATH_LINE_RE = re.compile(
    rb"^[-\d. ]+(?:re|W\*?|n|h|cm|w|J|j|M|i|Tc|Tw|Tz|TL|Tr|Ts)\r?\n"
    rb"|^[-\d. ]+[mlcvy]\r?\n",
    re.MULTILINE,
)
_TOKEN_RE = re.compile(
    rb"<<|>>|\[|\]"
    rb"|/(?:[^\s<>\[\]{}/%()]+)"
    rb"|\((?:\\.|[^\\()])*\)"
    rb"|<[0-9A-Fa-f\s]*>"
    rb"|[+-]?(?:\d+\.\d*|\.\d+|\d+)"
    rb"|[^\s<>\[\]{}/%()]+"
)


def _decode_name(raw: str) -> str:
    def repl(m: re.Match) -> str:
        try:
            return bytes([int(m.group(1), 16)]).decode("latin-1")
        except Exception:
            return m.group(0)

    return re.sub(r"#([0-9A-Fa-f]{2})", repl, raw)


def _subdict(text: str, key: str) -> str:
    """Wytnij treść słownika /Key << ... >> z tekstu obiektu (balansowanie)."""
    m = re.search(r"/" + re.escape(key) + r"\s*<<", text)
    if not m:
        return ""
    start = m.end()
    depth = 1
    i = start
    while i < len(text) - 1 and depth:
        pair = text[i : i + 2]
        if pair == "<<":
            depth += 1
            i += 2
        elif pair == ">>":
            depth -= 1
            i += 2
        else:
            i += 1
    return text[start : i - 2]


def _ref_map(dict_text: str) -> dict[str, int]:
    return {_decode_name(k): int(v) for k, v in _REF_RE.findall(dict_text)}


def _colorspace_names(doc, xref: int, cache: dict[int, list[str]]) -> list[str]:
    if xref in cache:
        return cache[xref]
    names: list[str] = []
    try:
        text = doc.xref_object(xref, compressed=False)
    except Exception:
        text = ""
    m = re.search(r"/Separation\s+/([^\s<>\[\]{}/%()]+)", text)
    if m:
        names = [_decode_name(m.group(1))]
    else:
        m = re.search(r"/DeviceN\s*\[([^\]]*)\]", text)
        if m:
            names = [_decode_name(n) for n in _NAME_RE.findall(m.group(1))]
        elif "/DeviceCMYK" in text:
            names = ["Cyan", "Magenta", "Yellow", "Black"]
        elif "/DeviceRGB" in text:
            names = ["__RGB__"]
        elif "/DeviceGray" in text:
            names = ["__Gray__"]
    cache[xref] = names
    return names


def _inline_colorspace_names(text: str) -> list[str]:
    m = re.search(r"/Separation\s+/([^\s<>\[\]{}/%()]+)", text)
    if m:
        return [_decode_name(m.group(1))]
    m = re.search(r"/DeviceN\s*\[([^\]]*)\]", text)
    if m:
        return [_decode_name(n) for n in _NAME_RE.findall(m.group(1))]
    return []


class _Scanner:
    def __init__(self, doc):
        self.doc = doc
        self.colors: dict[str, InternalColor] = {}
        self._cs_cache: dict[int, list[str]] = {}
        self._form_cache: dict[int, list[tuple[str, float, str, str | None]]] = {}
        self._form_busy: set[int] = set()

    def _record(self, sink, names, tints, kind, layer):
        for i, name in enumerate(names):
            tint = float(tints[i]) if i < len(tints) else 1.0
            if tint <= 0.0005:
                continue
            sink.append((name, tint, kind, layer))

    def _resources(self, obj_text: str, parent: dict | None) -> dict:
        res_text = _subdict(obj_text, "Resources")
        res: dict[str, dict[str, int]] = {}
        for section in ("ColorSpace", "XObject", "Properties", "Shading", "Pattern"):
            res[section] = _ref_map(_subdict(res_text, section))
        # Przestrzenie zdefiniowane inline (patterny): /CS1 [/Separation ...]
        inline: dict[str, list[str]] = {}
        cs_text = _subdict(res_text, "ColorSpace")
        for m in re.finditer(r"/([^\s<>\[\]{}/%()]+)\s*\[([^\]]*)\]", cs_text):
            names = _inline_colorspace_names("[" + m.group(2) + "]")
            if names:
                inline[_decode_name(m.group(1))] = names
        for m in re.finditer(r"/([^\s<>\[\]{}/%()]+)\s*/Device(CMYK|RGB|Gray)", cs_text):
            inline[_decode_name(m.group(1))] = {
                "CMYK": ["Cyan", "Magenta", "Yellow", "Black"],
                "RGB": ["__RGB__"],
                "Gray": ["__Gray__"],
            }[m.group(2)]
        res["_cs_inline"] = inline  # type: ignore[assignment]
        if parent:
            merged = {k: dict(v) for k, v in parent.items()}
            for k, v in res.items():
                merged.setdefault(k, {}).update(v)
            return merged
        return res

    def _ocg_name(self, res: dict, prop: str) -> str:
        xref = res.get("Properties", {}).get(prop)
        if xref:
            try:
                text = self.doc.xref_object(xref, compressed=False)
                m = re.search(r"/Name\s*\(([^)]*)\)", text)
                if m:
                    return m.group(1)
            except Exception:
                pass
        return prop

    def scan_separation_page(self, page_index: int) -> None:
        """Strona separacji: nazwa coloranta z obrazów Separation/zasobów.

        Content streamy stron separacji powtarzają cały artwork w czerni;
        parsowanie ich w całości jest drogie i nie wnosi nazw. Obraz
        Separation natomiast wprost nazywa swoją farbę, co daje też
        kolejność stacji w plikach Enfocus/Flexmar.
        """
        page = self.doc[page_index]
        try:
            obj_text = self.doc.xref_object(page.xref, compressed=False)
        except Exception:
            return
        res = self._resources(obj_text, None)
        sink: list[tuple[str, float, str, str | None]] = []
        for xref in res.get("ColorSpace", {}).values():
            names = _colorspace_names(self.doc, xref, self._cs_cache)
            self._record(sink, names, [1.0] * len(names), "separation-page", None)
        for img in page.get_images(full=True):
            names = self._image_names(img[0], res)
            self._record(sink, names, [1.0] * len(names), "separation-page", None)
        for name, tint, kind, layer in sink:
            color = self.colors.setdefault(name, InternalColor(name=name))
            color.pages.add(page_index)
            color.paints += 1
            color.max_tint = max(color.max_tint, tint)
            color.kinds.add(kind)

    def scan_page(self, page_index: int) -> None:
        page = self.doc[page_index]
        try:
            obj_text = self.doc.xref_object(page.xref, compressed=False)
        except Exception:
            return
        res = self._resources(obj_text, None)
        sink: list[tuple[str, float, str, str | None]] = []
        for xref in page.get_contents():
            try:
                data = self.doc.xref_stream(xref) or b""
            except Exception:
                data = b""
            self._scan_content(data, res, sink, depth=0)
        for name, tint, kind, layer in sink:
            color = self.colors.setdefault(name, InternalColor(name=name))
            color.pages.add(page_index)
            color.paints += 1
            color.max_tint = max(color.max_tint, tint)
            color.kinds.add(kind)
            if layer:
                color.layers.add(layer)

    def _scan_form(self, xref: int, parent_res: dict, sink, depth: int) -> None:
        if xref in self._form_cache:
            sink.extend(self._form_cache[xref])
            return
        if xref in self._form_busy or depth > 8:
            return
        self._form_busy.add(xref)
        try:
            obj_text = self.doc.xref_object(xref, compressed=False)
        except Exception:
            obj_text = ""
        res = self._resources(obj_text, parent_res)
        inner: list[tuple[str, float, str, str | None]] = []
        try:
            data = self.doc.xref_stream(xref) or b""
        except Exception:
            data = b""
        if data:
            self._scan_content(data, res, inner, depth=depth + 1)
        self._form_busy.discard(xref)
        self._form_cache[xref] = inner
        sink.extend(inner)

    def _image_names(self, xref: int, res: dict) -> list[str]:
        try:
            text = self.doc.xref_object(xref, compressed=False)
        except Exception:
            return []
        m = re.search(r"/ColorSpace\s+(\d+)\s+\d+\s+R", text)
        if m:
            return _colorspace_names(self.doc, int(m.group(1)), self._cs_cache)
        m = re.search(r"/ColorSpace\s+/([^\s<>\[\]{}/%()]+)", text)
        if m:
            name = _decode_name(m.group(1))
            cs_xref = res.get("ColorSpace", {}).get(name)
            if cs_xref:
                return _colorspace_names(self.doc, cs_xref, self._cs_cache)
            if name == "DeviceCMYK":
                return ["Cyan", "Magenta", "Yellow", "Black"]
            if name == "DeviceRGB":
                return ["__RGB__"]
            if name == "DeviceGray":
                return ["__Gray__"]
            return [name]
        return _inline_colorspace_names(text)

    def _scan_content(self, data: bytes, res: dict, sink, depth: int) -> None:
        cs_map = {
            name: _colorspace_names(self.doc, xref, self._cs_cache)
            for name, xref in res.get("ColorSpace", {}).items()
        }
        cs_map.update(res.get("_cs_inline", {}))  # type: ignore[arg-type]
        xobjects = res.get("XObject", {})
        shadings = res.get("Shading", {})
        patterns = res.get("Pattern", {})

        fill_names: list[str] = []
        fill_tints: list[float] = []
        stroke_names: list[str] = []
        stroke_tints: list[float] = []
        stack: list[tuple] = []
        layer_stack: list[str | None] = []
        operands: list[object] = []

        def layer() -> str | None:
            return layer_stack[-1] if layer_stack else None

        data = _PATH_LINE_RE.sub(b"", data)
        for match in _TOKEN_RE.finditer(data):
            token = match.group(0)
            first = token[:1]
            if first == b"/":
                operands.append(("name", _decode_name(token[1:].decode("latin-1"))))
                continue
            if first in b"([<":
                operands.append(("other", token))
                continue
            if first.isdigit() or first in b"+-.":
                try:
                    operands.append(("num", float(token)))
                except ValueError:
                    operands.append(("other", token))
                continue
            op = token.decode("latin-1")
            try:
                if op == "q":
                    stack.append((fill_names, fill_tints, stroke_names, stroke_tints))
                elif op == "Q":
                    if stack:
                        fill_names, fill_tints, stroke_names, stroke_tints = stack.pop()
                elif op in ("cs", "CS"):
                    name = next((v for t, v in operands if t == "name"), "")
                    # Nieznany alias zasobu (CS1, Pattern) nie jest nazwą farby.
                    names = cs_map.get(name) or []
                    if op == "cs":
                        fill_names, fill_tints = names, []
                    else:
                        stroke_names, stroke_tints = names, []
                elif op in ("sc", "scn", "SC", "SCN"):
                    vals = [v for t, v in operands if t == "num"]
                    pat = next((v for t, v in reversed(operands) if t == "name"), None)
                    if op in ("sc", "scn"):
                        fill_tints = vals
                    else:
                        stroke_tints = vals
                    if pat and pat in patterns:
                        self._scan_form(patterns[pat], res, sink, depth)
                elif op in ("g", "G", "rg", "RG", "k", "K"):
                    vals = [v for t, v in operands if t == "num"]
                    if op in ("g", "G"):
                        names, tints = ["__Gray__"], [1.0 - (vals[0] if vals else 0.0)]
                    elif op in ("rg", "RG"):
                        names, tints = ["__RGB__"], [max(vals) if vals else 0.0]
                    else:
                        names, tints = ["Cyan", "Magenta", "Yellow", "Black"], vals
                    if op.islower():
                        fill_names, fill_tints = names, tints
                    else:
                        stroke_names, stroke_tints = names, tints
                elif op == "BDC":
                    names_op = [v for t, v in operands if t == "name"]
                    if len(names_op) >= 2 and names_op[0] == "OC":
                        layer_stack.append(self._ocg_name(res, names_op[1]))
                    else:
                        layer_stack.append(layer())
                elif op == "BMC":
                    layer_stack.append(layer())
                elif op == "EMC":
                    if layer_stack:
                        layer_stack.pop()
                elif op in ("f", "f*", "B", "B*", "b", "b*"):
                    self._record(sink, fill_names, fill_tints, "fill", layer())
                    if op in ("B", "B*", "b", "b*"):
                        self._record(sink, stroke_names, stroke_tints, "stroke", layer())
                elif op in ("S", "s"):
                    self._record(sink, stroke_names, stroke_tints, "stroke", layer())
                elif op in ("Tj", "TJ", "'", '"'):
                    self._record(sink, fill_names, fill_tints, "text", layer())
                elif op == "sh":
                    name = next((v for t, v in operands if t == "name"), "")
                    xref = shadings.get(name)
                    if xref:
                        try:
                            text = self.doc.xref_object(xref, compressed=False)
                        except Exception:
                            text = ""
                        m = re.search(r"/ColorSpace\s+(\d+)\s+\d+\s+R", text)
                        names = (
                            _colorspace_names(self.doc, int(m.group(1)), self._cs_cache)
                            if m
                            else _inline_colorspace_names(text)
                        )
                        self._record(sink, names, [1.0] * len(names), "shading", layer())
                elif op == "Do":
                    name = next((v for t, v in operands if t == "name"), "")
                    xref = xobjects.get(name)
                    if xref:
                        try:
                            text = self.doc.xref_object(xref, compressed=False)
                        except Exception:
                            text = ""
                        if "/Subtype /Image" in text or "/Subtype/Image" in text:
                            names = self._image_names(xref, res)
                            self._record(sink, names, [1.0] * len(names), "image", layer())
                        else:
                            self._scan_form(xref, res, sink, depth)
            except Exception:
                pass
            operands = []

def scan_internal_colors(path: Path) -> list[InternalColor]:
    """Coloranty faktycznie malowane w PDF, ze stronami i klasyfikacją."""
    import fitz

    doc = fitz.open(path)
    try:
        scanner = _Scanner(doc)
        for i in range(doc.page_count):
            scanner.scan_page(i)
        return sorted(scanner.colors.values(), key=lambda c: c.name.lower())
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# Geometria legendy: stacja i pokrycie z pozycji słów na stronie 1
# ---------------------------------------------------------------------------


@dataclass
class _Word:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float


def _legend_words(path: Path, page_index: int) -> tuple[list[_Word], float, float]:
    import fitz

    doc = fitz.open(path)
    try:
        page = doc[min(page_index, doc.page_count - 1)]
        words = [
            _Word(_clean(w[4]), w[0], w[1], w[2], w[3])
            for w in page.get_text("words")
        ]
        return words, page.rect.width, page.rect.height
    finally:
        doc.close()


def _find_name_position(
    words: list[_Word], name: str, width: float, height: float
) -> _Word | None:
    """Znajdź nazwę farby w strefie legendy (prawa/dolna część strony)."""
    target = normalize_color_key(name)
    zone = [w for w in words if w.x0 > width * 0.52 and w.y0 > height * 0.68]
    # dopasowanie wielowyrazowe: łącz kolejne słowa w tym samym wierszu
    zone.sort(key=lambda w: (round(w.y0 / 6), w.x0))
    for i, word in enumerate(zone):
        joined = normalize_color_key(word.text)
        if joined == target or target in color_keys(word.text):
            return word
        acc = word.text
        for nxt in zone[i + 1 : i + 4]:
            if abs(nxt.y0 - word.y0) > 6:
                break
            acc += " " + nxt.text
            if normalize_color_key(acc) == target:
                return word
    return None


def _station_from_position(
    word: _Word, width: float, height: float, words: list[_Word] | None = None
) -> int | None:
    """Stacja z numerka stacji w legendzie albo z siatki wierszy Esko.

    Flexmar/Enfocus drukuje numer stacji jako tekst tuż przed nazwą —
    to najpewniejsze źródło i działa też przy przyciętej stronie.
    Esko ma numerki jako glify, więc tam używana jest siatka wierszy
    szablonu A4 (nazwy przy x≈451, wiersze co ~16,5 pt od y≈648).
    """
    if words:
        best: tuple[float, int] | None = None
        for cand in words:
            if not re.fullmatch(r"(?:[1-9]|1[01])", cand.text):
                continue
            dx = word.x0 - cand.x1
            dy = abs(cand.y0 - word.y0)
            if cand.x0 > width * 0.55 and 15 <= word.x0 - cand.x0 <= 35 and dy <= 8:
                if best is None or dx < best[0]:
                    best = (dx, int(cand.text))
        if best:
            return best[1]
    if 800 <= height <= 880:
        x = word.x0 / (width / 595.0)
        y = word.y0
        # Esko: nazwy przy x≈451, jedna kolumna stacji 1-11. Dwa warianty
        # szablonu różnią się wysokością wiersza (16,5 albo ~18,6 pt, gdy
        # pokrycie jest w drugiej linii) — pitch mierzymy ze znaczników F.
        if 440 <= x <= 475:
            pitch = 16.5
            if words:
                f_ys = sorted(
                    w.y0 for w in words
                    if w.text == "F" and 430 <= w.x0 / (width / 595.0) <= 450 and w.y0 > 600
                )
                diffs = [
                    b - a for a, b in zip(f_ys, f_ys[1:]) if 12 <= b - a <= 25
                ]
                if diffs:
                    diffs.sort()
                    pitch = diffs[len(diffs) // 2]
            station = round((y - 648) / pitch) + 1
            if 1 <= station <= 11 and abs(y - (648 + (station - 1) * pitch)) <= 8:
                return station
        # Flexmar/Enfocus A4: lewa kolumna x≈369 (1-6), prawa x≈490 (7-11).
        if 355 <= x <= 430 or 475 <= x <= 560:
            row = round((y - 635) / 14.5)
            if 0 <= row <= 5 and abs(y - (635 + row * 14.5)) <= 6:
                return row + 1 if x < 460 else row + 7
    return None


def _coverage_near(
    words: list[_Word], pos: _Word, width: float, height: float
) -> Decimal | None:
    """Pokrycie % w pobliżu nazwy: Esko pod nazwą, Flexmar po prawej."""
    best: tuple[float, Decimal] | None = None
    for word in words:
        m = re.fullmatch(r"(\d+(?:[.,]\d+)?)%", word.text)
        if not m:
            continue
        dy = word.y0 - pos.y0
        dx = word.x0 - pos.x0
        if -4 <= dy <= 16 and dx >= -6:
            try:
                value = Decimal(m.group(1).replace(",", "."))
            except InvalidOperation:
                continue
            if value > 100:
                continue
            dist = abs(dy) * 3 + max(dx, 0) / 10
            if best is None or dist < best[0]:
                best = (dist, value)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Uzgadnianie legendy z wnętrzem PDF
# ---------------------------------------------------------------------------

_NON_COLOR_PATTERNS = (
    re.compile(r"^ean\b", re.I),
    re.compile(r"\besx\b", re.I),
    re.compile(r"template", re.I),
    re.compile(r"^lac\b", re.I),
)


def _is_print_color(color: InternalColor, legend_names: list[str]) -> bool:
    """Czy colorant wnętrza jest farbą do zadrukowania pracy."""
    cls = color.classification
    if cls == "technical":
        return False
    if not color.on_composite and color.separation_page is None:
        return False
    # Czarny (wielka litera) malowany dopiero od strony 3 to atrament
    # podglądu separacji Esko, nie farba — prawdziwy black jest małymi
    # literami na stronach kompozytowych albo potwierdzony legendą Enfocus
    # z malowaniem na stronach 1-2.
    if normalize_color_key(color.name) == "black" and color.name[:1].isupper():
        # Szablon Flexmar maluje Black na każdej stronie (też separacji),
        # więc własna strona separacji nie dowodzi farby. Prawdziwy Black
        # Enfocus potwierdza legenda; Esko używa "black" małymi literami.
        return color.on_composite and any(
            _keys_match(color.name, n) for n in legend_names
        )
    if cls == "process" and color.name[:1].isupper():
        # Szum CMYK szablonu: prawdziwy proces potwierdza legenda albo
        # własna strona separacji.
        if color.separation_page is not None:
            return True
        return any(_keys_match(color.name, n) for n in legend_names)
    # Czerwony szablonu Flexmar; prawdziwy P186 potwierdzi legenda/separacja.
    if normalize_color_key(color.name) == "p186":
        if color.separation_page is not None:
            return True
        return any(_keys_match(color.name, n) for n in legend_names)
    return True


def reconcile_result(result: ExtractionResult, path: Path) -> ExtractionResult:
    """Porównaj wynik z legendy z wnętrzem PDF i popraw rozbieżności.

    - usuwa fałszywe wiersze legendy (EAN, kod profilu, nazwa produktu),
    - dokłada farby malowane w PDF, których parser legendy nie znalazł
      (np. PReflex Blue_raster/_solid, 319, K2, Holo-Foil),
    - poprawia numery stacji z geometrii legendy, gdy są zduplikowane,
    - odzyskuje pokrycie z tekstu legendy dla dołożonych wierszy.
    Gdy wnętrze nie daje żadnych farb, wynik zostaje bez zmian.
    """
    try:
        internal = scan_internal_colors(path)
    except Exception:
        return result
    legend_names = [row.color_name for row in result.separations]
    print_colors = [c for c in internal if _is_print_color(c, legend_names)]
    if not print_colors:
        return result

    try:
        words, width, height = _legend_words(path, result.page_index)
    except Exception:
        words, width, height = [], 595.0, 842.0

    issues: list[ValidationIssue] = []
    rows: list[SeparationDraft] = []
    matched_internal: set[str] = set()

    for row in result.separations:
        match = next((c for c in print_colors if _keys_match(c.name, row.color_name)), None)
        if match is None:
            suspicious = any(p.search(row.color_name) for p in _NON_COLOR_PATTERNS)
            if result.job_name:
                job_key = normalize_color_key(result.job_name)
                row_key = normalize_color_key(row.color_name)
                if job_key in row_key or row_key in job_key:
                    suspicious = True
            if len(row.color_name) > 28:
                suspicious = True
            in_legend = _find_name_position(words, row.color_name, width, height)
            if suspicious or (words and in_legend is None and len(print_colors) >= 2):
                issues.append(
                    ValidationIssue(
                        ErrorCode.COLOR_NOT_IN_PDF,
                        f"Wiersz legendy „{row.color_name}” nie występuje jako "
                        "separacja we wnętrzu PDF — usunięto jako fałszywy.",
                    )
                )
                continue
        else:
            matched_internal.add(match.name)
        rows.append(row)

    # Dołóż farby z wnętrza, których nie ma w legendzie.
    added: list[SeparationDraft] = []
    def _base_code(name: str) -> str | None:
        m = re.match(r"p(\d+)", normalize_color_key(name))
        return m.group(1) if m else None

    for color in print_colors:
        if color.name in matched_internal:
            continue
        base = _base_code(color.name)
        if base and any(
            word in normalize_color_key(color.name) for word in ("tone", "line")
        ):
            legend_base = sum(1 for r in rows if _base_code(r.color_name) == base)
            internal_base = sum(1 for c in print_colors if _base_code(c.name) == base)
            if legend_base >= internal_base and legend_base >= 2:
                continue
        if any(_keys_match(color.name, r.color_name) for r in rows + added):
            continue
        pos = _find_name_position(words, color.name, width, height)
        station = _station_from_position(pos, width, height, words) if pos else None
        coverage = _coverage_near(words, pos, width, height) if pos else None
        display = _clean(color.name)
        # Nazwy procesowe Esko są małymi literami; w systemie przyjęta jest
        # wielka litera (Cyan/Magenta/...), jak w legendach Flexmar.
        if color.classification == "process":
            display = display.capitalize()
        added.append(
            SeparationDraft(
                line_no=0,
                separation_number=str(station) if station else None,
                color_name=display,
                coverage=coverage,
                raw_coverage=f"{coverage}%" if coverage is not None else None,
                extraction_method=ExtractionMethod.MIXED,
                validation_status=ValidationStatus.SUCCESS,
            )
        )
        issues.append(
            ValidationIssue(
                ErrorCode.COLOR_MISSING_IN_LEGEND,
                f"Farba „{display}” jest malowana w PDF, ale parser legendy "
                "jej nie znalazł — dołożono z wnętrza pliku.",
            )
        )

    rows.extend(added)

    # Stacje z geometrii legendy są pewniejsze niż odczyt glifów parsera
    # (duplikaty i zamienione numery). Nadpisuj tylko unikalne odczyty.
    spatial: list[int | None] = []
    for idx, row in enumerate(rows):
        pos = _find_name_position(words, row.color_name, width, height)
        spatial.append(
            _station_from_position(pos, width, height, words) if pos else None
        )
        if pos and row.coverage is None:
            coverage = _coverage_near(words, pos, width, height)
            if coverage is not None:
                rows[idx] = replace(
                    row, coverage=coverage, raw_coverage=f"{coverage}%"
                )
    counts: dict[int, int] = {}
    for station in spatial:
        if station:
            counts[station] = counts.get(station, 0) + 1
    rows = [
        replace(row, separation_number=str(station))
        if station and counts.get(station) == 1
        else row
        for row, station in zip(rows, spatial)
    ]

    # Kolejność: według stacji, gdy wszystkie znane i unikalne; inaczej
    # zachowaj kolejność legendy, dołożone wstaw według stacji.
    def sort_key(item: tuple[int, SeparationDraft]):
        idx, row = item
        try:
            return (0, int(row.separation_number or ""), idx)
        except ValueError:
            return (1, idx, idx)

    if rows and all(r.separation_number for r in rows):
        rows = [r for _, r in sorted(enumerate(rows), key=sort_key)]
    rows = [replace(r, line_no=i) for i, r in enumerate(rows, start=1)]

    if not rows:
        return result

    method = result.extraction_method
    if added and method is ExtractionMethod.TEXT:
        method = ExtractionMethod.MIXED
    reconciled = replace(result, separations=tuple(rows), extraction_method=method)
    validated = validate_extraction(reconciled)
    if issues:
        # Rozbieżność legenda↔wnętrze zawsze idzie do weryfikacji człowieka,
        # nawet gdy po poprawce wiersze są kompletne.
        merged = tuple(validated.issues) + tuple(issues)
        status = validated.status
        if status is ValidationStatus.SUCCESS:
            status = ValidationStatus.REVIEW
        validated = replace(validated, issues=merged, status=status)
    return validated


def internal_only_result(
    path: Path,
    *,
    file_hash: str,
    file_size: int,
    page_count: int,
    filename_hint: str | None,
    revision: str | None,
) -> ExtractionResult | None:
    """Wynik wyłącznie z wnętrza PDF — dla legend zamienionych na krzywe.

    Kolejność farb według własnych stron separacji (Enfocus/Flexmar),
    potem kolejności występowania na stronach kompozytowych.
    """
    try:
        internal = scan_internal_colors(path)
    except Exception:
        return None
    print_colors = [c for c in internal if _is_print_color(c, [])]
    if not print_colors:
        return None

    def order(color: InternalColor):
        sep = color.separation_page
        return (0, sep) if sep is not None else (1, min(color.pages) if color.pages else 99)

    print_colors.sort(key=order)
    # Warianty zapisu tej samej farby (magenta/Magenta, lakier/Varnish)
    # to jedna separacja — zostaw pierwszy według kolejności separacji.
    def _dedupe_key(name: str) -> str:
        # Sufiks /1, /2, " 2" oznacza osobną stację tej samej farby
        # (np. P306 i P306 2) — nie wolno ich scalać przy dedupe.
        m = re.search(r"[/\s]([12])\s*$", name.strip())
        suffix = f"#{m.group(1)}" if m else ""
        return normalize_color_key(name) + suffix

    deduped: list[InternalColor] = []
    for color in print_colors:
        if any(_dedupe_key(color.name) == _dedupe_key(kept.name) for kept in deduped):
            continue
        deduped.append(color)
    print_colors = deduped
    rows = tuple(
        SeparationDraft(
            line_no=i,
            separation_number=None,
            color_name=(
                _clean(c.name).capitalize()
                if c.classification == "process"
                else _clean(c.name)
            ),
            coverage=None,
            raw_coverage=None,
            extraction_method=ExtractionMethod.MIXED,
            validation_status=ValidationStatus.REVIEW,
        )
        for i, c in enumerate(print_colors, start=1)
    )
    from pdf_extractor_core.extraction.profiles.flexo_spec import PROFILE_ID
    from pdf_extractor_core.version import CORE_VERSION, RESULT_CONTRACT_VERSION

    result = ExtractionResult(
        contract_version=RESULT_CONTRACT_VERSION,
        core_version=CORE_VERSION,
        source_filename=path.name,
        source_path=str(path),
        file_hash=file_hash,
        file_size=file_size,
        page_count=page_count,
        page_index=0,
        extraction_method=ExtractionMethod.MIXED,
        profile_id=PROFILE_ID,
        order_number=filename_hint,
        order_number_raw=filename_hint,
        filename_order_hint=filename_hint,
        document_revision=revision,
        job_name=None,
        production_date=None,
        production_date_raw=None,
        separations=rows,
        status=ValidationStatus.REVIEW,
        issues=(
            ValidationIssue(
                ErrorCode.COLOR_MISSING_IN_LEGEND,
                "Legenda nie ma warstwy tekstowej (krzywe) — separacje "
                "odczytano z wnętrza PDF; stacje i pokrycia do weryfikacji.",
            ),
        ),
        error=None,
    )
    validated = validate_extraction(result)
    return replace(
        validated,
        issues=tuple(validated.issues) + result.issues,
        status=ValidationStatus.REVIEW,
    )
