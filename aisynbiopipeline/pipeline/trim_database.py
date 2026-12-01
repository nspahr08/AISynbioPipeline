#!/usr/bin/env python3
"""Trim down a LIMS database file to a chosen set of experiments / seq orders.

Usage:
  trim_database.py <db_file> [--dry-run]

Pass ``--dry-run`` to log the rows/tables that would be removed without
changing the database (no deletes, drops, or VACUUM).

This script trims a copy of the SQLite LIMS database down to the data
relevant to experiment ``TFMN1``, sequencing orders
``Plasmidsaurus_2025-12-22_MQRBN8`` and ``Plasmidsaurus_2026-05-09_KPF9J2``,
and breseq runs ``breseq_483a96084b`` and ``breseq_13462fc81f``. It also
keeps the parent sample ``ANLstock.ACN2586.colony3`` (which belongs to a
different experiment and sequencing order) together with any experiment(s)
and sequencing order(s) that parent sample is associated with. It uses the
operations provided by ``limsapi.database.DatabaseManager``.

The trimming performs the following, in order:
  1. Derive the parent sample's experiment(s) and seq order(s) and merge them
     into the keep-sets so the parent and its lineage context survive.
  2. Delete rows from several tables that don't belong to the target
     experiments / sequencing orders / breseq runs (keeping the parent
     sample row explicitly).
  3. Drop tables that are not needed at all.
  4. Delete rows from Strains / Conditions / DNA_constructs that are no longer
     referenced by the remaining Samples rows.

WARNING: This operation removes data in place. Run it against a *copy* of the
database, never the production file.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from limsapi.config import load_config
from limsapi.database import DatabaseManager


LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

# Target identifiers to keep. Each may list multiple values.
TARGET_EXPERIMENTS = ['TFMN1']
TARGET_SEQORDERS = [
    'Plasmidsaurus_2025-12-22_MQRBN8',
    'Plasmidsaurus_2026-05-09_KPF9J2',
]
TARGET_BRESEQ_IDS = ['breseq_483a96084b', 'breseq_13462fc81f']

# Parent sample that is kept in addition to the targets above. Its experiment
# and sequencing order differ from the targets and are derived at runtime (see
# derive_parent_context) so they are kept as well. Its Samples row is also kept
# unconditionally.
PARENT_SAMPLE = 'ANLstock.ACN2586.colony3'

# Tables to drop entirely.
DROP_TABLES = [
    'Strain_stocks_ANL',
    'Plasmid_stocks_ANL',
    'Primers',
    'Wells',
    'dgoA_alleles',
    'dgoA_alleles_new',
    'dgoA_alleles_old',
    'dgoA_lib_variants',
    'Study',
    'Transformation_libraries',
    'robotic_mt_samples',
    'verAB_barcodes',
    'Library_candidates',
    'Sample_mixtures'
]

# (table, column, ref_table, ref_column) referential trims. Rows are kept only
# if their column value appears in ref_table.ref_column among the remaining
# (already-trimmed) Samples rows.
KEEP_REFERENCED = [
    ('Strains', 'Name', 'Samples', 'Strain'),
    ('Conditions', 'Name', 'Samples', 'Condition'),
    ('DNA_constructs', 'Name', 'Samples', 'Transforming_DNA'),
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
        description='Trim a LIMS database down to chosen experiments.'
    )
    parser.add_argument(
        'db_file',
        help='Path to the SQLite database file to trim (modified in place).',
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Report the rows/tables that would be removed without changing '
             'the database. No deletes, drops, or VACUUM are performed.',
    )
    return parser.parse_args()


def derive_parent_context(db_manager, logger):
    """Return (experiments, seqorders) associated with the parent sample.

    Looks up ``Samples.Experiment`` where ``Samples.Name == PARENT_SAMPLE`` and
    ``Seq_samples.Seqorder`` where ``Seq_samples.Sample_Name == PARENT_SAMPLE``.
    Either list may be empty if the parent sample is not present in a table.
    """
    conn = db_manager.get_connection()

    experiments = []
    if db_manager.table_exists('Samples'):
        rows = conn.execute(
            'SELECT DISTINCT "Experiment" FROM "Samples" '
            'WHERE "Name" = ? AND "Experiment" IS NOT NULL',
            (PARENT_SAMPLE,),
        ).fetchall()
        experiments = [r[0] for r in rows]
    else:
        logger.warning('Table Samples does not exist; cannot derive parent '
                       'experiment.')

    seqorders = []
    if db_manager.table_exists('Seq_samples'):
        rows = conn.execute(
            'SELECT DISTINCT "Seqorder" FROM "Seq_samples" '
            'WHERE "Sample_Name" = ? AND "Seqorder" IS NOT NULL',
            (PARENT_SAMPLE,),
        ).fetchall()
        seqorders = [r[0] for r in rows]
    else:
        logger.warning('Table Seq_samples does not exist; cannot derive parent '
                       'seqorder.')

    logger.info(
        'Parent sample %r is associated with experiment(s) %s and seqorder(s) %s',
        PARENT_SAMPLE, experiments, seqorders,
    )
    return experiments, seqorders


def build_keep_equal(experiments, seqorders, breseq_ids):
    """Build the (table, column, values) keep-list from the resolved sets."""
    return [
        ('Experiments', 'Name', experiments),
        ('Samples', 'Experiment', experiments),
        ('Measurements', 'Experiment', experiments),
        ('Robotic_run', 'Experiment', experiments),
        ('Robotic_ALE_samples', 'Experiment', experiments),
        ('Seq_orders', 'Poplar_Seqorder_Name', seqorders),
        ('Seq_samples', 'Seqorder', seqorders),
        ('Breseq_registry', 'ID', breseq_ids),
        ('Copy_numbers', 'Seqorder', seqorders),
        ('Copy_numbers', 'Breseq_registry_ID', breseq_ids),
        ('Mutations', 'Experiment', experiments),
    ]


def delete_keep_equal(db_manager, logger, table, column, values,
                      keep_sample_col=None, keep_sample_value=None,
                      dry_run=False):
    """Delete rows from ``table`` where ``column`` is not in ``values``.

    If ``keep_sample_col`` / ``keep_sample_value`` are given, rows matching that
    extra condition are kept regardless of ``column`` (used to preserve the
    parent sample's own row in the Samples table).

    When ``dry_run`` is True, nothing is deleted; the number of rows that
    *would* be removed is counted and logged instead.
    """
    if not db_manager.table_exists(table):
        logger.warning('Table %s does not exist; skipping.', table)
        return

    conn = db_manager.get_connection()

    # Build an IN (...) clause. An empty value list keeps nothing (deletes all
    # rows except any protected by the keep-sample exception).
    if values:
        placeholders = ', '.join('?' for _ in values)
        where = f'"{column}" NOT IN ({placeholders})'
        params = list(values)
    else:
        where = '1 = 1'
        params = []

    if keep_sample_col is not None:
        where = f'({where}) AND "{keep_sample_col}" IS NOT ?'
        params.append(keep_sample_value)

    keep_note = (
        f' (kept {keep_sample_col} = {keep_sample_value!r})'
        if keep_sample_col is not None else ''
    )

    if dry_run:
        count = conn.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE {where}', params
        ).fetchone()[0]
        logger.info(
            '[dry-run] Would trim %s: remove %d rows where %s not in %r%s',
            table, count, column, values, keep_note,
        )
        return

    cursor = conn.execute(f'DELETE FROM "{table}" WHERE {where}', params)
    conn.commit()
    logger.info(
        'Trimmed %s: removed %d rows where %s not in %r%s',
        table, cursor.rowcount, column, values, keep_note,
    )


def delete_keep_referenced(db_manager, logger, table, column,
                           ref_table, ref_column, dry_run=False):
    """Delete rows from ``table`` whose ``column`` is not referenced by the
    remaining rows of ``ref_table.ref_column``.

    When ``dry_run`` is True, nothing is deleted; the number of rows that
    *would* be removed is counted and logged instead.
    """
    if not db_manager.table_exists(table):
        logger.warning('Table %s does not exist; skipping.', table)
        return
    conn = db_manager.get_connection()
    where = (
        f'"{column}" NOT IN ('
        f'SELECT "{ref_column}" FROM "{ref_table}" '
        f'WHERE "{ref_column}" IS NOT NULL)'
    )

    if dry_run:
        count = conn.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE {where}'
        ).fetchone()[0]
        logger.info(
            '[dry-run] Would trim %s: remove %d rows not referenced by %s.%s',
            table, count, ref_table, ref_column,
        )
        return

    cursor = conn.execute(f'DELETE FROM "{table}" WHERE {where}')
    conn.commit()
    logger.info(
        'Trimmed %s: removed %d rows not referenced by %s.%s',
        table, cursor.rowcount, ref_table, ref_column,
    )


def main():
    """Main entry point."""
    args = parse_args()
    logger = configure_logging()

    dry_run = args.dry_run
    db_file = Path(args.db_file)
    logger.info(
        'Starting database trim on %s%s',
        db_file, ' [DRY RUN: no changes will be made]' if dry_run else '',
    )

    if not db_file.exists():
        logger.error('Database file not found: %s', db_file)
        raise FileNotFoundError(f'Database file not found: {db_file}')

    # Load configuration and point the manager at the supplied db file.
    config = load_config()
    db_manager = DatabaseManager(config)
    db_manager.db_path = db_file
    db_manager.connect()
    logger.info('Connected to database: %s', db_manager.db_path)

    # DatabaseManager.connect() turns FK enforcement ON. This trim deliberately
    # deletes rows and drops whole tables that other (kept) tables still
    # reference, so FK enforcement would block those DROPs (e.g. a kept table
    # with a FK onto dgoA_alleles). Disable it for this connection only; the
    # shared DatabaseManager default is unaffected. PRAGMA foreign_keys is a
    # no-op inside a transaction, so issue it before any writes while no
    # transaction is open.
    db_manager.get_connection().execute('PRAGMA foreign_keys = OFF')
    logger.info('Disabled foreign-key enforcement for this trim.')

    try:
        # 1. Derive the parent sample's experiment(s) / seqorder(s) and merge
        #    them into the keep-sets (order-preserving, de-duplicated).
        parent_experiments, parent_seqorders = derive_parent_context(
            db_manager, logger
        )
        experiments = list(dict.fromkeys(TARGET_EXPERIMENTS + parent_experiments))
        seqorders = list(dict.fromkeys(TARGET_SEQORDERS + parent_seqorders))
        breseq_ids = list(dict.fromkeys(TARGET_BRESEQ_IDS))
        logger.info('Keeping experiments=%s seqorders=%s breseq_ids=%s',
                    experiments, seqorders, breseq_ids)

        keep_equal = build_keep_equal(experiments, seqorders, breseq_ids)

        # 2. Row-level trims on the target experiments / seq orders / breseq
        #    runs. The parent sample's own Samples row is preserved explicitly.
        for table, column, values in keep_equal:
            if table == 'Samples':
                delete_keep_equal(
                    db_manager, logger, table, column, values,
                    keep_sample_col='Name', keep_sample_value=PARENT_SAMPLE,
                    dry_run=dry_run,
                )
            else:
                delete_keep_equal(db_manager, logger, table, column, values,
                                  dry_run=dry_run)

        # 3. Drop unneeded tables.
        for table in DROP_TABLES:
            if dry_run:
                exists = db_manager.table_exists(table)
                logger.info(
                    '[dry-run] Would drop table %s%s',
                    table, '' if exists else ' (does not exist; skipping)',
                )
            else:
                db_manager.drop_table(table)
                logger.info('Dropped table %s', table)

        # 4. Trim lookup tables to rows still referenced by remaining Samples.
        #    In dry-run mode these counts reflect the un-trimmed Samples table,
        #    since step 2 made no deletions.
        for table, column, ref_table, ref_column in KEEP_REFERENCED:
            delete_keep_referenced(
                db_manager, logger, table, column, ref_table, ref_column,
                dry_run=dry_run,
            )

        # Report any dangling foreign-key references left behind now that
        # referenced tables/rows have been removed with FK enforcement off.
        # This is diagnostic only and never aborts the trim.
        fk_problems = db_manager.get_connection().execute(
            'PRAGMA foreign_key_check'
        ).fetchall()
        if fk_problems:
            logger.warning(
                'foreign_key_check found %d dangling reference(s) after trim '
                '(expected for an intentionally trimmed copy):', len(fk_problems),
            )
            for row in fk_problems:
                # row = (table, rowid, referenced_table, fk_index)
                logger.warning('  dangling FK in %s (rowid=%s) -> %s',
                               row[0], row[1], row[2])
        else:
            logger.info('foreign_key_check: no dangling references.')

        if dry_run:
            logger.info('[dry-run] Skipping VACUUM; no changes were made.')
        else:
            # Reclaim space freed by the deletions.
            db_manager.get_connection().execute('VACUUM')
            logger.info('Vacuumed database to reclaim space.')
    except Exception as exc:
        logger.error('Failed to trim database: %s', exc)
        db_manager.disconnect()
        raise

    db_manager.disconnect()
    logger.info('Database connection closed')
    if dry_run:
        logger.info('Dry run completed successfully; database unchanged')
    else:
        logger.info('Database trim completed successfully')


if __name__ == '__main__':
    main()
