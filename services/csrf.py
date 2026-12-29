"""Ochrona CSRF Pulse v2 (paczka P2).

Model: token synchronizowany z sesją (synchronizer token pattern).

- Token jest losowy, przechowywany wyłącznie w podpisanej sesji
  (``request.session["csrf_token"]``) i tworzony przy pierwszym żądaniu
  strony (GET), więc istniejące sesje sprzed P2 dostają go automatycznie
  przy kolejnym wejściu na stronę — bez wylogowania.
- Każde żądanie zmieniające stan (POST/PUT/PATCH/DELETE) musi podać token
  jako nagłówek ``X-CSRF-Token`` (fetch/AJAX) albo pole formularza
  ``csrf_token`` (klasyczne formularze HTML, w tym multipart/uploady).
  Brak lub niezgodność tokenu = 403, handler w ogóle się nie wykonuje.
- Middleware wstrzykuje token do odpowiedzi HTML: ukryte pole do każdego
  formularza ``method="post"``, ``<meta name="csrf-token">`` oraz skrypt,
  który dokłada nagłówek do ``fetch`` i pole do formularzy tworzonych
  dynamicznie. Dzięki temu szablony Jinja nie muszą znać tokenu
  (``render_template`` nie dostaje requestu), a żaden formularz nie zostanie
  pominięty przy dodawaniu nowych widoków.
- Brak wyjątków: wszystkie endpointy zmieniające stan są wywoływane
  z przeglądarki (formularze albo fetch z szablonów), nie ma API
  zewnętrznego ani webhooków. Gdyby taki endpoint powstał, wyjątek trzeba
  dodać świadomie tutaj i udokumentować — nie wyłączać ochrony globalnie.

Wydajność uploadów: gdy token jest w nagłówku, ciało żądania przechodzi
bez dotykania (streaming). Gdy trzeba go szukać w ciele formularza,
middleware czyta tylko początek ciała (ukryte pole jest wstrzykiwane jako
pierwsze pole formularza), a przeczytane fragmenty odtwarza handlerowi —
duże uploady PDF nie są buforowane w całości w pamięci.
"""
from __future__ import annotations

import hmac
import re
import secrets
from urllib.parse import unquote_plus

CSRF_SESSION_KEY = "csrf_token"
CSRF_FIELD_NAME = "csrf_token"
CSRF_HEADER_NAME = "x-csrf-token"

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Ścieżki bez sesji/stron: nie tworzymy dla nich tokenu (i nie ustawiamy cookie).
_SKIP_TOKEN_PATHS = ("/static/", "/media/", "/health")
# Ile początku ciała formularza przeszukujemy w poszukiwaniu pola csrf_token.
# Ukryte pole jest pierwsze w formularzu, więc w praktyce wystarcza pierwszy
# fragment; limit chroni przed czytaniem całego dużego uploadu.
_SCAN_LIMIT = 256 * 1024

_FORM_RE = re.compile(
    r"(<form\b[^>]*>)(<input type=\"hidden\" name=\"csrf_token\"[^>]*>)?",
    re.IGNORECASE,
)
_METHOD_POST_RE = re.compile(r"""method\s*=\s*(?:"post"|'post'|post(?=[\s>]))""", re.IGNORECASE)
_HEAD_RE = re.compile(r"<head\b[^>]*>", re.IGNORECASE)
_BODY_END_RE = re.compile(r"</body\s*>", re.IGNORECASE)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def ensure_csrf_token(session: dict) -> str:
    token = session.get(CSRF_SESSION_KEY)
    if not isinstance(token, str) or len(token) < 32:
        token = new_csrf_token()
        session[CSRF_SESSION_KEY] = token
    return token


def rotate_csrf_token(session: dict) -> str:
    """Nowy token po zalogowaniu (ochrona przed fiksacją sesji/tokenu)."""
    token = new_csrf_token()
    session[CSRF_SESSION_KEY] = token
    return token


def _tokens_match(expected: object, supplied: object) -> bool:
    if not isinstance(expected, str) or not expected:
        return False
    if not isinstance(supplied, str) or not supplied:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))


