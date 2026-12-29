"""
Router: panel admina — zarządzanie użytkownikami, import danych, ustawienia powiadomień.
"""
import csv
import io
import logging
import os

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.requests import Request

from db_compat import INTEGRITY_ERRORS
from dependencies import get_db, require_admin, require_manager_or_admin
from helpers import (
    NOTIFICATION_EVENT_LABELS,
    dodaj_operacje,
    edit_password_is_set,
    render_template,
)
from services.planner.cleanup import clear_pdf_imports, clear_queued_plans, remove_files
from services.planner.fs_browse import normalize_folder_path
from services.planner.ingest import (
    ingest_status_counts,
    pending_ingest_count,
    process_ingest_queue,
    scan_pdf_folder,
)
from services.planner.lub_import import (
    build_lub_wykaz_csv,
    import_lub_wykaz_bytes,
    lub_import_status,
)
from services.planner.settings import get_planner_setting, set_planner_setting
from services.security import hash_password, verify_password

router = APIRouter(prefix="/admin")
logger = logging.getLogger(__name__)


def _wants_json(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return "application/json" in accept or request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _pdf_scan_payload(cur, summary) -> dict:
    counts = ingest_status_counts(cur)
    return {
        "ok": True,
        "message": summary.as_text(),
        "scanned": summary.scanned,
        "new_pending": summary.new_pending,
        "unchanged": summary.unchanged,
        "processed": summary.processed,
        "failed": summary.failed + summary.errors,
        "pending": counts.get("pending", 0),
        "done": counts.get("done", 0),
        "error": counts.get("error", 0),
    }


@router.get("")
def admin_panel(
    request: Request,
    admin=Depends(require_admin),
    error: str = Query(None),
    success: str = Query(None),
    pdf_page: int = Query(1, ge=1),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    cur.execute("SELECT id, username, role FROM users ORDER BY role DESC, username")
    users = cur.fetchall()
    cur.execute("SELECT name, start_time, end_time FROM shifts ORDER BY start_time")
    shifts = cur.fetchall()
    cur.execute("SELECT event_key, enabled FROM notification_settings")
    settings_map = {r["event_key"]: bool(r["enabled"]) for r in cur.fetchall()}
    notification_prefs = [
        {"key": k, "label": v, "enabled": settings_map.get(k, True)}
        for k, v in NOTIFICATION_EVENT_LABELS.items()
    ]
    pdf_errors = []
    try:
        cur.execute(
            """
            SELECT file_name, last_error, processed_at
            FROM pdf_ingest_files
            WHERE status='error' AND last_error IS NOT NULL
            ORDER BY id DESC
            LIMIT 8
            """
        )
        for r in cur.fetchall():
            try:
                pdf_errors.append(
                    {
                        "file_name": r["file_name"] if hasattr(r, "keys") else r[0],
                        "last_error": r["last_error"] if hasattr(r, "keys") else r[1],
                        "processed_at": r["processed_at"] if hasattr(r, "keys") else r[2],
                    }
                )
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pdf_errors = []
    pdf_page_size = 100
    cur.execute(
        """
        SELECT i.id AS ingest_id, i.file_name, i.status AS ingest_status,
               i.last_error, i.processed_at, i.color_job_id,
               j.order_number, j.artwork_number, j.order_name, j.color_count,
               j.extraction_status, j.extraction_method, j.thumbnail_path
        FROM pdf_ingest_files i
        LEFT JOIN color_jobs j ON j.id = i.color_job_id
        ORDER BY i.id DESC
        LIMIT ? OFFSET ?
        """,
        (pdf_page_size + 1, (pdf_page - 1) * pdf_page_size),
    )
    pdf_imports = cur.fetchall()
    pdf_imports_has_next = len(pdf_imports) > pdf_page_size
    pdf_imports = pdf_imports[:pdf_page_size]
    context = {
        "users": users,
        "shifts": shifts,
        "notification_prefs": notification_prefs,
        "edit_password_set": edit_password_is_set(cur),
        "user": {"username": request.session.get("username"), "role": request.session.get("role")},
        "planner_pdf_root": get_planner_setting(cur, "planner_pdf_root"),
        "planner_last_scan": get_planner_setting(cur, "planner_last_scan_at"),
        "planner_last_summary": get_planner_setting(cur, "planner_last_scan_summary"),
        "lub_status": lub_import_status(cur),
        "pdf_ingest": ingest_status_counts(cur),
        "pdf_errors": pdf_errors,
        "pdf_imports": pdf_imports,
        "pdf_page": pdf_page,
        "pdf_imports_has_next": pdf_imports_has_next,
    }
    if error:
        context["error"] = error
    if success:
        context["success"] = success
    return render_template("admin_panel.html", context)


@router.get("/planner-pdf/{ingest_id}")
def admin_planner_pdf(
    ingest_id: int,
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    """Udostępnia PDF z lokalnego dysku lub blobu tylko administratorowi."""

    from services.planner.pdf_blobs import materialize_pdf

    cur = conn.cursor()
    cur.execute(
        "SELECT file_path, file_name FROM pdf_ingest_files WHERE id=?",
        (ingest_id,),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Nie znaleziono importu PDF")
    file_path = row["file_path"] if hasattr(row, "keys") else row[0]
    file_name = row["file_name"] if hasattr(row, "keys") else row[1]
    try:
        path = materialize_pdf(
            cur,
            ingest_id=ingest_id,
            file_path=str(file_path),
            file_name=str(file_name) if file_name else None,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Plik PDF jest niedostępny") from exc
    response = FileResponse(
        path,
        media_type="application/pdf",
        filename=os.path.basename(str(file_name or path.name)),
        content_disposition_type="inline",
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@router.post("/planner-assign-artwork")
def admin_planner_assign_artwork(
    ingest_id: int = Form(...),
    artwork_number: str = Form(""),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    """Ręcznie zapisuje artwork PDF i odświeża powiązania z planami."""

    from urllib.parse import quote

    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT i.color_job_id, j.id AS existing_job_id
            FROM pdf_ingest_files i
            LEFT JOIN color_jobs j ON j.id = i.color_job_id
            WHERE i.id=?
            """,
            (ingest_id,),
        )
        row = cur.fetchone()
        if not row:
            return RedirectResponse(
                "/admin?error=Nie+znaleziono+importu+PDF",
                status_code=303,
            )
        job_id = row["color_job_id"] if hasattr(row, "keys") else row[0]
        if not job_id:
            return RedirectResponse(
                "/admin?error=Ten+PDF+nie+ma+jeszcze+wyniku+ekstrakcji",
                status_code=303,
            )
        existing_job_id = (
            row["existing_job_id"] if hasattr(row, "keys") else row[1]
        )
        if not existing_job_id:
            return RedirectResponse(
                "/admin?error=Nie+znaleziono+rekordu+ekstrakcji+PDF",
                status_code=303,
            )
        artwork = artwork_number.strip() or None
        cur.execute(
            """
            UPDATE color_jobs
            SET artwork_number=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (artwork, int(job_id)),
        )
        from services.planner.job_link import link_production_plans

        report = link_production_plans(cur)
        conn.commit()
        message = (
            f"Zapisano artwork PDF; powiązano {report['linked']} planów "
            f"(sprawdzono {report['checked']})."
        )
        return RedirectResponse(f"/admin?success={quote(message)}", status_code=303)
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        logger.exception("Nie udało się przypisać numeru artwork do PDF")
        return RedirectResponse(
            f"/admin?error={quote('Przypisanie artwork nieudane: ' + str(exc)[:200])}",
            status_code=303,
        )


@router.post("/add_operator")
def add_operator(request: Request, username: str = Form(...), admin=Depends(require_admin)):
    return RedirectResponse("/admin?error=U%C5%BCyj+formularza+dodawania+u%C5%BCytkownika", status_code=303)


@router.post("/add_user")
def add_user(
    request: Request,
    username: str = Form(...),
    role: str = Form(...),
    password: str = Form(""),
    confirm_password: str = Form(""),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    if role not in ["drukarz", "operator_przewijarki", "operator_mieszalni", "prepress", "manager", "admin", "planista"]:
        return RedirectResponse("/admin?error=Nieprawid%C5%82owa+rola", status_code=303)
    if not password or not confirm_password or password != confirm_password:
        return RedirectResponse("/admin?error=Has%C5%82a+niezgodne+lub+puste", status_code=303)
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO users (username, role, password) VALUES (?, ?, ?)",
            (username, role, hash_password(password)),
        )
        conn.commit()
    except INTEGRITY_ERRORS:
        return RedirectResponse("/admin?error=U%C5%BCytkownik+ju%C5%BC+istnieje", status_code=303)
    return RedirectResponse("/admin?success=U%C5%BCytkownik+dodany", status_code=303)


@router.post("/notification-settings")
async def admin_notification_settings(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    form = await request.form()
    cur = conn.cursor()
    for key in NOTIFICATION_EVENT_LABELS:
        enabled = 1 if form.get(key) == "on" else 0
        cur.execute("UPDATE notification_settings SET enabled=? WHERE event_key=?", (enabled, key))
    conn.commit()
    return RedirectResponse("/admin?success=Zapisano+ustawienia+powiadomie%C5%84", status_code=303)


@router.post("/delete_user")
def delete_user(
    request: Request,
    user_id: int = Form(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    cur.execute("SELECT role FROM users WHERE id=?", (user_id,))
    user = cur.fetchone()
    if user and user["role"] != "admin":
        cur.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.commit()
    return RedirectResponse("/admin", status_code=303)


@router.post("/change_password")
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    cur.execute("SELECT password FROM users WHERE username=? AND role='admin'", (admin["username"],))
    db_user = cur.fetchone()
    if db_user and new_password and verify_password(current_password, db_user["password"]):
        cur.execute(
            "UPDATE users SET password=? WHERE username=? AND role='admin'",
            (hash_password(new_password), admin["username"]),
        )
        conn.commit()
    return RedirectResponse("/admin", status_code=303)


@router.post("/set-edit-password")
def set_edit_password(
    request: Request,
    new_edit_password: str = Form(...),
    confirm_edit_password: str = Form(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    if not new_edit_password or new_edit_password != confirm_edit_password:
        return RedirectResponse("/admin?error=Has%C5%82a+niezgodne", status_code=303)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO system_settings (key, value) VALUES ('edit_password', ?)",
        (hash_password(new_edit_password),),
    )
    conn.commit()
    return RedirectResponse("/admin?success=Has%C5%82o+korekty+zmienione", status_code=303)


@router.post("/import_farby")
def import_farby(
    request: Request,
    plik: UploadFile = File(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    """CSV (stary) albo Excel Magazyn_farb_resztkowych (.xlsx/.xlsm) — replace żywego stanu."""

    from urllib.parse import quote

    from services.uploads import (
        UploadRejected,
        collect_single_sync,
        csv_max_bytes,
        excel_max_bytes,
    )

    # P4: typ/rozmiar walidowane przed importem (wcześniej dowolny plik
    # nie-Excel był traktowany jak CSV, bez limitu rozmiaru).
    try:
        _name, raw, ext = collect_single_sync(
            plik,
            label="importu farb",
            allowed_by_ext={
                ".xlsx": ("excel", excel_max_bytes()),
                ".xlsm": ("excel", excel_max_bytes()),
                ".csv": ("text", csv_max_bytes()),
            },
        )
    except UploadRejected as exc:
        return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)
    cur = conn.cursor()
    try:
        if ext in (".xlsx", ".xlsm"):
            from services.magazyn_import import import_magazyn_excel

            report = import_magazyn_excel(
                cur,
                raw,
                imported_by=request.session.get("username") or "admin",
            )
            if report.errors:
                conn.rollback()
                return RedirectResponse(
                    f"/admin?error={quote(report.errors[0])}",
                    status_code=303,
                )
            try:
                from services.recipes.jobs import enqueue_rebuild, start_job_thread

                job = enqueue_rebuild(cur, actor=request.session.get("username") or "admin")
                conn.commit()
                start_job_thread(int(job["id"]))
            except Exception:  # noqa: BLE001
                conn.commit()
            conn.commit()
            return RedirectResponse(
                f"/admin?success={quote(report.as_text())}",
                status_code=303,
            )

        from services.magazyn_import import ensure_farby_artwork_column

        ensure_farby_artwork_column(cur)
        content = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(content))
        count = 0
        for row in reader:
            pantone = row.get("pantone") or row.get("pantone".upper()) or row.get("PANTONE")
            lub = row.get("lub", "")
            polka = row.get("polka", "")
            artwork = row.get("artwork", "") or row.get("Artwork", "")
            waga = row.get("waga")
            data_produkcji = row.get("data_produkcji") or row.get("data_produkcji".replace("_", ""))
            if not pantone or not waga or not data_produkcji:
                continue
            try:
                waga_val = float(waga)
            except ValueError:
                continue
            cur.execute(
                "INSERT INTO farby (pantone, lub, artwork, polka, waga, status, data_produkcji) VALUES (?, ?, ?, ?, ?, 'dostepna', ?)",
                (pantone, lub, artwork or None, polka, waga_val, data_produkcji),
            )
            dodaj_operacje(cur, "przyjęcie", pantone, str(waga_val), polka, "", cur.lastrowid)
            count += 1
        lub_msg = ""
        try:
            from services.magazyn_lub import link_warehouse_lub, lub_link_summary

            lub_msg = " · " + lub_link_summary(link_warehouse_lub(cur))
        except Exception:  # noqa: BLE001
            pass
        conn.commit()
        return RedirectResponse(f"/admin?success={quote(f'Zaimportowano {count} farb' + lub_msg)}", status_code=303)
    except Exception as e:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return RedirectResponse(f"/admin?error={quote('Błąd importu farb: ' + str(e)[:200])}", status_code=303)


@router.post("/import_polimery")
def import_polimery(
    request: Request,
    plik: UploadFile = File(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    from urllib.parse import quote

    from services.uploads import UploadRejected, collect_single_sync, csv_max_bytes

    # P4: tylko CSV tekstowy do limitu rozmiaru (wcześniej dowolny plik).
    try:
        _name, raw, _ext = collect_single_sync(
            plik,
            label="importu polimerów",
            allowed_by_ext={".csv": ("text", csv_max_bytes())},
        )
    except UploadRejected as exc:
        return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)
    try:
        content = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(content))
        cur = conn.cursor()
        count = 0
        for row in reader:
            lub = row.get("lub") or row.get("LUB")
            kolor = row.get("kolor") or row.get("Kolor")
            lokalizacja = row.get("lokalizacja", "")
            data_waznosci = row.get("data_waznosci") or row.get("data_waznosci".replace("_", ""))
            uwagi = row.get("uwagi", "")
            if not lub or not kolor:
                continue
            cur.execute(
                "INSERT INTO polymers (lub, kolor, status, lokalizacja, data_waznosci, uwagi) VALUES (?, ?, 'dostepna', ?, ?, ?)",
                (lub, kolor, lokalizacja, data_waznosci, uwagi),
            )
            new_id = cur.lastrowid
            cur.execute(
                "INSERT INTO polymer_operations (typ, polymer_id, lokalizacja, uwagi) VALUES ('przyjęcie', ?, ?, ?)",
                (new_id, lokalizacja, f"Import CSV: LUB={lub}, kolor={kolor}"),
            )
            count += 1
        conn.commit()
        return RedirectResponse(f"/admin?success=Zaimportowano+{count}+polimerów", status_code=303)
    except Exception as e:
        return RedirectResponse(f"/admin?error=Błąd+importu+polimerów:+{str(e)}", status_code=303)


@router.post("/planner-scan")
def admin_planner_scan(
    request: Request,
    folder: str = Form(...),
    save_as_root: str = Form(""),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    from urllib.parse import quote

    cur = conn.cursor()
    folder = normalize_folder_path(folder)
    if not folder:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Podaj folder PDF"}, status_code=400)
        return RedirectResponse("/admin?error=Podaj+folder+PDF", status_code=303)
    # P4: nie zapisuj ani nie skanuj folderu poza katalogiem bazowym
    # (tryb serwerowy; lokalnie dowolny folder jak dotychczas).
    from services.runtime_env import SCAN_BLOCKED_MESSAGE, path_allowed_for_scan

    if not path_allowed_for_scan(folder):
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": SCAN_BLOCKED_MESSAGE}, status_code=400)
        return RedirectResponse(f"/admin?error={quote(SCAN_BLOCKED_MESSAGE)}", status_code=303)
    try:
        if save_as_root in ("1", "on", "true"):
            set_planner_setting(cur, "planner_pdf_root", folder)
            conn.commit()
        # Rejestracja + krótka partia OCR na webie (ten sam dysk co pliki).
        summary = scan_pdf_folder(cur, folder, process=False, requeue_weak=True)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": f"Skan PDF nieudany: {str(exc)[:200]}"}, status_code=500)
        return RedirectResponse(
            f"/admin?error={quote('Skan PDF nieudany: ' + str(exc)[:200])}",
            status_code=303,
        )

    if summary.missing_root or summary.blocked_root:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": summary.as_text()}, status_code=400)
        return RedirectResponse(f"/admin?error={quote(summary.as_text())}", status_code=303)
    pending = pending_ingest_count(cur)
    msg = summary.as_text()
    if pending:
        msg += f" · w kolejce pozostało {pending} PDF"
        if _wants_json(request):
            payload = _pdf_scan_payload(cur, summary)
            payload["message"] = msg
            return JSONResponse(payload)
        return RedirectResponse(
            f"/admin?success={quote('Skan PDF: ' + msg)}",
            status_code=303,
        )
    if _wants_json(request):
        payload = _pdf_scan_payload(cur, summary)
        payload["message"] = msg
        return JSONResponse(payload)
    return RedirectResponse(f"/admin?success={quote('Skan PDF: ' + msg)}", status_code=303)


@router.post("/planner-process-batch")
def admin_planner_process_batch(
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    """Kolejna partia OCR na webie (krótka, żeby nie ubić całego serwisu)."""

    from services.planner.job_link import link_production_plans
    from services.planner.ocr_lock import try_ocr_lock
    from services.planner.settings import set_planner_setting

    cur = conn.cursor()
    counts = ingest_status_counts(cur)
    if counts.get("pending", 0) <= 0:
        return {
            "ok": True,
            "busy": False,
            "processed": 0,
            "failed": 0,
            "pending": 0,
            "done": counts.get("done", 0),
            "error": counts.get("error", 0),
        }

    with try_ocr_lock(timeout=0.05) as acquired:
        if not acquired:
            return {
                "ok": True,
                "busy": True,
                "processed": 0,
                "failed": 0,
                "pending": counts.get("pending", 0),
                "done": counts.get("done", 0),
                "error": counts.get("error", 0),
            }
        try:
            result = process_ingest_queue(cur, limit=4, max_seconds=40.0)
            link_report = link_production_plans(cur)
            counts = ingest_status_counts(cur)
            set_planner_setting(
                cur,
                "planner_last_scan_summary",
                (
                    f"partia=+{result['processed']}/err={result['failed']}"
                    f" · pending={counts.get('pending', 0)}"
                    f" · done={counts.get('done', 0)}"
                    f" · link+={link_report.get('linked', 0)}"
                ),
            )
            conn.commit()
            return {
                "ok": True,
                "busy": False,
                "processed": result["processed"],
                "failed": result["failed"],
                "pending": counts.get("pending", 0),
                "done": counts.get("done", 0),
                "error": counts.get("error", 0),
            }
        except Exception as exc:  # noqa: BLE001
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            return {
                "ok": False,
                "error": str(exc)[:240],
                "pending": pending_ingest_count(cur),
                "busy": False,
            }


@router.post("/planner-relink")
def admin_planner_relink(
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    """Ponownie dopasowuje plany do istniejących rekordów ekstrakcji bez OCR PDF."""

    from urllib.parse import quote

    from services.planner.job_link import link_production_plans

    cur = conn.cursor()
    try:
        report = link_production_plans(cur)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        logger.exception("Nie udało się ponownie dopasować planów do ekstrakcji PDF")
        return RedirectResponse(
            f"/admin?error={quote('Ponowne dopasowanie nieudane: ' + str(exc)[:200])}",
            status_code=303,
        )

    message = (
        f"Sprawdzono {report['checked']} planów; "
        f"powiązano {report['linked']}, odświeżono {report['refreshed']}, "
        f"odłączono {report['unlinked']} niepasujących."
    )
    return RedirectResponse(f"/admin?success={quote(message)}", status_code=303)


@router.post("/planner-cleanup")
def admin_planner_cleanup(
    action: str = Form(...),
    confirm: str = Form(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    from urllib.parse import quote

    if action not in {"plans", "pdfs"}:
        return RedirectResponse(
            "/admin?error=Nieprawid%C5%82owy+zakres+czyszczenia",
            status_code=303,
        )
    if confirm != "1":
        return RedirectResponse(
            "/admin?error=Potwierd%C5%BA+czyszczenie",
            status_code=303,
        )

    cur = conn.cursor()
    try:
        if action == "plans":
            result = clear_queued_plans(cur)
            conn.commit()
            message = (
                f"Usunięto {result['deleted_plans']} planów oczekujących i "
                f"{result['deleted_drafts']} otwartych draftów. "
                f"Zachowano {result['retained_linked_plans']} planów powiązanych z historią."
            )
        else:
            from services.planner.ocr_lock import try_ocr_lock

            with try_ocr_lock(timeout=0.05) as acquired:
                if not acquired:
                    return RedirectResponse(
                        "/admin?error=Trwa+przetwarzanie+PDF%3B+spr%C3%B3buj+ponownie",
                        status_code=303,
                    )
                result = clear_pdf_imports(cur)
                conn.commit()
                source_files = remove_files(result["source_paths"], ".pdf")
                thumbnail_files = remove_files(result["thumbnail_paths"], ".png")
            file_errors = source_files["errors"] + thumbnail_files["errors"]
            for error in file_errors:
                logger.warning("Nie udało się usunąć pliku powiązanego z PDF: %s", error)
            message = (
                f"Usunięto {result['deleted_ingest_records']} wpisów PDF i "
                f"{result['deleted_jobs']} rekordów ekstrakcji; usunięto "
                f"{source_files['removed']} plików PDF i {thumbnail_files['removed']} miniaturek. "
                f"Zachowano {result['preserved_excel_jobs']} współdzielonych wpisów z importu Excel."
            )
            if file_errors:
                message += f" Nie udało się usunąć {len(file_errors)} plików."
            if source_files["missing"]:
                message += f" Brakujących plików źródłowych: {source_files['missing']}."
        return RedirectResponse(f"/admin?success={quote(message)}", status_code=303)
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        logger.exception("Czyszczenie danych planisty nie powiodło się")
        return RedirectResponse(
            f"/admin?error={quote('Czyszczenie nieudane: ' + str(exc)[:220])}",
            status_code=303,
        )


@router.post("/upload-pdfs")
async def admin_upload_pdfs(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    files: list[UploadFile] = File(...),
):
    """Wgrywa PDF i odpala krótką partię OCR na tym samym webie (punkt wyjścia)."""

    from urllib.parse import quote

    from services.runtime_env import planner_upload_dir
    from services.uploads import UploadRejected, stage_pdf_uploads

    # P4: cała paczka walidowana (typ/sygnatura/rozmiar/liczba) do
    # plików tymczasowych; pod docelowe nazwy trafia dopiero komplet —
    # odrzucenie = brak zapisu częściowego.
    staging = planner_upload_dir()
    try:
        staged = await stage_pdf_uploads(files, staging)
    except UploadRejected as exc:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)
    try:
        for safe_name, tmp_path in staged:
            os.replace(tmp_path, staging / safe_name)
        saved = len(staged)

        cur = conn.cursor()
        set_planner_setting(cur, "planner_pdf_root", str(staging))
        # OCR na webie — ten sam dysk co upload (jak wcześniej, gdy importy działały).
        summary = scan_pdf_folder(cur, str(staging), process=False, requeue_weak=False)
        conn.commit()
        pending = pending_ingest_count(cur)
        msg = f"Wgrano {saved} PDF. {summary.as_text()}"
        if pending:
            msg += f" · w kolejce pozostało {pending} PDF"
            if _wants_json(request):
                payload = _pdf_scan_payload(cur, summary)
                payload["message"] = msg
                payload["uploaded"] = saved
                return JSONResponse(payload)
            return RedirectResponse(
                f"/admin?success={quote(msg)}",
                status_code=303,
            )
        if _wants_json(request):
            payload = _pdf_scan_payload(cur, summary)
            payload["message"] = msg
            payload["uploaded"] = saved
            return JSONResponse(payload)
        return RedirectResponse(f"/admin?success={quote(msg)}", status_code=303)
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": f"Upload PDF nieudany: {str(exc)[:220]}"}, status_code=500)
        return RedirectResponse(
            f"/admin?error={quote('Upload PDF nieudany: ' + str(exc)[:220])}",
            status_code=303,
        )


@router.post("/import_plany")
def import_plany(
    request: Request,
    plik: UploadFile = File(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    from urllib.parse import quote

    from services.uploads import (
        UploadRejected,
        collect_single_sync,
        excel_max_bytes,
    )

    # P4: rozszerzenie + sygnatura Excela + limit rozmiaru przed importem.
    try:
        filename, content, _ext = collect_single_sync(
            plik,
            label="importu planów",
            allowed_by_ext={
                ".xlsx": ("excel", excel_max_bytes()),
                ".xlsm": ("excel", excel_max_bytes()),
            },
        )
    except UploadRejected as exc:
        return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)

    try:
        cur = conn.cursor()
        from services.planner.plan_excel import import_production_plan_bytes

        report = import_production_plan_bytes(
            cur,
            content,
            filename=filename,
            imported_by=admin.get("username"),
        )
        if report.errors and not report.rows_read:
            conn.rollback()
            return RedirectResponse(
                f"/admin?error={quote(report.errors[0])}",
                status_code=303,
            )
        conn.commit()
        return RedirectResponse(
            f"/admin?success={quote(report.as_text())}",
            status_code=303,
        )
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return RedirectResponse(
            f"/admin?error={quote('Błąd importu planów: ' + str(exc)[:220])}",
            status_code=303,
        )


@router.post("/import_lub_wykaz")
def import_lub_wykaz(
    request: Request,
    plik: UploadFile = File(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    """Import arkusza WYKAZ (LUB ↔ ARTWORK) + wiązanie z planami / PDF / draftami."""

    from urllib.parse import quote

    from services.uploads import (
        UploadRejected,
        collect_single_sync,
        excel_max_bytes,
    )

    # P4: wykaz LUB to Excel — typ/sygnatura/limit przed importem
    # (wcześniej dowolny plik trafiał do parsera Excela).
    try:
        _name, content, _ext = collect_single_sync(
            plik,
            label="importu wykazu LUB",
            allowed_by_ext={
                ".xlsx": ("excel", excel_max_bytes()),
                ".xlsm": ("excel", excel_max_bytes()),
            },
        )
    except UploadRejected as exc:
        return RedirectResponse(f"/admin?error={quote(str(exc))}", status_code=303)
    cur = conn.cursor()
    try:
        report = import_lub_wykaz_bytes(
            cur,
            content,
            filename=plik.filename or "Wykaz_LUB.xlsx",
            imported_by=admin.get("username"),
            link=True,
        )
        if report.errors and report.mapped == 0:
            return RedirectResponse(
                f"/admin?error={quote('Import LUB: ' + '; '.join(report.errors)[:240])}",
                status_code=303,
            )
        conn.commit()
        return RedirectResponse(
            f"/admin?success={quote(report.as_text())}",
            status_code=303,
        )
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return RedirectResponse(
            f"/admin?error={quote('Błąd importu LUB: ' + str(exc)[:200])}",
            status_code=303,
        )

@router.get("/export_lub_wykaz")
def export_lub_wykaz(user=Depends(require_manager_or_admin), conn=Depends(get_db)):
    """Eksport wykazu LUB z bazy do CSV (lub;artwork) — admin/kierownik.

    Wykaz siedzi w systemie (lub_artwork_map) także wtedy, gdy nie ma już
    pliku źródłowego; eksport pozwala go odzyskać i użyć lokalnie.
    """
    import io

    from time_utils import local_date_str

    content = build_lub_wykaz_csv(conn.cursor())
    filename = f"wykaz_lub_{local_date_str()}.csv"
    return StreamingResponse(
        io.StringIO(content),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )

