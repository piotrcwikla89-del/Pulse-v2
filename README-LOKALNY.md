# Pulse Planista + Ekstraktor PDF (program lokalny, Windows, offline)

Samodzielny program z panelem planisty i ekstraktorem separacji PDF z Pulse v2.
Działa w pełni lokalnie: bez internetu, bez logowania, bez synchronizacji z Renderem.
Magazyn, maszyny, raporty i użytkownicy nie są częścią tego programu.

## Uruchomienie

### Wariant A: gotowy plik .exe (zalecany)

1. Pobierz `PulsePlanista.exe` z artefaktów GitHub Actions
   (workflow „Build Pulse Planista (Windows)”) albo zbuduj go sam (niżej).
2. Kliknij dwukrotnie. Otworzy się konsola i przeglądarka z panelem planisty
   pod adresem `http://127.0.0.1:8765/planista`.
3. Zamknięcie: `Ctrl+C` w konsoli albo zamknięcie okna konsoli.

Windows SmartScreen może ostrzec o nieznanym wydawcy (plik nie jest podpisany) —
„Więcej informacji” → „Uruchom mimo to”.

### Wariant B: start.bat (bez .exe)

Wymaga Pythona 3.12 z python.org (przy instalacji zaznacz „Add python.exe to PATH”).
Rozpakuj repozytorium i kliknij `start.bat` — przy pierwszym uruchomieniu utworzy
`.venv` i zainstaluje zależności, potem wystartuje program tak samo jak .exe.

### Wariant C: ręcznie

```bat
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-local.txt
.venv\Scripts\python local_app.py
```

Opcje: `--port 8765`, `--no-browser`, `--data-dir D:\PulsePlanistaDane`.

## Gdzie są dane

Domyślnie `%APPDATA%\PulsePlanista`:

- `pulse-planista.db` — baza SQLite (plany, katalog kolorów, drafty, kolejki),
- `planner_uploads\` — wgrane PDF-y,
- `planner_thumbs\` — miniatury artworków.

Kopia zapasowa = skopiowanie tego folderu. Nic nie wysyła się do internetu;
serwer słucha tylko na `127.0.0.1` (ten komputer).

## Co działa

- Panel planisty w układzie jak w Pulse v2 (drukarnia / przewijanie / historia),
- import planu produkcyjnego i katalogu kolorów z Excela (.xlsx),
- skan folderu PDF z dysku (np. folder artworków) i wgrywanie PDF-ów,
- ekstrakcja separacji nowym ekstraktorem (legenda + faktycznie malowane
  coloranty; biel, lakier, foil i primer na liście separacji),
- miniatury artworków, kolejki maszyn D6/D8/D10 i P1/P2, drafty, publikacja
  planu do lokalnych kolejek, color matching.

## OCR (opcjonalny)

Program działa bez OCR: czyta legendę z warstwy tekstowej i wnętrze PDF-a.
OCR przydaje się tylko dla legend zamienionych na krzywe. Żeby go włączyć:
zainstaluj tesseract-ocr dla Windows, doinstaluj pakiety z komentarza
w `requirements-local.txt` i ustaw `PULSE_OCR_ENABLED=1`.
W gotowym .exe OCR jest wyłączony (mniejszy plik, szybszy start).

## Budowanie .exe

Lokalnie na Windows:

```bat
.venv\Scripts\python -m pip install pyinstaller
.venv\Scripts\pyinstaller packaging\PulsePlanista.spec --noconfirm
```

Wynik: `dist\PulsePlanista.exe`. Albo przez GitHub Actions:
zakładka Actions → „Build Pulse Planista (Windows)” → Run workflow →
artefakt `PulsePlanista-windows`.

## Uwagi

- Jeden program = jedna baza na tym komputerze. Nie uruchamiaj dwóch kopii
  na tej samej bazie jednocześnie.
- Publikacja planu działa tylko w lokalnych kolejkach — nie wysyła nic
  na Render ani do maszyn. Synchronizacja to osobna decyzja na później.
