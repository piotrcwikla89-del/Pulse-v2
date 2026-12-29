"""P4: miniatury i /docs za logowaniem, limity uploadów i ścieżek skanu.

Minimalna aplikacja ASGI z prawdziwym routerem media (bez main.py —
jego init_db() dotknąłby prawdziwej bazy), sesja jak w P2/P3.
Tryb serwerowy jest domyślny; tryb lokalny (PULSE_LOCAL_MODE=1) to
program offline bez logowania.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dependencies
import routers.admin as admin_router
import routers.media as media_router
import routers.planista as planista_router
import routers.recipes as recipes_router
import services.uploads as uploads
from services.planner.fs_browse import browse_directory
from services.planner.ingest import scan_pdf_folder
from services.runtime_env import (
    docs_enabled,
    fastapi_docs_kwargs,
    is_local_mode,
    path_allowed_for_scan,
)
from services.uploads import UploadRejected, UploadSizeLimitMiddleware, stage_pdf_uploads

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"x" * 2000
THUMB_NAME = "abcdef0123456789_v7.png"


def _call(app, method, path, headers=None, cookie=None):
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookie:
        raw_headers.append((b"cookie", cookie.encode()))
    path_only, _, query = path.partition("?")
    scope = {
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
        "path": path_only, "raw_path": path_only.encode(),
        "query_string": query.encode(), "root_path": "", "headers": raw_headers,
        "client": ("testclient", 50000), "server": ("testserver", 80),
    }
    sent, request_sent = [], False

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        # FileResponse nasłuchuje disconnectu równolegle z wysyłką pliku —
        # natychmiastowy disconnect ucinałby streaming w teście.
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    resp_headers = {}
    for m in sent:
        if m["type"] == "http.response.start":
            for k, v in m.get("headers", []):
                resp_headers.setdefault(k.decode().lower(), []).append(v.decode())
    return status, resp_headers, body


@pytest.fixture()
def server_env(tmp_path, monkeypatch):
    """Tryb serwerowy: brak trybu lokalnego, dane w tmp, miniatura na dysku."""
    monkeypatch.delenv("PULSE_LOCAL_MODE", raising=False)
    monkeypatch.delenv("PULSE_ENABLE_DOCS", raising=False)
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("PULSE_DATA_DIR", str(tmp_path / "data"))
    thumbs = tmp_path / "data" / "planner_thumbs"
    thumbs.mkdir(parents=True)
    (thumbs / THUMB_NAME).write_bytes(PNG_BYTES)

    db_path = tmp_path / "pulse.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " username TEXT UNIQUE NOT NULL, role TEXT NOT NULL, password TEXT)"
    )
    conn.executemany(
        "INSERT INTO users (username, role, password) VALUES (?, ?, 'x')",
        [("planista1", "planista"), ("szef", "admin"), ("drukarz1", "drukarz")],
    )
    conn.commit()
    conn.close()

    def fake_get_db_raw():
        c = sqlite3.connect(db_path)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(dependencies, "_get_db_raw", fake_get_db_raw)

    app = FastAPI(**fastapi_docs_kwargs())
    app.include_router(media_router.router)

    @app.get("/login-sim/{username}")
    def login_sim(username: str, request: Request):
        request.session["username"] = username
        return JSONResponse({"ok": True})

    app.add_middleware(SessionMiddleware, secret_key="test-secret")

    def login(username):
        status, headers, _ = _call(app, "GET", f"/login-sim/{username}")
        assert status == 200
        for value in headers.get("set-cookie", []):
            if value.startswith("session="):
                return value.split(";", 1)[0]
        raise AssertionError("brak cookie sesji")

    return app, login, tmp_path


# ==================== miniatury ====================


def test_thumbnail_rejected_without_login(server_env):
    app, _login, _ = server_env
    status, _, body = _call(app, "GET", f"/media/planner_thumbs/{THUMB_NAME}")
    assert status == 403
    assert PNG_BYTES[:20] not in body


def test_thumbnail_legacy_static_url_also_protected(server_env):
    app, _login, _ = server_env
    status, _, body = _call(app, "GET", f"/static/planner_thumbs/{THUMB_NAME}")
    assert status == 403
    assert PNG_BYTES[:20] not in body


def test_media_route_wins_over_static_mount(server_env, tmp_path):
    """Jak w main.py: router media przed mountem /static — legacy URL
    miniaturek nie omija logowania, zwykłe statyki działają publicznie."""
    from fastapi.staticfiles import StaticFiles

    _app, _login, _ = server_env
    static_dir = tmp_path / "static"
    (static_dir / "planner_thumbs").mkdir(parents=True)
    (static_dir / "planner_thumbs" / THUMB_NAME).write_bytes(PNG_BYTES)
    (static_dir / "logo.txt").write_bytes(b"logo")

    app = FastAPI(**fastapi_docs_kwargs())
    app.include_router(media_router.router)

    @app.get("/login-sim/{username}")
    def login_sim(username: str, request: Request):
        request.session["username"] = username
        return JSONResponse({"ok": True})

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    app.add_middleware(SessionMiddleware, secret_key="test-secret")

    status, _, body = _call(app, "GET", f"/static/planner_thumbs/{THUMB_NAME}")
    assert status == 403
    assert PNG_BYTES[:20] not in body
    status, _, body = _call(app, "GET", "/static/logo.txt")
    assert status == 200 and body == b"logo"


@pytest.mark.parametrize("username", ["planista1", "szef"])
def test_thumbnail_works_for_planner_roles(server_env, username):
    app, login, _ = server_env
    cookie = login(username)
    status, headers, body = _call(
        app, "GET", f"/media/planner_thumbs/{THUMB_NAME}", cookie=cookie
    )
    assert status == 200
    assert body == PNG_BYTES
    assert "image/png" in headers["content-type"][0]


def test_thumbnail_denied_for_other_role(server_env):
    app, login, _ = server_env
    cookie = login("drukarz1")
    status, _, body = _call(
        app, "GET", f"/media/planner_thumbs/{THUMB_NAME}", cookie=cookie
    )
    assert status == 403
    assert PNG_BYTES[:20] not in body


def test_thumbnail_open_in_local_mode(server_env, monkeypatch):
    """Program lokalny offline bez logowania działa jak dotychczas."""
    app, _login, _ = server_env
    monkeypatch.setenv("PULSE_LOCAL_MODE", "1")
    status, _, body = _call(app, "GET", f"/media/planner_thumbs/{THUMB_NAME}")
    assert status == 200
    assert body == PNG_BYTES


def test_local_mode_never_on_render(server_env, monkeypatch):
    monkeypatch.setenv("PULSE_LOCAL_MODE", "1")
    monkeypatch.setenv("RENDER", "true")
    assert is_local_mode() is False
    assert docs_enabled() is False


# ==================== /docs ====================


def test_docs_unavailable_publicly(server_env):
    app, _login, _ = server_env
    for path in ("/docs", "/redoc", "/openapi.json"):
        status, _, _ = _call(app, "GET", path)
        assert status == 404, path


def test_docs_available_in_local_mode(server_env, monkeypatch):
    monkeypatch.setenv("PULSE_LOCAL_MODE", "1")
    app = FastAPI(**fastapi_docs_kwargs())

    @app.get("/ping")
    def ping():
        return {"ok": True}

    status, _, _ = _call(app, "GET", "/docs")
    assert status == 200
    status, _, _ = _call(app, "GET", "/openapi.json")
    assert status == 200


# ==================== skan folderu PDF ====================


@pytest.fixture()
def scan_env(server_env, monkeypatch):
    _app, _login, tmp_path = server_env
    base = tmp_path / "pdf_base"
    (base / "podfolder").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "tajny.pdf").write_bytes(b"%PDF-1.4 test")
    monkeypatch.setenv("PLANNER_PDF_ROOT", str(base))
    return base, outside, tmp_path


def test_scan_path_inside_base_allowed(scan_env):
    base, _outside, _ = scan_env
    assert path_allowed_for_scan(str(base)) is True
    assert path_allowed_for_scan(str(base / "podfolder")) is True


def test_scan_traversal_and_absolute_outside_rejected(scan_env):
    base, outside, _ = scan_env
    assert path_allowed_for_scan(str(base / ".." / "outside")) is False
    assert path_allowed_for_scan(str(outside)) is False
    assert path_allowed_for_scan("/etc") is False
    assert browse_directory(str(outside))["ok"] is False
    assert browse_directory(str(base))["ok"] is True


def test_scan_symlink_escape_rejected(scan_env):
    base, outside, _ = scan_env
    link = base / "link_out"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("brak symlinków w tym środowisku")
    assert path_allowed_for_scan(str(link)) is False


def _scan_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    cur.execute(
        "CREATE TABLE pdf_ingest_files (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " file_path TEXT NOT NULL UNIQUE, file_name TEXT NOT NULL, file_hash TEXT,"
        " file_mtime REAL, file_size INTEGER, status TEXT NOT NULL DEFAULT 'pending',"
        " file_blob BLOB, last_error TEXT, scanned_at TIMESTAMP)"
    )
    return conn, cur


def test_scan_folder_outside_base_blocked_without_side_effect(scan_env, monkeypatch):
    _base, outside, _ = scan_env
    monkeypatch.setattr(
        "services.planner.job_link.link_production_plans", lambda cur: {"linked": 0}
    )
    conn, cur = _scan_conn()
    summary = scan_pdf_folder(cur, str(outside), process=False, requeue_weak=False)
    assert summary.blocked_root is True
    assert summary.scanned == 0
    cur.execute("SELECT COUNT(*) AS n FROM pdf_ingest_files")
    assert cur.fetchone()["n"] == 0
    conn.close()


def test_scan_folder_inside_base_works(scan_env, monkeypatch):
    base, _outside, _ = scan_env
    (base / "job.pdf").write_bytes(b"%PDF-1.4 test")
    monkeypatch.setattr(
        "services.planner.job_link.link_production_plans", lambda cur: {"linked": 0}
    )
    conn, cur = _scan_conn()
    summary = scan_pdf_folder(cur, str(base), process=False, requeue_weak=False)
    assert summary.blocked_root is False
    assert summary.new_pending == 1
    conn.close()


def test_scan_any_folder_in_local_mode(scan_env, monkeypatch):
    _base, outside, _ = scan_env
    monkeypatch.setenv("PULSE_LOCAL_MODE", "1")
    assert path_allowed_for_scan(str(outside)) is True
    assert browse_directory(str(outside))["ok"] is True


# ==================== uploady ====================


def _upload(name: str, data: bytes) -> UploadFile:
    return UploadFile(filename=name, file=BytesIO(data))


def test_pdf_upload_over_limit_rejected_no_partial_save(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "pdf_max_bytes", lambda: 1024)
    staging = tmp_path / "staging"
    good = _upload("dobry.pdf", b"%PDF-1.4 " + b"x" * 100)
    big = _upload("duzy.pdf", b"%PDF-1.4 " + b"x" * 5000)
    with pytest.raises(UploadRejected, match="przekracza limit"):
        asyncio.run(stage_pdf_uploads([good, big], staging))
    # Brak zapisu częściowego: ani docelowych, ani tymczasowych plików.
    assert list(staging.iterdir()) == []


def test_pdf_upload_bad_type_and_bad_signature_rejected(tmp_path):
    staging = tmp_path / "staging"
    with pytest.raises(UploadRejected, match="niedozwolony typ"):
        asyncio.run(stage_pdf_uploads([_upload("wirus.exe", b"MZ....")], staging))
    with pytest.raises(UploadRejected, match="nie jest prawidłowym PDF"):
        asyncio.run(stage_pdf_uploads([_upload("udawany.pdf", b"to nie pdf")], staging))
    assert list(staging.iterdir()) == []


def test_pdf_upload_too_many_files_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "PDF_MAX_FILES", 2)
    files = [_upload(f"a{i}.pdf", b"%PDF-1.4 x") for i in range(3)]
    with pytest.raises(UploadRejected, match="Za dużo plików"):
        asyncio.run(stage_pdf_uploads(files, tmp_path / "staging"))


def test_planista_upload_pdfs_bad_file_rejects_whole_batch(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    monkeypatch.setattr(planista_router, "planner_upload_dir", lambda: staging)
    request = Request({"type": "http", "method": "POST", "path": "/planista/upload-pdfs",
                       "headers": [], "query_string": b"", "server": ("t", 80),
                       "client": ("t", 1), "scheme": "http"})
    files = [
        _upload("dobry.pdf", b"%PDF-1.4 " + b"x" * 100),
        _upload("zly.txt", b"tekst"),
    ]
    response = asyncio.run(
        planista_router.planista_upload_pdfs(
            request, {"username": "p", "role": "planista"}, object(), files
        )
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert not staging.exists() or list(staging.iterdir()) == []


class _Conn:
    def cursor(self):
        return object()

    def commit(self):
        pass

    def rollback(self):
        pass


def _bare_request(path: str) -> Request:
    return Request({"type": "http", "method": "POST", "path": path,
                    "headers": [], "query_string": b"", "server": ("t", 80),
                    "client": ("t", 1), "scheme": "http", "session": {}})


def test_admin_import_polimery_bad_type_rejected():
    response = admin_router.import_polimery(
        _bare_request("/admin/import_polimery"),
        _upload("polimery.xlsx", b"PK\x03\x04dane"),
        {"username": "admin"},
        _Conn(),
    )
    assert response.status_code == 303
    assert "niedozwolony typ" in unquote(response.headers["location"])


def test_admin_import_plany_bad_signature_rejected():
    response = admin_router.import_plany(
        _bare_request("/admin/import_plany"),
        _upload("plan.xlsx", b"to nie jest excel"),
        {"username": "admin"},
        _Conn(),
    )
    assert response.status_code == 303
    assert "nie jest prawidłowym plikiem Excel" in unquote(response.headers["location"])


def test_recipe_import_over_limit_and_bad_type_rejected(monkeypatch):
    called = []
    monkeypatch.setattr(
        recipes_router, "import_files", lambda *a, **k: called.append(1)
    )
    monkeypatch.setenv("PULSE_UPLOAD_RECIPE_MAX_MB", "1")
    big = _upload("Recipe.txt", b"a,b,c\n" * 300_000)  # ~1,8 MB > limit 1 MB
    response = asyncio.run(
        recipes_router.admin_recipe_import_v2(
            _bare_request("/admin/receptury/import"),
            {"username": "admin"},
            _Conn(),
            [big],
        )
    )
    assert response.status_code == 303
    assert "przekracza limit" in unquote(response.headers["location"])
    assert called == []

    bad = _upload("receptury.exe", b"MZ....")
    response = asyncio.run(
        recipes_router.admin_recipe_import_v2(
            _bare_request("/admin/receptury/import"),
            {"username": "admin"},
            _Conn(),
            [bad],
        )
    )
    assert response.status_code == 303
    assert "niedozwolony typ" in unquote(response.headers["location"])
    assert called == []


def test_upload_size_middleware_rejects_huge_content_length():
    app = FastAPI()

    @app.post("/admin/import_polimery")
    def dummy():
        return {"ok": True}

    app.add_middleware(UploadSizeLimitMiddleware)
    status, _, body = _call(
        app, "POST", "/admin/import_polimery",
        headers={"content-length": str(500 * 1024 * 1024)},
    )
    assert status == 413
    assert "przekracza limit" in body.decode("utf-8")
