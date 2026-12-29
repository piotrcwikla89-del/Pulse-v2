"""
Punkt wejścia aplikacji PULSE.
Inicjalizuje FastAPI, middleware sesji, montuje statyczne pliki,
rejestruje routery i wywołuje init_db() przy starcie.

W produkcji ustaw SESSION_SECRET jako zmienną środowiskową.
"""
import os
import secrets

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from db_compat import get_db as _get_db_raw, is_postgres
from helpers import get_base_path, seed_notification_settings_rows, seed_problem_categories
from services.planner.schema import create_planner_tables
from services.recipes.schema import create_recipe_tables
from services.csrf import CSRFMiddleware
from services.runtime_env import fastapi_docs_kwargs, is_render, planner_thumbs_dir
from services.uploads import UploadSizeLimitMiddleware
from services.security import ensure_first_admin
from services.security_headers import SecurityHeadersMiddleware, https_enabled, session_cookie_kwargs
from services.warehouse_audit import ensure_audit_table

# ==================== APLIKACJA ====================
# P4: /docs, /redoc i openapi.json wyłączone poza trybem lokalnym/dev
# (patrz services/runtime_env.docs_enabled).
app = FastAPI(**fastapi_docs_kwargs())

_session_secret = os.environ.get("SESSION_SECRET") or secrets.token_urlsafe(32)
if is_render() and not os.environ.get("SESSION_SECRET"):
    # Na Render bez stałego SECRET każda redeploy wylogowuje użytkowników.
    import logging

    logging.getLogger("pulse").warning(
        "SESSION_SECRET nieustawiony — ustaw w Environment Render przed produkcją/demo."
    )

# CSRF wewnątrz sesji: ostatnie add_middleware jest najbardziej zewnętrzne,
# więc SessionMiddleware (dodane niżej) dekoduje cookie, zanim CSRF
# sprawdzi token z sesji. Patrz services/csrf.py.
app.add_middleware(CSRFMiddleware)
# P5: cookie sesji HttpOnly (zawsze, Starlette) + SameSite=Lax +
# Secure na Render/HTTPS — patrz services/security_headers.py.
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret,
    **session_cookie_kwargs(),
)
# P4: limit rozmiaru żądań uploadu (413) — odrzuca przed sesją/CSRF
# i parserem multipart; limity per plik/paczkę egzekwują dodatkowo handlery.
app.add_middleware(UploadSizeLimitMiddleware)
# P5: nagłówki bezpieczeństwa jako warstwa najbardziej zewnętrzna, żeby
# dostały je też odpowiedzi 413 i błędy wcześniejszych warstw.
app.add_middleware(SecurityHeadersMiddleware, hsts=https_enabled())

# ==================== ROUTERY ====================
from routers import auth, admin, magazyn, media, polimery, maszyny, kierownik, notifications, przewijarki, komponenty, traceability, planista, recipes  # noqa: E402

# P4: router miniaturek PRZED mountem /static, żeby legacy URL-e
# /static/planner_thumbs/... trafiały do uwierzytelnionej trasy,
# a nie do publicznego StaticFiles. include_router dokłada trasy
# na końcu listy, więc mount trzeba przenieść za rejestrację routerów
# — patrz mount niżej, po include_router(recipes.router).
app.include_router(media.router)
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(magazyn.router)
app.include_router(polimery.router)
app.include_router(maszyny.router)
app.include_router(kierownik.router)
app.include_router(notifications.router)
app.include_router(przewijarki.router)
app.include_router(komponenty.router)
app.include_router(traceability.router)
app.include_router(planista.router)
app.include_router(recipes.router)

# Mount statyczny dopiero po routerach (P4: trasa
# /static/planner_thumbs/... z routers/media.py ma pierwszeństwo
# przed publicznym StaticFiles).
app.mount("/static", StaticFiles(directory=os.path.join(get_base_path(), "static")), name="static")


