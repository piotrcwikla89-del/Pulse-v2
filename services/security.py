"""Bezpieczeństwo haseł Pulse v2 (paczka P0).

Hashowanie wyłącznie biblioteką standardową: PBKDF2-HMAC-SHA256 z losową solą.
Format zapisu: ``pbkdf2_sha256$<iteracje>$<sól base64>$<hash base64>``.

Stare hasła zapisane otwartym tekstem (plaintext) nadal przechodzą
weryfikację, żeby istniejące konta działały po wdrożeniu; wywołujący po
udanym sprawdzeniu powinien podmienić je na hash (migracja przy pierwszym
użyciu — patrz routery auth/planista oraz helpers.verify_edit_password).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import secrets
from typing import Mapping, Optional

logger = logging.getLogger("pulse.security")

_ALGORITHM = "pbkdf2_sha256"
# OWASP (2023+) zaleca 600 000 iteracji dla PBKDF2-HMAC-SHA256.
PBKDF2_ITERATIONS = 600_000
_SALT_BYTES = 16
_HASH_BYTES = 32

ENV_ADMIN_USERNAME = "PULSE_ADMIN_USERNAME"
ENV_ADMIN_PASSWORD = "PULSE_ADMIN_PASSWORD"


def hash_password(password: str) -> str:
    """Zwraca hash hasła w formacie pbkdf2_sha256$iter$sól$hash."""
    if not isinstance(password, str) or password == "":
        raise ValueError("Hasło nie może być puste")
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=_HASH_BYTES
    )
    return "$".join(
        (
            _ALGORITHM,
            str(PBKDF2_ITERATIONS),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        )
    )


def _parse_hash(stored: object) -> Optional[tuple[int, bytes, bytes]]:
    """Parsuje zapisany hash; zwraca None, gdy to nie jest poprawny hash."""
    if not isinstance(stored, str):
        return None
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != _ALGORITHM:
        return None
    try:
        iterations = int(parts[1])
        salt = base64.b64decode(parts[2], validate=True)
        digest = base64.b64decode(parts[3], validate=True)
    except (ValueError, binascii.Error):
        return None
    if iterations <= 0 or not salt or not digest:
        return None
    return iterations, salt, digest


def is_hashed(stored: object) -> bool:
    """Czy zapisana wartość jest hashem PBKDF2 (a nie plaintextem)."""
    return _parse_hash(stored) is not None


def verify_password(password: object, stored: object) -> bool:
    """Sprawdza hasło wobec zapisanego hasha albo starego plaintextu.

    Puste/brakujące hasło lub brak zapisanej wartości zawsze daje False —
    w szczególności konto bez hasła nie da się zalogować pustym hasłem.
    Wartość wyglądająca na hash, ale uszkodzona, też daje False (nie
    porównujemy jej wtedy jako plaintextu).
    """
    if not isinstance(password, str) or password == "":
        return False
    if not isinstance(stored, str) or stored == "":
        return False
    parsed = _parse_hash(stored)
    if parsed is not None:
        iterations, salt, expected = parsed
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations, dklen=len(expected)
        )
        return hmac.compare_digest(digest, expected)
    if stored.startswith(_ALGORITHM + "$"):
        return False
    # Legacy: hasło zapisane otwartym tekstem przed P0.
    return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))


def _count_users(cur) -> int:
    cur.execute("SELECT COUNT(*) AS n FROM users")
    row = cur.fetchone()
    if row is None:
        return 0
    try:
        return int(row["n"])
    except (KeyError, IndexError, TypeError):
        return int(row[0])


def ensure_first_admin(cur, environ: Optional[Mapping[str, str]] = None) -> bool:
    """Tworzy pierwszego admina tylko, gdy tabela users jest pusta.

    Dane logowania pochodzą wyłącznie ze zmiennych środowiskowych
    PULSE_ADMIN_USERNAME / PULSE_ADMIN_PASSWORD (hasło zapisywane jako hash).
    Bez nich nie powstaje żadne konto — w logu pojawia się jasny komunikat.
    Istniejące konta nigdy nie są tu ruszane. Zwraca True, gdy utworzono admina.
    Placeholdery ``?`` działają na SQLite i na kursorze Postgres z db_compat.
    """
    if _count_users(cur) > 0:
        return False
    env = os.environ if environ is None else environ
    username = (env.get(ENV_ADMIN_USERNAME) or "").strip()
    password = env.get(ENV_ADMIN_PASSWORD) or ""
    if not username or not password:
        logger.warning(
            "Tabela users jest pusta i nie utworzono żadnego konta. "
            "Ustaw zmienne środowiskowe %s i %s, aby przy starcie utworzyć "
            "pierwszego administratora.",
            ENV_ADMIN_USERNAME,
            ENV_ADMIN_PASSWORD,
        )
        return False
    cur.execute(
        "INSERT INTO users (username, role, password) VALUES (?, ?, ?)",
        (username, "admin", hash_password(password)),
    )
    logger.info("Utworzono pierwszego administratora z zmiennych środowiskowych: %s", username)
    return True
