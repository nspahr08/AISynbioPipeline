#!/usr/bin/env python3
"""Match denoised dgoA haplotypes against dgoA_alleles, inserting new alleles.

Usage:
  match_dgoA_alleles.py <denoised_haplotype_counts_csv> [--output-dir DIR]

Takes call_dgoA_haplotypes.py's dgoA_denoised_haplotype_counts.csv as input
(columns: Seqsample, Seqorder, Transformation_library, DNAseq, AAseq, Count).
This is the ONLY script that writes to dgoA_alleles -- kept separate from
haplotype calling/denoising so DB writes (the expensive, lock-serialized part)
don't force re-running mapping or calling every time, and so denoising logic
can be iterated on without touching the DB at all.

Newly-observed native-residue haplotypes are automatically inserted into
dgoA_alleles (see workflows/dgoA_allele_matching.py::find_or_create_alleles_batch()),
one batched db_lock acquisition + one commit for the whole input, not one per
distinct haplotype (that per-haplotype pattern was the original performance
bottleneck this script's split was designed to fix).

Output:
- <output-dir>/dgoA_lib_variants.csv: the input rows with dgoA_reference now
  populated, columns matching the dgoA_lib_variants schema (Seqsample,
  Seqorder, Transformation_library, DNAseq, AAseq, dgoA_reference, Count) --
  feeds db_update_dgoA_lib_variants.py.
- <output-dir>/dgoA_new_alleles.csv: audit trail of this run's novel inserts.
- <output-dir>/dgoA_pipeline_summary.json: per-sample distinct-haplotype and
  newly-discovered-allele counts are merged into this shared summary file
  (see workflows/dgoA_summary_utils.py) alongside map_reads.py's mapping
  stats and call_dgoA_haplotypes.py's calling/denoise stats.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd

# Add workspace root to path so aisynbiopipeline can be imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.workflows import dgoA_allele_matching as dam
from aisynbiopipeline.workflows import dgoA_summary_utils as dsu
from aisynbiopipeline.limsapi.config import load_config
from aisynbiopipeline.limsapi.database import DatabaseManager

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

REQUIRED_INPUT_COLUMNS = ['Seqsample', 'Seqorder', 'Transformation_library', 'DNAseq', 'AAseq', 'Count']

# dgoA52666 is the manuscript's unmutated native E. coli DgoA sequence (alias
# "dgoA Ec", AA_changes == "No change") -- AA_changes for every discovered
# haplotype is diffed against THIS canonical native, never against whichever
# backbone (dgoA52666 or dgoA52586) a given read happened to map to, so that
# AA_changes always means "relative to wild-type", matching the manuscript's
# own convention (footnote a: "relative to E. coli DgoA").
NATIVE_REFERENCE_ALLELE_NUMBER = 'dgoA52666'


def configure_logging():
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
        description='Match denoised dgoA haplotype counts against dgoA_alleles, inserting new alleles.'
    )
    parser.add_argument(
        'denoised_haplotype_counts_csv',
        help='Path to call_dgoA_haplotypes.py\'s dgoA_denoised_haplotype_counts.csv',
    )
    parser.add_argument(
        '--output-dir', default=None,
        help='Output directory (default: same directory as the input CSV)',
    )
    return parser.parse_args()


def get_native_reference_aa(db_manager: DatabaseManager) -> str:
    row = db_manager.get_connection().execute(
        'SELECT "AAseq_native" FROM "dgoA_alleles" WHERE "Allele_number" = ? AND "deleted" = 0',
        (NATIVE_REFERENCE_ALLELE_NUMBER,),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f'Native reference allele {NATIVE_REFERENCE_ALLELE_NUMBER} not found in dgoA_alleles'
        )
    return row[0]


def record_matching_stats(counts_df: pd.DataFrame, new_indices, output_dir: Path, logger) -> None:
    """Per-sample distinct-haplotype and newly-discovered-allele counts, merged
    into the shared dgoA_pipeline_summary.json alongside mapping and calling stats.

    `counts_df` already has dgoA_reference populated; `new_indices` is the set
    of Allele_DNA_index values inserted (not just matched) during this run.
    """
    new_indices = set(new_indices)
    samples_stats = {}
    for sample_name, group in counts_df.groupby('Seqsample'):
        new_mask = group['dgoA_reference'].isin(new_indices)
        samples_stats[sample_name] = {
            'matching': {
                'n_distinct_haplotypes': int(group['dgoA_reference'].nunique()),
                'n_reads_matched': int(group['Count'].sum()),
                'n_new_alleles': int(group.loc[new_mask, 'dgoA_reference'].nunique()),
                'new_allele_indices': sorted(int(i) for i in group.loc[new_mask, 'dgoA_reference'].unique()),
                'n_reads_in_new_alleles': int(group.loc[new_mask, 'Count'].sum()),
            }
        }
    dsu.update_summary(
        output_dir, run_info={'total_new_alleles_this_run': len(new_indices)}, samples=samples_stats,
    )
    logger.info('Recorded allele-matching stats for %d sample(s) to %s',
                len(samples_stats), Path(output_dir) / dsu.SUMMARY_FILENAME)


def run(denoised_haplotype_counts_csv: Path, output_dir: Path = None, logger=None) -> Path:
    """Match `denoised_haplotype_counts_csv`'s rows against dgoA_alleles,
    inserting new alleles as needed, and write the final dgoA_lib_variants CSV.

    Split out from main() so pipeline/dgoA_codon_screen.py (the wrapper) can
    call this directly without going through argparse. Returns the path to
    the written dgoA_lib_variants.csv.
    """
    if logger is None:
        logger = logging.getLogger(__name__)

    denoised_haplotype_counts_csv = Path(denoised_haplotype_counts_csv)
    if not denoised_haplotype_counts_csv.exists():
        raise FileNotFoundError(f'Input CSV not found: {denoised_haplotype_counts_csv}')

    logger.info('Starting dgoA allele matching from %s', denoised_haplotype_counts_csv)

    counts_df = pd.read_csv(denoised_haplotype_counts_csv)
    missing_cols = [c for c in REQUIRED_INPUT_COLUMNS if c not in counts_df.columns]
    if missing_cols:
        raise ValueError(f'Input CSV missing required columns: {missing_cols}')
    if counts_df.empty:
        raise RuntimeError('Input CSV has no rows; nothing to match')

    output_dir = Path(output_dir) if output_dir else denoised_haplotype_counts_csv.parent
    output_dir.mkdir(parents=True, exist_ok=True)

    config = load_config()

    # Dedupe distinct (DNAseq, AAseq) pairs across the whole input BEFORE touching the DB,
    # so one run never creates duplicate candidate rows for the same new sequence, and the
    # batched DB call only has to consider each distinct sequence once.
    distinct_observations = list(
        counts_df[['DNAseq', 'AAseq']].drop_duplicates().itertuples(index=False, name=None)
    )
    logger.info('%d distinct haplotype(s) to match against dgoA_alleles', len(distinct_observations))

    db_manager = DatabaseManager(config)
    db_manager.connect()
    try:
        (initial_max_dna_index,) = db_manager.get_connection().execute(
            'SELECT MAX("Allele_DNA_index") FROM "dgoA_alleles"'
        ).fetchone()
        initial_max_dna_index = initial_max_dna_index or 0

        reference_aa_native = get_native_reference_aa(db_manager)

        dna_to_ref_idx = dam.find_or_create_alleles_batch(
            distinct_observations, db_manager, reference_aa_native=reference_aa_native, config=config,
        )

        new_indices = sorted(i for i in set(dna_to_ref_idx.values()) if i > initial_max_dna_index)
        new_alleles = []
        for idx in new_indices:
            r = db_manager.get_connection().execute(
                'SELECT "DNAseq_native", "AAseq_native", "AA_changes" FROM "dgoA_alleles" '
                'WHERE "Allele_DNA_index" = ?', (idx,),
            ).fetchone()
            new_alleles.append({
                'Allele_DNA_index': idx, 'DNAseq': r[0], 'AAseq': r[1], 'AA_changes': r[2],
            })
    finally:
        db_manager.disconnect()

    logger.info('%d distinct haplotype(s) matched, %d newly inserted into dgoA_alleles',
                len(dna_to_ref_idx), len(new_indices))

    counts_df['dgoA_reference'] = counts_df['DNAseq'].str.lower().map(dna_to_ref_idx)
    unresolved = counts_df['dgoA_reference'].isna()
    if unresolved.any():
        raise RuntimeError(
            f'{unresolved.sum()} row(s) could not be resolved to a dgoA_reference -- '
            f'this should be impossible given find_or_create_alleles_batch() covers every '
            f'distinct input sequence, so something is wrong'
        )
    counts_df['dgoA_reference'] = counts_df['dgoA_reference'].astype(int)

    record_matching_stats(counts_df, new_indices, output_dir, logger)

    out_cols = ['Seqsample', 'Seqorder', 'Transformation_library', 'DNAseq', 'AAseq', 'dgoA_reference', 'Count']
    out_csv = output_dir / 'dgoA_lib_variants.csv'
    counts_df[out_cols].to_csv(out_csv, index=False)
    logger.info('Wrote %d dgoA_lib_variants row(s) to %s', len(counts_df), out_csv)

    if new_alleles:
        new_alleles_csv = output_dir / 'dgoA_new_alleles.csv'
        pd.DataFrame(new_alleles).to_csv(new_alleles_csv, index=False)
        logger.info('Wrote %d newly-discovered allele(s) to %s', len(new_alleles), new_alleles_csv)

    logger.info('dgoA allele matching completed')
    return out_csv


def main():
    args = parse_args()
    logger = configure_logging()
    run(Path(args.denoised_haplotype_counts_csv), output_dir=args.output_dir, logger=logger)


if __name__ == '__main__':
    main()
