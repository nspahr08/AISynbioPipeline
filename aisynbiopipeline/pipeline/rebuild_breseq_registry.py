#!/usr/bin/env python3
"""Rebuild the LIMS 'Breseq_registry' table from the on-disk breseq registries.

One-time cleanup (Dec 2026). The table used to be written both by the Google
Sheet sync and by ``Breseq.upload_registry``, which ended up as:
  * many duplicate rows per ID (one per uploaded sample, because summary.json
    junk values made each row hash different),
  * rows soft-deleted by the sheet sync (hidden from query_to_dataframe), and
  * a mix of sheet-typed ('TRUE'/'FALSE') and code-typed (1/0) values.
The sheet tab is retired; the table is code-owned and keyed by 'ID'.

This script scans every ``<library>/breseq/<sample>/.breseq_params_registry.json``
across the given seq orders (default: all of them, Illumina and Nanopore),
builds one row per registry ID, checks it, and - only with ``--apply`` -
replaces the table:
  1. Create a manual archive of the DB (``limsapi.archive.create_archive``).
  2. Under the shared DB lock, in ONE transaction: drop 'Breseq_registry',
     recreate it from BRESEQ_REGISTRY_SCHEMA (drops the sheet-only
     'Database_ID' column), insert one row per ID, and drop
     'Breseq_registry_old'.

``--apply`` refuses to run if
  * the same ID has different params in different samples' registry files, or
  * a Breseq_registry_ID used in Mutations / Copy_numbers is not on disk
    (its registry row would be lost).

Usage:
  python aisynbiopipeline/pipeline/rebuild_breseq_registry.py            # dry run
  python aisynbiopipeline/pipeline/rebuild_breseq_registry.py --apply
  python aisynbiopipeline/pipeline/rebuild_breseq_registry.py --seqorders A B

Logs to stdout only.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.limsapi.database import DatabaseManager
from aisynbiopipeline.workflows.breseq import (
    BRESEQ_REGISTRY_SCHEMA,
    format_registry_row,
)

TABLE = 'Breseq_registry'
OLD_TABLE = 'Breseq_registry_old'
DATA_TABLES = ['Mutations', 'Copy_numbers']
REGISTRY_FILENAME = '.breseq_params_registry.json'


def find_registry_files(seqorders: List[str]) -> List[Path]:
    """Return every per-sample registry file under the given seq orders."""
    from aisynbiopipeline.workflows.seq_folder_utils import Library

    files = []
    for so in seqorders:
        for platform in ('Illumina', 'Nanopore'):
            try:
                library = Library(so, platform)
            except (FileNotFoundError, ValueError):
                continue  # this seq order has no library for this platform
            breseq_dir = Path(library.path) / 'breseq'
            if breseq_dir.is_dir():
                files.extend(sorted(breseq_dir.glob(f'*/{REGISTRY_FILENAME}')))
    return files


def collect_registry_rows(
    registry_files: List[Path],
) -> Tuple[Dict[str, dict], Dict[str, List[str]], Dict[str, List[Path]]]:
    """Build one Breseq_registry row per ID from the registry files.

    Returns:
        (rows_by_id, conflicts, sources)
        rows_by_id: ID -> formatted row (first file seen wins)
        conflicts:  ID -> columns whose values differ between files
        sources:    ID -> registry files that list it
    """
    rows_by_id: Dict[str, dict] = {}
    conflicts: Dict[str, List[str]] = {}
    sources: Dict[str, List[Path]] = {}

    for path in registry_files:
        with open(path) as f:
            registry = json.load(f)
        for registry_id, params in registry.items():
            row = format_registry_row(registry_id, params)
            sources.setdefault(registry_id, []).append(path)
            if registry_id not in rows_by_id:
                rows_by_id[registry_id] = row
                continue
            diff = [c for c in row if row[c] != rows_by_id[registry_id][c]]
            if diff:
                conflicts.setdefault(registry_id, [])
                conflicts[registry_id] = sorted(set(conflicts[registry_id]) | set(diff))
    return rows_by_id, conflicts, sources


def referenced_ids(conn: sqlite3.Connection) -> Dict[str, int]:
    """Breseq_registry_ID -> count of live rows referencing it in the data tables."""
    counts: Dict[str, int] = {}
    for table in DATA_TABLES:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            continue
        for rid, n in conn.execute(
            f'SELECT Breseq_registry_ID, count(*) FROM "{table}" '
            f'WHERE deleted=0 AND Breseq_registry_ID IS NOT NULL GROUP BY 1'
        ):
            counts[rid] = counts.get(rid, 0) + n
    return counts


def current_table_summary(conn: sqlite3.Connection) -> Dict[str, Tuple[int, int]]:
    """ID -> (live rows, soft-deleted rows) in the current Breseq_registry table."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)
    ).fetchone()
    if not exists:
        return {}
    return {
        rid: (live, dead)
        for rid, live, dead in conn.execute(
            f'SELECT ID, sum(deleted=0), sum(deleted=1) FROM "{TABLE}" GROUP BY ID'
        )
    }


