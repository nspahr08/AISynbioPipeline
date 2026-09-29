#!/usr/bin/env python3
"""Map every sample's reads in a seqorder library against a reference FASTA,
in parallel via Celery workers.

Usage:
  map_reads.py <seqorder> <reference_fasta> [--platform Nanopore]
               [--output-dir DIR] [--wait-poll SECONDS] [--wait-timeout SECONDS]

Requires a running Celery worker for the `mapping` queue:
  python -m aisynbiopipeline.tasks.mapping_task <hostname-suffix>

Output goes into the seqorder/library folder structure, analogous to
breseq/<sample>/<run>/:

  <library_path>/mapped/<seqsample>/<reference_fasta_stem>/
      <seqsample>.sorted.bam(.bai)
      <seqsample>.sam
      <seqsample>_bowtie2.log

The bowtie2 index is built once, synchronously, before any mapping task is
dispatched (avoiding a build race across concurrent workers), and cached at
<library_path>/mapped/_bt2_index/<reference_fasta_stem>/ -- reused if already
present from a prior run against the same reference in this seqorder.

This script does no codon-calling, denoising, allele-matching, or DB access
at all -- see call_dgoA_haplotypes.py and match_dgoA_alleles.py for that,
which read the BAMs this script produces. Kept separate so the (fast-iterating)
calling/denoising/matching logic can be re-run without re-mapping (slow, and
now parallelized) every time.

Per-sample mapping stats (total/aligned-0/1/>1-times read counts and overall
alignment rate, parsed from each sample's bowtie2 log) are recorded into a
shared dgoA_pipeline_summary.json in <output-dir> (default:
ANALYSIS_HOME_ROOT/<seqorder>/dgoA_codon_screen -- same default
call_dgoA_haplotypes.py uses) via workflows/dgoA_summary_utils.py, so the
mapping-stage stats land in the same file as calling/denoising/matching stats
regardless of whether the three scripts are run separately or via the
dgoA_codon_screen.py wrapper.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from glob import glob
from pathlib import Path
from typing import List

# Add workspace root to path so aisynbiopipeline can be imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.workflows.seq_folder_utils import SeqOrder, Library
from aisynbiopipeline.workflows import mapping
from aisynbiopipeline.workflows import dgoA_summary_utils as dsu

# Import Celery task
from aisynbiopipeline.tasks.mapping_task import map_reads as mapping_task

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'
ANALYSIS_HOME_ROOT = Path('/storage/nspahr/lib_analysis')

DEFAULT_WAIT_POLL = 30  # seconds -- mapping jobs are fast, poll more often than breseq's 5 min
DEFAULT_WAIT_TIMEOUT = 60 * 60 * 4  # 4 hours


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
        description='Map all samples in a seqorder library against a reference FASTA, in parallel via Celery.'
    )
    parser.add_argument('seqorder', help='Sequencing order name')
    parser.add_argument('reference_fasta', help='Path to the bowtie2 reference FASTA')
    parser.add_argument('--platform', default='Nanopore', choices=['Nanopore', 'Illumina'])
    parser.add_argument(
        '--output-dir', default=None,
        help='Directory for the shared dgoA_pipeline_summary.json '
             '(default: ANALYSIS_HOME_ROOT/<seqorder>/dgoA_codon_screen)',
    )
    parser.add_argument('--wait-poll', type=int, default=DEFAULT_WAIT_POLL, help='Poll interval seconds')
    parser.add_argument('--wait-timeout', type=int, default=DEFAULT_WAIT_TIMEOUT, help='Overall timeout seconds')
    return parser.parse_args()


def ensure_index(reference_fasta: Path, index_dir: Path, logger) -> Path:
    """Build the bowtie2 index once, synchronously, if not already present.

    Must happen before any Celery task is dispatched: workflows.mapping.map_reads()
    itself only builds-if-missing, which is unsafe if several parallel workers hit
    a missing index at the same time (a build race).
    """
    prefix = str(index_dir / 'reference')
    if glob(prefix + '*'):
        logger.info('Reusing existing bowtie2 index in %s', index_dir)
    else:
        logger.info('Building bowtie2 index in %s from %s', index_dir, reference_fasta)
        mapping.index_reference(str(reference_fasta), index_dir=str(index_dir))
    return index_dir


def submit_mapping_tasks(manifest, library: Library, reference_fasta: Path, index_dir: Path, logger) -> List[dict]:
    tasks = []
    for _, row in manifest.iterrows():
        sample_name = row['sample_name']
        fastq = row['fastq_file']

        output_dir = library.path / 'mapped' / sample_name / reference_fasta.stem
        output_dir.mkdir(parents=True, exist_ok=True)

        logger.info('Submitting mapping for sample %s: reads=%s reference=%s -> folder=%s',
                    sample_name, fastq, reference_fasta, output_dir)
        async_res = mapping_task.apply_async(
            (str(fastq), str(reference_fasta), str(output_dir), sample_name, 'fastq', str(index_dir))
        )
        tasks.append({'sample': sample_name, 'task': async_res, 'output_dir': output_dir})
    return tasks


def wait_for_tasks(tasks, poll_interval: int, timeout: int, logger, phase_name: str) -> None:
    start = time.time()
    pending = tasks.copy()
    while pending:
        for t in pending[:]:
            res = t['task']
            state = res.state
            if state == 'SUCCESS':
                logger.info('%s task success for sample %s', phase_name, t['sample'])
                pending.remove(t)
            elif state in ('FAILURE', 'REVOKED'):
                logger.error('%s task failed for sample %s: state=%s', phase_name, t['sample'], state)
                raise RuntimeError(f'{phase_name} task failed for sample {t["sample"]}, state={state}')
            # else still pending or started
        if pending and (time.time() - start) > timeout:
            raise TimeoutError(f'Timeout while waiting for {phase_name} tasks after {timeout} seconds')
        if pending:
            logger.info('Waiting for %d %s tasks...', len(pending), phase_name)
            time.sleep(poll_interval)


def record_mapping_stats(tasks: List[dict], output_dir: Path, logger) -> None:
    """Parse each sample's bowtie2 log and record mapping stats into the
    shared dgoA_pipeline_summary.json in `output_dir`.

    Missing/unparseable logs are logged as a warning and skipped for that
    sample, rather than failing the whole run -- mapping already succeeded by
    the time this is called, and stats collection shouldn't be able to break it.
    """
    samples_stats = {}
    for t in tasks:
        sample_name = t['sample']
        log_file = t['output_dir'] / f'{sample_name}_bowtie2.log'
        counts = mapping.parse_bowtie2_counts(log_file)
        rate = mapping.parse_bowtie2_log(log_file)
        if counts is None or rate is None:
            logger.warning('Could not parse bowtie2 log for sample %s at %s; skipping mapping stats',
                            sample_name, log_file)
            continue
        bam_path = t['output_dir'] / f'{sample_name}.sorted.bam'
        samples_stats[sample_name] = {
            'mapping': {
                **counts,
                'overall_alignment_rate_pct': rate,
                'bam_path': str(bam_path),
            }
        }
    dsu.update_summary(output_dir, samples=samples_stats)
    logger.info('Recorded mapping stats for %d/%d sample(s) to %s',
                len(samples_stats), len(tasks), Path(output_dir) / dsu.SUMMARY_FILENAME)


def run(seqorder_name: str, reference_fasta: Path, platform: str = 'Nanopore',
        output_dir: Path = None, wait_poll: int = DEFAULT_WAIT_POLL, wait_timeout: int = DEFAULT_WAIT_TIMEOUT,
        logger=None) -> None:
    """Map every sample in `seqorder_name`'s `platform` library against `reference_fasta`.

    Split out from main() so pipeline/dgoA_codon_screen.py (the wrapper) can
    call this directly without going through argparse.
    """
    if logger is None:
        logger = logging.getLogger(__name__)

    reference_fasta = Path(reference_fasta)
    if not reference_fasta.exists():
        raise FileNotFoundError(f'Reference fasta not found: {reference_fasta}')

    output_dir = Path(output_dir) if output_dir else ANALYSIS_HOME_ROOT / seqorder_name / 'dgoA_codon_screen'
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info('Starting parallel read mapping for seqorder %s', seqorder_name)

    library = Library(SeqOrder(seqorder_name), platform)
    manifest = library.create_manifest('received')
    if manifest.empty:
        raise FileNotFoundError('No samples found in received folder')
    logger.info('Found %d samples in %s', len(manifest), library.path / 'received')

    library.create_subfolder('mapped')

    index_dir = library.path / 'mapped' / '_bt2_index' / reference_fasta.stem
    ensure_index(reference_fasta, index_dir, logger)

    tasks = submit_mapping_tasks(manifest, library, reference_fasta, index_dir, logger)
    if not tasks:
        raise RuntimeError('No mapping tasks were submitted')

    wait_for_tasks(tasks, wait_poll, wait_timeout, logger, 'mapping')

    dsu.update_summary(output_dir, run_info={
        'seqorder': seqorder_name, 'reference_fasta': str(reference_fasta), 'platform': platform,
    })
    record_mapping_stats(tasks, output_dir, logger)

    logger.info('All mapping jobs completed for seqorder %s', seqorder_name)


def main():
    args = parse_args()
    logger = configure_logging()
    run(args.seqorder, Path(args.reference_fasta), platform=args.platform,
        output_dir=args.output_dir, wait_poll=args.wait_poll, wait_timeout=args.wait_timeout, logger=logger)


if __name__ == '__main__':
    main()
