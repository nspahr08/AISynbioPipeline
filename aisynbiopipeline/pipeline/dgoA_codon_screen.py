#!/usr/bin/env python3
"""Wrapper: map reads, call/denoise haplotypes, then match dgoA alleles, end to end.

Usage:
  dgoA_codon_screen.py <seqorder> <reference_fasta> <min_frequency> [--platform Nanopore]
                        [--output-dir DIR] [--wait-poll SECONDS] [--wait-timeout SECONDS]
                        [--no-write-calls-detail]

Runs, in sequence:
  1. pipeline/map_reads.py -- parallelized bowtie2 mapping via Celery, output
     into the seqorder/library's mapped/<seqsample>/<reference_fasta_stem>/ folders.
  2. pipeline/call_dgoA_haplotypes.py -- codon-calling + per-sample per-nucleotide
     denoising against the BAMs step 1 produced. No DB writes.
  3. pipeline/match_dgoA_alleles.py -- matches denoised haplotypes against
     dgoA_alleles, auto-inserting new ones (the only DB-writing stage).

Each stage merges its own per-sample stats (mapping rate, full-coverage/
denoise-status breakdown, newly-discovered alleles) into one shared
<output-dir>/dgoA_pipeline_summary.json (see workflows/dgoA_summary_utils.py)
-- the same file accumulates the same information whether this wrapper is
used or the three scripts are run separately.

This is the common end-to-end entry point. Each stage is also independently
runnable: if you're iterating on calling/denoising logic, run
call_dgoA_haplotypes.py directly against already-mapped BAMs (no re-mapping);
if you're iterating on allele-matching, run match_dgoA_alleles.py directly
against an already-computed dgoA_denoised_haplotype_counts.csv (no
re-calling, and no re-mapping) -- that's the whole reason these three stages
live in separate scripts.

Requires a running Celery worker for the `mapping` queue (see map_reads.py).
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.pipeline import map_reads
from aisynbiopipeline.pipeline import call_dgoA_haplotypes
from aisynbiopipeline.pipeline import match_dgoA_alleles

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'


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
        description='Map reads, call/denoise haplotypes, then match dgoA alleles for a seqorder, end to end.'
    )
    parser.add_argument('seqorder', help='Sequencing order name')
    parser.add_argument(
        'reference_fasta',
        help='Path to the bowtie2 backbone reference FASTA built via Mapping_references.ipynb '
             '(contigs named by Allele_number, e.g. dgoA52666/dgoA52586)',
    )
    parser.add_argument(
        'min_frequency', type=float,
        help='Denoising frequency threshold (0-1), passed through to call_dgoA_haplotypes.py -- '
             'see its help for exact meaning. Required, no default.',
    )
    parser.add_argument('--platform', default='Nanopore', choices=['Nanopore', 'Illumina'])
    parser.add_argument(
        '--output-dir', default=None,
        help='Output directory for the calling/matching stages '
             '(default: ANALYSIS_HOME_ROOT/<seqorder>/dgoA_codon_screen)',
    )
    parser.add_argument('--wait-poll', type=int, default=map_reads.DEFAULT_WAIT_POLL,
                         help='Mapping-stage poll interval seconds')
    parser.add_argument('--wait-timeout', type=int, default=map_reads.DEFAULT_WAIT_TIMEOUT,
                         help='Mapping-stage overall timeout seconds')
    parser.add_argument(
        '--no-write-calls-detail', action='store_true',
        help='Skip writing the full per-read dgoA_calls_detail.csv (written by default)',
    )
    return parser.parse_args()


def run(seqorder_name: str, reference_fasta: Path, min_frequency: float, platform: str = 'Nanopore',
        output_dir: Path = None, wait_poll: int = map_reads.DEFAULT_WAIT_POLL,
        wait_timeout: int = map_reads.DEFAULT_WAIT_TIMEOUT, write_calls_detail: bool = True,
        logger=None) -> Path:
    """Run mapping, then calling/denoising, then allele-matching, in sequence.
    Returns the final dgoA_lib_variants.csv path.

    map_reads.run() already blocks (via wait_for_tasks) until every sample's
    mapping is complete, and call_dgoA_haplotypes.run() runs fully in-process
    before returning, so calling each stage in sequence is correctly
    synchronized -- no extra coordination needed here.
    """
    if logger is None:
        logger = logging.getLogger(__name__)

    reference_fasta = Path(reference_fasta)

    map_reads.run(seqorder_name, reference_fasta, platform=platform, output_dir=output_dir,
                   wait_poll=wait_poll, wait_timeout=wait_timeout, logger=logger)

    denoised_counts_csv = call_dgoA_haplotypes.run(
        seqorder_name, reference_fasta, min_frequency, platform=platform,
        output_dir=output_dir, write_calls_detail=write_calls_detail, logger=logger,
    )

    return match_dgoA_alleles.run(denoised_counts_csv, output_dir=output_dir, logger=logger)


def main():
    args = parse_args()
    logger = configure_logging()
    run(args.seqorder, Path(args.reference_fasta), args.min_frequency, platform=args.platform,
        output_dir=args.output_dir, wait_poll=args.wait_poll,
        wait_timeout=args.wait_timeout, write_calls_detail=not args.no_write_calls_detail,
        logger=logger)


if __name__ == '__main__':
    main()
