"""Bezpieczne listowanie folderów po stronie serwera (Windows / Linux / Render).

P4: w trybie serwerowym przeglądanie tylko wewnątrz katalogu bazowego
(PLANNER_PDF_ROOT / uploady planisty); dowolny folder tylko w trybie
lokalnym offline (PULSE_LOCAL_MODE=1).
"""

from __future__ import annotations

import os
import string
from pathlib import Path

from services.runtime_env import is_local_mode, path_allowed_for_browse, planner_browse_roots


def normalize_folder_path(raw: str | None) -> str:
    """Czyści wklejoną ścieżkę: cudzysłowy, slash'e, końcowe separatory."""

    if not raw:
        return ""
    path = str(raw).strip().strip('"').strip("'")
    if not path:
        return ""
    # Zachowaj UNC \\serwer\share (głównie Windows/LAN)
    if path.startswith("\\\\") or path.startswith("//"):
        path = path.replace("/", "\\")
        return path.rstrip("\\") if len(path) > 3 else path
    path = os.path.expandvars(os.path.expanduser(path))
    try:
        return str(Path(path))
    except Exception:  # noqa: BLE001
        return path


def list_windows_drives() -> list[dict]:
    drives: list[dict] = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if os.path.isdir(root):
            drives.append(
                {
                    "name": f"{letter}:",
                    "path": root,
                    "kind": "drive",
                    "pdf_count": None,
                }
            )
    return drives


def parent_path(path: str) -> str | None:
    p = Path(path)
    parent = p.parent
    if str(parent) == str(p):
        return None
    if len(str(p)) <= 3 and ":" in str(p):
        return None
    # W trybie serwerowym nie wychodź poza katalog bazowy — parent poza nim = None
    parent_s = str(parent)
    if not is_local_mode() and parent_s and not path_allowed_for_browse(parent_s):
        return None
    return parent_s


def browse_directory(path: str | None = None) -> dict:
    """Zwraca listę podfolderów. ``path`` puste = dyski / skróty / katalog bazowy."""

    raw = normalize_folder_path(path)
    if not raw:
        items: list[dict] = []
        for label, candidate in planner_browse_roots():
            if os.path.isdir(candidate):
                items.append(
                    {
                        "name": label,
                        "path": candidate,
                        "kind": "shortcut",
                        "pdf_count": _count_pdfs(candidate, shallow=True),
                    }
                )
        if is_local_mode():
            items.extend(list_windows_drives())
        return {
            "ok": True,
            "path": "",
            "parent": None,
            "exists": True,
            "items": items,
            "pdf_count_here": 0,
            "message": "Wybierz folder" if is_local_mode() else "Wybierz folder (tryb serwerowy: uploady / PLANNER_PDF_ROOT)",
        }

    if not path_allowed_for_browse(raw):
        return {
            "ok": False,
            "path": raw,
            "parent": None,
            "exists": False,
            "items": [],
            "pdf_count_here": 0,
            "message": "Ścieżka poza dozwolonym katalogiem bazowym (ustaw PLANNER_PDF_ROOT lub użyj uploadu).",
        }

    if not os.path.isdir(raw):
        return {
            "ok": False,
            "path": raw,
            "parent": parent_path(raw),
            "exists": False,
            "items": [],
            "pdf_count_here": 0,
            "message": f"Folder nie istnieje lub jest niedostępny: {raw}",
        }

    items = []
    try:
        with os.scandir(raw) as it:
            entries = sorted(it, key=lambda e: e.name.lower())
            for entry in entries:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.name.startswith("."):
                        continue
                    if not path_allowed_for_browse(entry.path):
                        continue
                    items.append(
                        {
                            "name": entry.name,
                            "path": entry.path,
                            "kind": "dir",
                            "pdf_count": _count_pdfs(entry.path, shallow=True),
                        }
                    )
                except OSError:
                    continue
    except OSError as exc:
        return {
            "ok": False,
            "path": raw,
            "parent": parent_path(raw),
            "exists": False,
            "items": [],
            "pdf_count_here": 0,
            "message": f"Brak dostępu: {exc}",
        }

    return {
        "ok": True,
        "path": raw,
        "parent": parent_path(raw),
        "exists": True,
        "items": items,
        "pdf_count_here": _count_pdfs(raw, shallow=True),
        "message": "",
    }


def _count_pdfs(folder: str, *, shallow: bool = True) -> int:
    count = 0
    try:
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    if entry.is_file() and entry.name.lower().endswith(".pdf"):
                        count += 1
                    elif not shallow and entry.is_dir(follow_symlinks=False):
                        count += _count_pdfs(entry.path, shallow=True)
                except OSError:
                    continue
    except OSError:
        return 0
    return count