def _extract_token_from_body(body: bytes, content_type: str) -> str | None:
    """Wyciąga csrf_token z (początku) ciała formularza; None = jeszcze nie ma."""
    text = body.decode("utf-8", errors="ignore")
    if "application/x-www-form-urlencoded" in content_type:
        match = re.search(r"(?:^|&)csrf_token=([^&]*)", text)
        if match:
            return unquote_plus(match.group(1))
        return None
    if "multipart/form-data" in content_type:
        match = re.search(
            r'name="csrf_token"\r?\n\r?\n([^\r\n]*)',
            text,
        )
        if match:
            return match.group(1).strip()
        return None
    return None


_CLIENT_SCRIPT = """<script>
(function () {
  if (window.__pulseCsrfInstalled) return;
  window.__pulseCsrfInstalled = true;
  var meta = document.querySelector('meta[name="csrf-token"]');
  var token = meta ? meta.getAttribute('content') : '';
  if (!token) return;
  var unsafe = { POST: 1, PUT: 1, PATCH: 1, DELETE: 1 };
  var origFetch = window.fetch;
  window.fetch = function (input, init) {
    init = init || {};
    var method = (init.method || (input && input.method) || 'GET').toUpperCase();
    var url = typeof input === 'string' ? input : (input && input.url) || '';
    var sameOrigin = true;
    try { sameOrigin = new URL(url, window.location.href).origin === window.location.origin; } catch (e) {}
    if (unsafe[method] && sameOrigin) {
      var headers = new Headers(init.headers || (input && input.headers) || undefined);
      if (!headers.has('X-CSRF-Token')) headers.set('X-CSRF-Token', token);
      init = Object.assign({}, init, { headers: headers });
      if (typeof input !== 'string' && input && input.url) {
        input = new Request(input, init);
        return origFetch.call(this, input);
      }
    }
    return origFetch.call(this, input, init);
  };
  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (!form || (form.method || '').toLowerCase() !== 'post') return;
    if (form.querySelector('input[name="csrf_token"]')) return;
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'csrf_token';
    input.value = token;
    form.appendChild(input);
  }, true);
})();
</script>"""


def inject_csrf_into_html(html: str, token: str) -> str:
    """Dokłada token do formularzy POST, meta i skrypt fetch (idempotentnie)."""
    hidden = f'<input type="hidden" name="{CSRF_FIELD_NAME}" value="{token}">'

    def _add_to_form(match: re.Match) -> str:
        tag, existing = match.group(1), match.group(2)
        if existing:
            return match.group(0)
        if _METHOD_POST_RE.search(tag):
            return tag + hidden
        return tag

    html = _FORM_RE.sub(_add_to_form, html)
    if '<meta name="csrf-token"' not in html:
        meta = f'<meta name="csrf-token" content="{token}">'
        if _HEAD_RE.search(html):
            html = _HEAD_RE.sub(lambda m: m.group(0) + meta, html, count=1)
        elif _BODY_END_RE.search(html):
            html = _BODY_END_RE.sub(meta + _CLIENT_SCRIPT + r"\g<0>", html, count=1)
            return html
    if "__pulseCsrfInstalled" not in html and _BODY_END_RE.search(html):
        html = _BODY_END_RE.sub(_CLIENT_SCRIPT + r"\g<0>", html, count=1)
    return html


