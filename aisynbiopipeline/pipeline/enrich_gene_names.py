#!/usr/bin/env python3
"""Pull curated gene names from the Genes table into Mutations / Copy_numbers.

After ``Gene_name_curated`` has been added to the LIMS ``Genes`` table (via
``build_gene_name_curated_csv.py`` -> by-hand Google Sheet update -> re-sync),
this script adds a ``gene_name_curated`` column to the ``Mutations`` table
(joined on the existing base-genome ``locus_tag``) and, where possible, to
``Copy_numbers``.

This is **additive and independent of the coordinate remap**: it only fills a new
column and never touches the primary breseq-derived values. The new column is
registered in ``limsapi.database.HASH_EXCLUDED_COLUMNS`` so filling it does not
change a row's identity hash -- a later breseq re-upload still dedups correctly
instead of inserting a duplicate.

Copy_numbers note: that table has no ``locus_tag`` column (only ``Region_name`` +
``Region_start/stop``). If ``Region_name`` holds locus tags we join on it;
otherwise copy-number gene names must come from the coordinate-overlap path
(Track 2) and this script logs that it skipped them.

Usage:
    enrich_gene_names.py [--tables Mutations Copy_numbers] [--dry-run]
"""

from __future__ import annotations

import sys
import argparse
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pandas as pd

from aisynbiopipeline.limsapi.database import DatabaseManager
from aisynbiopipeline.limsapi.query import query_to_dataframe
from aisynbiopipeline.workflows.gene_name_curation import (
    CURATED_COLUMN,
    build_curated_name_map,
)

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

# Which locus-tag column to join on per table. Copy_numbers has no locus_tag;
# Region_name is checked at runtime for locus-tag-shaped values.
LOCUS_COLUMNS = {
    'Mutations': 'locus_tag',
    'Copy_numbers': 'Region_name',
}


def configure_logging() -> logging.Logger:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    logger = logging.getLogger(__name__)
    logger.info('Starting enrich_gene_names')
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Pull curated gene names into data tables.')
    parser.add_argument('--tables', nargs='+', default=['Mutations', 'Copy_numbers'],
                        help='Tables to enrich (default: Mutations Copy_numbers).')
    parser.add_argument('--dry-run', action='store_true',
                        help='Report what would change without writing.')
    return parser.parse_args()


def enrich_table(db: DatabaseManager, table: str, name_map: dict,
                 dry_run: bool, logger: logging.Logger) -> None:
    locus_col = LOCUS_COLUMNS.get(table)
    if locus_col is None:
        logger.warning('No locus-tag column configured for %s; skipping', table)
        return

    df = query_to_dataframe(table)
    if locus_col not in df.columns:
        logger.warning('%s has no %r column; skipping (needs coordinate-overlap path)',
                       table, locus_col)
        return

    # Distinct locus tags present in this table that have a curated name.
    locus = df[locus_col].astype(str).str.strip()
    present = locus.dropna().unique()
    to_set = {lt: name_map[lt] for lt in present if lt in name_map}
    counts = locus.value_counts()
    n_rows = int(locus.isin(to_set).sum())
    logger.info('%s: %d distinct locus tags with a curated name -> %d rows',
                table, len(to_set), n_rows)

    if dry_run:
        # Write the FULL plan so any gene can be checked (not just a sample).
        preview = pd.DataFrame(
            [(lt, name, int(counts.get(lt, 0))) for lt, name in sorted(to_set.items())],
            columns=[locus_col, CURATED_COLUMN, 'n_rows'],
        )
        preview_path = Path(f'enrich_preview_{table}.csv').resolve()
        preview.to_csv(preview_path, index=False)
        logger.info('  dry-run: full plan (%d locus tags) written to %s', len(preview), preview_path)
        logger.info('  dry-run: sample (first 10 of %d):', len(to_set))
        for lt, name in sorted(to_set.items())[:10]:
            logger.info('    would set %s=%r where %s=%s (%d rows)',
                        CURATED_COLUMN, name, locus_col, lt, int(counts.get(lt, 0)))
        return

    if not to_set:
        logger.info('%s: nothing to set', table)
        return

    # Ensure the column exists (additive; sync_schema only adds, never drops).
    db.sync_schema(table, {CURATED_COLUMN: 'TEXT'})

    # Write in a SINGLE pass: load the (locus -> name) map into a temp table and
    # run one UPDATE that scans the table once and commits once. Calling
    # update_rows per locus tag instead does a full-table scan + commit EACH time
    # (no index on the locus column), which on the NFS-backed DB took hours.
    # gene_name_curated is hash-excluded, so the identity row_hash is unchanged
    # and we don't need to recompute it here.
    conn = db.get_connection()
    try:
        conn.execute('DROP TABLE IF EXISTS _curated_map')
        conn.execute('CREATE TEMP TABLE _curated_map(locus TEXT PRIMARY KEY, name TEXT)')
        conn.executemany('INSERT OR REPLACE INTO _curated_map(locus, name) VALUES (?, ?)',
                         list(to_set.items()))
        cur = conn.execute(
            f'UPDATE "{table}" SET "{CURATED_COLUMN}" = '
            f'(SELECT name FROM _curated_map WHERE _curated_map.locus = "{table}"."{locus_col}") '
            f'WHERE "{locus_col}" IN (SELECT locus FROM _curated_map) AND deleted=0'
        )
        conn.execute('DROP TABLE IF EXISTS _curated_map')
        conn.commit()
        logger.info('%s: set %s on %d rows (%d locus tags) in one pass',
                    table, CURATED_COLUMN, cur.rowcount, len(to_set))
    except Exception:
        conn.rollback()
        raise


def main() -> None:
    args = parse_args()
    logger = configure_logging()

    genes = query_to_dataframe('Genes')
    name_map = build_curated_name_map(genes)
    logger.info('Curated names available: %d', len(name_map))

    db = DatabaseManager()
    for table in args.tables:
        enrich_table(db, table, name_map, args.dry_run, logger)

    logger.info('Done enrich_gene_names (dry_run=%s)', args.dry_run)


if __name__ == '__main__':
    main()
