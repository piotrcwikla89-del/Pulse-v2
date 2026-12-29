"""
Zależności FastAPI współdzielone przez wszystkie routery.
W produkcji ustaw SESSION_SECRET jako zmienną środowiskową.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Generator

from fastapi import Depends, HTTPException
from starlette.requests import Request

from db_compat import get_db as _get_db_raw, is_postgres

logger = logging.getLogger("pulse.auth")


def get_db() -> Generator:
    """
    Dependency z yield — połączenie jest zawsze zamykane po zakończeniu requestu.
    W produkcji ustaw SESSION_SECRET jako zmienną środowiskową.
    """
    conn = _get_db_raw()
    try:
        yield conn
    finally:
        conn.close()


def get_current_user(request: Request) -> dict | None:
    """Użytkownik z sesji zweryfikowany w bazie (P2).

    Cookie sesji niesie tylko nazwę użytkownika jako wskazówkę — rola
    zawsze pochodzi z tabeli users, więc podrobiona/podniesiona rola
    w cookie nie daje uprawnień, a usunięte konto lub zmiana roli
    działają od razu, bez czekania na wygaśnięcie sesji. Tabela users
    nie ma flagi aktywności konta, więc jej nie sprawdzamy.
    Format cookie bez zmian: istniejące sesje działają dalej.
    """
    username = request.session.get("username")
    if not isinstance(username, str) or not username:
        return None
    try:
        conn = _get_db_raw()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT username, role FROM users WHERE username=?", (username,)
            )
            row = cur.fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — błąd bazy = brak uwierzytelnienia (fail closed)
        logger.exception("Nie udało się zweryfikować sesji w bazie")
        return None
    if row is None:
        # Konto usunięte po zalogowaniu — sesja przestaje obowiązywać.
        request.session.pop("username", None)
        request.session.pop("role", None)
        return None
    try:
        db_username, db_role = row["username"], row["role"]
    except (KeyError, IndexError, TypeError):
        db_username, db_role = row[0], row[1]
    if request.session.get("role") != db_role:
        request.session["role"] = db_role
    return {"username": db_username, "role": db_role}


def require_auth(user: dict | None = Depends(get_current_user)) -> dict:
    if not user:
        raise HTTPException(status_code=303, detail="Zaloguj się", headers={"Location": "/login"})
    return user


def require_admin(user: dict | None = Depends(get_current_user)) -> dict:
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Brak dostępu")
    return user


def require_manager_or_admin(user: dict | None = Depends(get_current_user)) -> dict:
    if not user or user.get("role") not in ["admin", "manager"]:
        raise HTTPException(status_code=403, detail="Brak dostępu")
    return user


def require_planista_or_above(user: dict | None = Depends(get_current_user)) -> dict:
    if not user or user.get("role") not in ["admin", "manager", "planista"]:
        raise HTTPException(status_code=403, detail="Brak dostępu")
    return user


def is_ajax(request: Request) -> bool:
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def forbidden_response(request: Request | None = None, redirect_path: str | None = None):
    """P3: odmowa z powodu roli — bez skutku ubocznego, z jasnym komunikatem.

    AJAX i pobrania (CSV) dostają 403 JSON; zwykły formularz wraca na
    listę z ?error=brak_dostepu (toast w szablonach magazynów).
    """
    from fastapi.responses import JSONResponse, RedirectResponse

    if redirect_path and not (request is not None and is_ajax(request)):
        sep = "&" if "?" in redirect_path else "?"
        return RedirectResponse(f"{redirect_path}{sep}error=brak_dostepu", status_code=303)
    return JSONResponse(
        {
            "success": False,
            "error": "brak_dostepu",
            "message": "Brak dostępu do tej operacji dla Twojej roli",
        },
        status_code=403,
    )
