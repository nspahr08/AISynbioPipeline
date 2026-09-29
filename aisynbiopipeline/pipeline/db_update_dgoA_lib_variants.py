#!/usr/bin/env python3
"""Update dgoA_lib_variants table in LIMS database from CSV.

Usage:
  db_update_dgoA_lib_variants.py <csv_file>

Reads dgoA_codon_screen.py's per-sample haplotype-count CSV and upserts it
into the dgoA_lib_variants table. Unlike most db_update_*.py scripts, table
creation uses a bespoke CREATE TABLE (not sync_schema) so the FOREIGN KEY to
dgoA_alleles.Allele_DNA_index can be declared -- sync_schema/create_table can
only emit plain columns. Subsequent runs use sync_schema for any additional
non-PK/FK columns, and ordinary upsert_rows() for the actual writes (its
row-hash dedup already makes re-running this script on the same CSV safe).

Expected CSV columns (others are ignored):
  - Seqsample
  - Seqorder
  - Transformation_library
  - DNAseq
  - AAseq
  - dgoA_reference
  - Count
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Dict

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from limsapi.config import load_config
from limsapi.database import DatabaseManager

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

TABLE_NAME = 'dgoA_lib_variants'
REFERENCE_TABLE = 'dgoA_alleles'

CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS "{TABLE_NAME}" (
    "Seqsample" TEXT NOT NULL,
    "Seqorder" TEXT,
    "Transformation_library" TEXT,
    "DNAseq" TEXT NOT NULL,
    "AAseq" TEXT NOT NULL,
    "dgoA_reference" INTEGER NOT NULL,
    "Count" INTEGER NOT NULL,
    "deleted" BOOLEAN DEFAULT 0,
    "last_synced" TIMESTAMP,
    "row_hash" TEXT,
    FOREIGN KEY ("dgoA_reference") REFERENCES "{REFERENCE_TABLE}"("Allele_DNA_index")
)
"""

# Any additional plain columns added later can go through sync_schema() safely
# (it never touches the PK/FK, which only exist from the bespoke CREATE TABLE above).
SCHEMA_MINUS_PK_FK: Dict[str, str] = {
    'Seqsample': 'TEXT NOT NULL',
    'Seqorder': 'TEXT',
    'Transformation_library': 'TEXT',
    'DNAseq': 'TEXT NOT NULL',
    'AAseq': 'TEXT NOT NULL',
    'dgoA_reference': 'INTEGER NOT NULL',
    'Count': 'INTEGER NOT NULL',
}

REQUIRED_COLUMNS = [
    'Seqsample',
    'Seqorder',
    'Transformation_library',
    'DNAseq',
    'AAseq',
    'dgoA_reference',
    'Count',
]


def configure_logging():
    """Set up logging to file and console."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    return logging.getLogger(__name__)


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description='Update dgoA_lib_variants table from CSV file'
    )
    parser.add_argument(
        'csv_file',
        help='Path to CSV file with dgoA haplotype-count data (from dgoA_codon_screen.py)',
    )
    return parser.parse_args()


def main():
    """Main entry point."""
    args = parse_args()
    logger = configure_logging()

    csv_file = Path(args.csv_file)

    logger.info('Starting dgoA_lib_variants table update from %s', csv_file)

    if not csv_file.exists():
        logger.error('CSV file not found: %s', csv_file)
        raise FileNotFoundError(f'CSV file not found: {csv_file}')

    try:
        config = load_config()
        logger.info('Loaded configuration from config.json')
    except Exception as exc:
        logger.error('Failed to load configuration: %s', exc)
        raise

    try:
        db_manager = DatabaseManager(config)
        db_manager.connect()
        logger.info('Connected to database: %s', db_manager.db_path)
    except Exception as exc:
        logger.error('Failed to connect to database: %s', exc)
        raise

    try:
        if not db_manager.table_exists(TABLE_NAME):
            conn = db_manager.get_connection()
            conn.execute(CREATE_TABLE_SQL)
            conn.commit()
            logger.info('Created %s table (bespoke schema with FK to %s)', TABLE_NAME, REFERENCE_TABLE)
        else:
            db_manager.sync_schema(TABLE_NAME, SCHEMA_MINUS_PK_FK)
            logger.info('Table schema synchronized')
    except Exception as exc:
        logger.error('Failed to ensure table schema: %s', exc)
        db_manager.disconnect()
        raise

    try:
        df = pd.read_csv(csv_file)
        logger.info('Read %d rows from CSV file', len(df))
    except Exception as exc:
        logger.error('Failed to read CSV file: %s', exc)
        db_manager.disconnect()
        raise

    missing_columns = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing_columns:
        logger.error('CSV file missing required columns: %s', missing_columns)
        db_manager.disconnect()
        raise ValueError(f'CSV file missing required columns: {missing_columns}')

    df_filtered = df[REQUIRED_COLUMNS].copy()

    # Defense-in-depth: SQLite won't retroactively enforce the FK against rows
    # inserted before it existed, and dgoA_reference should always resolve if
    # dgoA_codon_screen.py's auto-insert ran correctly against this same DB --
    # catch it explicitly here rather than silently writing an orphaned row.
    ref_ids = set(int(v) for v in df_filtered['dgoA_reference'].unique())
    if ref_ids:
        placeholders = ','.join('?' * len(ref_ids))
        existing = {
            row['Allele_DNA_index']
            for row in db_manager.get_connection().execute(
                f'SELECT "Allele_DNA_index" FROM "{REFERENCE_TABLE}" '
                f'WHERE "Allele_DNA_index" IN ({placeholders})',
                tuple(ref_ids),
            )
        }
        missing_refs = ref_ids - existing
        if missing_refs:
            logger.error('dgoA_reference values not found in %s: %s', REFERENCE_TABLE, sorted(missing_refs))
            db_manager.disconnect()
            raise ValueError(f'dgoA_reference values not found in {REFERENCE_TABLE}: {sorted(missing_refs)}')

    rows = df_filtered.to_dict('records')

    try:
        inserted, updated = db_manager.upsert_rows(TABLE_NAME, rows)
        logger.info(
            'Database update complete: %d rows inserted, %d rows updated',
            inserted,
            updated,
        )
    except Exception as exc:
        logger.error('Failed to upsert rows: %s', exc)
        db_manager.disconnect()
        raise

    db_manager.disconnect()
    logger.info('Database connection closed')
    logger.info('dgoA_lib_variants table update completed successfully')


if __name__ == '__main__':
    main()
