"""
Router: magazyn farb — widok główny, akcje na farbach, historia, statystyki, eksport.
"""
import io
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Query
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from starlette.requests import Request

from dependencies import forbidden_response, get_db, is_ajax, require_auth
from helpers import (
    alert_daty,
    build_redirect_url,
    dodaj_operacje,
    filtruj_farby,
    verify_edit_password,
    log_production_operation,
    render_template,
    safe_local_path,
)
from services.csv_safe import SafeCsvWriter
from services.warehouse_audit import (
    AUDIT_VIEW_ROLES,
    FARBY_ROLES,
    list_recent_corrections,
    record_correction,
)
from time_utils import local_date_str, local_now

router = APIRouter()


@router.get("/magazyn")
def magazyn(
    request: Request,
    search_field: str = Query("lub"),
    search_value: str = Query(""),
    filtr_alert: str = Query(""),
    status: str = Query(""),
    sort: str = Query("status"),
    dir: str = Query("asc"),
    error: str = Query(""),
    success: str = Query(""),
    assign_lub: str = Query(""),
    plan_id: int = Query(0),
    assign_machine: str = Query(""),
    return_to: str = Query(""),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    cur.execute("SELECT * FROM farby")
    dane = [dict(r) for r in cur.fetchall()]
    try:
        from services.magazyn_lub import enrich_farby_lub

        enrich_farby_lub(cur, dane)
    except Exception:  # noqa: BLE001 - brak wykazu nie blokuje magazynu
        pass

    farby, licznik_przeterminowane, licznik_uwaga, licznik_zutylizowane = filtruj_farby(
        dane, search_field, search_value, filtr_alert, status
    )

    reverse = dir == "desc"
    if sort == "status":
        order = {"dostepna": 1, "w_uzyciu": 2, "zutylizowana": 3}
        farby.sort(key=lambda x: order.get(x["status"], 9), reverse=reverse)
    else:
        farby.sort(key=lambda x: (x.get(sort) or ""), reverse=reverse)

    # Pobierz dane zlecenia jeśli jesteśmy w trybie przypisywania
    assign_plan = None
    if assign_lub and plan_id:
        cur.execute("SELECT order_number, order_name FROM production_plans WHERE id=?", (plan_id,))
        row = cur.fetchone()
        if row:
            assign_plan = dict(row)

    # Pobierz przypisania LUB z tabeli junction dla wyświetlenia przy farbach
    lub_assignments: dict = {}
    try:
        cur.execute("SELECT farba_id, lub_number FROM farba_lub_assignments")
        for row in cur.fetchall():
            lub_assignments.setdefault(row["farba_id"], []).append(row["lub_number"])
    except Exception:
        pass

    # Doklej przypisania do każdej farby
    for fb in farby:
        extra_lubs = [l for l in lub_assignments.get(fb["id"], []) if l != (fb.get("lub") or "")]
        fb["extra_lubs"] = extra_lubs

    return render_template("magazyn.html", {
        "farby": farby,
        "licznik_przeterminowane": licznik_przeterminowane,
        "licznik_uwaga": licznik_uwaga,
        "licznik_zutylizowane": licznik_zutylizowane,
        "search_field": search_field,
        "search_value": search_value,
        "filtr_alert": filtr_alert,
        "status": status,
        "sort": sort,
        "dir": dir,
        "user": {"username": user["username"], "role": user["role"]},
        "error": error,
        "success": success,
        "assign_lub": assign_lub,
        "plan_id": plan_id,
        "assign_machine": assign_machine,
        "return_to": safe_local_path(return_to, ("/maszyna/", "/plany")),
        "assign_plan": assign_plan,
        "can_edit": user["role"] in FARBY_ROLES,
        "needs_edit_password": user["role"] == "operator_mieszalni",
    })


@router.post("/magazyn/przelicz-lub")
def magazyn_przelicz_lub(request: Request, user=Depends(require_auth), conn=Depends(get_db)):
    """Przelicz powiązanie magazynu z wykazem LUB (tylko puste pola)."""
    if user["role"] not in ("admin", "manager"):
        return forbidden_response(request, "/magazyn")
    from urllib.parse import quote

    from services.magazyn_lub import link_warehouse_lub, lub_link_summary

    cur = conn.cursor()
    try:
        stats = link_warehouse_lub(cur)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return RedirectResponse(f"/magazyn?error={quote(str(exc)[:200])}", status_code=303)
    msg = lub_link_summary(stats)
    if stats["conflicts"]:
        sample = "; ".join(
            f"{c['pantone']} (półka {c['polka'] or '—'}): magazyn {','.join(c['lub_magazyn'])} vs wykaz {','.join(c['lub_wykaz'])}"
            for c in stats["conflicts"][:5]
        )
        msg += f". Konflikty: {sample}"
    return RedirectResponse(f"/magazyn?success={quote(msg)}", status_code=303)


@router.post("/farba/{farba_id}/przypisz-lub")
def farba_przypisz_lub(
    farba_id: int,
    request: Request,
    assign_lub: str = Form(...),
    plan_id: int = Form(0),
    assign_machine: str = Form(""),
    return_to: str = Form(""),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    """Ręczne przypisanie farby do numeru LUB — zapis w tabeli farba_lub_assignments (wiele LUB)."""
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    safe_return = safe_local_path(return_to, ("/maszyna/", "/plany"))
    cur = conn.cursor()
    cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
    f = cur.fetchone()
    if not f:
        redirect = safe_return or "/magazyn"
        return RedirectResponse(f"{redirect}?error=notfound", status_code=303)
    # Wstaw lub zaktualizuj przypisanie w tabeli junction
    cur.execute(
        "INSERT OR IGNORE INTO farba_lub_assignments (farba_id, lub_number, plan_id, assigned_by) VALUES (?, ?, ?, ?)",
        (farba_id, assign_lub, plan_id or None, user["username"]),
    )
    assignment_inserted = bool(cur.rowcount)
    dodaj_operacje(
        cur, "przypisanie_lub", f["pantone"], str(f["waga"]), f["polka"],
        f"Przypisano do LUB {assign_lub} (zlecenie ID {plan_id}) przez {user['username']}",
        f["id"],
    )
    if assignment_inserted:
        record_correction(
            cur, user=user, warehouse="farby", item_id=farba_id,
            item_label=f["pantone"],
            changes={"przypisanie_lub": ("", assign_lub)},
        )
    log_production_operation(
        cur, "przypisanie_farby_do_lub",
        f"Farba {f['pantone']} (ID {farba_id}) przypisana do LUB {assign_lub} przez {user['username']}",
        assign_machine or None, plan_id or None, user["username"],
    )
    conn.commit()
    redirect = safe_return or "/magazyn"
    sep = "&" if "?" in redirect else "?"
    return RedirectResponse(f"{redirect}{sep}success=przypisano_farbe", status_code=303)


@router.post("/farba/{farba_id}/edytuj")
def farba_edytuj(
    farba_id: int,
    request: Request,
    pantone: str = Form(...),
    lub: str = Form(""),
    artwork: str = Form(""),
    polka: str = Form(""),
    waga: float = Form(...),
    data_produkcji: str = Form(...),
    edit_password: str = Form(""),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    """Edycja danych farby — kierownik/admin bez hasła; operator_mieszalni z hasłem."""
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    cur = conn.cursor()
    if user["role"] == "operator_mieszalni":
        if not verify_edit_password(cur, edit_password):
            return RedirectResponse("/magazyn?error=bledne_haslo", status_code=303)
        conn.commit()  # utrwala ewentualną migrację hasła korekty na hash
    cur.execute("SELECT * FROM farby WHERE id=?", (farba_id,))
    f = cur.fetchone()
    if not f:
        return RedirectResponse("/magazyn?error=notfound", status_code=303)
    data_val = (data_produkcji or "").strip() or "0"
    cur.execute(
        "UPDATE farby SET pantone=?, lub=?, artwork=?, polka=?, waga=?, data_produkcji=? WHERE id=?",
        (pantone, lub, artwork or None, polka, waga, data_val, farba_id),
    )
    record_correction(
        cur, user=user, warehouse="farby", item_id=farba_id,
        item_label=f["pantone"],
        changes={
            "pantone": (f["pantone"], pantone),
            "lub": (f["lub"], lub),
            "artwork": (f["artwork"], artwork or None),
            "polka": (f["polka"], polka),
            "waga": (f["waga"], waga),
            "data_produkcji": (f["data_produkcji"], data_val),
        },
        via="haslo_korekty" if user["role"] == "operator_mieszalni" else "rola",
    )
    dodaj_operacje(cur, "edycja", pantone, str(waga), polka, f"Edycja przez {user['username']}", farba_id)
    conn.commit()
    return RedirectResponse("/magazyn?success=edytowano", status_code=303)


@router.post("/farba/{farba_id}/usun-lub")
def farba_usun_lub(
    farba_id: int,
    request: Request,
    lub_number: str = Form(...),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    """Usunięcie przypisania farby do LUB — tylko kierownik i admin."""
    if user["role"] not in ("manager", "admin"):
        return RedirectResponse("/magazyn?error=brak_dostepu", status_code=303)
    cur = conn.cursor()
    cur.execute("SELECT pantone FROM farby WHERE id=?", (farba_id,))
    row = cur.fetchone()
    cur.execute("DELETE FROM farba_lub_assignments WHERE farba_id=? AND lub_number=?", (farba_id, lub_number))
    if cur.rowcount:
        record_correction(
            cur, user=user, warehouse="farby", item_id=farba_id,
            item_label=row["pantone"] if row else str(farba_id),
            changes={"przypisanie_lub": (lub_number, "")},
        )
    conn.commit()
    return RedirectResponse("/magazyn?success=usunieto_lub", status_code=303)


@router.post("/dodaj_farba")
def dodaj_farba(
    request: Request,
    pantone: str = Form(...),
    lub: str = Form(""),
    artwork: str = Form(""),
    polka: str = Form(...),
    data_produkcji: str = Form(""),
    waga: float = Form(...),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    cur = conn.cursor()
    data_val = (data_produkcji or "").strip() or "0"
    cur.execute(
        "INSERT INTO farby (pantone, lub, artwork, polka, waga, status, data_produkcji) VALUES (?, ?, ?, ?, ?, 'dostepna', ?)",
        (pantone, lub, artwork or None, polka, waga, data_val),
    )
    dodaj_operacje(cur, "przyjęcie", pantone, str(waga), polka, "", cur.lastrowid)
    conn.commit()
    if is_ajax(request):
        return JSONResponse({"success": True, "message": "Dodano farbę"})
    return RedirectResponse(build_redirect_url(request, {"success": "dodano"}), status_code=303)


@router.post("/pobierz")
def pobierz(
    request: Request,
    id: int = Form(...),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    cur = conn.cursor()
    cur.execute("SELECT * FROM farby WHERE id=?", (id,))
    f = cur.fetchone()
    if not f:
        if is_ajax(request):
            return JSONResponse({"success": False, "error": "notfound"}, status_code=404)
        return RedirectResponse(build_redirect_url(request, {"error": "notfound"}), status_code=303)
    if f["status"] != "dostepna":
        if is_ajax(request):
            return JSONResponse({"success": False, "error": "niedostepna"}, status_code=400)
        return RedirectResponse(build_redirect_url(request, {"error": "niedostepna"}), status_code=303)
    if alert_daty(f["data_produkcji"]) == "przeterminowana":
        if is_ajax(request):
            return JSONResponse({"success": False, "error": "przeterminowana"}, status_code=400)
        return RedirectResponse(build_redirect_url(request, {"error": "przeterminowana"}), status_code=303)
    cur.execute("UPDATE farby SET status='w_uzyciu' WHERE id=?", (id,))
    dodaj_operacje(cur, "wydanie", f["pantone"], str(f["waga"]), f["polka"], "", f["id"])
    conn.commit()
    if is_ajax(request):
        return JSONResponse({"success": True, "message": "Pobrano farbę", "new_status": "w_uzyciu"})
    return RedirectResponse(build_redirect_url(request, {"success": "pobrano"}), status_code=303)


@router.post("/zwrot")
def zwrot(
    request: Request,
    id: int = Form(...),
    waga: float = Form(...),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    cur = conn.cursor()
    cur.execute("SELECT * FROM farby WHERE id=?", (id,))
    f = cur.fetchone()
    if not f:
        if is_ajax(request):
            return JSONResponse({"success": False, "error": "notfound"}, status_code=404)
        return RedirectResponse(build_redirect_url(request, {"error": "notfound"}), status_code=303)
    if f["status"] != "w_uzyciu":
        if is_ajax(request):
            return JSONResponse({"success": False, "error": "nie_w_uzyciu"}, status_code=400)
        return RedirectResponse(build_redirect_url(request, {"error": "nie_w_uzyciu"}), status_code=303)
    cur.execute("UPDATE farby SET status='dostepna', waga=? WHERE id=?", (waga, id))
    dodaj_operacje(cur, "zwrot", f["pantone"], str(waga), f["polka"], "", f["id"])
    conn.commit()
    if is_ajax(request):
        return JSONResponse({"success": True, "message": "Zwrócono farbę", "new_status": "dostepna", "new_waga": waga})
    return RedirectResponse(build_redirect_url(request, {"success": "zwrocono"}), status_code=303)


@router.post("/utylizacja")
def utylizacja(
    request: Request,
    id: int = Form(...),
    powod: str = Form(...),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    cur = conn.cursor()
    cur.execute("SELECT * FROM farby WHERE id=?", (id,))
    f = cur.fetchone()
    if not f:
        if is_ajax(request):
            return JSONResponse({"success": False, "error": "notfound"}, status_code=404)
        return RedirectResponse(build_redirect_url(request, {"error": "notfound"}), status_code=303)
    cur.execute("UPDATE farby SET status='zutylizowana', waga=0 WHERE id=?", (id,))
    dodaj_operacje(cur, "utylizacja", f["pantone"], str(f["waga"]), f["polka"], powod, f["id"])
    conn.commit()
    if is_ajax(request):
        return JSONResponse({"success": True, "message": "Zutylizowano farbę", "new_status": "zutylizowana"})
    return RedirectResponse(build_redirect_url(request, {"success": "utylizowano"}), status_code=303)


@router.post("/przywroc")
def przywroc(
    request: Request,
    id: int = Form(...),
    nowa_data: str = Form(...),
    nowa_waga: float = Form(...),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM farby WHERE id=?", (id,))
        f = cur.fetchone()
        if not f or f["status"] != "zutylizowana":
            if is_ajax(request):
                return JSONResponse({"success": False, "error": "blad_przywracania"}, status_code=400)
            return RedirectResponse(build_redirect_url(request, {"error": "blad_przywracania"}), status_code=303)
        cur.execute(
            "UPDATE farby SET status='dostepna', data_produkcji=?, waga=? WHERE id=?",
            (nowa_data, nowa_waga, id),
        )
        dodaj_operacje(cur, "przywrócenie", f["pantone"], str(nowa_waga), f["polka"], f"nowa data: {nowa_data}", f["id"])
        conn.commit()
    except Exception:
        conn.rollback()
        if is_ajax(request):
            return JSONResponse({"success": False, "error": "blad_przywracania"}, status_code=500)
        return RedirectResponse(build_redirect_url(request, {"error": "blad_przywracania"}), status_code=303)
    if is_ajax(request):
        return JSONResponse({
            "success": True,
            "message": "Przywrócono farbę",
            "new_status": "dostepna",
            "new_data": nowa_data,
            "new_waga": nowa_waga,
        })
    return RedirectResponse(build_redirect_url(request, {"success": "przywrocono"}), status_code=303)


@router.post("/pobierz_wszystkie")
def pobierz_wszystkie(
    request: Request,
    search_field: str = Form(...),
    search_value: str = Form(...),
    filtr_alert: str = Form(""),
    status: str = Form(""),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response(request, "/magazyn")
    cur = conn.cursor()
    cur.execute("SELECT * FROM farby")
    dane = [dict(r) for r in cur.fetchall()]
    try:
        from services.magazyn_lub import enrich_farby_lub

        enrich_farby_lub(cur, dane)
    except Exception:  # noqa: BLE001 - brak wykazu nie blokuje magazynu
        pass
    liczba = 0
    for f in dane:
        alert = alert_daty(f["data_produkcji"])
        if filtr_alert and alert != filtr_alert:
            continue
        if status and f["status"] != status:
            continue
        if search_value:
            if search_field == "lub" and search_value.lower() not in (f.get("_lub_search") or f["lub"] or "").lower():
                continue
            elif search_field == "pantone" and search_value.lower() not in f["pantone"].lower():
                continue
            elif search_field == "polka" and search_value.lower() not in (f["polka"] or "").lower():
                continue
        if f["status"] == "dostepna" and alert != "przeterminowana":
            cur.execute("UPDATE farby SET status='w_uzyciu' WHERE id=?", (f["id"],))
            dodaj_operacje(cur, "wydanie", f["pantone"], str(f["waga"]), f["polka"], "", f["id"])
            liczba += 1
    conn.commit()
    return RedirectResponse(build_redirect_url(request, {"success": f"pobrano_{liczba}"}), status_code=303)


@router.get("/get_row/{id}")
def get_row(
    id: int,
    request: Request,
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    cur.execute("SELECT * FROM farby WHERE id=?", (id,))
    f = cur.fetchone()
    if not f:
        from fastapi.responses import HTMLResponse
        return HTMLResponse("<tr><td colspan='8'>Błąd: farba nie istnieje</td></tr>", status_code=404)
    alert = alert_daty(f["data_produkcji"])
    f_dict = dict(f)
    f_dict["alert"] = alert
    return render_template("row.html", {"f": f_dict})


@router.get("/historia")
def historia(request: Request, user=Depends(require_auth), conn=Depends(get_db)):
    cur = conn.cursor()
    cur.execute("SELECT * FROM operacje ORDER BY id DESC")
    operacje = [dict(r) for r in cur.fetchall()]

    type_order = ["przyjęcie", "wydanie", "zwrot", "utylizacja", "przywrócenie", "edycja", "import", "przypisanie_lub"]
    by_type: dict[str, int] = {}
    mass_by_type: dict[str, float] = {}
    by_day: dict[str, dict[str, int]] = {}
    for op in operacje:
        typ = str(op.get("typ") or "inne")
        by_type[typ] = by_type.get(typ, 0) + 1
        try:
            mass = float(op.get("ilosc") or 0)
        except (TypeError, ValueError):
            mass = 0.0
        mass_by_type[typ] = mass_by_type.get(typ, 0.0) + mass
        day = str(op.get("data") or "")[:10]
        if day:
            bucket = by_day.setdefault(day, {"wydanie": 0, "zwrot": 0, "utylizacja": 0, "przyjęcie": 0, "inne": 0})
            key = typ if typ in ("wydanie", "zwrot", "utylizacja", "przyjęcie") else "inne"
            bucket[key] = bucket.get(key, 0) + 1

    labels_type = [t for t in type_order if t in by_type] + sorted(t for t in by_type if t not in type_order)
    day_labels = sorted(by_day.keys())[-21:]
    charts = {
        "by_type": {
            "labels": labels_type,
            "counts": [by_type[t] for t in labels_type],
            "masa": [round(mass_by_type.get(t, 0.0), 2) for t in labels_type],
        },
        "by_day": {
            "labels": day_labels,
            "przyjecie": [by_day[d].get("przyjęcie", 0) for d in day_labels],
            "wydanie": [by_day[d].get("wydanie", 0) for d in day_labels],
            "zwrot": [by_day[d].get("zwrot", 0) for d in day_labels],
            "utylizacja": [by_day[d].get("utylizacja", 0) for d in day_labels],
        },
    }
    kpi = {
        "total": len(operacje),
        "wydania": by_type.get("wydanie", 0),
        "zwroty": by_type.get("zwrot", 0),
        "utylizacje": by_type.get("utylizacja", 0),
        "masa_utyl": round(mass_by_type.get("utylizacja", 0.0), 2),
    }
    return render_template("historia.html", {
        "operacje": operacje,
        "charts": charts,
        "kpi": kpi,
        "user": {"username": user["username"], "role": user["role"]},
    })


@router.get("/statystyki")
def statystyki(request: Request, user=Depends(require_auth), conn=Depends(get_db)):
    if user["role"] not in FARBY_ROLES:
        return RedirectResponse("/dashboard", status_code=303)
    return RedirectResponse("/magazyn/dashboard", status_code=303)


@router.get("/magazyn/dashboard")
def magazyn_dashboard_view(request: Request, user=Depends(require_auth), conn=Depends(get_db)):
    """Dashboard magazynu farb — odpowiednik arkusza Dashboard z Excela."""

    if user["role"] not in FARBY_ROLES:
        return RedirectResponse("/dashboard", status_code=303)
    cur = conn.cursor()
    from services.magazyn_dashboard import (
        list_recent_daily_reports,
        refresh_magazyn_daily_report,
    )

    stats = refresh_magazyn_daily_report(cur)
    conn.commit()
    history = [dict(h) for h in list_recent_daily_reports(cur, limit=14)]
    cur.execute("""
        SELECT farba, COUNT(*) as ile
        FROM operacje
        WHERE typ='wydanie'
        GROUP BY farba
        ORDER BY ile DESC
        LIMIT 10
    """)
    top_farby = [dict(r) for r in cur.fetchall()]
    akt = stats.get("aktywnosc") or {}
    charts = {
        # Dashboard = tylko żywy magazyn; zutylizowane nie wchodzą
        # do struktury stanu ani żadnego wykresu dashboardu.
        "status": [
            stats.get("dostepna", 0),
            stats.get("w_uzyciu", 0),
        ],
        "activity": {
            "labels": ["Dziś", "7 dni", "30 dni"],
            "wydania": [
                (akt.get("wydania") or {}).get("dzis", 0),
                (akt.get("wydania") or {}).get("tydzien", 0),
                (akt.get("wydania") or {}).get("dni30", 0),
            ],
            "zwroty": [
                (akt.get("zwroty") or {}).get("dzis", 0),
                (akt.get("zwroty") or {}).get("tydzien", 0),
                (akt.get("zwroty") or {}).get("dni30", 0),
            ],
        },
        "shelves": {
            "labels": [s.get("polka") for s in (stats.get("polki") or [])],
            "fill": [s.get("fill_pct", 0) for s in (stats.get("polki") or [])],
            "used": [s.get("used", 0) for s in (stats.get("polki") or [])],
            "max": [s.get("max", 0) for s in (stats.get("polki") or [])],
        },
        "history": history,
        "top": {
            "labels": [t.get("farba") for t in top_farby],
            "counts": [t.get("ile", 0) for t in top_farby],
        },
    }
    from services.recipes.similarity import similarity_live_summary

    return render_template(
        "magazyn_dashboard.html",
        {
            "stats": stats,
            "history": history,
            "top_farby": top_farby,
            "charts": charts,
            # Panel wymienności liczy wyłącznie żywy magazyn; szczegóły
            # (grupy, zutylizowane, składy) są na podkarcie podobieństw.
            "similarity": similarity_live_summary(cur),
            "user": {"username": user["username"], "role": user["role"]},
        },
    )


@router.get("/magazyn/podobienstwa")
def magazyn_podobienstwa_view(request: Request, user=Depends(require_auth), conn=Depends(get_db)):
    """Podkarta podobieństw: grupy z żywym stanem + osobno zutylizowane."""
    if user["role"] not in FARBY_ROLES:
        return RedirectResponse("/dashboard", status_code=303)
    from services.recipes.similarity import similarity_live_page

    return render_template(
        "magazyn_podobienstwa.html",
        {
            "data": similarity_live_page(conn.cursor()),
            "user": {"username": user["username"], "role": user["role"]},
        },
    )


@router.get("/api/magazyn/receptura/{recipe_id}/sklad")
def magazyn_receptura_sklad(
    recipe_id: int,
    request: Request,
    reference_id: int = Query(0),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    """Skład receptury do rozwijanych szczegółów podkarty (leniwe pobranie)."""
    if user["role"] not in FARBY_ROLES:
        return forbidden_response()
    from services.recipes.similarity import recipe_composition

    composition = recipe_composition(
        conn.cursor(), recipe_id, reference_id or None
    )
    if composition is None:
        return JSONResponse(
            {"success": False, "error": "notfound", "message": "Brak receptury lub jej składu"},
            status_code=404,
        )
    return JSONResponse(composition)


@router.get("/raport_utylizacji")
def raport_utylizacji(
    request: Request,
    od: str = Query(""),
    do: str = Query(""),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    cur = conn.cursor()
    if od and do:
        cur.execute("""
            SELECT farba, ilosc, data, uwagi
            FROM operacje
            WHERE typ='utylizacja' AND date(data) BETWEEN ? AND ?
            ORDER BY data DESC
        """, (od, do))
    else:
        now_local = local_now()
        do_dom = local_date_str(now_local)
        od_dom = local_date_str(now_local - timedelta(days=30))
        cur.execute("""
            SELECT farba, ilosc, data, uwagi
            FROM operacje
            WHERE typ='utylizacja' AND date(data) BETWEEN ? AND ?
            ORDER BY data DESC
        """, (od_dom, do_dom))
        od, do = od_dom, do_dom
    utylizacje = [dict(r) for r in cur.fetchall()]
    by_reason: dict[str, dict[str, float]] = {}
    by_day: dict[str, float] = {}
    by_farba: dict[str, dict[str, float]] = {}
    total_masa = 0.0
    for row in utylizacje:
        powod = str(row.get("uwagi") or "").strip() or "(brak)"
        try:
            masa = float(row.get("ilosc") or 0)
        except (TypeError, ValueError):
            masa = 0.0
        total_masa += masa
        reason = by_reason.setdefault(powod, {"n": 0, "masa": 0.0})
        reason["n"] += 1
        reason["masa"] += masa
        day = str(row.get("data") or "")[:10]
        if day:
            by_day[day] = by_day.get(day, 0.0) + masa
        farba = str(row.get("farba") or "—")
        fb = by_farba.setdefault(farba, {"n": 0, "masa": 0.0})
        fb["n"] += 1
        fb["masa"] += masa

    reason_sorted = sorted(by_reason.items(), key=lambda x: x[1]["n"], reverse=True)
    day_labels = sorted(by_day.keys())
    top_farby = sorted(by_farba.items(), key=lambda x: x[1]["masa"], reverse=True)[:10]
    charts = {
        "reasons": {
            "labels": [r[0] for r in reason_sorted],
            "counts": [int(r[1]["n"]) for r in reason_sorted],
            "masa": [round(r[1]["masa"], 2) for r in reason_sorted],
        },
        "by_day": {
            "labels": day_labels,
            "masa": [round(by_day[d], 2) for d in day_labels],
            "counts": [
                sum(1 for u in utylizacje if str(u.get("data") or "")[:10] == d)
                for d in day_labels
            ],
        },
        "top": {
            "labels": [f[0] for f in top_farby],
            "masa": [round(f[1]["masa"], 2) for f in top_farby],
            "counts": [int(f[1]["n"]) for f in top_farby],
        },
    }
    kpi = {
        "count": len(utylizacje),
        "masa": round(total_masa, 2),
        "reasons": len(by_reason),
        "avg": round(total_masa / len(utylizacje), 2) if utylizacje else 0,
    }
    return render_template("raport_utylizacji.html", {
        "utylizacje": utylizacje,
        "od": od,
        "do": do,
        "charts": charts,
        "kpi": kpi,
        "user": {"username": user["username"], "role": user["role"]},
    })


@router.get("/export_raport_utylizacji")
def export_raport_utylizacji(
    od: str = Query(""),
    do: str = Query(""),
    user=Depends(require_auth),
    conn=Depends(get_db),
):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response()
    cur = conn.cursor()
    if od and do:
        cur.execute("""
            SELECT data, farba, ilosc, uwagi
            FROM operacje
            WHERE typ='utylizacja' AND date(data) BETWEEN ? AND ?
            ORDER BY data DESC
        """, (od, do))
    else:
        now_local = local_now()
        do_dom = local_date_str(now_local)
        od_dom = local_date_str(now_local - timedelta(days=30))
        cur.execute("""
            SELECT data, farba, ilosc, uwagi
            FROM operacje
            WHERE typ='utylizacja' AND date(data) BETWEEN ? AND ?
            ORDER BY data DESC
        """, (od_dom, do_dom))
    rows = cur.fetchall()
    output = io.StringIO()
    writer = SafeCsvWriter(output)
    writer.writerow(["Data", "Farba", "Ilość (kg)", "Powód"])
    for row in rows:
        writer.writerow([row["data"], row["farba"], row["ilosc"], row["uwagi"]])
    output.seek(0)
    return StreamingResponse(output, media_type="text/csv", headers={
        "Content-Disposition": "attachment; filename=raport_utylizacji.csv"
    })


@router.get("/magazyn/export")
def export_magazyn_csv(user=Depends(require_auth), conn=Depends(get_db)):
    """Eksport całego stanu magazynu farb (pozycje, nie historia operacji)."""
    if user["role"] not in FARBY_ROLES:
        return forbidden_response()
    from services.magazyn_export import build_magazyn_csv

    content = build_magazyn_csv(conn.cursor())
    filename = f"magazyn_farb_{local_date_str()}.csv"
    return StreamingResponse(
        io.StringIO(content),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/export")
def export_csv(user=Depends(require_auth), conn=Depends(get_db)):
    if user["role"] not in FARBY_ROLES:
        return forbidden_response()
    cur = conn.cursor()
    cur.execute("SELECT * FROM operacje")
    output = io.StringIO()
    writer = SafeCsvWriter(output)
    writer.writerow(["data", "typ", "farba", "ilosc", "polka", "uwagi"])
    for row in cur.fetchall():
        writer.writerow([row["data"], row["typ"], row["farba"], row["ilosc"], row["polka"], row["uwagi"]])
    output.seek(0)
    return StreamingResponse(output, media_type="text/csv", headers={
        "Content-Disposition": "attachment; filename=logi.csv"
    })


@router.get("/magazyn/audit-korekt")
def magazyn_audit_korekt(request: Request, user=Depends(require_auth), conn=Depends(get_db)):
    """P3: ostatnie korekty magazynowe (kto/kiedy/co) — admin/manager."""
    if user["role"] not in AUDIT_VIEW_ROLES:
        return forbidden_response()
    cur = conn.cursor()
    korekty = list_recent_corrections(cur, limit=200)
    conn.commit()  # utrwala ewentualne utworzenie tabeli audytu
    return render_template("magazyn_audit_korekt.html", {
        "korekty": korekty,
        "user": {"username": user["username"], "role": user["role"]},
    })
