"""Limity i walidacja uploadów (P4).

Zasady:

- każdy upload ma limit rozmiaru pojedynczego pliku, a uploady zbiorcze
  dodatkowo limit liczby plików i łącznego rozmiaru;
- rozszerzenie i sygnatura zawartości (magic bytes) są sprawdzane tam,
  gdzie wcześniej ich brakowało (PDF ``%PDF-``, Excel ZIP ``PK``,
  CSV/receptury: tekst UTF-8 bez bajtów NUL);
- walidacja **całej paczki przed zapisem czegokolwiek** — odrzucenie
  jednego pliku oznacza brak zapisu częściowego (ani plików na dysku,
  ani importu do bazy);
- odrzucenie zwraca jasny komunikat po polsku (``UploadRejected``),
  routery pokazują go użytkownikowi tak jak dotychczasowe błędy importu;
- ``UploadSizeLimitMiddleware`` odrzuca (413) żądania uploadu, których
  deklarowany ``Content-Length`` przekracza limit ścieżki, zanim ciało
  zostanie wczytane/spoolowane przez parser multipart. Żądania bez
  ``Content-Length`` (chunked — przeglądarki ich dla formularzy nie
  używają) nadal podlegają limitom w handlerach.

Limity dobrane do realnych plików z zapasem, żeby nie psuć pracy:
artworki PDF miewają kilkanaście MB (limit 50 MB/plik), katalog receptur
ok. 2 MB (limit 25 MB/plik), plany/katalogi Excel kilka MB (25 MB),
CSV magazynowe znacznie mniej (10 MB). Każdy limit można podnieść
zmienną środowiskową ``PULSE_UPLOAD_<KATEGORIA>_MAX_MB``.
"""

from __future__ import annotations

import os

MB = 1024 * 1024


