"""
SQLite database management module.

This module handles the SQLite mirror database, including schema creation,
data synchronization, and change detection using row hashing.
"""

import sqlite3
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from .config import load_config, get_db_path


# Columns that are code-derived, additive annotations layered onto a table AFTER
# its primary rows are written by the pipeline (e.g. remapped anchor coordinates,
# curated gene names). They are deliberately excluded from ``row_hash`` so that
# filling them in does not change a row's identity hash. Otherwise, because the
# pipeline re-upserts the primary data (which omits these columns) on later runs
# and dedups by full-row hash, an enriched row would fail the dedup check and be
# re-inserted as a duplicate. See workflows.gene_name_curation / region_mapping.
# Note: these tables are written only by this codebase (not Google-Sheet
# worksheets), so excluding the columns here does not affect sheet sync.
HASH_EXCLUDED_COLUMNS = frozenset({
    'gene_name_curated',
    'remap_version',
})
# Column-name prefixes excluded from row_hash (same rationale): the anchor
# coordinate columns written by remap_mutations / remap_copy_numbers.
HASH_EXCLUDED_PREFIXES: Tuple[str, ...] = ('ncbi_', 'neidle_')


class DatabaseManager:
    """
    Manages the SQLite mirror database.

    This class handles all database operations including schema creation,
    data updates, soft deletes, and change detection.
    """

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        """
        Initialize the DatabaseManager.

        Args:
            config: Configuration dict (loads from file if not provided)
        """
        if config is None:
            config = load_config()

        self.config = config
        self.db_path = get_db_path(config)
        self._connection = None

    def connect(self) -> None:
        """Establish connection to the SQLite database."""
        self._connection = sqlite3.connect(str(self.db_path))
        self._connection.row_factory = sqlite3.Row  # Return rows as dicts
        # Enable foreign keys (even though we won't use them for now)
        self._connection.execute("PRAGMA foreign_keys = ON")

    def disconnect(self) -> None:
        """Close the database connection."""
        if self._connection:
            self._connection.close()
            self._connection = None

    def get_connection(self) -> sqlite3.Connection:
        """
        Get the database connection, connecting if necessary.

        Returns:
            SQLite connection object

        Raises:
            Exception: If connection fails
        """
        if self._connection is None:
            self.connect()
        return self._connection

    def table_exists(self, table_name: str) -> bool:
        """
        Check if a table exists in the database.

        Args:
            table_name: Name of the table to check

        Returns:
            True if table exists, False otherwise
        """
        conn = self.get_connection()
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,)
        )
        return cursor.fetchone() is not None

    def create_table(self, table_name: str, schema: Dict[str, str]) -> None:
        """
        Create a table with the given schema.

        Adds backend columns: deleted, last_synced, row_hash

        Args:
            table_name: Name of the table to create
            schema: Dictionary mapping column names to SQL types

        Raises:
            Exception: If table creation fails
        """
        conn = self.get_connection()

        # Build column definitions
        columns = []
        for col_name, col_type in schema.items():
            # Sanitize column name (replace spaces with underscores)
            safe_col_name = col_name.replace(' ', '_').replace('-', '_')
            columns.append(f'"{safe_col_name}" {col_type}')

        # Add backend columns
        columns.extend([
            'deleted BOOLEAN DEFAULT 0',
            'last_synced TIMESTAMP',
            'row_hash TEXT'
        ])

        columns_str = ',\n    '.join(columns)
        create_sql = f'CREATE TABLE IF NOT EXISTS "{table_name}" (\n    {columns_str}\n)'

        try:
            conn.execute(create_sql)
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise Exception(f"Failed to create table '{table_name}': {e}")

    def get_table_schema(self, table_name: str) -> Dict[str, str]:
        """
        Get the schema of an existing table.

        Args:
            table_name: Name of the table

        Returns:
            Dictionary mapping column names to types

        Raises:
            Exception: If table doesn't exist
        """
        if not self.table_exists(table_name):
            raise Exception(f"Table '{table_name}' does not exist")

        conn = self.get_connection()
        cursor = conn.execute(f'PRAGMA table_info("{table_name}")')
        rows = cursor.fetchall()

        schema = {}
        for row in rows:
            col_name = row[1]  # Column name
            col_type = row[2]  # Column type
            # Skip backend columns
            if col_name not in ('deleted', 'last_synced', 'row_hash'):
                schema[col_name] = col_type

        return schema

    def add_column(self, table_name: str, column_name: str, column_type: str) -> None:
        """
        Add a new column to an existing table.

        Args:
            table_name: Name of the table
            column_name: Name of the new column
            column_type: SQL type of the new column

        Raises:
            Exception: If column addition fails
        """
        conn = self.get_connection()
        safe_col_name = column_name.replace(' ', '_').replace('-', '_')

        try:
            conn.execute(f'ALTER TABLE "{table_name}" ADD COLUMN "{safe_col_name}" {column_type}')
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise Exception(f"Failed to add column '{column_name}' to table '{table_name}': {e}")

    def drop_table(self, table_name: str) -> None:
        """
        Drop a table from the database.

        Args:
            table_name: Name of the table to drop

        Raises:
            Exception: If table drop fails
        """
        conn = self.get_connection()

        try:
            conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise Exception(f"Failed to drop table '{table_name}': {e}")

    def rename_column(self, table_name: str, old_column_name: str, new_column_name: str) -> None:
        """
        Rename a column in a table.

        Args:
            table_name: Name of the table
            old_column_name: Current column name
            new_column_name: New column name

        Raises:
            Exception: If column rename fails
        """
        conn = self.get_connection()

        try:
            conn.execute(f'ALTER TABLE "{table_name}" RENAME COLUMN "{old_column_name}" TO "{new_column_name}"')
            conn.commit()
        except Exception as e:
            conn.rollback()
            raise Exception(f"Failed to rename column '{old_column_name}' to '{new_column_name}' in table '{table_name}': {e}")
    
    def sync_schema(self, table_name: str, sheet_schema: Dict[str, str]) -> None:
        """
        Synchronize table schema with Google Sheets schema.

        Creates table if it doesn't exist, adds missing columns if they do.

        Args:
            table_name: Name of the table
            sheet_schema: Schema from Google Sheets

        Raises:
            Exception: If schema sync fails
        """
        if not self.table_exists(table_name):
            self.create_table(table_name, sheet_schema)
        else:
            # Check for new columns
            current_schema = self.get_table_schema(table_name)
            for col_name, col_type in sheet_schema.items():
                safe_col_name = col_name.replace(' ', '_').replace('-', '_')
                if safe_col_name not in current_schema:
                    self.add_column(table_name, safe_col_name, col_type)

    @staticmethod
    def calculate_row_hash(row_data: Dict[str, Any]) -> str:
        """
        Calculate a hash of row data for change detection.

        Args:
            row_data: Dictionary of column values

        Returns:
            SHA256 hash of the row data
        """
        # Exclude code-derived additive columns so enriching a row (filling in
        # remapped coords / curated names) does not change its identity hash.
        keys = [
            k for k in row_data
            if k not in HASH_EXCLUDED_COLUMNS and not k.startswith(HASH_EXCLUDED_PREFIXES)
        ]
        # Sort keys for consistent hashing
        sorted_data = {k: row_data[k] for k in sorted(keys)}
        # Convert to JSON string and hash
        data_str = json.dumps(sorted_data, sort_keys=True, default=str)
        return hashlib.sha256(data_str.encode()).hexdigest()

    def upsert_rows(self, table_name: str, rows: List[Dict[str, Any]]) -> Tuple[int, int]:
        """
        Insert or update rows in the table.

        Uses row hash to detect changes. Only inserts rows with new hashes.
        Skips rows that already exist with the same hash (deduplication).

        Args:
            table_name: Name of the table
            rows: List of row dictionaries

        Returns:
            Tuple of (rows_inserted, rows_updated)

        Raises:
            Exception: If upsert fails
        """
        if not rows:
            return (0, 0)

        conn = self.get_connection()

        inserted = 0
        updated = 0

        try:
            for row_data in rows:
                # Sanitize column names
                sanitized_row = {}
                for k, v in row_data.items():
                    safe_key = k.replace(' ', '_').replace('-', '_')
                    sanitized_row[safe_key] = v

                # Calculate hash
                row_hash = self.calculate_row_hash(sanitized_row)
                now = datetime.now().isoformat()

                # CHECK IF ROW WITH THIS HASH ALREADY EXISTS
                existing_hash = conn.execute(
                    f'SELECT row_hash FROM "{table_name}" WHERE row_hash=?',
                    (row_hash,)
                ).fetchone()

                if existing_hash:
                    # Row with same hash already exists - skip
                    # (deduplication)
                    continue

                self._insert_row(conn, table_name, sanitized_row, row_hash, now)
                inserted += 1

            conn.commit()
            return (inserted, updated)

        except Exception as e:
            conn.rollback()
            error_msg = (
                f"Failed to upsert rows in table '{table_name}': {e}"
            )
            raise Exception(error_msg)

    @staticmethod
    def _insert_row(conn, table_name: str, sanitized_row: Dict[str, Any],
                    row_hash: str, now: str) -> None:
        """INSERT one row plus the backend columns (deleted=0, last_synced, row_hash)."""
        columns = list(sanitized_row.keys()) + ['deleted', 'last_synced', 'row_hash']
        values = [sanitized_row[col] for col in sanitized_row] + [0, now, row_hash]
        placeholders = ','.join(['?'] * len(values))
        columns_str = ','.join([f'"{col}"' for col in columns])
        conn.execute(
            f'INSERT INTO "{table_name}" ({columns_str}) VALUES ({placeholders})',
            values,
        )

    def insert_rows_if_key_absent(
        self, table_name: str, key_column: str, rows: List[Dict[str, Any]]
    ) -> Tuple[int, int]:
        """Insert rows whose ``key_column`` value is not already present (non-deleted).

        For code-owned tables keyed by an identifier rather than by content -
        e.g. 'Breseq_registry', where 'ID' is itself a hash of the breseq
        parameters, so the same ID always means the same parameter set. Unlike
        ``upsert_rows`` (which dedupes by full-row hash), a row is skipped as
        soon as a live row with the same key exists, even if some column
        differs. Soft-deleted rows don't count as present.

        Returns:
            Tuple of (rows_inserted, rows_skipped)
        """
        if not rows:
            return (0, 0)

        conn = self.get_connection()
        key_col = key_column.replace(' ', '_').replace('-', '_')
        inserted = 0
        skipped = 0
        try:
            for row_data in rows:
                sanitized_row = {
                    k.replace(' ', '_').replace('-', '_'): v for k, v in row_data.items()
                }
                existing = conn.execute(
                    f'SELECT 1 FROM "{table_name}" WHERE "{key_col}"=? AND deleted=0',
                    (sanitized_row[key_col],),
                ).fetchone()
                if existing:
                    skipped += 1
                    continue
                self._insert_row(
                    conn, table_name, sanitized_row,
                    self.calculate_row_hash(sanitized_row), datetime.now().isoformat(),
                )
                inserted += 1
            conn.commit()
            return (inserted, skipped)
        except Exception as e:
            conn.rollback()
            raise Exception(f"Failed to insert rows in table '{table_name}': {e}")

    def mark_deleted_rows(self, table_name: str, current_hashes: List[str]) -> int:
        """
        Mark rows as deleted if they're not in the current set.

        Args:
            table_name: Name of the table
            current_hashes: List of row hashes that currently exist in Google Sheets

        Returns:
            Number of rows marked as deleted

        Raises:
            Exception: If marking fails
        """
        conn = self.get_connection()

        try:
            if not current_hashes:
                # All rows deleted
                cursor = conn.execute(
                    f'UPDATE "{table_name}" SET deleted=1, last_synced=? WHERE deleted=0',
                    (datetime.now().isoformat(),)
                )
            else:
                placeholders = ','.join(['?'] * len(current_hashes))
                cursor = conn.execute(
                    f'UPDATE "{table_name}" SET deleted=1, last_synced=? '
                    f'WHERE row_hash NOT IN ({placeholders}) AND deleted=0',
                    [datetime.now().isoformat()] + current_hashes
                )

            conn.commit()
            return cursor.rowcount

        except Exception as e:
            conn.rollback()
            raise Exception(f"Failed to mark deleted rows in table '{table_name}': {e}")

    def delete_rows(
        self,
        table_name: str,
        column: str,
        value: Any,
        soft: bool = True,
    ) -> int:
        """
        Delete rows from a table where ``column`` equals ``value``.

        By default this performs a *soft* delete (sets ``deleted=1``), which is
        consistent with how the rest of the codebase treats removed rows: reads
        via ``query.py`` hide ``deleted=1`` rows, and a soft delete survives the
        next Google Sheets sync. A *hard* delete (``soft=False``) removes the
        rows permanently, but note that if the matching row still exists in the
        source Google Sheet it will be re-inserted on the next sync.

        Args:
            table_name: Name of the table to delete from
            column: Column to match on
            value: Value the column must equal for a row to be deleted
            soft: If True (default), mark rows deleted=1; if False, remove them

        Returns:
            Number of rows affected

        Raises:
            Exception: If the table doesn't exist or the delete fails
        """
        if not self.table_exists(table_name):
            raise Exception(f"Table '{table_name}' does not exist")

        # Match the column-name sanitization used elsewhere (create_table,
        # upsert_rows) so callers can pass the human-readable column name.
        safe_col = column.replace(' ', '_').replace('-', '_')

        conn = self.get_connection()

        try:
            if soft:
                sql = (
                    f'UPDATE "{table_name}" SET deleted=1, last_synced=? '
                    f'WHERE "{safe_col}"=? AND deleted=0'
                )
                cursor = conn.execute(sql, (datetime.now().isoformat(), value))
            else:
                sql = f'DELETE FROM "{table_name}" WHERE "{safe_col}"=?'
                cursor = conn.execute(sql, (value,))

            conn.commit()
            return cursor.rowcount

        except Exception as e:
            conn.rollback()
            raise Exception(
                f"Failed to delete rows from table '{table_name}' "
                f"where {safe_col}={value!r}: {e}"
            )

    def delete_rows_where(
        self,
        table_name: str,
        conditions: Dict[str, Any],
        soft: bool = True,
    ) -> int:
        """
        Delete rows from a table matching ALL of the given column=value
        conditions (AND), for when a single ``delete_rows`` column isn't
        enough to uniquely identify the rows to remove.

        See ``delete_rows`` for soft vs hard delete semantics; behaves the
        same way, just with a multi-column WHERE clause.

        Args:
            table_name: Name of the table to delete from
            conditions: Mapping of column name -> value; a row is only
                deleted if it matches every condition
            soft: If True (default), mark rows deleted=1; if False, remove them

        Returns:
            Number of rows affected

        Raises:
            ValueError: If conditions is empty
            Exception: If the table doesn't exist or the delete fails
        """
        if not conditions:
            raise ValueError("conditions must contain at least one column/value pair")

        if not self.table_exists(table_name):
            raise Exception(f"Table '{table_name}' does not exist")

        # Match the column-name sanitization used elsewhere (create_table,
        # upsert_rows, delete_rows) so callers can pass human-readable names.
        safe_conditions = {
            col.replace(' ', '_').replace('-', '_'): value
            for col, value in conditions.items()
        }

        where_clause = ' AND '.join(f'"{col}"=?' for col in safe_conditions)
        values = list(safe_conditions.values())

        conn = self.get_connection()

        try:
            if soft:
                sql = (
                    f'UPDATE "{table_name}" SET deleted=1, last_synced=? '
                    f'WHERE {where_clause} AND deleted=0'
                )
                cursor = conn.execute(sql, [datetime.now().isoformat()] + values)
            else:
                sql = f'DELETE FROM "{table_name}" WHERE {where_clause}'
                cursor = conn.execute(sql, values)

            conn.commit()
            return cursor.rowcount

        except Exception as e:
            conn.rollback()
            raise Exception(
                f"Failed to delete rows from table '{table_name}' "
                f"where {safe_conditions}: {e}"
            )

    def delete_rows_where_any(
        self,
        table_name: str,
        conditions_list: List[Dict[str, Any]],
        soft: bool = True,
    ) -> int:
        """
        Delete rows matching ANY of several AND-condition sets, in one
        statement/commit - i.e. delete_rows_where for multiple condition
        sets at once, so a caller doing N delete_rows_where calls in a loop
        (N connections, N full-table scans, N commits) can instead do one of
        each. Each dict in conditions_list is ANDed internally exactly like
        delete_rows_where; the dicts themselves are ORed together.

        Args:
            table_name: Name of the table to delete from
            conditions_list: List of {column: value} dicts; a row is deleted
                if it matches every column in AT LEAST ONE dict. All dicts
                must have the same set of columns (after sanitization).
            soft: If True (default), mark rows deleted=1; if False, remove them

        Returns:
            Number of rows affected

        Raises:
            ValueError: If conditions_list is empty, or the dicts don't all
                share the same set of columns
            Exception: If the table doesn't exist or the delete fails

        Note: each condition set contributes len(columns) bound parameters,
        so this is bounded by SQLite's default ~999 host-parameter limit
        (e.g. 3 columns x ~300 condition sets) - not an issue for the batch
        sizes this is used for today, so no chunking is implemented.
        """
        if not conditions_list:
            raise ValueError("conditions_list must contain at least one conditions dict")

        # Match the column-name sanitization used elsewhere (create_table,
        # upsert_rows, delete_rows, delete_rows_where).
        sanitized_list = [
            {col.replace(' ', '_').replace('-', '_'): value for col, value in conditions.items()}
            for conditions in conditions_list
        ]

        columns = set(sanitized_list[0])
        if any(set(c) != columns for c in sanitized_list):
            raise ValueError("All conditions dicts must have the same set of columns")

        if not self.table_exists(table_name):
            raise Exception(f"Table '{table_name}' does not exist")

        ordered_columns = list(sanitized_list[0])
        clause = ' OR '.join(
            '(' + ' AND '.join(f'"{col}"=?' for col in ordered_columns) + ')'
            for _ in sanitized_list
        )
        values = [c[col] for c in sanitized_list for col in ordered_columns]

        conn = self.get_connection()

        try:
            if soft:
                sql = (
                    f'UPDATE "{table_name}" SET deleted=1, last_synced=? '
                    f'WHERE ({clause}) AND deleted=0'
                )
                cursor = conn.execute(sql, [datetime.now().isoformat()] + values)
            else:
                sql = f'DELETE FROM "{table_name}" WHERE {clause}'
                cursor = conn.execute(sql, values)

            conn.commit()
            return cursor.rowcount

        except Exception as e:
            conn.rollback()
            raise Exception(
                f"Failed to batch-delete rows from table '{table_name}': {e}"
            )

    def update_rows(
        self,
        table_name: str,
        updates: Dict[str, Any],
        conditions: Dict[str, Any],
    ) -> int:
        """
        Update rows in a table matching ALL of the given column=value
        conditions (AND), setting each column in ``updates`` to its new
        value. Only matches non-deleted rows (``deleted=0``), consistent
        with ``delete_rows``/``delete_rows_where``.

        Recomputes ``row_hash`` for each updated row from its new content
        (same hashing ``upsert_rows`` uses), so a later upsert of otherwise
        unchanged data still dedupes against the updated row instead of
        inserting a duplicate.

        Args:
            table_name: Name of the table to update
            updates: Mapping of column name -> new value
            conditions: Mapping of column name -> value; a row is only
                updated if it matches every condition

        Returns:
            Number of rows affected

        Raises:
            ValueError: If updates or conditions is empty
            Exception: If the table doesn't exist or the update fails
        """
        if not updates:
            raise ValueError("updates must contain at least one column/value pair")
        if not conditions:
            raise ValueError("conditions must contain at least one column/value pair")

        if not self.table_exists(table_name):
            raise Exception(f"Table '{table_name}' does not exist")

        # Match the column-name sanitization used elsewhere (create_table,
        # upsert_rows, delete_rows, delete_rows_where).
        safe_updates = {
            col.replace(' ', '_').replace('-', '_'): value
            for col, value in updates.items()
        }
        safe_conditions = {
            col.replace(' ', '_').replace('-', '_'): value
            for col, value in conditions.items()
        }

        where_clause = ' AND '.join(f'"{col}"=?' for col in safe_conditions)
        bookkeeping = {'deleted', 'last_synced', 'row_hash'}

        conn = self.get_connection()

        try:
            cursor = conn.execute(
                f'SELECT rowid, * FROM "{table_name}" '
                f'WHERE {where_clause} AND deleted=0',
                list(safe_conditions.values()),
            )
            matching_rows = [dict(row) for row in cursor.fetchall()]

            now = datetime.now().isoformat()
            set_columns = list(safe_updates) + ['row_hash', 'last_synced']
            set_clause = ', '.join(f'"{col}"=?' for col in set_columns)

            for row in matching_rows:
                rowid = row.pop('rowid')
                row_data = {k: v for k, v in row.items() if k not in bookkeeping}
                row_data.update(safe_updates)
                new_hash = self.calculate_row_hash(row_data)

                set_values = list(safe_updates.values()) + [new_hash, now]
                conn.execute(
                    f'UPDATE "{table_name}" SET {set_clause} WHERE rowid=?',
                    set_values + [rowid],
                )

            conn.commit()
            return len(matching_rows)

        except Exception as e:
            conn.rollback()
            raise Exception(
                f"Failed to update rows in table '{table_name}' "
                f"where {safe_conditions}: {e}"
            )

    def get_all_tables(self) -> List[str]:
        """
        Get list of all tables in the database.

        Returns:
            List of table names
        """
        conn = self.get_connection()
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
        return [row[0] for row in cursor.fetchall()]

    def execute_query(self, sql: str, params: Optional[Tuple] = None) -> List[Dict[str, Any]]:
        """
        Execute a SQL query and return results as dictionaries.

        Args:
            sql: SQL query string
            params: Optional query parameters

        Returns:
            List of result rows as dictionaries

        Raises:
            Exception: If query execution fails
        """
        conn = self.get_connection()

        try:
            if params:
                cursor = conn.execute(sql, params)
            else:
                cursor = conn.execute(sql)

            # Convert rows to dictionaries
            columns = [description[0] for description in cursor.description]
            results = []
            for row in cursor.fetchall():
                results.append(dict(zip(columns, row)))

            return results

        except Exception as e:
            raise Exception(f"Failed to execute query: {e}")

    def __enter__(self):
        """Context manager entry."""
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.disconnect()
