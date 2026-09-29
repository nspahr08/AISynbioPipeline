"""Matching observed dgoA haplotypes against the dgoA_alleles reference table,
and auto-inserting newly-discovered alleles.

Unlike dgoA_codon_calling.py, this module is DB-aware: it queries and writes
the dgoA_alleles table. The check-then-insert in find_or_create_allele() is
the first place in this codebase that needs true concurrency-safe
check-then-insert (SQLite's default locking/journal mode does not serialize
this by itself), so it's wrapped in the shared db_lock -- following the same
raw-SQL-via-DatabaseManager.get_connection() style as
pipeline/db_update_dgoA_alleles_initial.py, rather than query_table()/
upsert_rows() (query_table opens its own short-lived connection, unsuitable
for an atomic check-then-insert; upsert_rows dedupes by whole-row hash, not a
semantic key, and can't assign an autoincrement PK).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import pysam
from Bio.Seq import Seq

from aisynbiopipeline.limsapi.database import DatabaseManager
from aisynbiopipeline.limsapi.locking import db_lock
from aisynbiopipeline.limsapi.query import query_table

TABLE_NAME = 'dgoA_alleles'


def get_backbone_alleles(config: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """Return {Allele_number: position_2_codon} for the mapping-backbone alleles.

    WARNING: `position_2_codon` here is relative to the isolated manuscript CDS
    (dgoA_alleles.DNAseq), NOT to any particular mapping reference fasta -- the
    bowtie2 reference (built by Mapping_references.ipynb) embeds that same CDS
    inside a much larger amplicon fragment, so this value is NOT a valid BAM/
    reference coordinate by itself. Use resolve_backbone_codon_positions()
    instead when you need a position relative to a specific reference fasta's
    contig coordinates (i.e. for anything that reads BAM alignments).

    A plain read -- no locking needed, backbone rows are static (set once by
    pipeline/db_update_dgoA_alleles_initial.py, never touched by the
    auto-insert path in this module, which only ever inserts is_backbone=0 rows).
    """
    rows = query_table(
        TABLE_NAME,
        filters={'is_backbone': 1},
        columns=['Allele_number', 'position_2_codon'],
        config=config,
    )
    return {row['Allele_number']: row['position_2_codon'] for row in rows}


def resolve_backbone_codon_positions(
    reference_fasta, config: Optional[Dict[str, Any]] = None
) -> Dict[str, int]:
    """Return {Allele_number: position_2_codon}, adjusted to be relative to
    `reference_fasta`'s contig coordinates -- NOT the isolated manuscript CDS
    stored in dgoA_alleles.DNAseq.

    The bowtie2 mapping reference (built by Mapping_references.ipynb) embeds
    each backbone's CDS inside a much larger amplicon fragment (primers sit
    far outside the gene), so the DB's CDS-relative position_2_codon must be
    shifted by the CDS's actual start offset within this specific reference
    before it can be used as a BAM/reference coordinate (e.g. by
    dgoA_codon_calling.native_codon_positions0()). This is done by locating
    each backbone's known full-length DNAseq within its reference contig.
    """
    rows = query_table(
        TABLE_NAME,
        filters={'is_backbone': 1},
        columns=['Allele_number', 'position_2_codon', 'DNAseq'],
        config=config,
    )
    resolved = {}
    with pysam.FastaFile(str(reference_fasta)) as fa:
        for row in rows:
            contig = row['Allele_number']
            if contig not in fa.references:
                raise ValueError(f'Backbone contig {contig!r} not found in {reference_fasta}')
            ref_seq = fa.fetch(contig).upper()
            cds = row['DNAseq'].upper()
            idx = ref_seq.find(cds)
            if idx == -1:
                # Fall back to reverse complement, mirroring reference_utils.get_region_from_sequence()'s
                # precedent, in case a future reference-building approach doesn't preserve orientation.
                idx = ref_seq.find(str(Seq(cds).reverse_complement()))
            if idx == -1:
                raise ValueError(
                    f"Backbone allele {contig}'s DNAseq not found in reference contig {contig} "
                    f'of {reference_fasta} (forward or reverse complement) -- '
                    f'is this the right reference fasta for this allele?'
                )
            cds_start_1based = idx + 1
            resolved[contig] = cds_start_1based + (row['position_2_codon'] - 1)
    return resolved


def compute_aa_changes(aa_native: str, reference_aa_native: str) -> str:
    """Diff two equal-length native AA strings (residues 2..205), positions
    reported using native residue numbering (starts at 2), e.g. "F33I, D58N".
    Returns "No change" if identical.

    Raises ValueError if the two strings differ in length -- they must both be
    204-residue native slices for the diff to be meaningful.
    """
    if len(aa_native) != len(reference_aa_native):
        raise ValueError(
            f"aa_native (len {len(aa_native)}) and reference_aa_native "
            f"(len {len(reference_aa_native)}) must be the same length"
        )
    changes = [
        f"{ref}{i + 2}{obs}"
        for i, (ref, obs) in enumerate(zip(reference_aa_native, aa_native))
        if ref != obs
    ]
    return ", ".join(changes) if changes else "No change"


def find_or_create_allele(
    dna_native: str,
    aa_native: str,
    db_manager: DatabaseManager,
    reference_aa_native: str,
    config: Optional[Dict[str, Any]] = None,
    lock_timeout: float = 60,
) -> int:
    """Return the Allele_DNA_index for the given native-residue DNA sequence,
    inserting a new dgoA_alleles row if no exact match exists.

    New rows get a fresh Allele_DNA_index (via SQLite autoincrement) and either
    reuse an existing Allele_AA_index (if aa_native already matches a known
    protein) or get a fresh one -- per the dedup rule established for the
    manuscript-derived rows. Allele_number/Allele_alias/DNAseq/AAseq/n_codons/
    position_2_codon/codon_optimized stay NULL: a pipeline-discovered row can
    never know anything outside the native span it actually observed.

    dna_native/aa_native are normalized to the same case as dgoA_alleles
    (lowercase DNA, uppercase AA, per the Part (b) extraction convention)
    before comparison/storage, so exact-match lookups can't silently miss
    due to a caller passing mixed case.
    """
    dna_native = dna_native.lower()
    aa_native = aa_native.upper()
    reference_aa_native = reference_aa_native.upper()

    with db_lock(config, blocking=True, timeout=lock_timeout):
        conn = db_manager.get_connection()

        existing = conn.execute(
            f'SELECT "Allele_DNA_index" FROM "{TABLE_NAME}" '
            f'WHERE "DNAseq_native" = ? AND "deleted" = 0',
            (dna_native,),
        ).fetchone()
        if existing:
            return existing[0]

        aa_match = conn.execute(
            f'SELECT "Allele_AA_index" FROM "{TABLE_NAME}" '
            f'WHERE "AAseq_native" = ? AND "deleted" = 0 LIMIT 1',
            (aa_native,),
        ).fetchone()
        if aa_match:
            aa_index = aa_match[0]
        else:
            (max_aa,) = conn.execute(
                f'SELECT MAX("Allele_AA_index") FROM "{TABLE_NAME}"'
            ).fetchone()
            aa_index = (max_aa or 0) + 1

        aa_changes = compute_aa_changes(aa_native, reference_aa_native)

        cursor = conn.execute(
            f'INSERT INTO "{TABLE_NAME}" '
            f'("Allele_AA_index", "DNAseq_native", "AAseq_native", "AA_changes", "is_backbone") '
            f'VALUES (?, ?, ?, ?, 0)',
            (aa_index, dna_native, aa_native, aa_changes),
        )
        conn.commit()
        return cursor.lastrowid


def find_or_create_alleles_batch(
    observations: List[Tuple[str, str]],
    db_manager: DatabaseManager,
    reference_aa_native: str,
    config: Optional[Dict[str, Any]] = None,
    lock_timeout: float = 60,
) -> Dict[str, int]:
    """Batched version of find_or_create_allele() for many (dna_native, aa_native)
    pairs at once. Returns {dna_native: Allele_DNA_index}.

    Replaces calling find_or_create_allele() in a per-haplotype loop -- that
    pattern does one db_lock acquisition + several queries + (for any novel
    haplotype) an INSERT + commit PER DISTINCT HAPLOTYPE, which is fine for a
    handful of haplotypes but does not scale: a real run with hundreds of
    thousands of reads can have tens of thousands of distinct haplotypes, and
    each commit's fsync over a shared network filesystem is slow. This
    function does the whole batch under ONE db_lock acquisition and ONE
    commit, regardless of how many observations are passed in.

    dna_native/aa_native are normalized to lowercase/uppercase respectively
    (same convention as find_or_create_allele()) before comparison/storage.
    """
    if not observations:
        return {}

    normalized = [(dna.lower(), aa.upper()) for dna, aa in observations]
    reference_aa_native = reference_aa_native.upper()
    # observations should already be deduped by the caller, but be defensive
    dna_to_aa = dict(normalized)
    dna_native_set = list(dna_to_aa.keys())

    with db_lock(config, blocking=True, timeout=lock_timeout):
        conn = db_manager.get_connection()

        placeholders = ','.join('?' * len(dna_native_set))
        existing_rows = conn.execute(
            f'SELECT "DNAseq_native", "Allele_DNA_index" FROM "{TABLE_NAME}" '
            f'WHERE "DNAseq_native" IN ({placeholders}) AND "deleted" = 0',
            tuple(dna_native_set),
        ).fetchall()
        result = {row[0]: row[1] for row in existing_rows}

        novel_dna = [d for d in dna_native_set if d not in result]
        if not novel_dna:
            return result

        (max_aa,) = conn.execute(f'SELECT MAX("Allele_AA_index") FROM "{TABLE_NAME}"').fetchone()
        next_aa_index = (max_aa or 0) + 1

        novel_aa_seqs = list({dna_to_aa[d] for d in novel_dna})
        aa_placeholders = ','.join('?' * len(novel_aa_seqs))
        aa_existing_rows = conn.execute(
            f'SELECT "AAseq_native", "Allele_AA_index" FROM "{TABLE_NAME}" '
            f'WHERE "AAseq_native" IN ({aa_placeholders}) AND "deleted" = 0',
            tuple(novel_aa_seqs),
        ).fetchall()
        aa_index_by_seq = {row[0]: row[1] for row in aa_existing_rows}

        insert_rows = []
        for dna in novel_dna:
            aa = dna_to_aa[dna]
            if aa not in aa_index_by_seq:
                aa_index_by_seq[aa] = next_aa_index
                next_aa_index += 1
            aa_changes = compute_aa_changes(aa, reference_aa_native)
            insert_rows.append((aa_index_by_seq[aa], dna, aa, aa_changes))

        conn.executemany(
            f'INSERT INTO "{TABLE_NAME}" '
            f'("Allele_AA_index", "DNAseq_native", "AAseq_native", "AA_changes", "is_backbone") '
            f'VALUES (?, ?, ?, ?, 0)',
            insert_rows,
        )
        conn.commit()

        # executemany's cursor.lastrowid only gives the LAST inserted row, not all of
        # them -- re-select to recover each new row's assigned autoincrement PK.
        novel_placeholders = ','.join('?' * len(novel_dna))
        new_rows = conn.execute(
            f'SELECT "DNAseq_native", "Allele_DNA_index" FROM "{TABLE_NAME}" '
            f'WHERE "DNAseq_native" IN ({novel_placeholders})',
            tuple(novel_dna),
        ).fetchall()
        result.update({row[0]: row[1] for row in new_rows})

        return result