@app.get("/health")
def health():
    """Healthcheck dla Render (i monitoring)."""

    thumbs = planner_thumbs_dir()
    tesseract_ok = False
    try:
        from pdf_extractor_core.models.config import EngineConfig
        from pdf_extractor_core.ocr.tesseract_engine import resolve_tesseract

        tesseract_ok = resolve_tesseract(EngineConfig()) is not None
    except Exception:  # noqa: BLE001
        tesseract_ok = False
    return {
        "status": "ok",
        "postgres": is_postgres(),
        "render": is_render(),
        "thumbs_dir": str(thumbs),
        "tesseract": tesseract_ok,
    }

# ==================== INICJALIZACJA BAZY DANYCH ====================

def execute(cur, query, params=()):
    if is_postgres():
        query = query.replace("?", "%s")
    return cur.execute(query, params)


def migrate_schema(cur):
    """Dodaje brakujące kolumny w starszych plikach database.db."""
    if is_postgres():
        from db_compat import migrate_schema_postgres
        migrate_schema_postgres(cur)
        return
    migrations = {
        "farby": [("artwork", "TEXT")],
        "operacje": [("farba_id", "INTEGER")],
        "production_reports": [("plan_id", "INTEGER"), ("plan_verified", "INTEGER")],
        "print_control_reports": [
            ("plan_id", "INTEGER"),
            ("roll_meters", "REAL"),
            ("roll_pieces", "INTEGER"),
            ("dimensions_match", "TEXT"),
            ("colors_match", "TEXT"),
            ("barcode_grade", "TEXT"),
            ("roll_no", "INTEGER"),
            ("plan_verified", "INTEGER"),
        ],
        "production_plans": [
            ("assortment_prep_status", "TEXT"),
            ("farby_prep_status", "TEXT"),
            ("polimery_prep_status", "TEXT"),
            ("color_job_id", "INTEGER"),
        ],
        "notifications": [
            ("event_key", "TEXT"),
        ],
    }
    for table, columns in migrations.items():
        execute(cur, "PRAGMA table_info(%s)" % (table,))
        existing = {row[1] for row in cur.fetchall()}
        for col_name, col_type in columns:
            if col_name not in existing:
                execute(cur, "ALTER TABLE %s ADD COLUMN %s %s" % (table, col_name, col_type))
    # P1: oznacz historyczne raporty bez planu jako niezweryfikowane.
    for table in ("production_reports", "print_control_reports"):
        execute(cur, "PRAGMA table_info(%s)" % (table,))
        if "plan_verified" in {row[1] for row in cur.fetchall()}:
            execute(
                cur,
                "UPDATE %s SET plan_verified = CASE WHEN plan_id IS NULL THEN 0 ELSE 1 END "
                "WHERE plan_verified IS NULL" % (table,),
            )
    execute(cur, """
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS winding_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT NOT NULL,
            plan_id INTEGER,
            date DATE NOT NULL,
            shift TEXT NOT NULL,
            order_number TEXT NOT NULL,
            cut_meters REAL NOT NULL DEFAULT 0,
            ok_meters REAL NOT NULL DEFAULT 0,
            nok_meters REAL NOT NULL DEFAULT 0,
            notes TEXT,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS farba_lub_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            farba_id INTEGER NOT NULL,
            lub_number TEXT NOT NULL,
            plan_id INTEGER,
            assigned_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(farba_id, lub_number)
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS problem_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL,
            target_role TEXT NOT NULL,
            visible_for_manager INTEGER NOT NULL DEFAULT 1,
            is_active INTEGER NOT NULL DEFAULT 1,
            sort_order INTEGER NOT NULL DEFAULT 0
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS production_report_issues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            production_report_id INTEGER NOT NULL,
            problem_category_id INTEGER NOT NULL,
            machine TEXT NOT NULL,
            plan_id INTEGER,
            reported_by TEXT NOT NULL,
            issue_scope TEXT NOT NULL DEFAULT 'job',
            short_note TEXT,
            is_blocking INTEGER NOT NULL DEFAULT 0,
            needs_handover INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'new',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            resolved_at TIMESTAMP,
            resolved_by TEXT,
            resolution_note TEXT,
            FOREIGN KEY (production_report_id) REFERENCES production_reports(id) ON DELETE CASCADE,
            FOREIGN KEY (problem_category_id) REFERENCES problem_categories(id),
            FOREIGN KEY (plan_id) REFERENCES production_plans(id)
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS shift_handovers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            handover_date DATE NOT NULL,
            machine TEXT NOT NULL,
            outgoing_shift_id INTEGER NOT NULL,
            incoming_shift_id INTEGER NOT NULL,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            summary_comment TEXT,
            status TEXT NOT NULL DEFAULT 'waiting_ack',
            acknowledged_by TEXT,
            acknowledged_at TIMESTAMP,
            acknowledgement_note TEXT,
            UNIQUE(handover_date, machine, outgoing_shift_id, incoming_shift_id),
            FOREIGN KEY (outgoing_shift_id) REFERENCES shifts(id),
            FOREIGN KEY (incoming_shift_id) REFERENCES shifts(id)
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS shift_handover_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            handover_id INTEGER NOT NULL,
            item_type TEXT NOT NULL,
            target_role TEXT,
            production_report_issue_id INTEGER,
            plan_id INTEGER,
            job_number TEXT,
            machine TEXT,
            lub_number TEXT,
            title TEXT NOT NULL,
            details TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (handover_id) REFERENCES shift_handovers(id) ON DELETE CASCADE,
            FOREIGN KEY (production_report_issue_id) REFERENCES production_report_issues(id),
            FOREIGN KEY (plan_id) REFERENCES production_plans(id)
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS role_shift_handovers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            handover_date DATE NOT NULL,
            role TEXT NOT NULL,
            outgoing_shift_id INTEGER NOT NULL,
            incoming_shift_id INTEGER NOT NULL,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            summary_comment TEXT,
            status TEXT NOT NULL DEFAULT 'waiting_ack',
            acknowledged_by TEXT,
            acknowledged_at TIMESTAMP,
            acknowledgement_note TEXT,
            UNIQUE(handover_date, role, outgoing_shift_id, incoming_shift_id),
            FOREIGN KEY (outgoing_shift_id) REFERENCES shifts(id),
            FOREIGN KEY (incoming_shift_id) REFERENCES shifts(id)
        )
    """)


