#!/usr/bin/env python3
"""One-time initial load of the dgoA_alleles reference table from CSV.

Usage:
  db_update_dgoA_alleles_initial.py <csv_file> [--force]

Unlike the other db_update_*.py scripts, this table needs a real
autoincrement primary key (Allele_DNA_index) and a foreign key target for
dgoA_lib_variants.dgoA_reference -- something DatabaseManager.sync_schema()
cannot express (it only creates plain columns, no PRIMARY KEY/AUTOINCREMENT).
So this script creates the table with a bespoke CREATE TABLE and inserts rows
directly, rather than going through sync_schema()/upsert_rows().

This is a ONE-TIME load (the 40 alleles from the manuscript's Table S4). It
refuses to run against a non-empty table unless --force is passed, since
incremental additions (newly-discovered alleles from sequencing data) are
handled separately by the pipeline's allele-matching/auto-insert logic, not
by re-running this script.

Expected CSV columns:
  - Allele_number, Allele_alias, DNAseq, AAseq, DNAseq_native, AAseq_native,
    n_codons, position_2_codon, codon_optimized, AA_changes, is_backbone,
    Allele_AA_index
  (Allele_DNA_index in the CSV, if present, is ignored -- SQLite assigns it.)
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from limsapi.config import load_config
from limsapi.database import DatabaseManager


LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

TABLE_NAME = 'dgoA_alleles'

CREATE_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS "{TABLE_NAME}" (
    "Allele_DNA_index" INTEGER PRIMARY KEY AUTOINCREMENT,
    "Allele_AA_index" INTEGER NOT NULL,
    "Allele_number" TEXT,
    "Allele_alias" TEXT,
    "DNAseq" TEXT,
    "AAseq" TEXT,
    "DNAseq_native" TEXT NOT NULL,
    "AAseq_native" TEXT NOT NULL,
    "n_codons" INTEGER,
    "position_2_codon" INTEGER,
    "codon_optimized" TEXT,
    "AA_changes" TEXT,
    "is_backbone" INTEGER NOT NULL DEFAULT 0,
    "deleted" BOOLEAN DEFAULT 0,
    "last_synced" TIMESTAMP,
    "row_hash" TEXT
)
"""

REQUIRED_COLUMNS = [
    'Allele_number', 'Allele_alias', 'DNAseq', 'AAseq',
    'DNAseq_native', 'AAseq_native', 'n_codons', 'position_2_codon',
    'codon_optimized', 'AA_changes', 'is_backbone', 'Allele_AA_index',
]

INSERT_SQL = f"""
INSERT INTO "{TABLE_NAME}" (
    "Allele_AA_index", "Allele_number", "Allele_alias", "DNAseq", "AAseq",
    "DNAseq_native", "AAseq_native", "n_codons", "position_2_codon",
    "codon_optimized", "AA_changes", "is_backbone"
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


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
    parser = argparse.ArgumentParser(
        description='One-time initial load of dgoA_alleles from CSV'
    )
    parser.add_argument('csv_file', help='Path to dgoA_alleles ingest CSV')
    parser.add_argument(
        '--force', action='store_true',
        help='Allow running against a non-empty dgoA_alleles table',
    )
    return parser.parse_args()


def main():
    args = parse_args()
    logger = configure_logging()

    csv_file = Path(args.csv_file)
    logger.info('Starting dgoA_alleles initial load from %s', csv_file)

    if not csv_file.exists():
        logger.error('CSV file not found: %s', csv_file)
        raise FileNotFoundError(f'CSV file not found: {csv_file}')

    config = load_config()
    db_manager = DatabaseManager(config)
    db_manager.connect()
    logger.info('Connected to database: %s', db_manager.db_path)

    try:
        conn = db_manager.get_connection()
        conn.execute(CREATE_TABLE_SQL)
        conn.commit()
        logger.info('Ensured %s table exists', TABLE_NAME)

        if db_manager.table_exists(TABLE_NAME):
            (count,) = conn.execute(f'SELECT COUNT(*) FROM "{TABLE_NAME}"').fetchone()
            if count > 0 and not args.force:
                raise RuntimeError(
                    f'{TABLE_NAME} already has {count} rows. This is a one-time initial '
                    f'load script -- pass --force to load anyway, or use the pipeline\'s '
                    f'allele-matching/auto-insert path for incremental additions.'
                )

        df = pd.read_csv(csv_file)
        logger.info('Read %d rows from CSV file', len(df))

        missing_columns = [c for c in REQUIRED_COLUMNS if c not in df.columns]
        if missing_columns:
            raise ValueError(f'CSV file missing required columns: {missing_columns}')

        df = df.where(pd.notnull(df), None)  # NaN -> None for clean NULLs

        rows = df[REQUIRED_COLUMNS].to_dict('records')
        params = [
            (
                r['Allele_AA_index'], r['Allele_number'], r['Allele_alias'],
                r['DNAseq'], r['AAseq'], r['DNAseq_native'], r['AAseq_native'],
                r['n_codons'], r['position_2_codon'], r['codon_optimized'],
                r['AA_changes'], r['is_backbone'],
            )
            for r in rows
        ]
        conn.executemany(INSERT_SQL, params)
        conn.commit()
        logger.info('Inserted %d rows into %s', len(params), TABLE_NAME)

    except Exception:
        logger.exception('dgoA_alleles initial load failed')
        raise
    finally:
        db_manager.disconnect()
        logger.info('Database connection closed')

    logger.info('dgoA_alleles initial load completed successfully')


if __name__ == '__main__':
    main()