def _max_mb(env_name: str, default_mb: int) -> int:
    raw = (os.environ.get(env_name) or "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value * MB
        except ValueError:
            pass
    return default_mb * MB


def pdf_max_bytes() -> int:
    return _max_mb("PULSE_UPLOAD_PDF_MAX_MB", 50)


def excel_max_bytes() -> int:
    return _max_mb("PULSE_UPLOAD_EXCEL_MAX_MB", 25)


def csv_max_bytes() -> int:
    return _max_mb("PULSE_UPLOAD_CSV_MAX_MB", 10)


def recipe_max_bytes() -> int:
    return _max_mb("PULSE_UPLOAD_RECIPE_MAX_MB", 25)


PDF_MAX_FILES = 100
PDF_MAX_TOTAL_BYTES = 500 * MB
RECIPE_MAX_FILES = 20
RECIPE_MAX_TOTAL_BYTES = 100 * MB

# Limity łącznego rozmiaru żądania per ścieżka uploadu (middleware 413).
# Wartości liczone przy starcie procesu — zmiana env wymaga restartu,
# tak jak pozostała konfiguracja.
def _request_limits() -> dict[str, int]:
    return {
        "/admin/upload-pdfs": PDF_MAX_TOTAL_BYTES,
        "/planista/upload-pdfs": PDF_MAX_TOTAL_BYTES,
        "/admin/receptury/import": RECIPE_MAX_TOTAL_BYTES,
        "/admin/receptury/import/preview": RECIPE_MAX_TOTAL_BYTES,
        "/admin/import_farby": excel_max_bytes(),
        "/admin/import_polimery": csv_max_bytes(),
        "/admin/import_plany": excel_max_bytes(),
        "/admin/import_lub_wykaz": excel_max_bytes(),
        "/planista/import-excel": excel_max_bytes(),
    }


# Narzut multipart (nagłówki pól, csrf_token) ponad rozmiar plików.
_MULTIPART_OVERHEAD = 1 * MB


class UploadRejected(ValueError):
    """Upload odrzucony przez walidację P4; str() = komunikat dla użytkownika."""


def _fmt_mb(nbytes: int) -> str:
    return f"{nbytes / MB:.0f} MB" if nbytes >= MB else f"{nbytes // 1024} KB"


def validate_extension(filename: str, allowed: set[str], label: str) -> str:
    """Zwraca rozszerzenie (z kropką, małe litery) albo odrzuca upload.

    ``allowed`` może zawierać ``""`` dla plików bez rozszerzenia
    (eksporty dyspensera bywają bez rozszerzenia).
    """

    name = (filename or "").strip()
    ext = os.path.splitext(name)[1].lower()
    if ext not in allowed:
        pretty = ", ".join(sorted(e for e in allowed if e)) or "bez rozszerzenia"
        raise UploadRejected(
            f"Plik „{name or '(bez nazwy)'}” ma niedozwolony typ. "
            f"Dla {label} dozwolone: {pretty}."
        )
    return ext


def validate_content(kind: str, filename: str, data: bytes) -> None:
    """Sygnatura zawartości: kind = 'pdf' | 'excel' | 'text'."""

    name = filename or "(bez nazwy)"
    if not data:
        raise UploadRejected(f"Plik „{name}” jest pusty.")
    if kind == "pdf" and not data.startswith(b"%PDF-"):
        raise UploadRejected(
            f"Plik „{name}” nie jest prawidłowym PDF (brak sygnatury %PDF-)."
        )
    if kind == "excel" and not data.startswith(b"PK\x03\x04"):
        raise UploadRejected(
            f"Plik „{name}” nie jest prawidłowym plikiem Excel .xlsx/.xlsm."
        )
    if kind == "text":
        if b"\x00" in data:
            raise UploadRejected(
                f"Plik „{name}” nie jest plikiem tekstowym (zawiera bajty binarne)."
            )
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise UploadRejected(
                f"Plik „{name}” ma nieprawidłowe kodowanie — oczekiwano UTF-8."
            ) from None


async def read_upload_limited(upload, max_bytes: int, label: str) -> bytes:
    """Czyta UploadFile porcjami; ponad limit = odrzucenie bez doczytywania."""

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UploadRejected(
                f"Plik „{upload.filename or '(bez nazwy)'}” przekracza limit "
                f"{_fmt_mb(max_bytes)} dla {label}."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def read_upload_limited_sync(upload, max_bytes: int, label: str) -> bytes:
    """Wariant synchroniczny dla endpointów ``def`` (``plik.file``)."""

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = upload.file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UploadRejected(
                f"Plik „{upload.filename or '(bez nazwy)'}” przekracza limit "
                f"{_fmt_mb(max_bytes)} dla {label}."
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def collect_uploads(
    files,
    *,
    label: str,
    allowed_exts: set[str],
    kind: str,
    max_file_bytes: int,
    max_files: int,
    max_total_bytes: int,
) -> list[tuple[str, bytes]]:
    """Waliduje całą paczkę i zwraca [(nazwa, zawartość)].

    Nic nie jest zapisywane — wywołujący zapisuje dopiero po powrocie
    z tej funkcji, więc odrzucenie = brak zapisu częściowego.
    Puste pola pliku (przeglądarka wysyła je przy braku wyboru) są
    pomijane jak dotychczas; paczka bez żadnego pliku = odrzucenie.
    """

    real = [f for f in files if (f.filename or "").strip()]
    if not real:
        raise UploadRejected(f"Nie wybrano plików ({label}).")
    if len(real) > max_files:
        raise UploadRejected(
            f"Za dużo plików: {len(real)} (limit {max_files} dla {label}). "
            "Podziel upload na mniejsze paczki."
        )
    collected: list[tuple[str, bytes]] = []
    total = 0
    for upload in real:
        name = (upload.filename or "").strip()
        validate_extension(name, allowed_exts, label)
        data = await read_upload_limited(upload, max_file_bytes, label)
        validate_content(kind, name, data)
        total += len(data)
        if total > max_total_bytes:
            raise UploadRejected(
                f"Łączny rozmiar paczki przekracza limit "
                f"{_fmt_mb(max_total_bytes)} dla {label}. "
                "Podziel upload na mniejsze paczki."
            )
        collected.append((name, data))
    return collected


def collect_single_sync(
    upload,
    *,
    label: str,
    allowed_by_ext: dict[str, tuple[str, int]],
) -> tuple[str, bytes, str]:
    """Jeden plik (endpointy synchroniczne): rozszerzenie decyduje o
    rodzaju i limicie, np. {'.xlsx': ('excel', limit), '.csv': ('text', limit)}.
    Zwraca (nazwa, zawartość, rozszerzenie)."""

    name = (upload.filename or "").strip()
    ext = validate_extension(name, set(allowed_by_ext), label)
    kind, max_bytes = allowed_by_ext[ext]
    data = read_upload_limited_sync(upload, max_bytes, label)
    validate_content(kind, name, data)
    return name, data, ext


class UploadSizeLimitMiddleware:
    """413 przed wczytaniem ciała, gdy Content-Length przekracza limit ścieżki."""

    def __init__(self, app):
        self.app = app
        self._limits = _request_limits()

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("method") == "POST":
            limit = self._limits.get(scope.get("path") or "")
            if limit is not None:
                headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in scope.get("headers", [])
                }
                raw_length = headers.get("content-length")
                if raw_length is not None:
                    try:
                        length = int(raw_length)
                    except ValueError:
                        length = None
                    if length is not None and length > limit + _MULTIPART_OVERHEAD:
                        body = (
                            "Upload odrzucony: rozmiar żądania przekracza limit "
                            f"{_fmt_mb(limit)} dla tej operacji. "
                            "Podziel pliki na mniejsze paczki."
                        ).encode("utf-8")
                        await send(
                            {
                                "type": "http.response.start",
                                "status": 413,
                                "headers": [
                                    (b"content-type", b"text/plain; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode()),
                                ],
                            }
                        )
                        await send({"type": "http.response.body", "body": body})
                        return
        await self.app(scope, receive, send)


async def stage_pdf_uploads(files, staging_dir) -> list[tuple[str, "object"]]:
    """Streamuje paczkę PDF do plików tymczasowych w ``staging_dir``.

    Walidacja (liczba, rozszerzenie, sygnatura %PDF-, rozmiar pliku
    i paczki) obejmuje całość przed przeniesieniem czegokolwiek pod
    docelową nazwę — przy odrzuceniu pliki tymczasowe są usuwane,
    więc nie ma zapisu częściowego. Zwraca [(nazwa_pliku, ścieżka_tmp)];
    wywołujący robi ``os.replace`` na docelowe nazwy.
    """

    import tempfile
    from pathlib import Path

    label = "uploadu PDF"
    real = [f for f in files if (f.filename or "").strip()]
    if not real:
        raise UploadRejected("Nie wybrano plików PDF.")
    if len(real) > PDF_MAX_FILES:
        raise UploadRejected(
            f"Za dużo plików: {len(real)} (limit {PDF_MAX_FILES} dla {label}). "
            "Podziel upload na mniejsze paczki."
        )
    for upload in real:
        validate_extension((upload.filename or "").strip(), {".pdf"}, label)

    staging_dir = Path(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[str, Path]] = []
    total = 0
    try:
        for upload in real:
            name = Path((upload.filename or "").strip()).name
            max_bytes = pdf_max_bytes()
            fd, tmp_name = tempfile.mkstemp(
                dir=staging_dir, prefix=".pulse-upload-", suffix=".tmp"
            )
            tmp_path = Path(tmp_name)
            staged.append((name, tmp_path))
            size = 0
            first = True
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    if first:
                        validate_content("pdf", name, chunk[:5])
                        first = False
                    size += len(chunk)
                    total += len(chunk)
                    if size > max_bytes:
                        raise UploadRejected(
                            f"Plik „{name}” przekracza limit "
                            f"{_fmt_mb(max_bytes)} dla {label}."
                        )
                    if total > PDF_MAX_TOTAL_BYTES:
                        raise UploadRejected(
                            f"Łączny rozmiar paczki przekracza limit "
                            f"{_fmt_mb(PDF_MAX_TOTAL_BYTES)} dla {label}. "
                            "Podziel upload na mniejsze paczki."
                        )
                    out.write(chunk)
            if size == 0:
                raise UploadRejected(f"Plik „{name}” jest pusty.")
    except BaseException:
        for _, tmp_path in staged:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return staged
