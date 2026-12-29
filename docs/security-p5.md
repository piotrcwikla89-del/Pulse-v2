# P5: CSV injection, XSS, nagłówki bezpieczeństwa

Notatka z paczki P5 (gałąź `feature/security-p0-p5`). Bez zmian logiki
biznesowej — tylko neutralizacja/escapowanie i nagłówki.

## CSV injection

Wspólny helper: `services/csv_safe.py` (`SafeCsvWriter`,
`sanitize_csv_cell`). Komórka tekstowa zaczynająca się (po białych znakach)
od `=`, `+`, `-`, `@`, tabulatora lub CR dostaje prefiks apostrofu, więc
Excel/LibreOffice pokazują ją jako tekst, nie formułę. Liczby — także
ujemne i zapisane tekstowo (`-5`, `+2,5`) — przechodzą bez zmian, format
pliku (delimiter, BOM) bez zmian.

Eksporty objęte helperem (wszystkie, jakie są w aplikacji):

- `GET /magazyn/export` — stan magazynu farb (`services/magazyn_export.py`),
- `GET /export` — historia operacji magazynu (`logi.csv`),
- `GET /export_raport_utylizacji` — raport utylizacji,
- `GET /maszyna/{machine}/export-csv` — plany maszyny.

Eksportu receptur do CSV w aplikacji nie ma (receptury są tylko
importowane); gdyby powstał, ma użyć `SafeCsvWriter`. Przy okazji nazwy
plików do pobrania budowane z parametrów URL (plany maszyny, PDF raportu
zmiany kierownika) są ograniczone do bezpiecznych znaków, żeby parametr
nie wstrzyknął cudzysłowu/CRLF do nagłówka `Content-Disposition`.

## XSS — co naprawiono

Szablony Jinja mają `autoescape=True` i nie ma żadnego `|safe`; komunikaty
`error`/`message` z parametrów URL są escapowane. Znalezione luki były
w kontekstach, których autoescape nie chroni:

1. **Filtr `tojson`** (`helpers.py`) zwracał goły `json.dumps` jako
   `Markup`: `</script>` w danych (np. nazwa farby na wykresie historii)
   zamykał blok `<script>`, a apostrof kończył atrybut
   `data-plan-json='...'` w planiście. Teraz `<`, `>`, `&`, `'`, `\"`,
   U+2028/U+2029 są escapowane jako `\uXXXX` — `JSON.parse` i JS czytają
   te same wartości, parser HTML nie widzi końca tagu/atrybutu.
2. **`onclick="confirm('... {{ dane }} ...')"`** (admin: nazwa użytkownika,
   magazyn: pantone + LUB, polimery: kolor + LUB) — apostrof w danych
   wychodził ze stringa JS (encja `&#39;` jest dekodowana przed wykonaniem
   handlera). Komunikat jest teraz przekazywany przez `|tojson`.
3. **Przeglądarka folderów** (`templates/_folder_picker.html`) wstawiała
   nazwę folderu z dysku serwera i treść błędu przez `innerHTML` bez
   escapowania — dodany `escapeHtml`.
4. **Toasty** w magazynie i polimerach wstawiały komunikat przez
   `innerHTML` — teraz `textContent` (komunikaty były statyczne, to
   zabezpieczenie na przyszłość).
5. **`return_to` z URL** w magazynie/polimerach trafiał bez walidacji do
   `href` (`javascript:...` = XSS po kliknięciu); walidacja istniała tylko
   dla POST. Teraz GET i POST używają `helpers.safe_local_path`
   (tylko `/maszyna/...` i `/plany...`). Ten sam helper chroni
   przekierowania `return_to` w recepturach przed `//evil.example`
   (open redirect; wcześniej wystarczył początkowy `/`).

## XSS — miejsca świadomie zostawione (celowy HTML serwera)

Te miejsca wstawiają HTML, ale bez nieescapowanych danych użytkownika:

- `magazyn.html`/`polimery.html`: `updateRow` wstawia fragment
  `row.html`/`polimery_row.html` pobrany z serwera — renderowany przez
  Jinja z autoescape, jak cała strona.
- `planista.html`: budowanie wierszy/kart przez `innerHTML` z danymi
  z API — pola użytkownika przechodzą przez lokalne `escapeHtml`
  (w tym atrybuty `data-*` i JSON kolorów); bez escapowania zostają
  wyłącznie liczby/identyfikatory z bazy, nazwy maszyn z ustalonej listy
  i fragmenty HTML budowane przez własne funkcje (`chips`, `prepPill`,
  `fmtCell`, `patternCellHtml`) z escapowanymi polami. Cache kafelków
  (`outerHTML`) odtwarza już wyrenderowany, escapowany DOM.
- `magazyn.html`: panel historii receptury (`renderTracePanel`) — wszystkie
  pola przez `escapeHtml`; szerokość paska składu to liczba przycięta
  do 0–100.
- `_notification_poll.html`, `admin_recipe_physical.html`, panel admina:
  dane wstawiane przez `textContent`; `innerHTML` tylko ze statycznym
  szkieletem HTML bez danych.
- Odpowiedzi `HTMLResponse` z komunikatami błędów w routerach — stałe
  teksty, bez parametrów użytkownika.

## Nagłówki i cookie sesji

`services/security_headers.py`, middleware najbardziej zewnętrzne w
`main.py`: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`
(aplikacja nie używa iframe), `Referrer-Policy: same-origin`,
`Permissions-Policy: camera=(), microphone=(), geolocation=()`,
`Strict-Transport-Security: max-age=31536000` tylko na HTTPS
(Render/`FORCE_HTTPS`, bez `includeSubDomains`/`preload`).

Cookie sesji: `HttpOnly` zawsze (Starlette), `SameSite=Lax`,
`Secure` na Render/HTTPS; lokalnie po HTTP bez `Secure` (inaczej
przeglądarka odrzuciłaby cookie w programie lokalnym).

### CSP — decyzja do podjęcia

Włączona jest tylko `Content-Security-Policy-Report-Only` opisująca obecny
kształt strony (`'self'` + CDN jsDelivr/cdnjs + `'unsafe-inline'` dla
skryptów i stylów). Wymuszająca CSP **z** `'unsafe-inline'` niewiele daje
przeciw XSS, a wymuszająca **bez** niego zepsułaby aplikację: szablony mają
dużo skryptów/stylów inline i handlery `onclick`. Przejście na tryb
wymuszający wymaga osobnej pracy (nonce na skrypty inline albo wyniesienie
JS do plików statycznych) i decyzji właściciela — dlatego P5 jej nie
wymusza. Tryb report-only niczego nie blokuje; raporty naruszeń nie są
zbierane (brak `report-uri`), nagłówek służy jako udokumentowana polityka
i punkt wyjścia.
