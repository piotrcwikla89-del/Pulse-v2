"""Ręczny skrypt pomocniczy: zapewnia tabelę users w lokalnym database.db.

NIE tworzy kont domyślnych i NIE zmienia istniejących kont ani haseł.
Pierwszy administrator powstaje tylko przy pustej tabeli users i tylko
ze zmiennych środowiskowych PULSE_ADMIN_USERNAME / PULSE_ADMIN_PASSWORD
(hasło zapisywane jako hash PBKDF2 — services/security.py).
"""
import os
import sqlite3
import sys


def get_db_path():
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "database.db")


def main() -> None:
    base = os.path.dirname(os.path.abspath(__file__))
    if base not in sys.path:
        sys.path.insert(0, base)
    from services.security import ensure_first_admin

    conn = sqlite3.connect(get_db_path())
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                role TEXT NOT NULL,
                password TEXT
            )
            """
        )
        created = ensure_first_admin(cur)
        conn.commit()
    finally:
        conn.close()

    print("✅ Tabela users gotowa.")
    if created:
        print("   Utworzono pierwszego administratora z PULSE_ADMIN_USERNAME.")
    else:
        print("   Nie utworzono konta (tabela users niepusta albo brak")
        print("   PULSE_ADMIN_USERNAME / PULSE_ADMIN_PASSWORD w środowisku).")


if __name__ == "__main__":
    main()
