"""Nagłówki bezpieczeństwa i konfiguracja cookie sesji (paczka P5).

Middleware dokłada do każdej odpowiedzi HTTP (także błędów, plików
i odpowiedzi odrzucanych przez wcześniejsze warstwy — w main.py jest
warstwą najbardziej zewnętrzną):

- ``X-Content-Type-Options: nosniff`` — przeglądarka nie zgaduje typu
  treści (ważne przy pobieranych plikach i odpowiedziach JSON/HTML);
- ``X-Frame-Options: DENY`` — aplikacja nie jest osadzana w ramkach
  (żaden szablon nie używa iframe), ochrona przed clickjackingiem;
- ``Referrer-Policy: same-origin`` — adresy z parametrami (np. wyszukiwane
  frazy, numery zleceń) nie wyciekają do CDN ani linków zewnętrznych;
- ``Permissions-Policy`` — kamera/mikrofon/geolokalizacja nie są używane;
- ``Content-Security-Policy-Report-Only`` — CSP na razie tylko raportująca.
  Szablony mają dużo skryptów/stylów inline i ładują Bootstrap/FontAwesome/
  Chart.js z CDN (cdn.jsdelivr.net, cdnjs.cloudflare.com), więc wymuszająca
  CSP bez ``'unsafe-inline'`` wymagałaby przebudowy szablonów (nonce/hash).
  Polityka poniżej opisuje obecny, dozwolony kształt strony; przejście na
  tryb wymuszający to osobna decyzja (patrz docs/security-p5.md).
  Uwaga: w trybie report-only ``frame-ancestors`` nie jest egzekwowane —
  od ramek chroni X-Frame-Options powyżej;
- ``Strict-Transport-Security`` tylko gdy aplikacja działa po HTTPS
  (Render albo FORCE_HTTPS) — bez ``includeSubDomains``/``preload``,
  żeby nie zamykać drogi przy zmianie domeny/hostingu.

Cookie sesji: Starlette ``SessionMiddleware`` zawsze ustawia ``HttpOnly``
(brak parametru, żeby to wyłączyć); tutaj ustalamy jawnie ``SameSite=Lax``
i ``Secure`` (``https_only``) na Render/HTTPS. Lokalnie po HTTP cookie
działa jak dotychczas (bez Secure przeglądarka by je odrzuciła).
"""

from __future__ import annotations

import os

from services.runtime_env import is_render

_CDN = "https://cdn.jsdelivr.net https://cdnjs.cloudflare.com"

CSP_REPORT_ONLY = (
    "default-src 'self'; "
    f"script-src 'self' 'unsafe-inline' {_CDN}; "
    f"style-src 'self' 'unsafe-inline' {_CDN}; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data: https://cdnjs.cloudflare.com; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    (b"content-security-policy-report-only", CSP_REPORT_ONLY.encode("latin-1")),
)

_HSTS = (b"strict-transport-security", b"max-age=31536000")


def https_enabled() -> bool:
    """Czy aplikacja jest serwowana po HTTPS (Render albo wymuszenie env)."""
    return is_render() or os.environ.get("FORCE_HTTPS", "").lower() in ("1", "true", "yes")


def session_cookie_kwargs() -> dict:
    """Kwargs dla SessionMiddleware: SameSite=Lax, Secure na HTTPS.

    HttpOnly dokłada zawsze samo Starlette przy ustawianiu cookie.
    """
    return {"https_only": https_enabled(), "same_site": "lax"}


class SecurityHeadersMiddleware:
    """Czyste ASGI: dokłada nagłówki bezpieczeństwa do odpowiedzi HTTP.

    Nie nadpisuje nagłówka, jeśli handler/middleware niżej ustawił go sam
    (świadoma decyzja endpointu wygrywa z domyślną polityką).
    """

    def __init__(self, app, *, hsts: bool = False):
        self.app = app
        self._headers = SECURITY_HEADERS + ((_HSTS,) if hsts else ())

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {name.lower() for name, _ in headers}
                for name, value in self._headers:
                    if name not in present:
                        headers.append((name, value))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
