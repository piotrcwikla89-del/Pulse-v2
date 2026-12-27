"""Testy programu lokalnego Pulse Planista (offline, SQLite, bez logowania)."""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_local_mode_user_without_login(monkeypatch):
    monkeypatch.setenv("PULSE_LOCAL_MODE", "1")
    from dependencies import get_current_user

    class Req:
        session: dict = {}

    assert get_current_user(Req()) == {"username": "planista", "role": "planista"}


def test_local_db_init_and_planista_route(tmp_path, monkeypatch):
    monkeypatch.setenv("PULSE_LOCAL_MODE", "1")
    monkeypatch.setenv("PULSE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PULSE_DB_PATH", str(tmp_path / "pulse-planista.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)

    import local_app

    local_app.init_local_db()
    conn = sqlite3.connect(tmp_path / "pulse-planista.db")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    # Minimalny zestaw planisty — bez magazynu/maszyn/raportów/użytkowników.
    assert {"production_plans", "color_jobs", "color_separations", "pdf_ingest_files",
            "plan_drafts", "plan_draft_items", "system_settings"} <= tables
    assert "farby" not in tables and "users" not in tables

    app = local_app.create_app()
    paths = set(app.openapi()["paths"].keys())
    assert "/planista/import-excel" in paths
    assert "/planista/upload-pdfs" in paths
    assert "/planista/scan" in paths
    assert "/planista/publish" in paths
    assert not any(p.startswith("/magazyn") for p in paths)


def test_ocr_disabled_by_env(monkeypatch):
    monkeypatch.setenv("PULSE_OCR_ENABLED", "0")
    from services.planner.engine_factory import default_process_options, ocr_available

    assert ocr_available() is False
    assert default_process_options().ocr_enabled is False


def test_sqlite_path_env_override(tmp_path, monkeypatch):
    target = tmp_path / "x.db"
    monkeypatch.setenv("PULSE_DB_PATH", str(target))
    from db_compat import _sqlite_db_path

    assert _sqlite_db_path() == str(target)
    assert os.environ["PULSE_DB_PATH"] == str(target)
