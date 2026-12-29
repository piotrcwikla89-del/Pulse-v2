# Symulacja ruchu Pulse v2 (lokalna, bezpieczna)

Symuluje nocny ruch w systemie przez prawdziwe endpointy HTTP aplikacji,
ale **wyłącznie lokalnie**: świeża baza SQLite `sim_pulse.db`, serwer
`127.0.0.1`, użytkownicy `sim_*`, zlecenia `SIM-W<fala>-NNN`, LUB-y `99xx`.
Produkcyjny Render i prawdziwe dane nie są dotykane — skrypt ma twarde
bramki: odmawia startu przy ustawionym `DATABASE_URL`, w środowisku Render
i dla bazy bez „sim” w nazwie.

## Przebieg jednej fali

1. Seed z prawdziwych danych lokalnych: magazyn farb (eksport CSV),
   receptury dyspensera (katalog + MOD + historia), baza PDF
   (`color_jobs` + separacje z wyników ekstrakcji 238 artworków).
   Rodziny LUB: z pliku wykazu (`--lub-wykaz`, eksport z panelu admina
   `/admin/export_lub_wykaz`), a bez niego odtworzone z par artwork–LUB
   świeżego eksportu magazynu (`--warehouse-csv`); syntetyczne `99xx`
   zostają tylko dla artworków spoza wykazu i eksportu. Seed loguje
   pokrycie farb artworków PDF: wprost / przez LUB / tylko kod / brak.
2. Generator pliku wsadowego Excel w formacie ERP planisty
   (Stanowisko robocze / Zlecenie / Artwork Number / Numer wzorca=LUB).
3. Planista importuje plik (`/planista/import-excel`) — system wiąże
   artworki z bazą PDF — i ustawia kolejki (`/planista/queue/reorder`).
4. Prepress potwierdza polimery, farbiarz farby
   (`potwierdz-asortyment`, auto-pobranie z magazynu).
5. Drukarz: start, kontrola zadruku, raport produkcji OK/NOT OK.
6. Zwrot farb z umownym zużyciem i zwrot polimerów.
7. Przewijarki P1/P2: start, raport przewijania, zakończenie.
8. Dwa celowe przypadki problemowe na falę: brak farb i brak polimerów —
   system ma je zatrzymać na przygotowaniu i tak się dzieje.

## Uruchomienie

```bash
# prototyp: 1 fala, 5 zleceń na maszynę + 2 problemowe + 4 przewijania
python tools/simulation/simulate.py

# noc: 8 fal, tempo ~1 krok / 20 s (fala ≈ 45–60 min ruchu)
python tools/simulation/simulate.py --waves 8 --per-machine 5 --delay 20

# wierniejsza symulacja: świeży eksport magazynu + wykaz LUB z systemu
python tools/simulation/simulate.py --waves 8 --delay 20 \
  --warehouse-csv ~/workspace/user/files/magazyn_farb_2026-12-29_0_h56p.csv \
  --lub-wykaz ~/workspace/user/files/wykaz_lub.csv

# czyszczenie danych SIM
python tools/simulation/simulate.py --cleanup
```

Wyniki: `pulse-symulacja-prototyp.json` (zdarzenia per aktor i czas
symulowany), `pulse-symulacja-plan-wsadowy-fala<N>.xlsx` w katalogu
`--out-dir` (domyślnie `~/workspace/your_files`).

## Plan nocny (propozycja)

- Skala: 8 fal × (15 zleceń druku + 2 problemowe + 4 przewijania)
  = 136 zleceń druku i 32 przewijania przez noc.
- Tempo: `--delay 20` daje falę w ok. 45–60 minut; całość 6–8 godzin.
- Zatrzymanie: Ctrl+C / kill procesu; baza SIM zostaje do oględzin.
- Czyszczenie: `--cleanup` usuwa bazę SIM; pliki wsadowe i raport JSON
  zostają jako dowód przebiegu.
- Ograniczenie: pula artworków z świeżymi farbami spotowymi na stanie
  ogranicza liczbę fal bez powtórek artworków; farby po zwrocie wracają
  do puli, polimery SIM są generowane per zlecenie.
