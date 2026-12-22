"""Panel rejestru receptur, import źródłowy i powiązania z magazynem."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.requests import Request

from dependencies import get_db, require_admin, require_auth
from helpers import render_template
from services.recipes.importer import commit_batch, create_preview, get_batch, list_batches
from services.recipes.links import approve_link, link_history, unlink
from services.recipes.matching import rebuild_candidates
from services.recipes.queries import STATUS_LABELS, list_recipes, recipe_detail, registry_counts
from services.recipes.schema import ensure_recipe_tables
from services.recipes.similarity import build_groups, set_threshold
from services.recipes.trace import farba_trace

router = APIRouter()


@router.get("/admin/receptury")
def admin_recipes(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    q: str = Query(""),
    status: str = Query(""),
    error: str = Query(""),
    success: str = Query(""),
):
    cur = conn.cursor()
    ensure_recipe_tables(cur)
    listing = list_recipes(cur, q=q, status=status)
    return render_template(
        "admin_recipes.html",
        {
            "user": admin,
            "counts": registry_counts(cur),
            "recipes": listing["items"],
            "total": listing["total"],
            "empty": listing["empty"],
            "q": q,
            "status": status,
            "status_labels": STATUS_LABELS,
            "batches": list_batches(cur),
            "error": error,
            "success": success,
        },
    )


@router.post("/admin/receptury/import/preview")
async def admin_recipe_import_preview(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    pliki: list[UploadFile] = File(...),
):
    files = []
    for item in pliki:
        raw = await item.read()
        files.append((item.filename or "upload.bin", raw))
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
    batch = get_batch(cur, batch_id)
    if not batch:
        return RedirectResponse("/admin/receptury?error=Nie+znaleziono+importu", status_code=303)
    return render_template(
        "admin_recipe_import.html",
        {"user": admin, "batch": batch, "error": error},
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
        report = commit_batch(cur, batch_id, actor=admin["username"])
        rebuild_candidates(cur)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(
            f"/admin/receptury/import/{batch_id}?error={exc}",
            status_code=303,
        )
    return RedirectResponse(
        f"/admin/receptury/import/{batch_id}?success=1",
        status_code=303,
    )


@router.get("/admin/receptury/similarity")
def admin_recipe_similarity(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    warehouse_only: int = Query(0),
):
    cur = conn.cursor()
    data = build_groups(cur, warehouse_only=bool(warehouse_only))
    conn.commit()
    return render_template(
        "admin_recipe_similarity.html",
        {"user": admin, "data": data, "warehouse_only": bool(warehouse_only)},
    )


@router.post("/admin/receptury/similarity/threshold")
def admin_recipe_similarity_threshold(
    request: Request,
    admin=Depends(require_admin),
    conn=Depends(get_db),
    threshold: float = Form(97),
):
    cur = conn.cursor()
    set_threshold(cur, threshold)
    conn.commit()
    return RedirectResponse("/admin/receptury/similarity", status_code=303)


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
    rebuild_candidates(cur)
    conn.commit()
    return RedirectResponse("/admin/receptury?success=Przeliczono+kandydatow", status_code=303)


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
        target = return_to or f"/admin/receptury/{recipe_id}"
        return RedirectResponse(f"{target}?error={exc}", status_code=303)
    if return_to.startswith("/"):
        return RedirectResponse(return_to, status_code=303)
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
        target = return_to or "/admin/receptury"
        return RedirectResponse(f"{target}?error={exc}", status_code=303)
    if return_to.startswith("/"):
        return RedirectResponse(return_to, status_code=303)
    return RedirectResponse("/admin/receptury", status_code=303)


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
    return JSONResponse(payload)
