#!/usr/bin/env python3
"""Rename a SeqSample identifier across the sequencing-result tables.

Mutations, Copy_numbers, and verAB_barcodes are populated by the Breseq
upload scripts (db_update_mutations.py / db_update_copy_numbers.py /
db_update_verAB_barcodes.py), not by the Google Sheets sync. So correcting a
sample or SeqSample name in the LIMS Google Sheet does not touch these
tables - they keep whatever SeqSample identifier was in effect when the
mutation/copy-number/barcode rows were uploaded. This script fixes that by
renaming the SeqSample identifier (the value in Mutations.Seq_sample /
Copy_numbers.Seqsample / verAB_barcodes.Seqsample, per
domain.entities.JOIN_KEYS) directly in the database.

It does NOT touch Samples or Seq_samples - fix those names in the Google
Sheet as usual and let the normal sync pick them up.

Note: if the SeqSample's on-disk folder/fastq names are also wrong and get
re-processed through the Breseq pipeline later, the old (wrong) name will be
re-uploaded to Mutations/Copy_numbers. Fix the on-disk naming too (see
SeqSample.rename in workflows/seq_folder_utils.py) if that's a risk.

Usage:
  rename_seqsample_results.py <map_csv> [--apply]

<map_csv> must have columns old_name,new_name - one row per SeqSample
identifier that needs correcting. By default the script only reports how
many rows in each table would be affected (dry run); pass --apply to
actually perform the updates.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import List, Tuple

import pandas as pd

# Add repo root to path for imports (matches organize_seqdata.py convention)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.limsapi.config import load_config
from aisynbiopipeline.limsapi.database import DatabaseManager
from aisynbiopipeline.domain.entities import JOIN_KEYS


LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

# Sequencing-result tables keyed on the SeqSample identifier, per JOIN_KEYS.
RESULT_JOINS = ('mutations', 'copy_numbers', 'barcodes')


def configure_logging() -> logging.Logger:
    """Set up logging to file and console."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    return logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            'Rename SeqSample identifiers in Mutations/Copy_numbers/'
            'verAB_barcodes to match a corrected name.'
        )
    )
    parser.add_argument(
        'map_csv',
        help='CSV file with columns old_name,new_name',
    )
    parser.add_argument(
        '--apply',
        action='store_true',
        help=(
            'Actually perform the updates. Without this flag, only reports '
            'how many rows in each table would be affected (dry run).'
        ),
    )
    return parser.parse_args()


def load_rename_map(map_csv: Path, logger: logging.Logger) -> List[Tuple[str, str]]:
    """Read and validate the old_name/new_name mapping CSV."""
    df = pd.read_csv(map_csv, dtype=str)
    missing = [c for c in ('old_name', 'new_name') if c not in df.columns]
    if missing:
        raise ValueError(f'{map_csv} is missing required column(s): {missing}')

    df = df.dropna(subset=['old_name', 'new_name'])

    duplicated = sorted(df.loc[df['old_name'].duplicated(keep=False), 'old_name'].unique())
    if duplicated:
        raise ValueError(f'Duplicate old_name value(s) in {map_csv}: {duplicated}')

    pairs = list(df[['old_name', 'new_name']].itertuples(index=False, name=None))

    no_op = [old for old, new in pairs if old == new]
    if no_op:
        logger.warning('old_name == new_name for: %s (skipping)', no_op)
    pairs = [(old, new) for old, new in pairs if old != new]

    logger.info('Loaded %d rename(s) from %s', len(pairs), map_csv)
    return pairs


def count_matching(db_manager: DatabaseManager, table: str, column: str, value: str) -> int:
    """Count non-deleted rows where ``column`` equals ``value``."""
    rows = db_manager.execute_query(
        f'SELECT COUNT(*) as n FROM "{table}" WHERE "{column}"=? AND deleted=0',
        (value,),
    )
    return rows[0]['n']


def main() -> None:
    """Main entry point."""
    args = parse_args()
    logger = configure_logging()

    pairs = load_rename_map(Path(args.map_csv), logger)
    if not pairs:
        logger.info('Nothing to do.')
        return

    config = load_config()
    db_manager = DatabaseManager(config)
    db_manager.connect()
    logger.info('Connected to database: %s', db_manager.db_path)

    mode = 'APPLY' if args.apply else 'DRY RUN'
    logger.info('Mode: %s', mode)

    try:
        totals = {join_name: 0 for join_name in RESULT_JOINS}

        for join_name in RESULT_JOINS:
            spec = JOIN_KEYS[join_name]
            table, column = spec['table'], spec['key']

            if not db_manager.table_exists(table):
                logger.info('%s: table does not exist - skipping', table)
                continue

            for old_name, new_name in pairs:
                count = count_matching(db_manager, table, column, old_name)
                if count == 0:
                    logger.info('%s.%s: no rows for %r', table, column, old_name)
                    continue

                colliding = count_matching(db_manager, table, column, new_name)
                if colliding:
                    logger.warning(
                        '%s.%s already has %d row(s) with %r - renaming %r will merge them',
                        table, column, colliding, new_name, old_name,
                    )

                if args.apply:
                    affected = db_manager.update_rows(
                        table,
                        updates={column: new_name},
                        conditions={column: old_name},
                    )
                    logger.info(
                        '%s.%s: renamed %d row(s) %r -> %r',
                        table, column, affected, old_name, new_name,
                    )
                    totals[join_name] += affected
                else:
                    logger.info(
                        '%s.%s: would rename %d row(s) %r -> %r',
                        table, column, count, old_name, new_name,
                    )
                    totals[join_name] += count

        logger.info('Summary (%s): %s', mode, totals)
        if not args.apply:
            logger.info('Dry run only - re-run with --apply to perform these updates.')

    finally:
        db_manager.disconnect()
        logger.info('Database connection closed')


if __name__ == '__main__':
    main()
