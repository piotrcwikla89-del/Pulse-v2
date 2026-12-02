from __future__ import annotations

import sys
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from starlette.datastructures import UploadFile
from starlette.requests import Request

import routers.admin as admin_router
from services.planner.plan_excel import ProductionPlanImportReport


class _Connection:
    def __init__(self):
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return object()

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/admin/import_plany",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "scheme": "http",
        }
    )


def test_admin_plan_import_passes_xlsx_bytes_to_production_importer(monkeypatch):
    content = b"PK\x03\x04\x00\x88binary-xlsx-data"
    captured = {}
    report = ProductionPlanImportReport(rows_read=1, created=1)

    def fake_import(cur, received, **kwargs):
        captured.update(content=received, kwargs=kwargs)
        return report

    monkeypatch.setattr(
        "services.planner.plan_excel.import_production_plan_bytes",
        fake_import,
    )
    conn = _Connection()
    upload = UploadFile(filename="plan.xlsx", file=BytesIO(content))

    response = admin_router.import_plany(
        _request(),
        upload,
        {"username": "admin"},
        conn,
    )

    assert captured["content"] == content
    assert captured["kwargs"] == {"filename": "plan.xlsx", "imported_by": "admin"}
    assert response.status_code == 303
    assert "success=" in response.headers["location"]
    assert conn.committed
    assert not conn.rolled_back


def test_admin_planner_relink_uses_existing_database_records(monkeypatch):
    captured = {}

    def fake_link(cur):
        captured["cursor"] = cur
        return {"checked": 12, "linked": 4, "refreshed": 2, "unlinked": 1}

    monkeypatch.setattr("services.planner.job_link.link_production_plans", fake_link)
    conn = _Connection()

    response = admin_router.admin_planner_relink({"username": "admin"}, conn)

    assert response.status_code == 303
    assert "Sprawdzono%2012%20plan%C3%B3w" in response.headers["location"]
    assert "od%C5%82%C4%85czono%201%20niepasuj%C4%85cych" in response.headers["location"]
    assert "cursor" in captured
    assert conn.committed
    assert not conn.rolled_back
