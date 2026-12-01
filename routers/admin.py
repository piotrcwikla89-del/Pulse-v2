"""
Router: panel admina — zarządzanie użytkownikami, import danych, ustawienia powiadomień.
"""
import csv
import io
import logging
import os
import tempfile

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.requests import Request

from db_compat import INTEGRITY_ERRORS
from dependencies import get_db, require_admin
from helpers import (
    NOTIFICATION_EVENT_LABELS,
    PRODUCTION_MACHINES,
    dodaj_operacje,
    get_edit_password,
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
from services.planner.lub_import import import_lub_wykaz_bytes, lub_import_status
from services.planner.settings import get_planner_setting, set_planner_setting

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
    context = {
        "users": users,
        "shifts": shifts,
        "notification_prefs": notification_prefs,
        "edit_password_current": get_edit_password(cur),
        "user": {"username": request.session.get("username"), "role": request.session.get("role")},
        "planner_pdf_root": get_planner_setting(cur, "planner_pdf_root"),
        "planner_last_scan": get_planner_setting(cur, "planner_last_scan_at"),
        "planner_last_summary": get_planner_setting(cur, "planner_last_scan_summary"),
        "lub_status": lub_import_status(cur),
        "pdf_ingest": ingest_status_counts(cur),
        "pdf_errors": pdf_errors,
    }
    if error:
        context["error"] = error
    if success:
        context["success"] = success
    return render_template("admin_panel.html", context)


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
            (username, role, password),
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
    if db_user and db_user["password"] == current_password:
        cur.execute(
            "UPDATE users SET password=? WHERE username=? AND role='admin'",
            (new_password, admin["username"]),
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
    if new_edit_password != confirm_edit_password:
        return RedirectResponse("/admin?error=Has%C5%82a+niezgodne", status_code=303)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO system_settings (key, value) VALUES ('edit_password', ?)",
        (new_edit_password,),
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

    name = (plik.filename or "").lower()
    cur = conn.cursor()
    try:
        raw = plik.file.read()
        if name.endswith(".xlsx") or name.endswith(".xlsm"):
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
            conn.commit()
            return RedirectResponse(
                f"/admin?success={quote(report.as_text())}",
                status_code=303,
            )

        from services.magazyn_import import ensure_farby_artwork_column

        ensure_farby_artwork_column(cur)
        content = raw.decode("utf-8")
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
        conn.commit()
        return RedirectResponse(f"/admin?success=Zaimportowano+{count}+farb", status_code=303)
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
    try:
        content = plik.file.read().decode("utf-8")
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

    if summary.missing_root:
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

    from services.planner.job_link import backfill_all_artworks, link_production_plans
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
            backfill_all_artworks(cur)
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

    from pathlib import Path
    from urllib.parse import quote

    from services.runtime_env import planner_upload_dir

    try:
        staging = planner_upload_dir()
        saved = 0
        for upload in files:
            name = (upload.filename or "").strip()
            if not name.lower().endswith(".pdf"):
                continue
            safe = Path(name).name
            target = staging / safe
            first_chunk = await upload.read(1024 * 1024)
            if not first_chunk:
                continue
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=staging,
                    prefix=".pulse-upload-",
                    suffix=".tmp",
                    delete=False,
                ) as output:
                    temporary_path = Path(output.name)
                    output.write(first_chunk)
                    while chunk := await upload.read(1024 * 1024):
                        output.write(chunk)
                os.replace(temporary_path, target)
                temporary_path = None
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
            saved += 1
        if saved == 0:
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "Nie wgrano plików PDF"}, status_code=400)
            return RedirectResponse("/admin?error=Nie+wgrano+plik%C3%B3w+PDF", status_code=303)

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
    try:
        content = plik.file.read().decode("utf-8")
        reader = csv.DictReader(io.StringIO(content))
        cur = conn.cursor()
        count = 0
        skipped = 0
        seen_orders = set()
        for row in reader:
            machine = (row.get("machine") or row.get("maszyna") or "").upper()
            order_number = (row.get("order_number") or row.get("numer_zlecenia") or "").strip()
            artwork_number = row.get("artwork_number") or row.get("numer_artwork")
            lub_number = row.get("lub_number") or row.get("numer_lub")
            order_name = row.get("order_name") or row.get("nazwa_zlecenia")
            laminate = row.get("laminate") or row.get("laminat")
            meters = row.get("meters") or row.get("ilosc_metrow") or 0
            pieces = row.get("pieces") or row.get("ilosc_sztuk") or 0
            planned_date = row.get("planned_date") or row.get("data_planowana")
            if machine not in PRODUCTION_MACHINES or not order_number:
                continue
            if order_number in seen_orders:
                skipped += 1
                continue
            try:
                meters_val = int(meters)
                pieces_val = int(pieces)
            except ValueError:
                continue
            seen_orders.add(order_number)
            cur.execute(
                "SELECT 1 FROM production_plans WHERE TRIM(order_number)=? LIMIT 1",
                (order_number,),
            )
            if cur.fetchone():
                skipped += 1
                continue
            cur.execute(
                """INSERT INTO production_plans (machine, order_number, artwork_number, lub_number, order_name, laminate, meters, pieces, planned_date, status, assortment_prep_status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', 'pending')""",
                (machine, order_number, artwork_number, lub_number, order_name, laminate, meters_val, pieces_val, planned_date),
            )
            count += 1
        conn.commit()
        return RedirectResponse(
            f"/admin?success=Zaimportowano+{count}+planów;+pominięto+{skipped}+duplikatów",
            status_code=303,
        )
    except Exception as e:
        return RedirectResponse(f"/admin?error=Błąd+importu+planów:+{str(e)}", status_code=303)


@router.post("/import_lub_wykaz")
def import_lub_wykaz(
    request: Request,
    plik: UploadFile = File(...),
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    """Import arkusza WYKAZ (LUB ↔ ARTWORK) + wiązanie z planami / PDF / draftami."""

    from urllib.parse import quote

    cur = conn.cursor()
    try:
        content = plik.file.read()
        if not content:
            return RedirectResponse("/admin?error=Pusty+plik", status_code=303)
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
