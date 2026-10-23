#!/usr/bin/env python3
"""Build the Gene_name_curated update CSV for the LIMS Genes table.

Reads the hand-curated Excel (column E = gene name, keyed by column A = locus tag),
aligns it to the current Genes table (by ``ID``), and writes a CSV with columns
``ID, Gene_name_curated, Aliases`` in the Genes table's row order. The user then
pastes the ``Gene_name_curated`` column into the Google Sheet ``Genes`` worksheet
(or VLOOKUPs it by ``ID``) and re-syncs.

The Genes table is read live via ``query_to_dataframe('Genes')`` by default; pass
``--genes-csv`` to use a dump instead (e.g. when the live DB isn't reachable).

Usage:
    build_gene_name_curated_csv.py \
        [--excel context/locus\\ tags\\ and\\ genes\\ A.-baylyi-ADP1\\ v2.xlsx] \
        [--genes-csv context/genes_dump.csv] \
        [--out context/genes_name_curated_update.csv]
"""

from __future__ import annotations

import sys
import argparse
import logging
from pathlib import Path

# Add workspace root to path so aisynbiopipeline can be imported.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pandas as pd

from aisynbiopipeline.workflows.gene_name_curation import build_gene_name_curated_update

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

DEFAULT_EXCEL = 'context/locus tags and genes A.-baylyi-ADP1 v2.xlsx'
DEFAULT_OUT = 'context/genes_name_curated_update.csv'


def configure_logging() -> logging.Logger:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    logger = logging.getLogger(__name__)
    logger.info('Starting build_gene_name_curated_csv')
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Build the Gene_name_curated update CSV.')
    parser.add_argument('--excel', default=DEFAULT_EXCEL, help='Curated gene-name Excel (strict-OOXML ok).')
    parser.add_argument('--genes-csv', default=None,
                        help='CSV dump of the Genes table. Omit to query the live LIMS DB.')
    parser.add_argument('--out', default=DEFAULT_OUT, help='Output CSV path.')
    parser.add_argument('--id-col', default='ID', help="Genes table locus-tag column (default 'ID').")
    parser.add_argument('--no-aliases', action='store_true', help='Omit the existing Aliases review column.')
    return parser.parse_args()


def load_genes_table(genes_csv: str | None, logger: logging.Logger) -> pd.DataFrame:
    if genes_csv:
        logger.info('Loading Genes table from CSV: %s', genes_csv)
        return pd.read_csv(genes_csv, dtype=str).fillna('')
    logger.info('Querying live LIMS Genes table')
    from aisynbiopipeline.limsapi.query import query_to_dataframe
    return query_to_dataframe('Genes').fillna('')


def main() -> None:
    args = parse_args()
    logger = configure_logging()

    genes_df = load_genes_table(args.genes_csv, logger)
    logger.info('Genes rows: %d', len(genes_df))

    update = build_gene_name_curated_update(
        genes_df, args.excel, id_col=args.id_col, include_aliases=not args.no_aliases,
    )

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    update.to_csv(out, index=False)

    n_named = int((update['Gene_name_curated'].str.strip() != '').sum())
    logger.info('Wrote %s (%d rows, %d with a curated name, %d blank)',
                out, len(update), n_named, len(update) - n_named)
    print(f'Wrote {out}: {len(update)} rows, {n_named} curated names, {len(update) - n_named} blank')


if __name__ == '__main__':
    main()
