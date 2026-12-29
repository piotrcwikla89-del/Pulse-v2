"""Serwowanie miniaturek artworków PDF (P4).

Miniatura to podgląd wzoru klienta — w trybie serwerowym wymaga
zalogowania i roli korzystającej z panelu planisty/admina
(admin/manager/planista, jak ``require_planista_or_above``). Wcześniej
endpoint był publiczny: każdy znający URL (hash pliku) mógł pobrać
miniaturę bez logowania, a lokalnie pliki leżały dodatkowo pod
publicznym ``/static/planner_thumbs/...``.

W trybie lokalnym (``PULSE_LOCAL_MODE=1``, program offline bez
logowania) miniatury działają jak dotychczas — bez sesji.

Stare URL-e ``/static/planner_thumbs/...`` zapisane w bazie są
obsługiwane tą samą uwierzytelnioną trasą (rejestrowaną przed mountem
``/static`` w main.py), więc nie psują się po aktualizacji, ale też
nie są już publiczne.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, JSONResponse, Response

from dependencies import get_current_user
from services.runtime_env import is_local_mode, planner_thumbs_dir

router = APIRouter()

THUMB_ROLES = ("admin", "manager", "planista")
_CACHE_HEADERS = {"Cache-Control": "private, max-age=86400"}


def _authorized(user: dict | None) -> bool:
    if is_local_mode():
        return True
    return bool(user) and user.get("role") in THUMB_ROLES


def serve_planner_thumb(filename: str, user: dict | None):
    """Wspólna logika dla /media/... i legacy /static/planner_thumbs/..."""

    if not _authorized(user):
        # 403 zamiast redirectu na /login: to <img>, nie strona —
        # przeglądarka pokaże pustą miniaturę, a nie HTML logowania.
        return JSONResponse(
            {"detail": "Miniatury artworków wymagają zalogowania."},
            status_code=403,
        )

    from services.planner.thumb_serve import find_thumb_file, hash_prefix_from_filename

    name = filename.replace("\\", "/").split("/")[-1]
    path = find_thumb_file(name)
    if path is not None:
        return FileResponse(path, media_type="image/png", headers=_CACHE_HEADERS)

    prefix = hash_prefix_from_filename(name)
    if prefix:
        try:
            from db_compat import get_db
            from services.planner.pdf_blobs import load_thumbnail_blob

            conn = get_db()
            try:
                cur = conn.cursor()
                found = load_thumbnail_blob(cur, file_hash_prefix=prefix)
            finally:
                conn.close()
            if found:
                blob, _ = found
                # Cache lokalnie pod oczekiwaną nazwą — kolejne requesty bez DB.
                out = planner_thumbs_dir() / name
                try:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(blob)
                    return FileResponse(out, media_type="image/png", headers=_CACHE_HEADERS)
                except OSError:
                    return Response(content=blob, media_type="image/png", headers=_CACHE_HEADERS)
        except Exception:  # noqa: BLE001
            pass
    return Response(status_code=404)


@router.get("/media/planner_thumbs/{filename:path}")
def planner_thumb(filename: str, user=Depends(get_current_user)):
    return serve_planner_thumb(filename, user)


@router.get("/static/planner_thumbs/{filename:path}")
def planner_thumb_legacy_static(filename: str, user=Depends(get_current_user)):
    """Legacy URL-e z bazy — ta sama ochrona co /media/... (P4).

    Trasa musi być zarejestrowana przed mountem StaticFiles("/static")
    w main.py, inaczej mount obsłuży plik publicznie.
    """

    return serve_planner_thumb(filename, user)
