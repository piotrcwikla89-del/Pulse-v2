#!/usr/bin/env python3
"""Symulacja ruchu w Pulse v2 — wyłącznie lokalnie, na świeżej bazie SIM.

Bezpieczeństwo (twarde bramki):
- odmawia startu, gdy ustawione jest DATABASE_URL (produkcja/Postgres),
- odmawia startu w środowisku Render,
- baza musi mieć w nazwie „sim” i leżeć poza katalogiem repo produkcyjnego,
- wszystkie zlecenia mają prefiks SIM-, użytkownicy sim_*, LUB-y 99xx.

Przebieg przez prawdziwe endpointy HTTP aplikacji (TestClient):
planista importuje plik wsadowy Excel (format ERP) -> system wiąże artworki
z bazą color_jobs -> planista ustawia kolejki -> prepress potwierdza polimery
-> farbiarz potwierdza farby -> drukarz start + kontrola zadruku + raport
produkcji -> zwrot farb z zużyciem i polimerów -> przewijarka P1/P2.

Dane wejściowe (lokalne, prawdziwe): eksport magazynu farb, pliki dyspensera,
wyniki ekstrakcji 238 artworków PDF. Rodziny LUB: z pliku wykazu
(--lub-wykaz, eksport z /admin/export_lub_wykaz), a bez niego odtworzone
z par artwork-LUB świeżego eksportu magazynu; syntetyczne 99xx zostają
tylko dla artworków spoza wykazu i eksportu.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

HOME = Path.home()
WAREHOUSE_CSV = HOME / "workspace/user/files/magazyn_farb_2026-12-29_0_h56p.csv"
WAREHOUSE_CSV_FALLBACK = HOME / "workspace/user/files/magazyn_farb_2026-12-28_6_uzd9.csv"
EXTRACTION_JSON = HOME / "workspace/your_files/pulse-v2-ekstraktor-pdf-wyniki-238.json"
DISPENSER_FILES = [
    "Recipe14052026_3_ci8g.txt", "MOD_1_ofoa.asc",
    "type10_5_j4sq.asc", "type40_4_6rbj.asc",
]
SIM_PASSWORD = "sim-local-only"  # tylko lokalna baza SIM, nigdy produkcja
TODAY = date(2026, 12, 29)


def guard(db_path: Path) -> None:
    if os.environ.get("DATABASE_URL"):
        raise SystemExit("STOP: DATABASE_URL ustawione — symulacja nie dotyka produkcji.")
    if os.environ.get("RENDER") or os.environ.get("RENDER_SERVICE_ID"):
        raise SystemExit("STOP: środowisko Render — symulacja tylko lokalnie.")
    if "sim" not in db_path.name.lower():
        raise SystemExit("STOP: nazwa bazy symulacji musi zawierać 'sim'.")
    if db_path.resolve() == (REPO / "database.db").resolve():
        raise SystemExit("STOP: to jest baza aplikacji, nie baza SIM.")


def color_code(name: str) -> str | None:
    m = re.match(r"^\s*P\s?(\d{3,4})\b", name or "", re.I)
    return f"P{m.group(1)}" if m else None


def load_warehouse(path: Path | None = None) -> list[dict]:
    path = path or (WAREHOUSE_CSV if WAREHOUSE_CSV.exists() else WAREHOUSE_CSV_FALLBACK)
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh, delimiter=";"):
            r["waga"] = float(r["waga_kg"] or 0)
            r["code"] = color_code(r["pantone"])
            try:
                r["prod_date"] = date.fromisoformat(r["data_produkcji"])
            except (ValueError, TypeError):
                r["prod_date"] = None
            r["fresh"] = bool(r["prod_date"] and (TODAY - r["prod_date"]).days <= 365)
            rows.append(r)
    return rows



def parse_lubs(row: dict) -> list[str]:
    """LUB-y pozycji magazynowej (lub + dodatkowe_lub) jako ``LUBnnnn``."""
    out = []
    for part in re.split(r"[,;]", f"{row.get('lub') or ''},{row.get('dodatkowe_lub') or ''}"):
        m = re.search(r"(\d+)", part)
        if m:
            lub = f"LUB{int(m.group(1))}"
            if lub not in out:
                out.append(lub)
    return out


def artwork_num(value) -> str | None:
    m = re.search(r"(\d{6,7})", str(value or ""))
    return m.group(1) if m else None


def load_lub_families(warehouse, wykaz_path: Path | None = None):
    """Rodziny LUB: wykaz z systemu albo odtworzone z eksportu magazynu.

    Zwraca (artwork -> {LUB}, zbiór par (artwork, LUB), źródło).
    Eksport magazynu odtwarza tylko rodziny obecne na półkach, więc bez
    pełnego wykazu większość rodzin ma jeden artwork.
    """
    pairs: set[tuple[str, str]] = set()
    if wykaz_path and Path(wykaz_path).exists():
        with open(wykaz_path, encoding="utf-8-sig", newline="") as fh:
            sample = fh.read(2048)
            fh.seek(0)
            delim = ";" if ";" in sample.splitlines()[0] else ","
            for r in csv.DictReader(fh, delimiter=delim):
                lub_raw = r.get("lub") or r.get("LUB") or r.get("Przypisany_LUB") or ""
                art = artwork_num(r.get("artwork") or r.get("ARTWORK") or "")
                m = re.search(r"(\d+)", str(lub_raw))
                if art and m:
                    pairs.add((art, f"LUB{int(m.group(1))}"))
        source = f"wykaz {Path(wykaz_path).name}"
    else:
        for w in warehouse:
            art = artwork_num(w.get("artwork"))
            if art:
                for lub in parse_lubs(w):
                    pairs.add((art, lub))
        source = "odtworzone z eksportu magazynu"
    art2lub: dict[str, set[str]] = {}
    for art, lub in pairs:
        art2lub.setdefault(art, set()).add(lub)
    return art2lub, pairs, source


def coverage_report(warehouse, artworks, art2lub) -> dict:
    """Ile artworków PDF ma farby spotowe na stanie: wprost / przez LUB / brak."""
    live = [w for w in warehouse
            if w["status"] in ("dostepna", "w_uzyciu") and w["waga"] > 0 and w["fresh"]]
    by_code: dict[str, list[dict]] = {}
    by_art: dict[str, list[dict]] = {}
    by_lub: dict[str, list[dict]] = {}
    for w in live:
        if w["code"]:
            by_code.setdefault(w["code"], []).append(w)
        if (a := artwork_num(w.get("artwork"))):
            by_art.setdefault(a, []).append(w)
        for lub in parse_lubs(w):
            by_lub.setdefault(lub, []).append(w)
    out = {"artworkow_pdf": 0, "z_kodami_spot": 0, "bezposrednio": 0,
           "przez_lub": 0, "tylko_kod": 0, "brak": 0, "znany_w_rodzinach": 0}
    for a in artworks:
        out["artworkow_pdf"] += 1
        if a["artwork"] in art2lub:
            out["znany_w_rodzinach"] += 1
        if not a["spot_codes"]:
            continue
        out["z_kodami_spot"] += 1
        same = {w["code"] for w in by_art.get(a["artwork"], [])}
        fam = [w for lub in art2lub.get(a["artwork"], []) for w in by_lub.get(lub, [])]
        fam_codes = {w["code"] for w in fam}
        if all(c in same for c in a["spot_codes"]):
            out["bezposrednio"] += 1
        elif all(c in fam_codes for c in a["spot_codes"]):
            out["przez_lub"] += 1
        elif all(c in by_code for c in a["spot_codes"]):
            out["tylko_kod"] += 1
        else:
            out["brak"] += 1
    return out


def load_artworks() -> list[dict]:
    data = json.loads(EXTRACTION_JSON.read_text(encoding="utf-8"))
    out = []
    for r in data["results"]:
        if r["status"] == "ERROR" or not r["seps"]:
            continue
        spot = [s for s in r["seps"] if s["class"] == "print"]
        codes = sorted({c for s in spot if (c := color_code(s["color"]))})
        out.append({
            "artwork": r["order"], "job": r.get("job") or "", "status": r["status"],
            "seps": r["seps"], "spot_codes": codes,
            "named_spot": [s["color"] for s in spot if not color_code(s["color"])],
        })
    return out


def select_orders(warehouse, artworks, per_machine=5, seed=42, prefix='SIM-20261229', lub_base=9900, exclude_artworks=frozenset(), art2lub=None):
    """Dobór zleceń: separacje -> maszyna, kody spotowe na stanie i świeże."""
    rng = random.Random(seed)
    fresh_by_code: dict[str, list[dict]] = {}
    same_art: dict[str, list[dict]] = {}
    for w in warehouse:
        if w["status"] == "dostepna" and w["waga"] > 0 and w["fresh"] and w["code"]:
            fresh_by_code.setdefault(w["code"], []).append(w)
        if w["status"] == "dostepna" and w["artwork"]:
            same_art.setdefault(w["artwork"].strip(), []).append(w)
    for v in fresh_by_code.values():
        v.sort(key=lambda w: -w["waga"])

    def machine_for(n):
        return "D6" if n <= 6 else "D8" if n <= 8 else "D10" if n <= 10 else None

    candidates = []
    for a in artworks:
        machine = machine_for(len(a["seps"]))
        if not machine or not a["spot_codes"]:
            continue
        if not all(c in fresh_by_code for c in a["spot_codes"]):
            continue
        score = (len(same_art.get(a["artwork"], [])) * 10
                 + (5 if a["status"] == "SUCCESS" else 0)
                 + len(a["spot_codes"]))
        candidates.append((score, rng.random(), machine, a))
    candidates.sort(key=lambda t: (-t[0], t[1]))

    chosen, used_art, used_ink = [], set(exclude_artworks), set()
    for machine in ("D6", "D8", "D10"):
        picked = 0
        for score, _, m, a in candidates:
            if m != machine or a["artwork"] in used_art or picked >= per_machine:
                continue
            inks = {}
            ok = True
            for code in a["spot_codes"]:
                pool = [w for w in fresh_by_code[code] if w["id"] not in used_ink]
                same = [w for w in pool if (w["artwork"] or "").strip() == a["artwork"]]
                fam_lubs = (art2lub or {}).get(a["artwork"], set())
                family = [w for w in pool if fam_lubs & set(parse_lubs(w))]
                pick = (same or family or pool or [None])[0]
                if pick is None:
                    ok = False
                    break
                inks[code] = pick
            if not ok:
                continue
            used_art.add(a["artwork"])
            used_ink.update(w["id"] for w in inks.values())
            chosen.append({"machine": machine, "art": a, "inks": inks, "problem": None})
            picked += 1
    # Dwa celowe przypadki problemowe: brak farby i brak polimeru.
    rest = [a for _, _, m, a in candidates if a["artwork"] not in used_art]
    if len(rest) >= 2:
        a1, a2 = rest[0], rest[1]
        chosen.append({"machine": machine_for(len(a1["seps"])), "art": a1,
                       "inks": {}, "problem": "brak_farb"})
        inks2 = {}
        for code in a2["spot_codes"]:
            pool = [w for w in fresh_by_code[code] if w["id"] not in used_ink]
            if pool:
                inks2[code] = pool[0]
                used_ink.add(pool[0]["id"])
        chosen.append({"machine": machine_for(len(a2["seps"])), "art": a2,
                       "inks": inks2, "problem": "brak_polimerow"})
    for i, c in enumerate(chosen, 1):
        c["order"] = f"{prefix}-{i:03d}"
        real = sorted((art2lub or {}).get(c["art"]["artwork"], []))
        c["lub"] = real[0].removeprefix("LUB") if real else str(lub_base + i)
        c["lub_real"] = bool(real)
        c["meters"] = rng.choice([1200, 1800, 2400, 3000, 4200])
        c["pieces"] = c["meters"] * rng.choice([4, 6, 8])
    return chosen


def build_batch_xlsx(orders, winding, path: Path) -> None:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Plan SIM"
    headers = ["Stanowisko robocze", "Materiał", "Parent", "Zlecenie",
               "Setup Start Date", "Setup Start Time", "Artwork Number",
               "Numer wzorca", "Opis materiału", "Nazwa 1",
               "Lenght", "Production Order Qty", "Liczba kolorow"]
    ws.append(headers)
    ws_map = {"D6": "16-D006", "D8": "16-D008", "D10": "16-D010",
              "P1": "16-P001", "P2": "16-P002"}
    for o in orders + winding:
        ws.append([
            ws_map[o["machine"]], "SIM-LAMINAT", "", o["order"],
            TODAY.isoformat(), "22:00:00", o["art"]["artwork"], o["lub"],
            f"SIM {o['art']['job']}"[:80], f"SIM {o['art']['job']}"[:80],
            o["meters"], o["pieces"], len(o["art"]["seps"]),
        ])
    wb.save(path)


class _NoRedirect(__import__("urllib.request", fromlist=["HTTPRedirectHandler"]).HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class _Resp:
    def __init__(self, status, headers, text):
        self.status_code = status
        self.headers = headers
        self.text = text


class Actor:
    """Sesja HTTP jednej roli (prawdziwy serwer lokalny, obsługa CSRF)."""

    def __init__(self, base_url, username):
        import http.cookiejar
        import urllib.request
        self.base = base_url
        self.username = username
        self.token = ""
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            _NoRedirect())

    def _grab_token(self, html):
        m = re.search(r'name="csrf-token" content="([^"]+)"', html or "")
        if m:
            self.token = m.group(1)

    def _request(self, method, url, body=None, headers=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + url, data=body,
                                     method=method, headers=headers or {})
        try:
            with self.opener.open(req, timeout=60) as r:
                return _Resp(r.status, {k.lower(): v for k, v in r.headers.items()},
                             r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            return _Resp(e.code, {k.lower(): v for k, v in e.headers.items()},
                         e.read().decode("utf-8", "ignore"))

    def login(self):
        import urllib.parse
        r = self._request("GET", "/login")
        self._grab_token(r.text)
        body = urllib.parse.urlencode({
            "username": self.username, "password": SIM_PASSWORD,
            "csrf_token": self.token}).encode()
        r = self._request("POST", "/login", body,
                          {"Content-Type": "application/x-www-form-urlencoded"})
        loc = r.headers.get("location", "/dashboard")
        self._grab_token(self._request("GET", loc).text)
        return r.status_code, loc

    def post(self, url, data=None, files=None, json_body=None):
        import urllib.parse
        headers = {"X-CSRF-Token": self.token}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            return self._request("POST", url, json.dumps(json_body).encode(), headers)
        if files:
            boundary = "----sim" + os.urandom(8).hex()
            parts = []
            for field, (filename, fh, ctype) in files.items():
                content = fh.read() if hasattr(fh, "read") else fh
                parts.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; "
                    f'name="{field}"; filename="{filename}"\r\n'
                    f"Content-Type: {ctype}\r\n\r\n".encode()
                    + content + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            return self._request("POST", url, b"".join(parts), headers)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode(data or {}).encode()
        return self._request("POST", url, body, headers)

    def get(self, url):
        r = self._request("GET", url)
        self._grab_token(r.text)
        return r


def start_server(app, port=18765):
    import threading
    import urllib.request
    import uvicorn
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/login", timeout=2)
            return server, f"http://127.0.0.1:{port}"
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("Serwer SIM nie wstał na 127.0.0.1")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(HOME / "workspace/projects/pulse-simulation/sim_pulse.db"))
    ap.add_argument("--out-dir", default=str(HOME / "workspace/your_files"))
    ap.add_argument("--per-machine", type=int, default=5)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--delay", type=float, default=0.0,
                    help="pauza między krokami w sekundach (tempo nocne)")
    ap.add_argument("--waves", type=int, default=1,
                    help="liczba fal zleceń (noc: np. 8 fal co godzinę)")
    ap.add_argument("--skip-recipes", action="store_true")
    ap.add_argument("--warehouse-csv", default=None,
                    help="eksport magazynu farb (domyślnie najświeższy lokalny)")
    ap.add_argument("--lub-wykaz", default=None,
                    help="plik wykazu LUB (eksport /admin/export_lub_wykaz); "
                         "bez niego rodziny odtwarzane z eksportu magazynu")
    ap.add_argument("--cleanup", action="store_true",
                    help="usuń bazę SIM i wyjdź")
    args = ap.parse_args()

    db_path = Path(args.db)
    guard(db_path)
    if args.cleanup:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        print(f"Usunięto bazę SIM: {db_path}")
        return 0
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)

    os.environ.pop("DATABASE_URL", None)
    os.environ["PULSE_LOCAL_MODE"] = "1"
    os.environ.setdefault("SESSION_SECRET", "sim-local-secret")

    import db_compat
    db_compat._sqlite_db_path = lambda: str(db_path)  # noqa: E731
    import main as pulse_main  # init_db() na bazie SIM
    from services.security import hash_password

    events: list[dict] = []
    sim_clock = datetime(2026, 12, 29, 22, 0)

    def log(actor, action, order, result, detail=""):
        nonlocal sim_clock
        sim_clock += timedelta(minutes=random.Random(len(events)).choice([1, 2, 3, 5]))
        events.append({
            "sim_time": sim_clock.strftime("%d.%m %H:%M"), "actor": actor,
            "action": action, "order": order, "result": result,
            "detail": str(detail)[:300],
        })
        if args.delay:
            time.sleep(args.delay)

    warehouse = load_warehouse(Path(args.warehouse_csv) if args.warehouse_csv else None)
    artworks = load_artworks()
    art2lub, lub_pairs, lub_source = load_lub_families(
        warehouse, Path(args.lub_wykaz) if args.lub_wykaz else None)
    coverage = coverage_report(warehouse, artworks, art2lub)
    waves = []
    used_artworks = set()
    for wave in range(1, args.waves + 1):
        w_orders = select_orders(
            warehouse, artworks, args.per_machine, args.seed + wave,
            prefix=f"SIM-W{wave}", lub_base=9900 + (wave - 1) * 100,
            exclude_artworks=frozenset(used_artworks), art2lub=art2lub)
        used_artworks.update(o["art"]["artwork"] for o in w_orders)
        w_winding = []
        for i, src in enumerate([o for o in w_orders if not o["problem"]][:4]):
            w = dict(src)
            w["machine"] = "P1" if i % 2 == 0 else "P2"
            w["order"] = f"SIM-W{wave}-P{i + 1:02d}"
            w_winding.append(w)
        waves.append((w_orders, w_winding))
    orders = [o for w_orders, _ in waves for o in w_orders]
    winding = [o for _, w_winding in waves for o in w_winding]

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # --- użytkownicy SIM ---
    for username, role in [
        ("sim_planista", "planista"), ("sim_prepress", "prepress"),
        ("sim_farbiarz", "operator_mieszalni"), ("sim_drukarz", "drukarz"),
        ("sim_przewijarka", "operator_przewijarki"), ("sim_manager", "manager"),
    ]:
        cur.execute("INSERT OR IGNORE INTO users (username, role, password) VALUES (?,?,?)",
                    (username, role, hash_password(SIM_PASSWORD)))

    # --- magazyn farb z eksportu ---
    for w in warehouse:
        cur.execute(
            "INSERT INTO farby (id, pantone, lub, artwork, polka, waga, status, data_produkcji)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (int(w["id"]), w["pantone"], w["lub"] or None, w["artwork"] or None,
             w["polka"], w["waga"], w["status"], w["data_produkcji"]))
    log("system", "seed_magazyn", "-", "ok",
        f"{len(warehouse)} pozycji z eksportu; rodziny LUB: {lub_source}, "
        f"par={len(lub_pairs)}, pokrycie PDF={coverage}")

    # --- baza PDF: color_jobs + separacje dla wybranych artworków ---
    seen_art = set()
    for o in orders:
        art = o["art"]
        if art["artwork"] in seen_art:
            continue
        seen_art.add(art["artwork"])
        cur.execute(
            "INSERT INTO color_jobs (order_number, artwork_number, lub_number, order_name,"
            " source_path, color_count, extraction_status, extraction_method)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (art["artwork"], art["artwork"], o["lub"], art["job"],
             f"SIM/{art['artwork']}.pdf", len(art["seps"]),
             "ok" if art["status"] == "SUCCESS" else "review", "SIM-SEED"))
        job_id = cur.lastrowid
        for j, s in enumerate(art["seps"]):
            station = int(s["station"]) if str(s["station"]).isdigit() else j + 1
            cur.execute(
                "INSERT INTO color_separations (color_job_id, station_no, color_name,"
                " coverage, sort_order) VALUES (?,?,?,?,?)",
                (job_id, station, s["color"], s.get("coverage"), j))
        # rodzina LUB zlecenia (prawdziwa z wykazu/eksportu albo syntetyczna)
        try:
            cur.execute(
                "INSERT OR IGNORE INTO lub_artwork_map"
                " (lub_number, artwork_number, artwork_key, source_file)"
                " VALUES (?,?,?,?)",
                (f"LUB{o['lub']}", art["artwork"], art["artwork"], "SIM-SEED"))
        except sqlite3.Error:
            pass
    for art_num, lub in sorted(lub_pairs):
        try:
            cur.execute(
                "INSERT OR IGNORE INTO lub_artwork_map"
                " (lub_number, artwork_number, artwork_key, source_file)"
                " VALUES (?,?,?,?)", (lub, art_num, art_num, f"SIM:{lub_source}"))
        except sqlite3.Error:
            pass
    log("system", "seed_pdf", "-", "ok", f"{len(seen_art)} artworków w bazie PDF")

    # --- przypisanie farb do LUB + polimery SIM ---
    polymer_count = 0
    for o in orders:
        for code, w in o["inks"].items():
            cur.execute(
                "INSERT OR IGNORE INTO farba_lub_assignments"
                " (farba_id, lub_number, assigned_by) VALUES (?,?,?)",
                (int(w["id"]), o["lub"], "sim"))
        if o["problem"] != "brak_polimerow":
            for s in o["art"]["seps"]:
                cur.execute(
                    "INSERT INTO polymers (lub, kolor, status, lokalizacja, uwagi)"
                    " VALUES (?,?, 'dostepna', ?, 'SIM')",
                    (o["lub"], s["color"], f"SIM-PRE-{o['machine']}"))
                polymer_count += 1
    conn.commit()
    log("system", "seed_lub_polimery", "-", "ok",
        f"farby przypisane do LUB, polimerów SIM: {polymer_count}")

    # --- receptury dyspensera (prawdziwe pliki) ---
    recipe_summary = {}
    if not args.skip_recipes:
        t0 = time.time()
        try:
            from services.recipes.simple_import import import_files
            files = []
            for name in DISPENSER_FILES:
                p = HOME / "workspace/user/files" / name
                if p.exists():
                    files.append((name, p.read_bytes()))
            recipe_summary = import_files(cur, files, actor="sim")
            conn.commit()
            log("system", "import_receptur", "-", "ok",
                f"{recipe_summary} w {time.time() - t0:.1f}s")
        except Exception as exc:  # raportuj, nie ukrywaj
            conn.rollback()
            log("system", "import_receptur", "-", "blad", repr(exc))

    results = []
    for wave_idx, (orders, winding) in enumerate(waves, 1):
        # --- plik wsadowy planów ---
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        batch_path = out_dir / f"pulse-symulacja-plan-wsadowy-fala{wave_idx}.xlsx"
        build_batch_xlsx(orders, winding, batch_path)
        log("planista", "plik_wsadowy", "-", "ok",
            f"{len(orders)} zleceń druku + {len(winding)} przewijania -> {batch_path.name}")

        if wave_idx == 1:
            server, base_url = start_server(pulse_main.app)
            planista = Actor(base_url, "sim_planista")
            prepress = Actor(base_url, "sim_prepress")
            farbiarz = Actor(base_url, "sim_farbiarz")
            drukarz = Actor(base_url, "sim_drukarz")
            przewijarka = Actor(base_url, "sim_przewijarka")
            for actor in (planista, prepress, farbiarz, drukarz, przewijarka):
                code, loc = actor.login()
                log(actor.username, "login", "-", "ok" if code == 303 else f"HTTP {code}", loc)

        # --- import planów przez endpoint planisty ---
        with open(batch_path, "rb") as fh:
            r = planista.post("/planista/import-excel",
                              files={"file": (batch_path.name, fh,
                                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
        log("sim_planista", "import_planow", "-", f"HTTP {r.status_code}",
            r.headers.get("location", "")[:220])

        plans = {row["order_number"]: dict(row) for row in cur.execute(
            "SELECT * FROM production_plans WHERE order_number LIKE 'SIM-%'")}
        linked = sum(1 for p in plans.values() if p.get("color_job_id"))
        log("system", "wiazanie_artworkow", "-", "ok",
            f"planów SIM: {len(plans)}, powiązanych z bazą PDF: {linked}")

        # --- planista ustawia kolejki (odwrócenie = świadoma zmiana kolejności) ---
        # kolejka przewijarek nie jest przestawialna (reorder odrzuca P1/P2)
        for machine in ("D6", "D8", "D10"):
            ids = [p["id"] for p in sorted(
                (p for p in plans.values() if p["machine"] == machine),
                key=lambda p: (p.get("sort_order") or 0, p["id"]))]
            if len(ids) > 1:
                r = planista.post("/planista/queue/reorder", json_body={
                    "machine": machine, "scope": "live",
                    "ordered_ids": list(reversed(ids))})
                log("sim_planista", "kolejka", machine, f"HTTP {r.status_code}",
                    r.text[:160])

        # --- przebieg ról per zlecenie druku ---
        # results akumulowane między falami
        for o in orders:
            plan = plans.get(o["order"])
            if not plan:
                results.append({**o, "outcome": "brak_planu"})
                log("system", "plan", o["order"], "blad", "plan nie powstał po imporcie")
                continue
            pid, machine = plan["id"], o["machine"]
            # prepress: polimery
            r = prepress.post(f"/maszyna/{machine.lower()}/plan/{pid}/potwierdz-asortyment")
            loc = r.headers.get("location", "")
            pre_ok = "success=" in loc
            log("sim_prepress", "polimery", o["order"],
                "ok" if pre_ok else "blad", loc[:200])
            # farbiarz: farby
            r = farbiarz.post(f"/maszyna/{machine.lower()}/plan/{pid}/potwierdz-asortyment")
            loc = r.headers.get("location", "")
            ink_ok = "success=" in loc
            log("sim_farbiarz", "farby", o["order"],
                "ok" if ink_ok else "blad", loc[:200])
            if not (pre_ok and ink_ok):
                results.append({**o, "outcome": "stop_przygotowanie",
                                "pre_ok": pre_ok, "ink_ok": ink_ok})
                continue
            # drukarz: wybór maszyny, start, kontrola, raport
            drukarz.post("/select-machine", data={"machine": machine})
            drukarz.get(f"/maszyna/{machine.lower()}/plany")
            r = drukarz.post(f"/maszyna/{machine.lower()}/job/{pid}/start")
            log("sim_drukarz", "start", o["order"], f"HTTP {r.status_code}",
                r.headers.get("location", "")[:160])
            pieces = o["pieces"]
            nok = max(1, pieces // 200)
            ok_qty = pieces - nok
            r = drukarz.post(f"/maszyna/{machine.lower()}/job/{pid}/submit-report", data={
                "report_type": "print_control", "report_date": TODAY.isoformat(),
                "shift": "noc", "job_number": o["order"], "roll_meters": o["meters"],
                "roll_pieces": pieces, "dimensions_match": "tak",
                "colors_match": "tak", "barcode_grade": "A", "notes": "SIM kontrola"})
            log("sim_drukarz", "kontrola_zadruku", o["order"], f"HTTP {r.status_code}",
                r.headers.get("location", "")[:160])
            r = drukarz.post(f"/maszyna/{machine.lower()}/job/{pid}/submit-report", data={
                "report_type": "production", "report_date": TODAY.isoformat(),
                "shift": "noc", "job_number": o["order"], "quantity": pieces,
                "ok_quantity": ok_qty, "nok_quantity": nok,
                "notes": "SIM wykonanie na sucho"})
            log("sim_drukarz", "raport_produkcji", o["order"], f"HTTP {r.status_code}",
                f"OK {ok_qty} NOK {nok}; " + r.headers.get("location", "")[:120])
            # zwrot farb z zużyciem i polimerów
            consumed = 0.0
            for code, w in o["inks"].items():
                use = round(min(w["waga"] * 0.4, 0.05 + o["meters"] / 20000), 3)
                consumed += use
                farbiarz.post("/zwrot", data={
                    "id": int(w["id"]), "waga": round(w["waga"] - use, 3)})
            for row in cur.execute(
                    "SELECT id FROM polymers WHERE lub=? AND status='w_uzyciu'",
                    (o["lub"],)).fetchall():
                prepress.post("/zwroc_polimer", data={"id": row["id"]})
            log("sim_farbiarz", "zwrot_farb", o["order"], "ok",
                f"zużycie umowne {consumed:.2f} kg, polimery zwrócone")
            results.append({**o, "outcome": "completed", "ok_qty": ok_qty,
                            "nok_qty": nok, "consumed_kg": round(consumed, 3)})

        # --- przewijarki ---
        for o in winding:
            plan = plans.get(o["order"])
            if not plan:
                log("system", "plan", o["order"], "blad", "brak planu przewijarki")
                continue
            pid, machine = plan["id"], o["machine"]
            przewijarka.post("/select-przewijarka", data={"machine": machine})
            przewijarka.get(f"/przewijarka/{machine.lower()}/plany")
            r = przewijarka.post(f"/przewijarka/{machine.lower()}/job/{pid}/start")
            log("sim_przewijarka", "start", o["order"], f"HTTP {r.status_code}")
            r = przewijarka.post(
                f"/przewijarka/{machine.lower()}/job/{pid}/submit-winding-report",
                data={"report_date": TODAY.isoformat(), "shift": "noc",
                      "cut_meters": 12, "ok_meters": o["meters"] - 12,
                      "nok_meters": 12, "notes": "SIM przewijanie"})
            log("sim_przewijarka", "raport_przewijania", o["order"],
                f"HTTP {r.status_code}", r.headers.get("location", "")[:140])
            r = przewijarka.post(f"/przewijarka/{machine.lower()}/job/{pid}/complete")
            log("sim_przewijarka", "zakonczenie", o["order"], f"HTTP {r.status_code}")

    # --- weryfikacja końcowa z bazy ---
    final = {row["order_number"]: dict(row) for row in cur.execute(
        "SELECT * FROM production_plans WHERE order_number LIKE 'SIM-%'")}
    reports = cur.execute(
        "SELECT COUNT(*) FROM production_reports WHERE job_number LIKE 'SIM-%'"
    ).fetchone()[0]
    winding_reports = cur.execute(
        "SELECT COUNT(*) FROM winding_reports WHERE order_number LIKE 'SIM-%'"
    ).fetchone()[0]
    all_orders = [o for w_orders, _ in waves for o in w_orders]
    completed = [o for o in all_orders
                 if final.get(o["order"], {}).get("status") == "completed"]
    locked_inks = cur.execute(
        "SELECT COUNT(*) FROM farby WHERE status='w_uzyciu'").fetchone()[0]
    locked_polymers = cur.execute(
        "SELECT COUNT(*) FROM polymers WHERE status='w_uzyciu'").fetchone()[0]
    notifications = cur.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
    summary = {
        "orders_print": sum(len(w[0]) for w in waves), "orders_winding": sum(len(w[1]) for w in waves), "waves": args.waves,
        "plans_created": len(final), "linked_pdf": linked,
        "completed_print": len(completed),
        "production_reports": reports, "winding_reports": winding_reports,
        "events": len(events), "locked_inks_w_uzyciu": locked_inks,
        "locked_polymers_w_uzyciu": locked_polymers, "notifications": notifications,
        "errors": [e for e in events if e["result"] == "blad"],
        "recipe_import": {k: v for k, v in recipe_summary.items()
                          if isinstance(v, (int, str))},
        "db": str(db_path), "batch_file": str(batch_path),
    }
    report = {"summary": summary, "events": events,
              "orders": [{k: v for k, v in r.items() if k not in ("art", "inks")}
                         | {"artwork": r["art"]["artwork"],
                            "colors": r["art"]["spot_codes"],
                            "separations": len(r["art"]["seps"])}
                         for r in results]}
    report_path = out_dir / "pulse-symulacja-prototyp.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                           encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"Raport: {report_path}")
    server.should_exit = True
    conn.close()
    return 0 if completed else 1


if __name__ == "__main__":
    raise SystemExit(main())
