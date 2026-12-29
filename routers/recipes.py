"""Panel rejestru receptur, import źródłowy i powiązania z magazynem."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.requests import Request

from dependencies import get_db, require_admin, require_auth
from helpers import render_template, safe_local_path
from services.recipes.dbutil import json_safe
from services.recipes.automatch import (
    bulk_decide,
    decide,
    mark_physical,
    match_counts,
    parse_pairs,
    physical_queue,
    rebuild_links,
    resolve_physical,
    search_recipes,
    save_physical_note,
    uncertain_queue,
    unmark_physical,
)
from services.recipes.importer import create_preview, get_batch, list_batches
from services.recipes.simple_import import import_files
from services.recipes.jobs import (
    active_job,
    enqueue_commit,
    enqueue_rebuild,
    get_job,
    kick_pending_jobs,
    latest_job_for_batch,
    start_job_thread,
)
from services.recipes.links import approve_link, link_history, unlink
from services.recipes.queries import SORT_LABELS, STATUS_LABELS, list_recipes, recipe_detail, registry_counts
from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import rebuild_similarity, set_layer_thresholds, similarity_view
from services.recipes.trace import farba_trace

router = APIRouter()


@router.get("/admin/receptury")
def admin_recipes(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    q: str = Query(""),
    status: str = Query(""),
    letter: str = Query(""),
    sort: str = Query("name"),
    page: int = Query(1),
    error: str = Query(""),
    success: str = Query(""),
):
    cur = conn.cursor()
    ensure_recipe_tables(cur)
    kick_pending_jobs(cur)
    conn.commit()
    listing = list_recipes(cur, q=q, status=status, letter=letter, sort=sort, page=page)
    return render_template(
        "admin_recipes.html",
        {
            "user": admin,
            "counts": registry_counts(cur),
            "recipes": listing["items"],
            "total": listing["total"],
            "matched": listing["matched"],
            "empty": listing["empty"],
            "page": listing["page"],
            "pages": listing["pages"],
            "shown_from": listing["shown_from"],
            "shown_to": listing["shown_to"],
            "q": q,
            "status": status,
            "letter": listing["letter"],
            "sort": listing["sort"],
            "letter_counts": listing["letter_counts"],
            "letters": listing["letters"],
            "status_labels": STATUS_LABELS,
            "sort_labels": SORT_LABELS,
            "batches": list_batches(cur),
            "match_counts": match_counts(cur),
            "queue": uncertain_queue(cur, limit=100),
            "job": active_job(cur),
            "error": error,
            "success": success,
        },
    )



@router.post("/admin/receptury/import")
async def admin_recipe_import_v2(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    pliki: list[UploadFile] = File(...),
):
    """Import v2: dowolny plik dyspensera, od razu, bez preview. Po imporcie auto-matching."""
    # P4: limity rozmiaru/liczby i walidacja typu całej paczki przed
    # importem — odrzucenie = brak zapisu częściowego. Rozszerzenia
    # eksportów dyspensera (.txt/.asc/.csv/.mod/bez rozszerzenia);
    # właściwy typ i tak wykrywa parser ze struktury pliku.
    from urllib.parse import quote as _quote

    from services.uploads import (
        RECIPE_MAX_FILES,
        RECIPE_MAX_TOTAL_BYTES,
        UploadRejected,
        collect_uploads,
        recipe_max_bytes,
    )

    try:
        files = await collect_uploads(
            pliki,
            label="importu receptur",
            allowed_exts={".txt", ".asc", ".csv", ".mod", ""},
            kind="text",
            max_file_bytes=recipe_max_bytes(),
            max_files=RECIPE_MAX_FILES,
            max_total_bytes=RECIPE_MAX_TOTAL_BYTES,
        )
    except UploadRejected as exc:
        return RedirectResponse(
            f"/admin/receptury?error={_quote(str(exc))}", status_code=303
        )
    cur = conn.cursor()
    try:
        summary = import_files(cur, files, actor=admin["username"])
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury?error={exc}", status_code=303)
    m = summary.get("matching") or {}
    layers = (summary.get("similarity") or {}).get("layers") or {}
    msg = (
        f"Import gotowy: {summary['recipes_new']} nowych receptur "
        f"(z historii {summary['recipes_from_history']}), {summary['versions_new']} nowych wersji składu, "
        f"{summary['history_new']} nowych dozowań. Magazyn: {m.get('auto', 0)} powiązanych automatycznie, "
        f"{m.get('uncertain', 0)} niepewnych z sugestiami, {m.get('unlinked', 0)} bez powiązania. "
        f"Podobieństwa przeliczone: {layers.get('identical', {}).get('groups', 0)} grup identycznych, "
        f"{layers.get('substitute', {}).get('groups', 0)} zamiennych, "
        f"{layers.get('similar', {}).get('groups', 0)} podobnych."
    )
    from urllib.parse import quote
    return RedirectResponse(f"/admin/receptury?success={quote(msg)}#kolejka", status_code=303)


@router.post("/admin/receptury/rematch")
def admin_recipe_rematch(request: Request, admin=Depends(require_admin), conn=Depends(get_db)):
    cur = conn.cursor()
    try:
        stats = rebuild_links(cur)
        sim = rebuild_similarity(cur)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury?error={exc}", status_code=303)
    from urllib.parse import quote
    layers = sim.get("layers") or {}
    msg = (
        f"Przeliczono powiązania: {stats['auto']} automatycznych, {stats['uncertain']} niepewnych, "
        f"{stats['unlinked']} bez powiązania, uzupełniono artworków: {stats.get('artwork_filled', 0)}. "
        f"Podobieństwa: {layers.get('identical', {}).get('groups', 0)} grup identycznych, "
        f"{layers.get('substitute', {}).get('groups', 0)} zamiennych, "
        f"{layers.get('similar', {}).get('groups', 0)} podobnych."
    )
    return RedirectResponse(f"/admin/receptury?success={quote(msg)}#kolejka", status_code=303)


@router.post("/admin/receptury/decide")
def admin_recipe_decide(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    farba_id: int = Form(...),
    recipe_id: int = Form(0),
):
    """Decyzja z kolejki: recipe_id>0 zatwierdza/wybiera recepturę, 0 = brak receptury."""
    cur = conn.cursor()
    try:
        decide(cur, farba_id=farba_id, recipe_id=recipe_id or None, actor=admin["username"])
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury?error={exc}#kolejka", status_code=303)
    return RedirectResponse("/admin/receptury?success=Zapisano+decyzję#kolejka", status_code=303)

@router.post("/admin/receptury/decide-bulk")
def admin_recipe_decide_bulk(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    pair: list[str] = Form([]),
    action: str = Form("approve"),
):
    """Akcja zbiorcza na zaznaczonych parach: zatwierdź / brak receptury / do weryfikacji."""
    from urllib.parse import quote

    cur = conn.cursor()
    pairs = parse_pairs(pair)
    if not pairs:
        return RedirectResponse("/admin/receptury?error=Nie+zaznaczono+żadnej+pary#kolejka", status_code=303)
    try:
        result = bulk_decide(cur, pairs=pairs, action=action, actor=admin["username"])
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury?error={quote(str(exc))}#kolejka", status_code=303)
    labels = {
        "approve": "Zatwierdzono powiązania",
        "reject": "Oznaczono jako brak receptury",
        "physical": "Oznaczono do weryfikacji fizycznej",
    }
    msg = f"{labels.get(action, 'Zapisano')}: {result['saved']}."
    if result.get("artwork_filled"):
        msg += f" Uzupełniono artworków w magazynie: {result['artwork_filled']}."
    if result["skipped"]:
        msg += f" Pominięto {result['skipped']}: " + "; ".join(result["reasons"][:5])
    anchor = "#kolejka"
    return RedirectResponse(f"/admin/receptury?success={quote(msg)}{anchor}", status_code=303)


@router.get("/admin/receptury/weryfikacja")
def admin_recipe_physical(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    error: str = Query(""),
    success: str = Query(""),
):
    """Lista do fizycznej weryfikacji przy magazynie, posortowana po półce."""
    cur = conn.cursor()
    ensure_recipe_tables(cur)
    conn.commit()
    return render_template(
        "admin_recipe_physical.html",
        {
            "user": admin,
            "items": physical_queue(cur),
            "match_counts": match_counts(cur),
            "error": error,
            "success": success,
        },
    )


@router.post("/admin/receptury/physical/mark")
def admin_recipe_physical_mark(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    farba_id: int = Form(...),
    recipe_id: int = Form(0),
):
    cur = conn.cursor()
    try:
        mark_physical(cur, farba_id=farba_id, recipe_id=recipe_id or None, actor=admin["username"])
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury?error={exc}#kolejka", status_code=303)
    return RedirectResponse(
        "/admin/receptury?success=Oznaczono+do+weryfikacji+fizycznej#kolejka", status_code=303
    )


@router.post("/admin/receptury/physical/unmark")
def admin_recipe_physical_unmark(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    farba_id: int = Form(...),
):
    cur = conn.cursor()
    unmark_physical(cur, farba_id=farba_id, actor=admin["username"])
    conn.commit()
    return RedirectResponse(
        "/admin/receptury/weryfikacja?success=Zdjęto+znacznik+weryfikacji", status_code=303
    )


@router.post("/admin/receptury/physical/note")
def admin_recipe_physical_note(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    farba_id: int = Form(...),
    note: str = Form(""),
):
    cur = conn.cursor()
    save_physical_note(cur, farba_id=farba_id, note=note, actor=admin["username"])
    conn.commit()
    return RedirectResponse("/admin/receptury/weryfikacja?success=Zapisano+notatkę", status_code=303)


@router.post("/admin/receptury/physical/resolve")
def admin_recipe_physical_resolve(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    farba_id: int = Form(...),
    recipe_id: int = Form(0),
    note: str = Form(""),
):
    """Rozstrzygnięcie przy magazynie: receptura z etykiety albo brak receptury."""
    cur = conn.cursor()
    try:
        resolve_physical(
            cur, farba_id=farba_id, recipe_id=recipe_id or None, note=note, actor=admin["username"]
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury/weryfikacja?error={exc}", status_code=303)
    return RedirectResponse(
        "/admin/receptury/weryfikacja?success=Rozstrzygnięto+i+zapisano+powiązanie", status_code=303
    )


@router.get("/api/receptury/szukaj")
def api_recipe_search(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    q: str = Query(""),
    limit: int = Query(20),
):
    """Mini-wyszukiwarka receptur z dyspensera (JSON) do ręcznego przypisania."""
    cur = conn.cursor()
    return JSONResponse({"results": search_recipes(cur, query=q, limit=limit)})


@router.post("/admin/receptury/physical/assign")
def admin_recipe_physical_assign(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    farba_id: int = Form(...),
    recipe_id: int = Form(...),
    note: str = Form(""),
):
    """Ręczne przypisanie receptury z wyszukiwarki przy weryfikacji fizycznej."""
    cur = conn.cursor()
    try:
        result = resolve_physical(
            cur, farba_id=farba_id, recipe_id=recipe_id, note=note, actor=admin["username"]
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury/weryfikacja?error={exc}", status_code=303)
    msg = "Przypisano recepturę ręcznie i zapisano powiązanie"
    if result.get("artwork_filled"):
        msg += f"; uzupełniono artwork pozycji: {result['artwork_filled']}"
    from urllib.parse import quote
    return RedirectResponse(f"/admin/receptury/weryfikacja?success={quote(msg)}", status_code=303)


@router.post("/admin/receptury/import/preview")
async def admin_recipe_import_preview(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    pliki: list[UploadFile] = File(...),
):
    # P4: te same limity/walidacja co import v2, przed zapisem preview.
    from urllib.parse import quote as _quote

    from services.uploads import (
        RECIPE_MAX_FILES,
        RECIPE_MAX_TOTAL_BYTES,
        UploadRejected,
        collect_uploads,
        recipe_max_bytes,
    )

    try:
        files = await collect_uploads(
            pliki,
            label="importu receptur",
            allowed_exts={".txt", ".asc", ".csv", ".mod", ""},
            kind="text",
            max_file_bytes=recipe_max_bytes(),
            max_files=RECIPE_MAX_FILES,
            max_total_bytes=RECIPE_MAX_TOTAL_BYTES,
        )
    except UploadRejected as exc:
        return RedirectResponse(
            f"/admin/receptury?error={_quote(str(exc))}", status_code=303
        )
    cur = conn.cursor()
    try:
        summary = create_preview(cur, files, created_by=admin["username"])
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury?error={exc}", status_code=303)
    return RedirectResponse(f"/admin/receptury/import/{summary['batch_id']}", status_code=303)


@router.get("/admin/receptury/import/{batch_id}")
def admin_recipe_import_detail(
    batch_id: int,
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    error: str = Query(""),
):
    cur = conn.cursor()
    kick_pending_jobs(cur)
    conn.commit()
    batch = get_batch(cur, batch_id)
    if not batch:
        return RedirectResponse("/admin/receptury?error=Nie+znaleziono+importu", status_code=303)
    return render_template(
        "admin_recipe_import.html",
        {
            "user": admin,
            "batch": batch,
            "job": latest_job_for_batch(cur, batch_id),
            "error": error,
            "success": request.query_params.get("success") or "",
        },
    )


@router.post("/admin/receptury/import/{batch_id}/commit")
def admin_recipe_import_commit(
    batch_id: int,
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    try:
        job = enqueue_commit(cur, batch_id, actor=admin["username"])
        conn.commit()
        start_job_thread(int(job["id"]))
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(
            f"/admin/receptury/import/{batch_id}?error={exc}",
            status_code=303,
        )
    return RedirectResponse(
        f"/admin/receptury/import/{batch_id}?job={job['id']}",
        status_code=303,
    )


@router.get("/admin/receptury/similarity")
def admin_recipe_similarity(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    warehouse_only: int = Query(0),
    layer: str = Query("identical"),
    page: int = Query(1),
    success: str = Query(""),
    error: str = Query(""),
):
    # Widok tylko czyta cache grup; przeliczenie robi import / rematch / przycisk.
    cur = conn.cursor()
    data = similarity_view(cur, warehouse_only=bool(warehouse_only), layer=layer, page=page)
    conn.commit()
    return render_template(
        "admin_recipe_similarity.html",
        {
            "user": admin,
            "data": data,
            "warehouse_only": bool(warehouse_only),
            "success": success,
            "error": error,
        },
    )


@router.post("/admin/receptury/similarity/rebuild")
def admin_recipe_similarity_rebuild(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    layer: str = Form("identical"),
    warehouse_only: int = Form(0),
):
    from urllib.parse import quote

    cur = conn.cursor()
    try:
        sim = rebuild_similarity(cur)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury/similarity?error={quote(str(exc))}", status_code=303)
    layers = sim.get("layers") or {}
    msg = (
        f"Przeliczono podobieństwa ({sim.get('duration_s', 0)} s, {sim.get('pairs_compared', 0)} porównań): "
        f"{layers.get('identical', {}).get('groups', 0)} grup identycznych, "
        f"{layers.get('substitute', {}).get('groups', 0)} zamiennych, "
        f"{layers.get('similar', {}).get('groups', 0)} podobnych."
    )
    return RedirectResponse(
        f"/admin/receptury/similarity?layer={layer}&warehouse_only={warehouse_only}&success={quote(msg)}",
        status_code=303,
    )


@router.post("/admin/receptury/similarity/threshold")
def admin_recipe_similarity_threshold(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    substitute: float = Form(99.5),
    similar: float = Form(98.5),
):
    from urllib.parse import quote

    cur = conn.cursor()
    try:
        set_layer_thresholds(cur, substitute=substitute, similar=similar)
        sim = rebuild_similarity(cur)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury/similarity?error={quote(str(exc))}", status_code=303)
    msg = f"Zapisano progi warstw i przeliczono grupy ({sim.get('duration_s', 0)} s)."
    return RedirectResponse(f"/admin/receptury/similarity?success={quote(msg)}", status_code=303)


@router.get("/admin/receptury/{recipe_id}")
def admin_recipe_detail(
    recipe_id: int,
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    detail = recipe_detail(cur, recipe_id)
    if not detail:
        return RedirectResponse("/admin/receptury?error=Nie+znaleziono+receptury", status_code=303)
    history = link_history(cur, recipe_id=recipe_id)
    return render_template(
        "admin_recipe_detail.html",
        {"user": admin, "recipe": detail, "link_history": history},
    )


@router.post("/admin/receptury/candidates/rebuild")
def admin_rebuild_candidates(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    try:
        job = enqueue_rebuild(cur, actor=admin["username"])
        conn.commit()
        start_job_thread(int(job["id"]))
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/admin/receptury?error={exc}", status_code=303)
    return RedirectResponse(f"/admin/receptury?job={job['id']}", status_code=303)


@router.post("/admin/receptury/link")
def admin_recipe_link(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    recipe_id: int = Form(...),
    farba_id: int = Form(...),
    origin: str = Form("manual"),
    reason: str = Form(""),
    return_to: str = Form(""),
):
    cur = conn.cursor()
    try:
        approve_link(
            cur,
            recipe_id=recipe_id,
            farba_id=farba_id,
            actor=admin["username"],
            origin=origin,
            reason=reason,
        )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        target = safe_local_path(return_to) or f"/admin/receptury/{recipe_id}"
        return RedirectResponse(f"{target}?error={exc}", status_code=303)
    safe_return = safe_local_path(return_to)
    if safe_return:
        return RedirectResponse(safe_return, status_code=303)
    return RedirectResponse(f"/admin/receptury/{recipe_id}", status_code=303)


@router.post("/admin/receptury/unlink")
def admin_recipe_unlink(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    farba_id: int = Form(...),
    reason: str = Form(""),
    return_to: str = Form(""),
):
    cur = conn.cursor()
    try:
        unlink(cur, farba_id=farba_id, actor=admin["username"], reason=reason)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        target = safe_local_path(return_to) or "/admin/receptury"
        return RedirectResponse(f"{target}?error={exc}", status_code=303)
    safe_return = safe_local_path(return_to)
    if safe_return:
        return RedirectResponse(safe_return, status_code=303)
    return RedirectResponse("/admin/receptury", status_code=303)


@router.get("/api/receptury/jobs/{job_id}")
def api_recipe_job(
    job_id: int,
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    kick_pending_jobs(cur)
    conn.commit()
    job = get_job(cur, job_id)
    if not job:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    job["ok"] = True
    return JSONResponse(json_safe(job))


@router.get("/api/receptury/active-job")
def api_recipe_active_job(
    admin=Depends(require_admin),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    kick_pending_jobs(cur)
    conn.commit()
    job = active_job(cur)
    if not job:
        return JSONResponse({"ok": True, "job": None})
    return JSONResponse(json_safe({"ok": True, "job": job}))


@router.get("/api/farba/{farba_id}/trace")
def api_farba_trace(
    farba_id: int,
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    payload = farba_trace(cur, farba_id)
    conn.commit()
    if not payload:
        return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
    payload["ok"] = True
    payload["can_link"] = user.get("role") == "admin"
    return JSONResponse(json_safe(payload))
