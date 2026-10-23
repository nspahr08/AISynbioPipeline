"""
Coordinate remapping between reference genomes.

Mutations and copy-number regions are stored relative to the per-strain *base*
reference genome breseq was run against. To translate a base-genome position into
a common *anchor* genome (NCBI RefSeq ``NC_005966`` or the lab ``ADP1_Neidle_CDM``),
we build a whole-genome alignment of base -> anchor with ``minimap2`` and turn it
into a piecewise-linear coordinate map.

The map is a chain of collinear ``AnchorBlock`` s (one per run of the alignment
with a constant base<->anchor offset), broken at every indel / structural
breakpoint. This handles the lab's base genomes, which are ADP1 + a few SNPs and
small indels **plus one or a few large deletions / insertions (engineered cargo
genes)**:

  * a base position inside an alignment block maps 1:1 to the anchor;
  * a base position after a large deletion maps fine (the block chain absorbs the
    shift);
  * a base position inside a base-only insertion (cargo absent from the anchor)
    has no anchor coordinate -> ``status='novel_base_sequence'``;
  * a base position outside any alignment -> ``status='unmappable'``.

Coordinates are 1-based inclusive throughout (matching reference_utils /
region_utils), converted from minimap2's 0-based half-open PAF at the boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from bisect import bisect_right
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple, Union

import pandas as pd
from Bio import SeqIO

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class AnchorBlock:
    """A maximal run of base<->anchor alignment with a constant linear relation.

    All coordinates are 1-based inclusive with start <= stop. For
    ``strand_relative == +1`` the anchor increases with the base; for ``-1`` the
    anchor decreases as the base increases (an inversion).
    """

    base_seq_id: str
    base_start: int
    base_stop: int
    anchor_seq_id: str
    anchor_start: int
    anchor_stop: int
    strand_relative: int  # +1 or -1

    def anchor_at(self, base_pos: int) -> int:
        if self.strand_relative == 1:
            return self.anchor_start + (base_pos - self.base_start)
        return self.anchor_start + (self.base_stop - base_pos)


@dataclass
class MapResult:
    """Outcome of mapping one base position onto an anchor."""

    anchor_seq_id: Optional[str]
    anchor_position: Optional[int]
    strand_relative: Optional[int]
    status: str          # mapped | novel_base_sequence | unmappable | ambiguous
    method: str = "minimap2"
    confidence: Optional[float] = None


# ---------------------------------------------------------------------------
# minimap2 driver + PAF/CIGAR parsing
# ---------------------------------------------------------------------------


def _resolve_minimap2(minimap2: str = "minimap2") -> str:
    """Find the minimap2 executable: PATH first, then next to the interpreter."""
    found = shutil.which(minimap2)
    if found:
        return found
    sibling = Path(sys.executable).parent / "minimap2"
    if sibling.exists():
        return str(sibling)
    return minimap2  # let subprocess raise a clear error


def _gbk_to_fasta(gbk: Union[str, Path], fasta: Union[str, Path]) -> int:
    """Convert a (possibly multi-record) GenBank file to FASTA. Returns record count."""
    return SeqIO.convert(str(gbk), "genbank", str(fasta), "fasta")


def _parse_cigar(cigar: str) -> List[Tuple[int, str]]:
    ops: List[Tuple[int, str]] = []
    num = ""
    for ch in cigar:
        if ch.isdigit():
            num += ch
        else:
            ops.append((int(num), ch))
            num = ""
    return ops


def _blocks_from_record(
    qname: str, qstart: int, qend: int, strand: str,
    tname: str, tstart: int, tend: int, cigar: str,
) -> List[AnchorBlock]:
    """Turn one PAF alignment record's CIGAR into AnchorBlocks.

    PAF coordinates are 0-based half-open. The CIGAR walks the target (anchor)
    from tstart to tend; M/=/X consume both, I consumes query (base) only, D
    consumes target (anchor) only. For '-' strand the forward-query position
    decreases as the target increases.
    """
    ops = _parse_cigar(cigar)
    blocks: List[AnchorBlock] = []
    ta = tstart  # 0-based anchor cursor
    forward = strand == "+"
    bq = qstart if forward else qend - 1  # 0-based base cursor
    step = 1 if forward else -1

    # Open block state (0-based): base anchorage + length.
    blk_base0: Optional[int] = None   # base coord at block start (the end nearest tstart)
    blk_anchor0: Optional[int] = None
    blk_len = 0

    def close():
        nonlocal blk_base0, blk_anchor0, blk_len
        if blk_base0 is None or blk_len == 0:
            blk_base0 = blk_anchor0 = None
            blk_len = 0
            return
        anchor_lo = blk_anchor0 + 1
        anchor_hi = blk_anchor0 + blk_len
        if forward:
            base_lo = blk_base0 + 1
            base_hi = blk_base0 + blk_len
        else:
            # base cursor decreased; blk_base0 is the HIGH base coord at anchor_lo
            base_hi = blk_base0 + 1
            base_lo = blk_base0 - blk_len + 2
        blocks.append(AnchorBlock(
            base_seq_id=qname, base_start=base_lo, base_stop=base_hi,
            anchor_seq_id=tname, anchor_start=anchor_lo, anchor_stop=anchor_hi,
            strand_relative=1 if forward else -1,
        ))
        blk_base0 = blk_anchor0 = None
        blk_len = 0

    for length, op in ops:
        if op in ("M", "=", "X"):
            if blk_base0 is None:
                blk_base0, blk_anchor0, blk_len = bq, ta, 0
            blk_len += length
            ta += length
            bq += step * length
        elif op == "I":  # insertion to the reference = base-only sequence
            close()
            bq += step * length
        elif op in ("D", "N"):  # deletion from the reference = anchor-only sequence
            close()
            ta += length
        # S/H clips don't occur in PAF cg CIGARs
    close()
    return blocks


def _run_minimap2(
    anchor_fasta: Union[str, Path], base_fasta: Union[str, Path],
    preset: str = "asm5", minimap2: str = "minimap2",
) -> str:
    """Run minimap2 (CIGAR output) with anchor as reference, base as query -> PAF text."""
    exe = _resolve_minimap2(minimap2)
    cmd = [exe, "-c", "-x", preset, str(anchor_fasta), str(base_fasta)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"minimap2 failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def build_blocks_from_paf(paf_text: str, primary_only: bool = True) -> List[AnchorBlock]:
    """Parse PAF text (with cg:Z: CIGARs) into AnchorBlocks across all records."""
    blocks: List[AnchorBlock] = []
    for line in paf_text.splitlines():
        if not line.strip():
            continue
        f = line.split("\t")
        if len(f) < 12:
            continue
        qname, _qlen, qstart, qend, strand = f[0], f[1], int(f[2]), int(f[3]), f[4]
        tname, _tlen, tstart, tend = f[5], f[6], int(f[7]), int(f[8])
        tags = {t[:5]: t for t in f[12:]}
        tp = tags.get("tp:A:")
        if primary_only and tp is not None and tp.split(":")[-1] not in ("P", "I"):
            continue  # skip secondary alignments
        cg = next((t for t in f[12:] if t.startswith("cg:Z:")), None)
        if cg is None:
            continue
        cigar = cg[len("cg:Z:"):]
        blocks.extend(_blocks_from_record(
            qname, qstart, qend, strand, tname, tstart, tend, cigar))
    return blocks


# ---------------------------------------------------------------------------
# CoordinateMap
# ---------------------------------------------------------------------------

_BLOCK_FIELDS = [
    "base_seq_id", "base_start", "base_stop",
    "anchor_seq_id", "anchor_start", "anchor_stop", "strand_relative",
]


class CoordinateMap:
    """A piecewise-linear base->anchor coordinate map for one (base, anchor) pair."""

    def __init__(self, blocks: List[AnchorBlock], meta: Optional[dict] = None):
        self.blocks = blocks
        self.meta = meta or {}
        # Index blocks by base_seq_id, sorted by base_start, for fast lookup.
        self._by_seq: Dict[str, List[AnchorBlock]] = {}
        for b in blocks:
            self._by_seq.setdefault(b.base_seq_id, []).append(b)
        self._starts: Dict[str, List[int]] = {}
        for seq, bl in self._by_seq.items():
            bl.sort(key=lambda b: b.base_start)
            self._starts[seq] = [b.base_start for b in bl]

    # -- mapping -----------------------------------------------------------
    def _resolve_seq(self, base_seq_id: str) -> Optional[str]:
        """Resolve a requested base seq_id to a key in this map.

        Exact match wins. Otherwise, if the map has exactly one base contig, use
        it: base ``.gbk`` files sometimes carry an internal record name (empty,
        ``.``, or an inherited ``NC_005966``) that differs from breseq's recorded
        ``seq_id``, and for a single-chromosome genome the label is unambiguous.
        A multi-contig map with no exact match returns None (surfaces as
        unmappable, so a real contig-naming problem isn't silently hidden).
        """
        if base_seq_id in self._by_seq:
            return base_seq_id
        if len(self._by_seq) == 1:
            return next(iter(self._by_seq))
        return None

    def map_position(self, base_seq_id: str, base_pos: int) -> MapResult:
        seq = self._resolve_seq(base_seq_id)
        if seq is None:
            return MapResult(None, None, None, "unmappable")
        blocks = self._by_seq[seq]
        starts = self._starts[seq]
        i = bisect_right(starts, base_pos) - 1
        # Candidate blocks: the one starting at/just before pos (and guard i+1).
        for j in (i, i + 1):
            if 0 <= j < len(blocks):
                b = blocks[j]
                if b.base_start <= base_pos <= b.base_stop:
                    return MapResult(
                        b.anchor_seq_id, b.anchor_at(base_pos),
                        b.strand_relative, "mapped", confidence=1.0,
                    )
        # Not in any block: inside the aligned span -> base-only insertion.
        lo = blocks[0].base_start
        hi = max(b.base_stop for b in blocks)
        status = "novel_base_sequence" if lo <= base_pos <= hi else "unmappable"
        return MapResult(None, None, None, status)

    def map_region(self, base_seq_id: str, start: int, stop: int) -> Tuple[MapResult, MapResult]:
        lo, hi = (start, stop) if start <= stop else (stop, start)
        return self.map_position(base_seq_id, lo), self.map_position(base_seq_id, hi)

    def region_spans_breakpoint(self, start_res: MapResult, stop_res: MapResult,
                                base_len: int) -> bool:
        """True if a region's endpoints don't map to one collinear anchor span."""
        if start_res.status != "mapped" or stop_res.status != "mapped":
            return True
        if start_res.anchor_seq_id != stop_res.anchor_seq_id:
            return True
        if start_res.strand_relative != stop_res.strand_relative:
            return True
        anchor_span = abs(stop_res.anchor_position - start_res.anchor_position) + 1
        return anchor_span != base_len

    # -- persistence (CSV blocks + JSON meta; no parquet dependency) --------
    def save(self, out_dir: Union[str, Path]) -> Path:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        import csv
        with open(out / "blocks.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=_BLOCK_FIELDS)
            w.writeheader()
            for b in self.blocks:
                w.writerow({k: getattr(b, k) for k in _BLOCK_FIELDS})
        meta = dict(self.meta)
        meta.update({"n_blocks": len(self.blocks)})
        with open(out / "meta.json", "w") as fh:
            json.dump(meta, fh, indent=2, default=str)
        return out

    @classmethod
    def load(cls, in_dir: Union[str, Path]) -> "CoordinateMap":
        src = Path(in_dir)
        import csv
        blocks = []
        with open(src / "blocks.csv") as fh:
            for row in csv.DictReader(fh):
                blocks.append(AnchorBlock(
                    base_seq_id=row["base_seq_id"],
                    base_start=int(row["base_start"]), base_stop=int(row["base_stop"]),
                    anchor_seq_id=row["anchor_seq_id"],
                    anchor_start=int(row["anchor_start"]), anchor_stop=int(row["anchor_stop"]),
                    strand_relative=int(row["strand_relative"]),
                ))
        meta = {}
        meta_path = src / "meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text())
        return cls(blocks, meta)


class IdentityMap:
    """A no-op map for records whose base genome *is* the anchor (coords unchanged)."""

    meta: dict = {}
    blocks: list = []

    def map_position(self, base_seq_id: str, base_pos: int) -> MapResult:
        return MapResult(base_seq_id, base_pos, 1, "mapped", method="identity", confidence=1.0)

    def map_region(self, base_seq_id: str, start: int, stop: int) -> Tuple[MapResult, MapResult]:
        return self.map_position(base_seq_id, start), self.map_position(base_seq_id, stop)

    def region_spans_breakpoint(self, start_res: MapResult, stop_res: MapResult,
                                base_len: int) -> bool:
        return False  # identity mapping is always collinear


def coordinate_map_dir(
    maps_dir: Union[str, Path], base_reference: str, anchor_key: str, mapping_version: str,
) -> Path:
    """Canonical on-disk location of a cached (base -> anchor) map.

    ``base_reference`` is the base ``.gbk`` filename (Breseq_registry.reference);
    ``anchor_key`` is 'ncbi' or 'neidle'.
    """
    base_stem = Path(base_reference).stem
    return Path(maps_dir) / f"{base_stem}__to__{anchor_key}" / mapping_version


def bulk_update_by_rowid(conn, table: str, updates: Dict[int, dict], columns: List[str]) -> int:
    """Apply per-row column updates keyed by SQLite rowid in ONE transaction.

    ``updates`` maps rowid -> {column: value}. Missing columns for a row are set
    to NULL. One executemany + one commit (rowid is the primary key, so each
    UPDATE is indexed) -- the fast path that avoids the per-row scan/commit trap.
    """
    if not updates:
        return 0
    set_clause = ", ".join(f'"{c}"=?' for c in columns)
    rows = []
    for rowid, vals in updates.items():
        rows.append([vals.get(c) for c in columns] + [rowid])
    try:
        conn.executemany(f'UPDATE "{table}" SET {set_clause} WHERE rowid=?', rows)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(rows)


def build_coordinate_map(
    base_gbk: Union[str, Path],
    anchor_gbk: Union[str, Path],
    anchor_name: str,
    mapping_version: str = "v1",
    preset: str = "asm5",
    minimap2: str = "minimap2",
) -> CoordinateMap:
    """Build a base->anchor CoordinateMap via a minimap2 whole-genome alignment."""
    with tempfile.TemporaryDirectory() as td:
        base_fa = Path(td) / "base.fa"
        anchor_fa = Path(td) / "anchor.fa"
        n_base = _gbk_to_fasta(base_gbk, base_fa)
        n_anchor = _gbk_to_fasta(anchor_gbk, anchor_fa)
        paf = _run_minimap2(anchor_fa, base_fa, preset=preset, minimap2=minimap2)
    blocks = build_blocks_from_paf(paf)
    base_bp = sum(b.base_stop - b.base_start + 1 for b in blocks)
    meta = {
        "base_gbk": str(base_gbk),
        "anchor_gbk": str(anchor_gbk),
        "anchor_name": anchor_name,
        "mapping_version": mapping_version,
        "preset": preset,
        "n_base_records": n_base,
        "n_anchor_records": n_anchor,
        "base_bp_mapped": base_bp,
    }
    return CoordinateMap(blocks, meta)


# ---------------------------------------------------------------------------
# Anchor gene lookup
# ---------------------------------------------------------------------------


class AnchorAnnotation:
    """In-memory gene/CDS index for an anchor genome, loaded once.

    Re-reading the anchor ``.gbk`` for every mutation (as a naive
    ``get_features_in_region`` call would) means parsing a 3.6 Mb GenBank tens of
    thousands of times. This parses it once into per-seq_id sorted CDS/gene
    intervals and answers ``gene_at`` with a binary search. CDS is preferred over
    gene at the same position.
    """

    def __init__(self, gbk: Union[str, Path]):
        # per seq_id: list of (start, stop, type_rank, gene, locus), sorted by start
        self._by_seq: Dict[str, List[tuple]] = {}
        self._starts: Dict[str, List[int]] = {}
        for record in SeqIO.parse(str(gbk), "genbank"):
            feats = []
            for f in record.features:
                if f.type not in ("CDS", "gene"):
                    continue
                start = int(f.location.start) + 1  # 1-based inclusive
                stop = int(f.location.end)
                q = f.qualifiers
                gene = q.get("gene", [None])[0]
                locus = q.get("locus_tag", [None])[0]
                rank = 0 if f.type == "CDS" else 1  # CDS preferred
                feats.append((start, stop, rank, gene, locus))
            feats.sort(key=lambda t: (t[0], t[2]))
            # index under both record.name and record.id (breseq seq_id may be either)
            for key in {record.name, record.id}:
                self._by_seq[key] = feats
                self._starts[key] = [t[0] for t in feats]

    def gene_at(self, seq_id: str, pos: int) -> Tuple[Optional[str], Optional[str]]:
        feats = self._by_seq.get(seq_id)
        if not feats:
            return None, None
        starts = self._starts[seq_id]
        # All features with start <= pos; scan back for one whose stop >= pos.
        i = bisect_right(starts, pos) - 1
        best = None
        j = i
        # Features are sorted by start; a feature covering pos has start<=pos<=stop.
        # Scan left while start could still cover pos (bounded: genes are short vs genome).
        while j >= 0 and starts[j] >= pos - 50000:
            start, stop, rank, gene, locus = feats[j]
            if start <= pos <= stop:
                if best is None or rank < best[2]:
                    best = feats[j]
            j -= 1
        if best is None:
            return None, None
        return best[3], best[4]


_COMPLEMENT = str.maketrans("ACGTacgt", "TGCAtgca")


class SnpValidator:
    """Confirm a SNP's amino-acid change is preserved after remapping to an anchor.

    Loads the anchor genome once (CDS features + sequence). For a SNP mapped to an
    anchor position inside a CDS, it re-derives the reference and mutant codons (on
    the CDS strand) and checks their translations against the stored aa_ref/aa_new.

    Returns (status, detail). Statuses:
      * ``verified``             -- both ref and new AA match.
      * ``aa_mismatch``          -- mutant AA differs (coordinate/gene-call issue).
      * ``ref_codon_mismatch``   -- ref AA differs (base-vs-anchor sequence diff).
      * ``unverifiable_intergenic`` / ``unverifiable`` -- no CDS / can't check.
    """

    def __init__(self, anchor_gbk: Union[str, Path]):
        self._records: Dict[str, tuple] = {}
        for rec in SeqIO.parse(str(anchor_gbk), "genbank"):
            cds = [f for f in rec.features if f.type == "CDS"]
            for key in {rec.name, rec.id}:
                self._records[key] = (rec, cds)

    def _find_cds(self, seq_id: str, pos: int):
        rc = self._records.get(seq_id)
        if rc is None:
            return None, None
        rec, cds = rc
        for f in cds:
            if int(f.location.start) + 1 <= pos <= int(f.location.end):
                return rec, f
        return rec, None

    def validate(self, seq_id: str, anchor_pos: int, base_new_seq: str,
                 strand_relative: int, exp_aa_ref: str, exp_aa_new: str,
                 transl_table: int = 11) -> Tuple[str, str]:
        from Bio.Seq import Seq

        rec, feat = self._find_cds(seq_id, anchor_pos)
        if rec is None:
            return "unverifiable", "anchor seq_id not found"
        if feat is None:
            return "unverifiable_intergenic", "no anchor CDS at position"

        start1 = int(feat.location.start) + 1
        end1 = int(feat.location.end)
        cds_strand = feat.location.strand
        cds_seq = str(feat.extract(rec.seq))
        idx0 = (anchor_pos - start1) if cds_strand == 1 else (end1 - anchor_pos)
        if idx0 < 0 or idx0 >= len(cds_seq):
            return "unverifiable", "position outside CDS frame"

        codon_i, within = divmod(idx0, 3)
        ref_codon = cds_seq[codon_i * 3: codon_i * 3 + 3]
        if len(ref_codon) < 3:
            return "unverifiable", "partial codon at CDS end"

        allele = (base_new_seq or "").strip().upper()
        if len(allele) != 1:
            return "unverifiable", "non-SNP allele"
        if strand_relative == -1:
            allele = allele.translate(_COMPLEMENT)
        if cds_strand == -1:
            allele = allele.translate(_COMPLEMENT)
        mut_codon = ref_codon[:within] + allele + ref_codon[within + 1:]

        ref_aa = str(Seq(ref_codon).translate(table=transl_table))
        new_aa = str(Seq(mut_codon).translate(table=transl_table))
        exp_ref = (exp_aa_ref or "").strip()
        exp_new = (exp_aa_new or "").strip()
        if exp_ref and ref_aa != exp_ref:
            return "ref_codon_mismatch", f"anchor ref AA {ref_aa} != stored {exp_ref}"
        if exp_new and new_aa != exp_new:
            return "aa_mismatch", f"anchor new AA {new_aa} != stored {exp_new}"
        return "verified", f"{ref_aa}->{new_aa}"


def remap_gene_at(
    anchor: Union[str, Path, AnchorAnnotation], anchor_seq_id: str, anchor_pos: int,
) -> Tuple[Optional[str], Optional[str]]:
    """Return (gene_name, locus_tag) of the CDS/gene overlapping an anchor position.

    ``anchor`` may be an AnchorAnnotation (preferred, built once) or a path to an
    anchor ``.gbk`` (loaded on the spot -- convenient for one-offs, not for loops).
    Returns (None, None) if nothing overlaps (intergenic).
    """
    anno = anchor if isinstance(anchor, AnchorAnnotation) else AnchorAnnotation(anchor)
    return anno.gene_at(anchor_seq_id, anchor_pos)


# ---------------------------------------------------------------------------
# Per-record remapping (shared by remap_mutations / remap_copy_numbers)
# ---------------------------------------------------------------------------

# Immutable identifying columns of a breseq mutation -- stable across re-runs,
# so a remap row can be matched back to exactly one mutation.
UID_FIELDS = [
    "Seqorder", "Seq_sample", "Breseq_registry_ID", "seq_id", "type",
    "position", "position_start", "position_end", "insert_position", "new_seq",
]


def mutation_uid(row: Mapping) -> str:
    """Deterministic id for a mutation from its immutable identifying columns."""
    parts = [str(row.get(f, "") if row.get(f) is not None else "") for f in UID_FIELDS]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _as_int(value) -> Optional[int]:
    try:
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return None
        s = str(value).strip()
        if s == "" or s.lower() == "nan":
            return None
        return int(float(s))
    except (TypeError, ValueError):
        return None


# Suffixes of the anchor columns written per prefix (e.g. ncbi_position, ...).
ANCHOR_COLUMN_SUFFIXES = [
    "seq_id", "position", "position_start", "position_end",
    "strand_relative", "gene_name", "locus_tag", "map_status",
]


def anchor_columns(prefix: str) -> List[str]:
    """The full anchor column names for a prefix (e.g. 'ncbi' -> ['ncbi_seq_id', ...])."""
    return [f"{prefix}_{s}" for s in ANCHOR_COLUMN_SUFFIXES]


def remap_record(
    row: Mapping,
    cmap: "CoordinateMap",
    anchor_anno: AnchorAnnotation,
    prefix: str,
    seq_id_col: str = "seq_id",
    pos_col: str = "position",
) -> dict:
    """Produce the anchor columns for one record (mutation or copy-number region).

    Columns: ``{prefix}_seq_id, _position, _position_start, _position_end,
    _strand_relative, _gene_name, _locus_tag, _map_status``. For a position in
    base-only inserted sequence the anchor coordinate is None but the base-genome
    gene_name/locus_tag are carried through (those are the engineered genes).
    """
    seq_id = str(row.get(seq_id_col) or "")
    out: dict = {}

    pos = _as_int(row.get(pos_col))
    res = (cmap.map_position(seq_id, pos) if pos is not None
           else MapResult(None, None, None, "unmappable"))
    out[f"{prefix}_seq_id"] = res.anchor_seq_id
    out[f"{prefix}_position"] = res.anchor_position
    out[f"{prefix}_strand_relative"] = res.strand_relative
    out[f"{prefix}_map_status"] = res.status

    for col in ("position_start", "position_end"):
        v = _as_int(row.get(col))
        out[f"{prefix}_{col}"] = cmap.map_position(seq_id, v).anchor_position if v is not None else None

    gene = locus = None
    if res.status == "mapped" and res.anchor_position is not None:
        gene, locus = anchor_anno.gene_at(res.anchor_seq_id, res.anchor_position)
    elif res.status == "novel_base_sequence":
        gene = row.get("gene_name")
        locus = row.get("locus_tag")
    out[f"{prefix}_gene_name"] = gene
    out[f"{prefix}_locus_tag"] = locus
    return out


def remap_run_records(
    records_df: pd.DataFrame,
    cmap: "CoordinateMap",
    anchor: Union[str, Path, AnchorAnnotation],
    prefix: str,
    seq_id_col: str = "seq_id",
    pos_col: str = "position",
) -> pd.DataFrame:
    """Add anchor columns (``{prefix}_*``) to every row of ``records_df``.

    ``anchor`` is an AnchorAnnotation (built once) or a path to the anchor ``.gbk``
    (loaded once here). Loading the annotation once is essential: a per-row gbk
    re-parse would be pathologically slow over a whole mutation table.
    """
    anno = anchor if isinstance(anchor, AnchorAnnotation) else AnchorAnnotation(anchor)
    added = [
        remap_record(row, cmap, anno, prefix, seq_id_col, pos_col)
        for _, row in records_df.iterrows()
    ]
    add_df = pd.DataFrame(added, index=records_df.index)
    return pd.concat([records_df, add_df], axis=1)


# ---------------------------------------------------------------------------
# Copy-number region remapping
# ---------------------------------------------------------------------------

COPY_NUMBER_ANCHOR_SUFFIXES = ["region_seq_id", "region_start", "region_stop", "region_map_status"]


def copy_number_anchor_columns(prefix: str) -> List[str]:
    return [f"{prefix}_{s}" for s in COPY_NUMBER_ANCHOR_SUFFIXES]


def remap_copy_number_row(
    row: Mapping, cmap, prefix: str,
    refgenome_col: str = "Refgenome", start_col: str = "Region_start", stop_col: str = "Region_stop",
) -> dict:
    """Produce anchor region columns for one copy-number row.

    Maps both region endpoints; flags ``spans_breakpoint`` when they don't land on
    one collinear anchor span (a large indel between them).
    """
    seq_id = str(row.get(refgenome_col) or "")
    start = _as_int(row.get(start_col))
    stop = _as_int(row.get(stop_col))
    out = {c: None for c in copy_number_anchor_columns(prefix)}
    if start is None or stop is None:
        out[f"{prefix}_region_map_status"] = "unmappable"
        return out
    s_res, e_res = cmap.map_region(seq_id, start, stop)
    base_len = abs(stop - start) + 1
    if s_res.status == "mapped" and e_res.status == "mapped":
        status = "spans_breakpoint" if cmap.region_spans_breakpoint(s_res, e_res, base_len) else "mapped"
        out[f"{prefix}_region_seq_id"] = s_res.anchor_seq_id
        out[f"{prefix}_region_start"] = min(s_res.anchor_position, e_res.anchor_position)
        out[f"{prefix}_region_stop"] = max(s_res.anchor_position, e_res.anchor_position)
        out[f"{prefix}_region_map_status"] = status
    else:
        out[f"{prefix}_region_map_status"] = (
            "novel_base_sequence" if "novel_base_sequence" in (s_res.status, e_res.status)
            else "unmappable")
    return out


def remap_copy_numbers_df(df: pd.DataFrame, cmap, prefix: str, **cols) -> pd.DataFrame:
    """Add anchor region columns (``{prefix}_region_*``) to every copy-number row."""
    added = [remap_copy_number_row(row, cmap, prefix, **cols) for _, row in df.iterrows()]
    return pd.concat([df, pd.DataFrame(added, index=df.index)], axis=1)


# ---------------------------------------------------------------------------
# Going-forward integration: enrich a run's records at upload time
# ---------------------------------------------------------------------------

# Process-local caches so repeated uploads in one worker don't re-parse anchors
# or reload maps. Keyed by path / (base, anchor, maps_dir, version).
_ANNO_CACHE: Dict[str, AnchorAnnotation] = {}
_MAP_CACHE: Dict[tuple, object] = {}


def _cached_annotation(anchor_path: Union[str, Path]) -> AnchorAnnotation:
    key = str(anchor_path)
    if key not in _ANNO_CACHE:
        _ANNO_CACHE[key] = AnchorAnnotation(anchor_path)
    return _ANNO_CACHE[key]


def _get_map_for_run(base_reference: str, anchor_key: str, anchor_path: Union[str, Path],
                     maps_dir: Union[str, Path], version: str, build_if_missing: bool):
    """Return a map (IdentityMap if base IS the anchor), loading from cache/disk.

    ``build_if_missing`` is False in the upload hook (maps are pre-built by
    build_coordinate_maps / create_reference_genome) to avoid concurrent celery
    tasks racing to build the same map on /storage; a missing map returns None and
    that anchor is simply skipped (backfilled later).
    """
    if base_reference == Path(anchor_path).name:
        return IdentityMap()
    cache_key = (base_reference, anchor_key, str(maps_dir), version)
    if cache_key in _MAP_CACHE:
        return _MAP_CACHE[cache_key]
    d = coordinate_map_dir(maps_dir, base_reference, anchor_key, version)
    cmap = None
    if (d / "blocks.csv").exists():
        cmap = CoordinateMap.load(d)
    elif build_if_missing:
        from aisynbiopipeline.workflows.reference_utils import get_ref_genomes_path
        base_path = Path(get_ref_genomes_path()) / base_reference
        cmap = build_coordinate_map(base_path, anchor_path, anchor_key, version)
        cmap.save(d)
    _MAP_CACHE[cache_key] = cmap
    return cmap


def _anchor_specs(anchors):
    if anchors is not None:
        return anchors
    from aisynbiopipeline.workflows.reference_utils import get_anchor_paths
    return get_anchor_paths()


def remap_mutations_for_upload(df: pd.DataFrame, base_reference: str, version: str = "v1", *,
                               anchors=None, maps_dir=None, build_if_missing: bool = False):
    """Add anchor columns to a just-formatted mutations DataFrame (upload hook).

    Returns ``(df, columns)``; ``columns`` is the anchor column set to sync into the
    schema. If no anchor map is available, returns the original df and ``[]`` so the
    upload proceeds unchanged (anchors can be backfilled by remap_mutations.py).
    """
    anchors = _anchor_specs(anchors)
    if maps_dir is None:
        from aisynbiopipeline.workflows.reference_utils import get_maps_dir
        maps_dir = get_maps_dir()
    out = df
    any_mapped = False
    for key, apath in anchors.items():
        cmap = _get_map_for_run(base_reference, key, apath, maps_dir, version, build_if_missing)
        if cmap is None:
            continue
        out = remap_run_records(out, cmap, _cached_annotation(apath), prefix=key)
        any_mapped = True
    if not any_mapped:
        return df, []
    out = out.copy()
    out["remap_version"] = version
    cols = [c for k in anchors for c in anchor_columns(k)] + ["remap_version"]
    return out, cols


def remap_copy_numbers_for_upload(df: pd.DataFrame, base_reference: str, version: str = "v1", *,
                                  anchors=None, maps_dir=None, build_if_missing: bool = False):
    """Add anchor region columns to a just-formatted copy-numbers DataFrame (upload hook)."""
    anchors = _anchor_specs(anchors)
    if maps_dir is None:
        from aisynbiopipeline.workflows.reference_utils import get_maps_dir
        maps_dir = get_maps_dir()
    out = df
    any_mapped = False
    for key, apath in anchors.items():
        cmap = _get_map_for_run(base_reference, key, apath, maps_dir, version, build_if_missing)
        if cmap is None:
            continue
        out = remap_copy_numbers_df(out, cmap, prefix=key)
        any_mapped = True
    if not any_mapped:
        return df, []
    out = out.copy()
    out["remap_version"] = version
    cols = [c for k in anchors for c in copy_number_anchor_columns(k)] + ["remap_version"]
    return out, cols
