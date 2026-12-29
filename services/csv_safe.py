"""Bezpieczny eksport CSV (paczka P5) — neutralizacja CSV/formula injection.

Komórka tekstowa, która po odrzuceniu wiodących białych znaków zaczyna się
od ``=``, ``+``, ``-`` albo ``@`` (albo od tabulatora/CR, po których Excel
też potrafi dojść do formuły), jest w arkuszu kalkulacyjnym interpretowana
jako formuła — także groźna, np. DDE albo hiperłącze. Takie komórki
poprzedzamy apostrofem: Excel/LibreOffice traktują je wtedy jako tekst
(apostrof jest znacznikiem tekstu, nie częścią wyświetlanej wartości).

Wyjątki, żeby nie psuć danych liczbowych:
- wartości liczbowe (int/float/Decimal) przechodzą bez zmian, więc liczby
  ujemne eksportują się jak dotychczas;
- tekst, który w całości jest liczbą (``-5``, ``+2,5``, ``-1.5e3``),
  też zostaje bez zmian — arkusz odczyta go jako liczbę, nie formułę.

Wszystkie eksporty CSV w aplikacji mają używać ``SafeCsvWriter`` zamiast
gołego ``csv.writer`` (magazyn farb, historia operacji, raport utylizacji,
plany maszyny; eksportu receptur do CSV w aplikacji nie ma).
"""

from __future__ import annotations

import csv
import re

_FORMULA_PREFIXES = ("=", "+", "-", "@")
_LEADING_BLANKS = " \t\r\n"
# Cała komórka jest liczbą (kropka albo polski przecinek dziesiętny).
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][+-]?\d+)?$")


def sanitize_csv_cell(value):
    """Zwraca komórkę bezpieczną dla arkusza kalkulacyjnego.

    Typy inne niż str (liczby, None) przechodzą bez zmian — formatowanie
    zostaje po stronie ``csv.writer`` jak dotychczas.
    """
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(_LEADING_BLANKS)
    if not stripped:
        return value
    if stripped[0] not in _FORMULA_PREFIXES and value[0] not in "\t\r":
        return value
    if _NUMBER_RE.match(stripped):
        return value
    return "'" + value


def sanitize_csv_row(row) -> list:
    return [sanitize_csv_cell(cell) for cell in row]


class SafeCsvWriter:
    """Opakowanie na ``csv.writer`` neutralizujące każdą komórkę.

    Interfejs jak ``csv.writer`` (``writerow``/``writerows``), więc podmiana
    w miejscu eksportu nie zmienia formatu pliku (delimiter, quoting, BOM
    dokłada wywołujący jak dotychczas).
    """

    def __init__(self, fileobj, **writer_kwargs):
        self._writer = csv.writer(fileobj, **writer_kwargs)

    def writerow(self, row):
        return self._writer.writerow(sanitize_csv_row(row))

    def writerows(self, rows):
        for row in rows:
            self.writerow(row)