def init_db():
    conn = _get_db_raw()
    cur = conn.cursor()

    if is_postgres():
        from db_compat import init_postgres_schema
        init_postgres_schema(cur)
        ensure_audit_table(cur)
        migrate_schema(cur)
        seed_notification_settings_rows(cur)
        seed_problem_categories(cur)
        ensure_first_admin(cur)
        create_planner_tables(cur, execute)
        create_recipe_tables(cur, execute)
        _apply_env_planner_settings(cur)
        execute(cur, "SELECT COUNT(*) FROM shifts")
        if cur.fetchone()[0] == 0:
            execute(cur, "INSERT INTO shifts (name, start_time, end_time) VALUES (?, ?, ?)", ("dzień", "06:00", "18:00"))
            execute(cur, "INSERT INTO shifts (name, start_time, end_time) VALUES (?, ?, ?)", ("noc", "18:00", "06:00"))
        conn.commit()
        conn.close()
        return

    execute(cur, """
        CREATE TABLE IF NOT EXISTS farby (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pantone TEXT NOT NULL,
            lub TEXT,
            artwork TEXT,
            polka TEXT,
            waga REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'dostepna',
            data_produkcji TEXT NOT NULL
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS operacje (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TEXT NOT NULL,
            typ TEXT NOT NULL,
            farba TEXT NOT NULL,
            ilosc TEXT NOT NULL,
            polka TEXT,
            uwagi TEXT,
            farba_id INTEGER
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS polymers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lub TEXT NOT NULL,
            kolor TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'dostepna',
            lokalizacja TEXT,
            data_waznosci DATE,
            uwagi TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS polymer_operations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            data TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            typ TEXT NOT NULL,
            polymer_id INTEGER NOT NULL,
            lokalizacja TEXT,
            uwagi TEXT,
            FOREIGN KEY (polymer_id) REFERENCES polymers(id) ON DELETE CASCADE
        )
    """)
    execute(cur, """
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
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS production_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT NOT NULL,
            date DATE NOT NULL,
            shift TEXT NOT NULL,
            job_number TEXT NOT NULL,
            start_time TIME,
            end_time TIME,
            quantity INTEGER NOT NULL,
            ok_quantity INTEGER NOT NULL,
            nok_quantity INTEGER NOT NULL,
            notes TEXT,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            plan_id INTEGER,
            plan_verified INTEGER
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS print_control_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT NOT NULL,
            date DATE NOT NULL,
            time TIME NOT NULL,
            job_number TEXT NOT NULL,
            status TEXT NOT NULL,
            notes TEXT,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            plan_id INTEGER,
            roll_meters REAL,
            roll_pieces INTEGER,
            dimensions_match TEXT,
            colors_match TEXT,
            barcode_grade TEXT,
            roll_no INTEGER,
            plan_verified INTEGER
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS shifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            start_time TIME NOT NULL,
            end_time TIME NOT NULL
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT,
            plan_id INTEGER,
            message TEXT NOT NULL,
            target_role TEXT NOT NULL,
            target_user TEXT,
            created_by TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            event_key TEXT
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS production_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_type TEXT NOT NULL,
            description TEXT NOT NULL,
            machine TEXT,
            plan_id INTEGER,
            user TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            event_type TEXT NOT NULL,
            actor_user TEXT NOT NULL,
            machine TEXT,
            plan_id INTEGER,
            lub_number TEXT,
            payload TEXT
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS notification_settings (
            event_key TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS farba_lub_assignments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            farba_id INTEGER NOT NULL,
            lub_number TEXT NOT NULL,
            plan_id INTEGER,
            assigned_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(farba_id, lub_number)
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            role TEXT NOT NULL,
            password TEXT
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS winding_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine TEXT NOT NULL,
            plan_id INTEGER,
            date DATE NOT NULL,
            shift TEXT NOT NULL,
            order_number TEXT NOT NULL,
            cut_meters REAL NOT NULL DEFAULT 0,
            ok_meters REAL NOT NULL DEFAULT 0,
            nok_meters REAL NOT NULL DEFAULT 0,
            notes TEXT,
            created_by TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    execute(cur, """
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    ensure_audit_table(cur)
    migrate_schema(cur)
    seed_notification_settings_rows(cur)
    seed_problem_categories(cur)

    # Bez kont domyślnych: pierwszy admin tylko z PULSE_ADMIN_USERNAME /
    # PULSE_ADMIN_PASSWORD i tylko przy pustej tabeli users.
    ensure_first_admin(cur)

    create_planner_tables(cur, execute)
    create_recipe_tables(cur, execute)
    _apply_env_planner_settings(cur)

    execute(cur, "SELECT COUNT(*) FROM shifts")
    if cur.fetchone()[0] == 0:
        execute(cur, "INSERT INTO shifts (name, start_time, end_time) VALUES (?, ?, ?)", ("dzień", "06:00", "18:00"))
        execute(cur, "INSERT INTO shifts (name, start_time, end_time) VALUES (?, ?, ?)", ("noc", "18:00", "06:00"))

    conn.commit()
    conn.close()


def _apply_env_planner_settings(cur) -> None:
    """Ustawia planner_pdf_root z env (przydatne na Render / Docker)."""

    root = (os.environ.get("PLANNER_PDF_ROOT") or "").strip()
    if not root:
        return
    from services.planner.settings import set_planner_setting

    set_planner_setting(cur, "planner_pdf_root", root)


init_db()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
