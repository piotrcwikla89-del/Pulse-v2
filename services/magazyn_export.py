"""Eksport stanu magazynu farb do CSV.

Jeden wiersz = jedna pozycja magazynu (wiadro), ze wszystkimi polami
potrzebnymi do analizy powiązań z recepturami dyspensera: nazwa/Pantone,
LUB (także dodatkowe przypisania), artwork, półka, waga, status i data
produkcji. Format przyjazny polskiemu Excelowi: średnik + BOM UTF-8.
"""

from __future__ import annotations

import io

from services.csv_safe import SafeCsvWriter

HEADER = [
    "id",
    "pantone",
    "lub",
    "dodatkowe_lub",
    "artwork",
    "polka",
    "waga_kg",
    "status",
    "data_produkcji",
]


def build_magazyn_csv(cur) -> str:
    """Zbuduj treść CSV z całym stanem tabeli farby (posortowanym po półce)."""
    cur.execute(
        "SELECT id, pantone, lub, artwork, polka, waga, status, data_produkcji "
        "FROM farby ORDER BY polka, pantone, id"
    )
    farby = [dict(row) for row in cur.fetchall()]

    extra_lubs: dict[int, list[str]] = {}
    try:
        cur.execute(
            "SELECT farba_id, lub_number FROM farba_lub_assignments ORDER BY lub_number"
        )
        for row in cur.fetchall():
            row = dict(row)
            extra_lubs.setdefault(row["farba_id"], []).append(str(row["lub_number"]))
    except Exception:
        extra_lubs = {}

    output = io.StringIO()
    output.write("\ufeff")  # BOM: polskie znaki w Excelu
    writer = SafeCsvWriter(output, delimiter=";")
    writer.writerow(HEADER)
    for fb in farby:
        lub = (fb.get("lub") or "").strip()
        dodatkowe = [l for l in extra_lubs.get(fb["id"], []) if l != lub]
        writer.writerow(
            [
                fb["id"],
                fb.get("pantone") or "",
                lub,
                ", ".join(dodatkowe),
                fb.get("artwork") or "",
                fb.get("polka") or "",
                fb.get("waga") if fb.get("waga") is not None else "",
                fb.get("status") or "",
                fb.get("data_produkcji") or "",
            ]
        )
    return output.getvalue()
