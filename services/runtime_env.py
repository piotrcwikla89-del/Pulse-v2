"""Wykrywanie środowiska (Render / serwer / program lokalny) i ścieżki danych.

P4 — dwa tryby pracy:

- **tryb serwerowy** (domyślny, m.in. Render): miniatury PDF tylko po
  zalogowaniu, /docs wyłączone, skan/przeglądanie folderów PDF tylko
  wewnątrz dozwolonego katalogu bazowego (env ``PLANNER_PDF_ROOT``)
  albo katalogu uploadów planisty.
- **tryb lokalny** (``PULSE_LOCAL_MODE=1``): program offline na komputerze
  użytkownika, bez logowania — miniatury i skan dowolnego folderu na
  dysku działają jak dotychczas, /docs dostępne. Tryb lokalny jest
  świadomym opt-inem i **nigdy nie działa na Render** (zmienna jest tam
  ignorowana), żeby przypadkowe ustawienie jej w produkcji nie zdjęło
  zabezpieczeń.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_TRUTHY = ("true", "1", "yes")


def is_render() -> bool:
    return os.environ.get("RENDER", "").lower() in _TRUTHY


def is_local_mode() -> bool:
    """Program lokalny offline (bez logowania). Na Render zawsze False."""

    if is_render():
        return False
    return os.environ.get("PULSE_LOCAL_MODE", "").lower() in _TRUTHY


def docs_enabled() -> bool:
    """/docs, /redoc i openapi.json tylko lokalnie/dev, nigdy w produkcji.

    Dokumentacja API nie jest potrzebna w produkcji, a wylicza wszystkie
    endpointy — wyłączamy ją zamiast chować za logowaniem admina (mniej
    powierzchni ataku, zero utrzymania). Dev może włączyć ją jawnie przez
    ``PULSE_ENABLE_DOCS=1`` poza Render.
    """

    if is_render():
        return False
    if is_local_mode():
        return True
    return os.environ.get("PULSE_ENABLE_DOCS", "").lower() in _TRUTHY


def fastapi_docs_kwargs() -> dict:
    """Kwargs dla FastAPI() wyłączające dokumentację poza trybem lokalnym/dev."""

    if docs_enabled():
        return {}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def get_data_dir() -> Path:
    """Trwałe-ish dane aplikacji. Na Render bez dysku: /tmp (efemeryczne)."""

    override = (os.environ.get("PULSE_DATA_DIR") or "").strip()
    if override:
        path = Path(override)
        path.mkdir(parents=True, exist_ok=True)
        return path
    if is_render():
        path = Path("/tmp/pulse_data")
        path.mkdir(parents=True, exist_ok=True)
        return path
    from helpers import get_base_path

    path = Path(get_base_path()) / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def planner_upload_dir() -> Path:
    path = get_data_dir() / "planner_uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def planner_thumbs_dir() -> Path:
    """Katalog zapisu miniaturek — zawsze poza ``static/`` (P4).

    Wcześniej lokalnie miniatury lądowały w ``static/planner_thumbs``,
    czyli były serwowane publicznie pod ``/static/planner_thumbs/...``
    z pominięciem endpointu ``/media/...``. Teraz zapis idzie do katalogu
    danych; stare pliki w ``static/`` nadal są znajdowane przez
    ``thumb_serve.find_thumb_file``, ale serwuje je wyłącznie
    uwierzytelniony endpoint ``/media/planner_thumbs/...``.
    """

    path = get_data_dir() / "planner_thumbs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def planner_scan_roots() -> list[tuple[str, str]]:
    """Dozwolone korzenie skanu/przeglądania folderów PDF w trybie serwerowym.

    Baza jest konfigurowalna env ``PLANNER_PDF_ROOT`` (może być udziałem
    sieciowym UNC); katalog uploadów planisty jest zawsze dozwolony, bo
    tam lądują PDF wgrane przez panel. W trybie lokalnym lista służy
    tylko jako skróty w przeglądarce folderów — limit nie obowiązuje.
    """

    roots: list[tuple[str, str]] = []
    pdf_root = (os.environ.get("PLANNER_PDF_ROOT") or "").strip()
    if pdf_root and os.path.isdir(pdf_root):
        roots.append(("PDF root (env)", pdf_root))
    roots.append(("Uploady planisty", str(planner_upload_dir())))
    return roots


def planner_browse_roots() -> list[tuple[str, str]]:
    """Korzenie/skróty przeglądarki folderów."""

    roots = planner_scan_roots()
    if is_local_mode():
        home = str(Path.home())
        roots.append(("Folder użytkownika", home))
        desktop = Path.home() / "Desktop"
        docs = Path.home() / "Documents"
        if desktop.is_dir():
            roots.append(("Pulpit", str(desktop)))
        if docs.is_dir():
            roots.append(("Dokumenty", str(docs)))
    return roots


def _path_within_roots(path: str, roots: list[tuple[str, str]]) -> bool:
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    for _, root in roots:
        try:
            root_res = Path(root).resolve()
            if resolved == root_res or root_res in resolved.parents:
                return True
        except OSError:
            continue
    return False


def path_allowed_for_scan(path: str) -> bool:
    """Czy wolno skanować ten folder w poszukiwaniu PDF.

    Tryb lokalny: dowolny folder na dysku użytkownika (jak dotychczas).
    Tryb serwerowy: tylko wewnątrz ``PLANNER_PDF_ROOT`` albo katalogu
    uploadów — ścieżki absolutne poza bazą i traversal (``..``,
    symlinki) są odrzucane po ``resolve()``.
    """

    if is_local_mode():
        return True
    if not path:
        return False
    return _path_within_roots(path, planner_scan_roots())


def path_allowed_for_browse(path: str) -> bool:
    """Przeglądanie folderów podlega tej samej granicy co skan (P4)."""

    return path_allowed_for_scan(path)


SCAN_BLOCKED_MESSAGE = (
    "Folder poza dozwolonym katalogiem bazowym. W trybie serwerowym skan "
    "PDF działa tylko wewnątrz PLANNER_PDF_ROOT (zmienna środowiskowa) "
    "albo w katalogu uploadów planisty — wgraj pliki przez panel albo "
    "poproś administratora o ustawienie PLANNER_PDF_ROOT."
)
