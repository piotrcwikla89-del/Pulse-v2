"""Pulse Planista + Ekstraktor PDF — samodzielny program lokalny.

Uruchamia wyłącznie panel planisty i ekstraktor PDF z Pulse v2:
bez magazynu, maszyn, raportów i logowania. Serwer słucha tylko na
127.0.0.1, dane (SQLite, uploady, miniatury) leżą w katalogu danych
użytkownika, a przeglądarka otwiera się automatycznie.

Start:
    python local_app.py [--port 8765] [--no-browser] [--data-dir KATALOG]

Zmienne środowiskowe:
    PULSE_DATA_DIR   katalog danych (domyślnie %APPDATA%\\PulsePlanista na Windows)
    PULSE_PORT       port lokalny (domyślnie 8765)
    PULSE_OCR_ENABLED=1/0   wymuś/wyłącz OCR (domyślnie: gdy jest tesseract)
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path


def _prepare_environment(data_dir: str | None) -> Path:
    """Ustawia tryb lokalny PRZED importem modułów aplikacji (db_compat czyta env)."""
    os.environ["PULSE_LOCAL_MODE"] = "1"
    os.environ.pop("DATABASE_URL", None)  # lokalnie zawsze SQLite
    os.environ.pop("RENDER", None)
    if data_dir:
        os.environ["PULSE_DATA_DIR"] = str(Path(data_dir).expanduser().resolve())

    from services.runtime_env import local_user_data_dir

    data = local_user_data_dir()
    os.environ.setdefault("PULSE_DATA_DIR", str(data))
    os.environ["PULSE_DB_PATH"] = str(data / "pulse-planista.db")
    (data / "planner_uploads").mkdir(parents=True, exist_ok=True)
    (data / "planner_thumbs").mkdir(parents=True, exist_ok=True)
    return data


def init_local_db() -> None:
    """Tworzy minimalny schemat planisty w SQLite (bez tabel magazynu/maszyn/raportów)."""
    from db_compat import get_db
    from services.planner.schema import create_planner_tables

    def execute(cur, query, params=()):
        return cur.execute(query, params)

    conn = get_db()
    try:
        cur = conn.cursor()
        execute(
            cur,
            """
            CREATE TABLE IF NOT EXISTS production_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                machine TEXT NOT NULL,
                order_number TEXT NOT NULL,
                artwork_number TEXT,
                lub_number TEXT,
                order_name TEXT,
                laminate TEXT,
                meters INTEGER,
                pieces INTEGER,
                planned_date DATE,
                status TEXT DEFAULT 'planned',
                assortment_prep_status TEXT DEFAULT 'pending',
                farby_prep_status TEXT DEFAULT 'pending',
                polimery_prep_status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
        )
        execute(
            cur,
            """
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
        )
        # Tabele planisty + importu planu + mapy LUB + ustawienia (create_planner_tables
        # dokłada też kolumny sort_order/color_job_id do production_plans).
        create_planner_tables(cur, execute)
        conn.commit()
    finally:
        conn.close()


def create_app():
    """FastAPI tylko z panelem planisty; reszta Pulse v2 nie jest montowana."""
    from fastapi import FastAPI
    from fastapi.responses import FileResponse, RedirectResponse, Response
    from fastapi.staticfiles import StaticFiles
    from starlette.middleware.sessions import SessionMiddleware

    from helpers import get_base_path
    from routers import planista

    app = FastAPI(title="Pulse Planista (lokalnie)")
    app.add_middleware(SessionMiddleware, secret_key="pulse-local", https_only=False, same_site="lax")

    static_dir = Path(get_base_path()) / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/media/planner_thumbs/{filename:path}")
    def serve_planner_thumb(filename: str):
        from services.planner.thumb_serve import find_thumb_file

        name = filename.replace("\\", "/").split("/")[-1]
        path = find_thumb_file(name)
        if path is not None:
            return FileResponse(
                path, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"}
            )
        return Response(status_code=404)

    app.include_router(planista.router)

    @app.get("/")
    def root():
        return RedirectResponse("/planista", status_code=303)

    @app.get("/dashboard")
    def dashboard():
        return RedirectResponse("/planista", status_code=303)

    @app.get("/logout")
    def logout():
        return RedirectResponse("/planista", status_code=303)

    @app.get("/health")
    def health():
        from services.planner.engine_factory import ocr_available
        from services.runtime_env import local_user_data_dir

        return {
            "status": "ok",
            "local_mode": True,
            "data_dir": str(local_user_data_dir()),
            "ocr": ocr_available(),
        }

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pulse Planista + Ekstraktor PDF (lokalnie)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PULSE_PORT", "8765")))
    parser.add_argument("--host", default="127.0.0.1", help="domyślnie tylko ten komputer")
    parser.add_argument("--data-dir", default=None, help="katalog danych (SQLite, uploady, miniatury)")
    parser.add_argument("--no-browser", action="store_true", help="nie otwieraj przeglądarki")
    args = parser.parse_args(argv)

    data = _prepare_environment(args.data_dir)
    init_local_db()
    app = create_app()

    url = f"http://{args.host}:{args.port}/planista"
    print("Pulse Planista + Ekstraktor PDF")
    print(f"  adres:  {url}")
    print(f"  dane:   {data}")
    print("  stop:   Ctrl+C")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