def rebuild_table(conn: sqlite3.Connection, rows: List[dict], drop_old: bool = True) -> None:
    """Replace Breseq_registry with ``rows`` (and drop Breseq_registry_old) in one transaction."""
    columns = [f'"{c}" {t}' for c, t in BRESEQ_REGISTRY_SCHEMA.items()]
    columns += ['deleted BOOLEAN DEFAULT 0', 'last_synced TIMESTAMP', 'row_hash TEXT']
    now = datetime.now().isoformat()

    conn.execute('BEGIN')
    try:
        conn.execute(f'DROP TABLE IF EXISTS "{TABLE}"')
        conn.execute(f'CREATE TABLE "{TABLE}" (\n    ' + ',\n    '.join(columns) + '\n)')
        for row in rows:
            DatabaseManager._insert_row(
                conn, TABLE, row, DatabaseManager.calculate_row_hash(row), now
            )
        if drop_old:
            conn.execute(f'DROP TABLE IF EXISTS "{OLD_TABLE}"')
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--seqorders', nargs='+',
                   help='Seq order folder names to scan (default: all seq orders)')
    p.add_argument('--apply', action='store_true',
                   help='Archive the DB and replace the table (default: dry run)')
    return p.parse_args()


def main() -> int:
    from aisynbiopipeline.limsapi.archive import create_archive
    from aisynbiopipeline.limsapi.config import load_config
    from aisynbiopipeline.limsapi.locking import db_lock
    from aisynbiopipeline.workflows.seq_folder_utils import list_seqorders

    args = parse_args()
    config = load_config()
    seqorders = args.seqorders or sorted(list_seqorders())

    files = find_registry_files(seqorders)
    rows_by_id, conflicts, sources = collect_registry_rows(files)
    print(f'Scanned {len(seqorders)} seq orders, {len(files)} registry files, '
          f'{len(rows_by_id)} distinct registry IDs on disk.')

    db = DatabaseManager(config)
    conn = db.get_connection()
    current = current_table_summary(conn)
    refs = referenced_ids(conn)
    db.disconnect()

    print(f'\nCurrent {TABLE}: {sum(l + d for l, d in current.values())} rows, '
          f'{len(current)} distinct IDs.')
    for rid in sorted(set(current) | set(rows_by_id)):
        live, dead = current.get(rid, (0, 0))
        status = 'on disk' if rid in rows_by_id else 'NOT ON DISK'
        print(f'  {rid}: live={live} deleted={dead} data_rows={refs.get(rid, 0)} '
              f'[{status}]')

    problems = False
    if conflicts:
        problems = True
        print('\nCONFLICT - same ID, different params across samples:')
        for rid, cols in sorted(conflicts.items()):
            print(f'  {rid}: {cols}')
            for path in sources[rid]:
                print(f'      {path}')
    missing = sorted(set(refs) - set(rows_by_id))
    if missing:
        problems = True
        print('\nMISSING - IDs used by Mutations/Copy_numbers but not found on disk:')
        for rid in missing:
            print(f'  {rid} ({refs[rid]} data rows)')

    print(f'\nWould write {len(rows_by_id)} rows (one per ID) and drop {OLD_TABLE}.')
    if not args.apply:
        print('Dry run - nothing changed. Re-run with --apply.')
        return 1 if problems else 0
    if problems:
        print('Refusing to apply: resolve the problems above first.')
        return 1

    archive = create_archive('manual', config)
    print(f'Archived DB to {archive}')

    with db_lock(config, blocking=True, timeout=300):
        db = DatabaseManager(config)
        conn = db.get_connection()
        try:
            rebuild_table(conn, [rows_by_id[rid] for rid in sorted(rows_by_id)])
            n, n_ids = conn.execute(f'SELECT count(*), count(DISTINCT ID) FROM "{TABLE}"').fetchone()
            orphans = sorted(set(referenced_ids(conn)) - set(rows_by_id))
        finally:
            db.disconnect()

    print(f'Done: {TABLE} now has {n} rows / {n_ids} IDs; {OLD_TABLE} dropped.')
    if orphans:
        print(f'WARNING: data rows still reference unknown IDs: {orphans}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
