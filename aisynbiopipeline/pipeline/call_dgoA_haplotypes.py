#!/usr/bin/env python3
"""Call and denoise dgoA codon haplotypes from already-mapped amplicon reads.

Usage:
  call_dgoA_haplotypes.py <seqorder> <reference_fasta> <min_frequency>
                           [--platform Nanopore] [--output-dir DIR] [--no-write-calls-detail]

Requires that map_reads.py has already been run for this seqorder against
this same reference_fasta -- this script reads the BAMs it produced from
<library_path>/mapped/<seqsample>/<reference_fasta_stem>/, it does not map
anything itself.

Does NO writes to dgoA_alleles (or any DB table) -- see match_dgoA_alleles.py
for that. Kept separate so this (fast, DB-free, easily-iterated) calling and
denoising logic can be developed/re-run without touching the DB, and without
re-running mapping.

Generalizes notebooks/BWBRYV_CodonBasecall_Testing.ipynb's per-experiment
hardcoded codon-loci list: for reads mapped to each backbone contig (named to
match dgoA_alleles.Allele_number, e.g. dgoA52666/dgoA52586), calls codons at
every native DgoA position (2-205).

Denoising (workflows/dgoA_codon_calling.py::denoise_haplotypes()): full-length
reads with a basecall below `min_frequency` (within-sample, per-position) are
corrected to that position's consensus when exactly one basecall at that
position has frequency >= min_frequency; reads with an unresolvable position
(no unique consensus) fail denoising and are excluded. This replaces
discarding low-count haplotypes outright (which would discard almost every
read, since nearly all of them carry a Nanopore sequencing error somewhere)
with error correction, so genuinely-rare-but-real biology isn't conflated
with noise the way a raw count/discard threshold would. `min_frequency` is
required, with no default -- a deliberate choice each run.

Each sample's Transformation_library is looked up from the LIMS db, not
supplied once for the whole run -- a single seqorder can contain samples
transformed with different libraries. The lookup is two hops: the
fastq-derived sample_name matches Seq_samples.Sequencing_sample exactly (no
renaming), which points at Seq_samples.Sample_Name == Samples.Name, whose
Transforming_DNA column holds the actual transformation-library value.

Output:
- <output-dir>/dgoA_calls_detail.csv: every read, with original + denoised
  haplotype and denoise_status (partial_coverage/unchanged/corrected/
  failed_no_consensus) -- full QC detail. Written by default; skip with
  --no-write-calls-detail.
- <output-dir>/dgoA_denoised_haplotype_counts.csv: per-sample counts of
  denoised haplotypes (unchanged/corrected reads only), columns Seqsample,
  Seqorder, Transformation_library, DNAseq, AAseq, Count -- NO dgoA_reference
  yet, that's match_dgoA_alleles.py's job.
- <output-dir>/dgoA_pipeline_summary.json: per-sample full-coverage and
  denoise-status (unchanged/corrected/failed_no_consensus/partial_coverage)
  counts are merged into this shared summary file (see
  workflows/dgoA_summary_utils.py) alongside map_reads.py's mapping stats and
  match_dgoA_alleles.py's allele-matching stats.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd
import pysam

# Add workspace root to path so aisynbiopipeline can be imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.workflows.seq_folder_utils import SeqOrder, Library
from aisynbiopipeline.workflows import dgoA_codon_calling as dcc
from aisynbiopipeline.workflows import dgoA_allele_matching as dam
from aisynbiopipeline.workflows import dgoA_summary_utils as dsu
from aisynbiopipeline.limsapi.config import load_config
from aisynbiopipeline.limsapi.query import query_to_dataframe

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'
ANALYSIS_HOME_ROOT = Path('/storage/nspahr/lib_analysis')

PASSING_STATUSES = ('unchanged', 'corrected')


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
        description='Call and denoise dgoA codon haplotypes from already-mapped amplicon reads.'
    )
    parser.add_argument('seqorder', help='Sequencing order name')
    parser.add_argument(
        'reference_fasta',
        help='Path to the bowtie2 backbone reference FASTA used by map_reads.py for this seqorder '
             '(contigs named by Allele_number, e.g. dgoA52666/dgoA52586)',
    )
    parser.add_argument(
        'min_frequency', type=float,
        help='Denoising frequency threshold (0-1): per-sample, per-nucleotide-position basecalls '
             'with frequency below this are corrected to the consensus if exactly one basecall at '
             'that position has frequency >= this value, otherwise the read fails denoising. '
             'Required, no default -- a deliberate choice each run.',
    )
    parser.add_argument('--platform', default='Nanopore', choices=['Nanopore', 'Illumina'])
    parser.add_argument(
        '--output-dir', default=None,
        help='Output directory (default: ANALYSIS_HOME_ROOT/<seqorder>/dgoA_codon_screen)',
    )
    parser.add_argument(
        '--no-write-calls-detail', action='store_true',
        help='Skip writing the full per-read dgoA_calls_detail.csv (written by default)',
    )
    return parser.parse_args()


def resolve_transformation_libraries(
    manifest: pd.DataFrame, seqorder_name: str, config=None
) -> dict:
    """Look up each sample's Transformation_library value from the LIMS db.

    A seqorder can contain samples transformed with different libraries, so
    this must be resolved per sample rather than supplied once for the whole
    run. Two-hop join, per entities.py's documented (and DB-verified) key
    provenance: fastq-derived sample_name == Seq_samples.Sequencing_sample
    (no renaming needed) -> Seq_samples.Sample_Name == Samples.Name ->
    Samples.Transforming_DNA.

    Returns {sample_name: Transforming_DNA value}. Raises if any sample in
    the manifest can't be resolved at either hop, rather than silently
    writing a null Transformation_library into dgoA_lib_variants.
    """
    seq_samples = query_to_dataframe(
        'Seq_samples', filters={'Seqorder': seqorder_name}, config=config
    )
    if seq_samples.empty:
        raise RuntimeError(f'No Seq_samples rows found for Seqorder={seqorder_name!r}')
    seq_samples = seq_samples[['Sequencing_sample', 'Sample_Name']]

    merged = manifest.merge(
        seq_samples, left_on='sample_name', right_on='Sequencing_sample', how='left'
    )
    unresolved = merged.loc[merged['Sample_Name'].isna(), 'sample_name'].tolist()
    if unresolved:
        raise RuntimeError(
            f'Could not resolve Seq_samples.Sample_Name for sample(s) {unresolved} '
            f'(no matching Sequencing_sample in Seq_samples for Seqorder={seqorder_name!r})'
        )

    samples_meta = query_to_dataframe('Samples', config=config)[['Name', 'Transforming_DNA']]
    merged = merged.merge(samples_meta, left_on='Sample_Name', right_on='Name', how='left')
    unresolved_tf = merged.loc[merged['Transforming_DNA'].isna(), 'sample_name'].tolist()
    if unresolved_tf:
        raise RuntimeError(f'Could not resolve Samples.Transforming_DNA for sample(s) {unresolved_tf}')

    return dict(zip(merged['sample_name'], merged['Transforming_DNA']))


def record_calling_stats(calls_df: pd.DataFrame, output_dir: Path, logger) -> None:
    """Per-sample full-coverage and denoise-status breakdown, merged into the
    shared dgoA_pipeline_summary.json alongside mapping and matching stats.

    `calls_df` already has is_full_length/denoise_status columns from
    denoise_haplotypes() and a Seqsample column attached per-read.
    """
    samples_stats = {}
    for sample_name, group in calls_df.groupby('Seqsample'):
        n_total = len(group)
        n_full_length = int(group['is_full_length'].sum())
        status_counts = {k: int(v) for k, v in group['denoise_status'].value_counts().items()}
        n_passing = int(group['denoise_status'].isin(PASSING_STATUSES).sum())
        samples_stats[sample_name] = {
            'calling': {
                'n_reads_called': n_total,
                'n_full_length': n_full_length,
                'pct_full_length': round(100 * n_full_length / n_total, 2) if n_total else 0.0,
                'denoise_status_counts': status_counts,
                'n_passing_denoise': n_passing,
                'pct_passing_of_full_length': (
                    round(100 * n_passing / n_full_length, 2) if n_full_length else 0.0
                ),
            }
        }
    dsu.update_summary(output_dir, samples=samples_stats)
    logger.info('Recorded calling/denoise stats for %d sample(s) to %s',
                len(samples_stats), Path(output_dir) / dsu.SUMMARY_FILENAME)


def find_mapped_bam(library: Library, sample_name: str, reference_fasta: Path) -> Path:
    bam_path = library.path / 'mapped' / sample_name / reference_fasta.stem / f'{sample_name}.sorted.bam'
    if not bam_path.exists():
        raise FileNotFoundError(
            f'No mapped BAM found for sample {sample_name!r} at {bam_path}. '
            f'Run map_reads.py for this seqorder against {reference_fasta} first.'
        )
    return bam_path


def run(seqorder_name: str, reference_fasta: Path, min_frequency: float, platform: str = 'Nanopore',
        output_dir: Path = None, write_calls_detail: bool = True, logger=None) -> Path:
    """Call and denoise dgoA codon haplotypes for `seqorder_name` against reads
    already mapped (by map_reads.py) to `reference_fasta`.

    `min_frequency` is required (no default) -- see dgoA_codon_calling.denoise_haplotypes()
    for its exact meaning.

    Split out from main() so pipeline/dgoA_codon_screen.py (the wrapper) can
    call this directly without going through argparse. Returns the path to
    the written dgoA_denoised_haplotype_counts.csv.
    """
    if logger is None:
        logger = logging.getLogger(__name__)

    reference_fasta = Path(reference_fasta)
    if not reference_fasta.exists():
        raise FileNotFoundError(f'Reference fasta not found: {reference_fasta}')

    logger.info('Starting dgoA haplotype calling for seqorder %s', seqorder_name)

    library = Library(SeqOrder(seqorder_name), platform)
    manifest = library.create_manifest('received')
    if manifest.empty:
        raise FileNotFoundError('No samples found in received folder')
    logger.info('Found %d samples in %s', len(manifest), library.path / 'received')

    config = load_config()
    sample_to_library = resolve_transformation_libraries(manifest, seqorder_name, config=config)
    logger.info('Resolved Transformation_library for %d samples: %s',
                len(sample_to_library), sorted(set(sample_to_library.values())))

    backbones = dam.get_backbone_alleles(config=config)
    if not backbones:
        raise RuntimeError('No is_backbone=1 rows found in dgoA_alleles')
    logger.info('Backbone alleles: %s', backbones)

    with pysam.FastaFile(str(reference_fasta)) as fa:
        ref_contigs = set(fa.references)
    missing = set(backbones) - ref_contigs
    if missing:
        raise ValueError(
            f'Reference fasta {reference_fasta} is missing contig(s) for backbone allele(s) '
            f'{sorted(missing)} (found contigs: {sorted(ref_contigs)})'
        )

    output_dir = Path(output_dir) if output_dir else ANALYSIS_HOME_ROOT / seqorder_name / 'dgoA_codon_screen'
    output_dir.mkdir(parents=True, exist_ok=True)

    # backbones (above) gives CDS-relative position_2_codon, not usable as a BAM/reference
    # coordinate directly -- the mapping reference embeds each backbone's CDS inside a much
    # larger amplicon fragment (primers sit far outside the gene), so resolve the actual
    # reference-contig-relative position by locating each backbone's DNAseq in the fasta.
    reference_relative_positions = dam.resolve_backbone_codon_positions(reference_fasta, config=config)
    logger.info('Backbone codon positions resolved against %s: %s', reference_fasta, reference_relative_positions)

    codon_positions_by_contig = {
        contig: dcc.native_codon_positions0(position_2_codon)
        for contig, position_2_codon in reference_relative_positions.items()
    }

    all_calls = []
    for _, row in manifest.iterrows():
        sample_name = row['sample_name']
        bam_path = find_mapped_bam(library, sample_name, reference_fasta)
        logger.info('Calling codons for sample %s from %s', sample_name, bam_path)
        with pysam.AlignmentFile(str(bam_path), 'rb') as bam:
            bam_contigs = set(bam.references)
        for contig, codon_positions0 in codon_positions_by_contig.items():
            if contig not in bam_contigs:
                continue
            df = dcc.call_reads_in_bam(bam_path, contig, codon_positions0)
            if df.empty:
                continue
            df['Seqsample'] = sample_name
            df['Seqorder'] = seqorder_name
            all_calls.append(df)

    if not all_calls:
        raise RuntimeError('No reads mapped to any backbone contig across all samples')
    calls_df = pd.concat(all_calls, ignore_index=True)

    calls_df = dcc.denoise_haplotypes(calls_df, min_frequency=min_frequency)
    status_counts = calls_df['denoise_status'].value_counts()
    n_total = len(calls_df)
    logger.info(
        'Denoising breakdown for %d reads: %s',
        n_total, {k: int(v) for k, v in status_counts.items()},
    )

    dsu.update_summary(output_dir, run_info={
        'seqorder': seqorder_name, 'reference_fasta': str(reference_fasta), 'platform': platform,
        'min_frequency': min_frequency,
    })
    record_calling_stats(calls_df, output_dir, logger)

    if write_calls_detail:
        calls_detail_csv = output_dir / 'dgoA_calls_detail.csv'
        calls_df.to_csv(calls_detail_csv, index=False)
        logger.info('Wrote %d per-read call records to %s', len(calls_df), calls_detail_csv)

    passing_df = calls_df[calls_df['denoise_status'].isin(PASSING_STATUSES)].copy()
    if passing_df.empty:
        raise RuntimeError('No reads passed denoising (unchanged/corrected); nothing to report')

    counts_df = (
        passing_df.groupby(['Seqsample', 'Seqorder', 'denoised_haplotype'])
        .size()
        .reset_index(name='Count')
    )
    counts_df['Transformation_library'] = counts_df['Seqsample'].map(sample_to_library)
    dna_aa = counts_df['denoised_haplotype'].apply(dcc.haplotype_to_dna_aa)
    counts_df['DNAseq'] = dna_aa.apply(lambda t: t[0])
    counts_df['AAseq'] = dna_aa.apply(lambda t: t[1])

    out_cols = ['Seqsample', 'Seqorder', 'Transformation_library', 'DNAseq', 'AAseq', 'Count']
    out_csv = output_dir / 'dgoA_denoised_haplotype_counts.csv'
    counts_df[out_cols].to_csv(out_csv, index=False)
    logger.info('Wrote %d denoised haplotype-count rows to %s', len(counts_df), out_csv)

    logger.info('dgoA haplotype calling completed for seqorder %s', seqorder_name)
    return out_csv


def main():
    args = parse_args()
    logger = configure_logging()
    run(args.seqorder, Path(args.reference_fasta), args.min_frequency, platform=args.platform,
        output_dir=args.output_dir, write_calls_detail=not args.no_write_calls_detail,
        logger=logger)


if __name__ == '__main__':
    main()