class CSRFMiddleware:
    """Czyste ASGI: musi działać *wewnątrz* SessionMiddleware.

    W main.py dodawana przed SessionMiddleware (ostatnie add_middleware
    jest najbardziej zewnętrzne), dzięki czemu scope zawiera już sesję.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        session = scope.get("session")
        if session is None:
            await self.app(scope, receive, send)
            return

        method = (scope.get("method") or "GET").upper()
        path = scope.get("path") or ""
        skip_token = path.startswith(_SKIP_TOKEN_PATHS)

        if method in _UNSAFE_METHODS:
            expected = session.get(CSRF_SESSION_KEY)
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            supplied = headers.get(CSRF_HEADER_NAME)
            if not _tokens_match(expected, supplied):
                content_type = headers.get("content-type", "")
                if "application/x-www-form-urlencoded" in content_type or (
                    "multipart/form-data" in content_type
                ):
                    supplied, receive, complete = await self._read_body_token(
                        receive, content_type
                    )
                    if complete is None:  # klient się rozłączył
                        return
                if not _tokens_match(expected, supplied):
                    await self._reject(scope, send, headers)
                    return
        elif not skip_token:
            # Strona/formularz musi dostać token; istniejące sesje sprzed P2
            # uzupełniają go tutaj bez wylogowania.
            ensure_csrf_token(session)

        await self.app(scope, receive, self._wrap_send(scope, send))

    async def _read_body_token(self, receive, content_type):
        """Czyta początek ciała, szuka tokenu i przygotowuje odtworzenie ciała.

        Zwraca (token|None, receive_do_handlera, True) albo (None, receive, None)
        przy rozłączeniu klienta.
        """
        buffered = bytearray()
        more_body = True
        token = None
        while more_body and len(buffered) <= _SCAN_LIMIT:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return None, receive, None
            if message.get("type") != "http.request":
                continue
            buffered.extend(message.get("body", b""))
            more_body = bool(message.get("more_body"))
            token = _extract_token_from_body(bytes(buffered), content_type)
            if token is not None:
                break

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": bytes(buffered),
                    "more_body": more_body,
                }
            return await receive()

        return token, replay_receive, True

    def _wrap_send(self, scope, send):
        """Buforuje odpowiedzi HTML i wstrzykuje do nich token CSRF."""
        state: dict = {"start": None, "chunks": [], "buffering": False}

        async def wrapped_send(message):
            if message.get("type") == "http.response.start":
                headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in message.get("headers", [])
                }
                content_type = headers.get("content-type", "")
                if (
                    "text/html" in content_type
                    and message.get("status", 200) < 300
                    and "content-encoding" not in headers
                ):
                    state["start"] = message
                    state["buffering"] = True
                    return
                await send(message)
                return
            if message.get("type") == "http.response.body" and state["buffering"]:
                state["chunks"].append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = b"".join(state["chunks"])
                # Token bierzemy z sesji po handlerze (logowanie go rotuje,
                # wylogowanie czyści) — nie wstrzykujemy martwego tokenu.
                session = scope.get("session") or {}
                token = session.get(CSRF_SESSION_KEY)
                if isinstance(token, str) and token:
                    html = body.decode("utf-8", errors="replace")
                    body = inject_csrf_into_html(html, token).encode("utf-8")
                start = dict(state["start"])
                headers = [
                    (k, v)
                    for k, v in start.get("headers", [])
                    if k.decode("latin-1").lower()
                    not in ("content-length", "etag")
                ]
                headers.append((b"content-length", str(len(body)).encode("latin-1")))
                start["headers"] = headers
                await send(start)
                await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        return wrapped_send

    async def _reject(self, scope, send, headers):
        accept = headers.get("accept", "")
        wants_json = (
            "application/json" in accept
            or headers.get("x-requested-with") == "XMLHttpRequest"
            or "application/json" in headers.get("content-type", "")
        )
        if wants_json:
            body = (
                b'{"detail": "Brak lub nieprawidlowy token CSRF. '
                b'Odswiez strone i sprobuj ponownie."}'
            )
            content_type = b"application/json"
        else:
            body = (
                "<!DOCTYPE html><html lang=\"pl\"><head><meta charset=\"utf-8\">"
                "<title>403 — token CSRF</title></head><body>"
                "<h1>Żądanie odrzucone (403)</h1>"
                "<p>Brak lub nieprawidłowy token CSRF. Najczęściej oznacza to, "
                "że formularz był otwarty sprzed aktualizacji systemu albo "
                "sesja wygasła. Odśwież stronę i spróbuj ponownie.</p>"
                "<p><a href=\"/\">Wróć do strony głównej</a></p>"
                "</body></html>"
            ).encode("utf-8")
            content_type = b"text/html; charset=utf-8"
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", content_type),
                    (b"content-length", str(len(body)).encode("latin-1")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
