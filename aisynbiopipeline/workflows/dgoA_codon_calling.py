"""Per-read codon basecalling for dgoA transformation-library amplicon data.

Generalizes the per-locus codon extraction prototyped in
notebooks/BWBRYV_CodonBasecall_Testing.ipynb to call every native DgoA residue
(2-205) for any backbone allele, rather than a hardcoded per-experiment loci
list. Pure functions only -- no filesystem/DB access beyond the BAM path
passed in, so this module is testable without a database.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import pysam
from Bio.Seq import Seq

N_NATIVE_RESIDUES = 205  # DgoA is 205 native residues; codons 2..205 are interrogated


def translate_codon(codon: str) -> str:
    """Translate a 3-base codon to its amino acid; non-ACGT/incomplete -> 'X'."""
    if codon and len(codon) == 3 and set(codon) <= set('ACGT'):
        return str(Seq(codon).translate())
    return 'X'


def read_codon(read: pysam.AlignedSegment, ref_positions0: List[int]) -> Optional[str]:
    """Basecalls at the given 0-based reference positions for one read.

    Returns a string the same length as ref_positions0, with '-' at any
    position not covered by this read's alignment. Returns None if the read
    has no query sequence (e.g. unmapped with no stored sequence).
    """
    seq = read.query_sequence
    if seq is None:
        return None
    wanted = set(ref_positions0)
    r2q = {}
    for qpos, rpos in read.get_aligned_pairs(matches_only=False):
        if rpos in wanted and qpos is not None:
            r2q[rpos] = qpos
    return ''.join(seq[r2q[rp]].upper() if rp in r2q else '-' for rp in ref_positions0)


def native_codon_positions0(
    position_2_codon: int, n_native_residues: int = N_NATIVE_RESIDUES
) -> Dict[int, Tuple[int, int, int]]:
    """0-based reference positions of each native residue's codon (residues 2..n_native_residues).

    `position_2_codon` is the 1-based DNA offset (from dgoA_alleles) where native
    residue 2's codon begins in the mapping reference contig for this backbone --
    this generalizes the notebook's hardcoded LOCI list to every native position.
    """
    positions = {}
    for residue in range(2, n_native_residues + 1):
        start0 = position_2_codon - 1 + (residue - 2) * 3
        positions[residue] = (start0, start0 + 1, start0 + 2)
    return positions


def call_haplotype(
    read: pysam.AlignedSegment, codon_positions0: Dict[int, Tuple[int, int, int]]
) -> Dict[int, str]:
    """Per-residue codon calls for one read, in a single pass over aligned pairs.

    Returns {residue_number: 3-char codon string}, with '-' at uncovered bases.
    Residues entirely outside the read's aligned footprint still appear, as '---'.
    """
    seq = read.query_sequence
    if seq is None:
        return {residue: '---' for residue in codon_positions0}

    wanted_positions = set()
    for positions in codon_positions0.values():
        wanted_positions.update(positions)

    r2q = {}
    for qpos, rpos in read.get_aligned_pairs(matches_only=False):
        if rpos in wanted_positions and qpos is not None:
            r2q[rpos] = qpos

    calls = {}
    for residue, (p0, p1, p2) in codon_positions0.items():
        calls[residue] = ''.join(
            seq[r2q[p]].upper() if p in r2q else '-' for p in (p0, p1, p2)
        )
    return calls


def haplotype_to_string(
    calls: Dict[int, str], n_native_residues: int = N_NATIVE_RESIDUES
) -> Tuple[str, int]:
    """Concatenate residue 2..n_native_residues codon calls into one fixed-width string.

    Missing residues get '---'. Returns (haplotype_str, n_positions_called), where
    the latter counts fully-covered (no '-') codons -- used for the full-coverage
    filter (only reads/haplotypes with n_positions_called == n_native_residues - 1
    contribute to counts / allele-matching).
    """
    parts = []
    n_covered = 0
    for residue in range(2, n_native_residues + 1):
        codon = calls.get(residue, '---')
        parts.append(codon)
        if '-' not in codon:
            n_covered += 1
    return ''.join(parts), n_covered


def haplotype_to_dna_aa(haplotype_str: str) -> Tuple[str, str]:
    """Split a full-coverage haplotype string back into (DNAseq_native, AAseq_native)."""
    dna = haplotype_str.lower()
    codons = [haplotype_str[i:i + 3] for i in range(0, len(haplotype_str), 3)]
    aa = ''.join(translate_codon(c) for c in codons)
    return dna, aa


def call_reads_in_bam(
    bam_path: str, contig: str, codon_positions0: Dict[int, Tuple[int, int, int]]
) -> pd.DataFrame:
    """Per-read haplotype calls for all primary-aligned reads mapped to `contig`.

    Returns a DataFrame with columns: read_id, haplotype, n_positions_called.
    """
    n_native_residues = max(codon_positions0.keys())
    rows = []
    with pysam.AlignmentFile(str(bam_path), 'rb') as bam:
        for read in bam.fetch(contig):
            if read.is_unmapped or read.is_secondary or read.is_supplementary:
                continue
            calls = call_haplotype(read, codon_positions0)
            haplotype, n_covered = haplotype_to_string(calls, n_native_residues)
            rows.append({
                'read_id': read.query_name,
                'haplotype': haplotype,
                'n_positions_called': n_covered,
            })
    return pd.DataFrame(rows, columns=['read_id', 'haplotype', 'n_positions_called'])


def denoise_haplotypes(
    calls_df: pd.DataFrame, min_frequency: float, n_native_residues: int = N_NATIVE_RESIDUES
) -> pd.DataFrame:
    """Per-sample, per-nucleotide-position error correction.

    For each sample (grouped by the `Seqsample` column, which callers must
    attach to `calls_df` before calling this), and independently at each of
    the (n_native_residues-1)*3 nucleotide positions in the haplotype string:
    a base value whose FREQUENCY (count / total full-length reads in that
    sample) is below `min_frequency` is "low-frequency"; frequency >=
    `min_frequency` is "high-frequency" (consensus-eligible). A read with a
    low-frequency base at some position is corrected to that position's
    consensus IF exactly one distinct high-frequency value exists there; if
    zero or 2+ distinct high-frequency values exist (no unique consensus),
    the WHOLE read fails denoising, not just that position.

    `min_frequency` has no default -- it's a deliberate, required choice each
    run, not a guessed constant. There is no fixed `min_frequency` value that
    exactly reproduces a "singleton = noise" rule, since frequency is
    relative to each sample's own full-length read count, which varies; that
    is intentional (the same `min_frequency` is effectively stricter, in
    absolute read count, for a high-depth sample than a low-depth one).

    Only reads that already pass the full-coverage filter (n_positions_called
    == n_native_residues - 1) are eligible; partial-coverage reads keep their
    existing QC-only treatment, unchanged.

    Adds three columns to a copy of `calls_df`:
      - is_full_length: bool
      - denoised_haplotype: corrected string for reads that pass denoising
        (None for partial-coverage or failed reads)
      - denoise_status: 'partial_coverage' | 'unchanged' | 'corrected' | 'failed_no_consensus'

    Pure in-memory numpy/pandas -- no DB access. This is what shrinks the
    downstream allele-matching workload: many single-error reads collapse
    onto the same corrected sequence instead of each being a "distinct novel
    haplotype".
    """
    full_len_residues = n_native_residues - 1
    expected_len = full_len_residues * 3

    df = calls_df.copy()
    df['is_full_length'] = df['n_positions_called'] == full_len_residues
    df['denoised_haplotype'] = None
    df['denoise_status'] = 'partial_coverage'

    for _sample, group in df[df['is_full_length']].groupby('Seqsample'):
        idx = group.index
        haplotypes = group['haplotype'].tolist()
        char_matrix = np.array([list(h) for h in haplotypes])  # shape (n_reads, expected_len)
        n_reads = len(haplotypes)
        corrected = char_matrix.copy()
        failed_mask = np.zeros(n_reads, dtype=bool)

        for col in range(expected_len):
            column = char_matrix[:, col]
            values, counts = np.unique(column, return_counts=True)
            freqs = counts / n_reads
            low_freq_values = values[freqs < min_frequency]
            if len(low_freq_values) == 0:
                continue  # nothing to correct at this position
            high_freq_values = values[freqs >= min_frequency]
            low_freq_mask = np.isin(column, low_freq_values)
            if len(high_freq_values) == 1:
                corrected[low_freq_mask, col] = high_freq_values[0]
            else:
                # zero or 2+ distinct high-frequency values: no unique consensus,
                # any read with a low-frequency call here fails entirely
                failed_mask |= low_freq_mask

        denoised_strings = [''.join(row) for row in corrected]
        statuses = []
        for i, (orig, den) in enumerate(zip(haplotypes, denoised_strings)):
            if failed_mask[i]:
                statuses.append('failed_no_consensus')
                denoised_strings[i] = None
            elif den != orig:
                statuses.append('corrected')
            else:
                statuses.append('unchanged')

        df.loc[idx, 'denoised_haplotype'] = denoised_strings
        df.loc[idx, 'denoise_status'] = statuses

    return df
