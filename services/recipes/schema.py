"""Puste tabele rejestru receptur. Bez seedów i bez danych referencyjnych."""

from __future__ import annotations

from db_compat import is_postgres


def _pk() -> str:
    return "SERIAL PRIMARY KEY" if is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"


def _blob() -> str:
    return "BYTEA" if is_postgres() else "BLOB"


def _table_columns(cur, execute, table: str) -> set[str]:
    if is_postgres():
        execute(
            cur,
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema='public' AND table_name=?
            """,
            (table,),
        )
        return {str(row[0] if not hasattr(row, "keys") else row["column_name"]) for row in cur.fetchall()}
    execute(cur, f"PRAGMA table_info({table})")
    names = set()
    for row in cur.fetchall():
        if hasattr(row, "keys"):
            names.add(str(row["name"]))
        else:
            names.add(str(row[1]))
    return names


def _add_column(cur, execute, table: str, column: str, definition: str) -> None:
    if column in _table_columns(cur, execute, table):
        return
    execute(cur, f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def create_recipe_tables(cur, execute) -> None:
    pk = _pk()
    statements = [
        f"""
        CREATE TABLE IF NOT EXISTS recipe_import_batches (
            id {pk},
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_by TEXT NOT NULL,
            source_kind TEXT NOT NULL DEFAULT 'manual_upload',
            status TEXT NOT NULL DEFAULT 'preview',
            file_count INTEGER NOT NULL DEFAULT 0,
            records_read INTEGER NOT NULL DEFAULT 0,
            records_new INTEGER NOT NULL DEFAULT 0,
            records_updated INTEGER NOT NULL DEFAULT 0,
            records_skipped INTEGER NOT NULL DEFAULT 0,
            error_count INTEGER NOT NULL DEFAULT 0,
            warning_count INTEGER NOT NULL DEFAULT 0,
            summary_json TEXT,
            report_json TEXT,
            committed_at TIMESTAMP
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_import_files (
            id {pk},
            batch_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            detected_type TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            byte_size INTEGER NOT NULL DEFAULT 0,
            records_read INTEGER NOT NULL DEFAULT 0,
            stored_path TEXT,
            ignored INTEGER NOT NULL DEFAULT 0,
            content {_blob()}
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_source_records (
            id {pk},
            batch_id INTEGER NOT NULL,
            file_id INTEGER NOT NULL,
            line_no INTEGER NOT NULL,
            record_type TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            raw_json TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_ingredients (
            id {pk},
            code TEXT NOT NULL UNIQUE,
            description TEXT,
            first_seen_batch_id INTEGER,
            last_seen_batch_id INTEGER,
            first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipes (
            id {pk},
            source_name TEXT NOT NULL UNIQUE,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            completeness TEXT NOT NULL DEFAULT 'incomplete',
            current_version_id INTEGER,
            first_seen_batch_id INTEGER,
            last_seen_batch_id INTEGER,
            first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            source_summary TEXT,
            history_count INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_identifiers (
            id {pk},
            recipe_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            value TEXT NOT NULL,
            source TEXT NOT NULL,
            confirmed INTEGER NOT NULL DEFAULT 0,
            UNIQUE(recipe_id, kind, value, source)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_versions (
            id {pk},
            recipe_id INTEGER NOT NULL,
            version_no INTEGER NOT NULL,
            composition_hash TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            source_batch_id INTEGER,
            source_file TEXT,
            source_order INTEGER,
            percent_sum REAL,
            component_count INTEGER NOT NULL DEFAULT 0,
            completeness TEXT NOT NULL DEFAULT 'complete',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(recipe_id, version_no)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_version_components (
            id {pk},
            version_id INTEGER NOT NULL,
            seq INTEGER NOT NULL,
            ingredient_code TEXT NOT NULL,
            ingredient_description TEXT,
            percent REAL,
            raw_field_a TEXT,
            raw_field_b TEXT,
            swapped INTEGER NOT NULL DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_identity_conflicts (
            id {pk},
            source_name TEXT NOT NULL,
            batch_id INTEGER NOT NULL,
            details_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS dispense_batches (
            id {pk},
            source_batch_id TEXT NOT NULL UNIQUE,
            recipe_id INTEGER,
            recipe_name TEXT,
            parent_source_batch_id TEXT,
            is_correction INTEGER NOT NULL DEFAULT 0,
            started_at TEXT,
            ended_at TEXT,
            operator TEXT,
            line_count INTEGER NOT NULL DEFAULT 0,
            first_batch_id INTEGER,
            last_batch_id INTEGER
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS dispense_lines (
            id {pk},
            dispense_batch_id INTEGER NOT NULL,
            recipe_id INTEGER,
            fingerprint TEXT NOT NULL UNIQUE,
            dispensed_at TEXT,
            ingredient_code TEXT,
            ingredient_lot TEXT,
            qty_target REAL,
            qty_actual REAL,
            operator TEXT,
            source_record_id INTEGER,
            raw_json TEXT
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS mix_events (
            id {pk},
            fingerprint TEXT NOT NULL UNIQUE,
            recipe_id INTEGER,
            recipe_name TEXT,
            dispense_batch_id INTEGER,
            parent_source_batch_id TEXT,
            occurred_at TEXT,
            container TEXT,
            status_code TEXT,
            extra_value TEXT,
            operator TEXT,
            link_quality TEXT NOT NULL DEFAULT 'unlinked',
            source_record_id INTEGER,
            raw_json TEXT
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_warehouse_candidates (
            id {pk},
            farba_id INTEGER NOT NULL,
            recipe_id INTEGER NOT NULL,
            match_class TEXT NOT NULL,
            name_score REAL,
            artwork_match TEXT,
            reasons_json TEXT NOT NULL,
            warehouse_name TEXT,
            warehouse_artwork TEXT,
            recipe_name TEXT,
            recipe_artwork TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(farba_id, recipe_id)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_warehouse_links (
            id {pk},
            recipe_id INTEGER NOT NULL,
            farba_id INTEGER,
            status TEXT NOT NULL DEFAULT 'active',
            link_origin TEXT NOT NULL,
            recipe_version_id INTEGER,
            warehouse_name TEXT,
            warehouse_artwork TEXT,
            warehouse_polka TEXT,
            warehouse_lub TEXT,
            warehouse_waga REAL,
            warehouse_data TEXT,
            approved_by TEXT,
            approved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            note TEXT
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_warehouse_link_events (
            id {pk},
            link_id INTEGER,
            recipe_id INTEGER,
            farba_id INTEGER,
            previous_recipe_id INTEGER,
            previous_farba_id INTEGER,
            operation TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            payload_json TEXT
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_similarity_cache (
            id {pk},
            left_version_id INTEGER NOT NULL,
            right_version_id INTEGER NOT NULL,
            score REAL NOT NULL,
            UNIQUE(left_version_id, right_version_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS recipe_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_jobs (
            id {pk},
            kind TEXT NOT NULL,
            batch_id INTEGER,
            status TEXT NOT NULL DEFAULT 'queued',
            stage TEXT,
            detail TEXT,
            current_n INTEGER NOT NULL DEFAULT 0,
            total_n INTEGER NOT NULL DEFAULT 0,
            pct INTEGER NOT NULL DEFAULT 0,
            actor TEXT,
            worker_pid INTEGER,
            error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            finished_at TIMESTAMP
        )
        """,
    ]
    for sql in statements:
        execute(cur, sql)
    _add_column(cur, execute, "recipe_import_files", "content", _blob())
    _add_column(cur, execute, "recipe_jobs", "worker_pid", "INTEGER")
    # Import v2: znormalizowana tożsamość, kod koloru, ostatnie dozowanie, aliasy decyzji.
    _add_column(cur, execute, "recipes", "normalized_name", "TEXT")
    _add_column(cur, execute, "recipes", "color_code", "TEXT")
    _add_column(cur, execute, "recipes", "last_dispensed_at", "TEXT")
    _add_column(cur, execute, "recipe_versions", "source_date", "TEXT")
    execute(
        cur,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_aliases (
            id {pk},
            warehouse_key TEXT NOT NULL UNIQUE,
            warehouse_name TEXT,
            warehouse_artwork TEXT,
            recipe_id INTEGER,
            decision TEXT NOT NULL DEFAULT 'linked',
            actor TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    # Kolejka zbiorcza: pary oznaczone do fizycznej weryfikacji przy magazynie.
    execute(
        cur,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_physical_checks (
            id {pk},
            farba_id INTEGER NOT NULL,
            recipe_id INTEGER,
            note TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            actor TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            resolved_at TIMESTAMP,
            resolved_recipe_id INTEGER
        )
        """,
    )
    # Podobieństwo v2: cache grup warstwowych (identyczne/zamienne/podobne),
    # przeliczany po imporcie/przeliczeniu powiązań, widok tylko czyta.
    execute(
        cur,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_similarity_groups (
            id {pk},
            layer TEXT NOT NULL,
            min_score REAL NOT NULL,
            member_count INTEGER NOT NULL DEFAULT 0,
            warehouse_kg REAL NOT NULL DEFAULT 0,
            warehouse_buckets INTEGER NOT NULL DEFAULT 0,
            computed_at TEXT
        )
        """,
    )
    execute(
        cur,
        f"""
        CREATE TABLE IF NOT EXISTS recipe_similarity_members (
            id {pk},
            group_id INTEGER NOT NULL,
            recipe_id INTEGER NOT NULL,
            source_name TEXT NOT NULL,
            is_reference INTEGER NOT NULL DEFAULT 0,
            warehouse_kg REAL NOT NULL DEFAULT 0,
            warehouse_buckets INTEGER NOT NULL DEFAULT 0,
            diffs_json TEXT,
            UNIQUE(group_id, recipe_id)
        )
        """,
    )
    execute(cur, "CREATE INDEX IF NOT EXISTS idx_similarity_groups_layer ON recipe_similarity_groups(layer, warehouse_kg)")
    execute(cur, "CREATE INDEX IF NOT EXISTS idx_similarity_members_group ON recipe_similarity_members(group_id)")
    execute(cur, "CREATE INDEX IF NOT EXISTS idx_physical_checks_pending ON recipe_physical_checks(status, farba_id)")
    execute(cur, "CREATE INDEX IF NOT EXISTS idx_recipes_normalized ON recipes(normalized_name)")
    execute(cur, "CREATE INDEX IF NOT EXISTS idx_recipes_color ON recipes(color_code)")
    # Stary pojedynczy próg zostaje w bazie (bez psucia danych), model v2
    # używa progów warstw: zamienne >= 99,5%, podobne >= 98,5%.
    for key, value in (
        ("similarity_threshold", "97"),
        ("similarity_layer_substitute", "99.5"),
        ("similarity_layer_similar", "98.5"),
    ):
        execute(cur, "SELECT value FROM recipe_settings WHERE key=?", (key,))
        if not cur.fetchone():
            execute(
                cur,
                "INSERT INTO recipe_settings (key, value) VALUES (?, ?)",
                (key, value),
            )


def ensure_recipe_tables(cur) -> None:
    """Tworzy tabele na istniejącym połączeniu (request albo test)."""

    def execute(c, query, params=()):
        return c.execute(query, params)

    create_recipe_tables(cur, execute)
