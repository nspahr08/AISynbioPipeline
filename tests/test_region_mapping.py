"""Tests for the coordinate-remapping engine (region_mapping).

Builds two tiny synthetic GenBank genomes that differ by a SNP, a large
base-only insertion (engineered cargo), and a base deletion, runs a real
minimap2 alignment, and asserts the resulting CoordinateMap maps positions
correctly -- including the offset shift across the deletion and
``novel_base_sequence`` inside the insertion.
"""

import random
import shutil
from pathlib import Path

import pytest
from Bio.Seq import Seq
from Bio.SeqRecord import SeqRecord
from Bio.SeqFeature import SeqFeature, FeatureLocation
from Bio import SeqIO

import pandas as pd

import sqlite3

from aisynbiopipeline.workflows.region_mapping import (
    build_coordinate_map,
    CoordinateMap,
    AnchorBlock,
    IdentityMap,
    MapResult,
    remap_gene_at,
    remap_run_records,
    mutation_uid,
    SnpValidator,
    bulk_update_by_rowid,
    _resolve_minimap2,
)

minimap2_missing = shutil.which(_resolve_minimap2()) is None and not Path(_resolve_minimap2()).exists()
needs_minimap2 = pytest.mark.skipif(minimap2_missing, reason="minimap2 not available")

# Segment layout (1-based):
#   anchor = S1[1..800] + S2[801..1600] + S3[1601..2400]
#   base   = S1[1..800] + INSERT[801..1100] + S2'[1101..1900] + S3a[1901..2300] + S3b[2301..2550]
# where S2' has a SNP and S3 has a 150 bp internal deletion (anchor 2001..2150).
ANCHOR_ID = "anchor1"
BASE_ID = "base1"


def _make_genomes(tmp: Path):
    rng = random.Random(42)
    rseq = lambda n: "".join(rng.choice("ACGT") for _ in range(n))
    s1, s2, s3 = rseq(800), rseq(800), rseq(800)
    insert = rseq(300)

    anchor_seq = s1 + s2 + s3
    s2l = list(s2)
    s2l[400] = "A" if s2l[400] != "A" else "C"      # SNP at base 1501 / anchor 1201
    s2m = "".join(s2l)
    base_seq = s1 + insert + s2m + s3[:400] + s3[550:]  # delete anchor 2001..2150

    anchor = SeqRecord(Seq(anchor_seq), id=ANCHOR_ID, name=ANCHOR_ID, description="")
    anchor.annotations["molecule_type"] = "DNA"
    # A CDS at anchor 1001..1200 so remap_gene_at has something to find.
    anchor.features.append(SeqFeature(
        FeatureLocation(1000, 1200, strand=1), type="CDS",
        qualifiers={"gene": ["testA"], "locus_tag": ["TEST_0001"]},
    ))
    base = SeqRecord(Seq(base_seq), id=BASE_ID, name=BASE_ID, description="")
    base.annotations["molecule_type"] = "DNA"

    anchor_gbk = tmp / "anchor.gbk"
    base_gbk = tmp / "base.gbk"
    SeqIO.write(anchor, str(anchor_gbk), "genbank")
    SeqIO.write(base, str(base_gbk), "genbank")
    return base_gbk, anchor_gbk


@pytest.fixture(scope="module")
def cmap(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("genomes")
    base_gbk, anchor_gbk = _make_genomes(tmp)
    return build_coordinate_map(base_gbk, anchor_gbk, anchor_name="synthetic")


@needs_minimap2
def test_identity_region_maps_one_to_one(cmap):
    r = cmap.map_position(BASE_ID, 400)        # inside S1, offset 0
    assert r.status == "mapped" and r.anchor_position == 400 and r.strand_relative == 1


@needs_minimap2
def test_mapping_after_insertion_offset(cmap):
    r = cmap.map_position(BASE_ID, 1300)       # inside S2', shifted by +300 insert
    assert r.status == "mapped" and r.anchor_position == 1000


@needs_minimap2
def test_snp_position_still_maps(cmap):
    r = cmap.map_position(BASE_ID, 1501)       # the substituted base
    assert r.status == "mapped" and r.anchor_position == 1201


@needs_minimap2
def test_position_in_base_insert_is_novel(cmap):
    r = cmap.map_position(BASE_ID, 950)        # inside the 300 bp cargo insert
    assert r.status == "novel_base_sequence" and r.anchor_position is None


@needs_minimap2
def test_offset_changes_across_deletion(cmap):
    before = cmap.map_position(BASE_ID, 2000)  # S3a: offset -300
    after = cmap.map_position(BASE_ID, 2400)   # S3b: offset -150 (deletion absorbed)
    assert before.status == "mapped" and before.anchor_position == 1700
    assert after.status == "mapped" and after.anchor_position == 2250


@needs_minimap2
def test_unmappable_outside_alignment(cmap):
    r = cmap.map_position(BASE_ID, 10_000)     # beyond the genome
    assert r.status == "unmappable"
    # Single-contig map: a wrong contig label falls back, so only the out-of-range
    # position is unmappable (not the label).
    assert cmap.map_position("no_such_contig", 10_000).status == "unmappable"
    assert cmap.map_position("no_such_contig", 400).status == "mapped"


@needs_minimap2
def test_remap_gene_at(tmp_path):
    base_gbk, anchor_gbk = _make_genomes(tmp_path)
    gene, locus = remap_gene_at(anchor_gbk, ANCHOR_ID, 1100)  # inside the CDS 1001..1200
    assert gene == "testA" and locus == "TEST_0001"


@needs_minimap2
def test_save_load_roundtrip(cmap, tmp_path):
    cmap.save(tmp_path / "map")
    loaded = CoordinateMap.load(tmp_path / "map")
    assert len(loaded.blocks) == len(cmap.blocks)
    assert loaded.map_position(BASE_ID, 1300).anchor_position == 1000
    assert loaded.meta.get("anchor_name") == "synthetic"


def test_mutation_uid_stable_and_distinct():
    a = {"Seqorder": "O", "Seq_sample": "S", "Breseq_registry_ID": "b",
         "seq_id": "c", "type": "SNP", "position": "100", "new_seq": "A"}
    assert mutation_uid(a) == mutation_uid(dict(a))          # stable
    assert mutation_uid(a) != mutation_uid(dict(a, position="101"))  # position matters
    # Adding a non-identity field (e.g. an enrichment column) doesn't change it.
    assert mutation_uid(a) == mutation_uid(dict(a, gene_name_curated="vanK"))


@needs_minimap2
def test_remap_run_records(tmp_path):
    base_gbk, anchor_gbk = _make_genomes(tmp_path)
    cmap = build_coordinate_map(base_gbk, anchor_gbk, anchor_name="synthetic")
    muts = pd.DataFrame([
        {"seq_id": BASE_ID, "position": 400, "type": "SNP", "gene_name": "", "locus_tag": ""},
        {"seq_id": BASE_ID, "position": 1350, "type": "SNP", "gene_name": "", "locus_tag": ""},
        {"seq_id": BASE_ID, "position": 950, "type": "INS",
         "gene_name": "cargoX", "locus_tag": "CARGO_1"},
    ])
    out = remap_run_records(muts, cmap, anchor_gbk, prefix="ncbi")
    # identity-region SNP
    assert out.loc[0, "ncbi_position"] == 400 and out.loc[0, "ncbi_map_status"] == "mapped"
    # SNP inside the anchor CDS (anchor 1050) -> gene annotation attached
    assert out.loc[1, "ncbi_position"] == 1050
    assert out.loc[1, "ncbi_gene_name"] == "testA" and out.loc[1, "ncbi_locus_tag"] == "TEST_0001"
    # position in base-only cargo insert -> novel, no anchor coord, base name carried
    assert out.loc[2, "ncbi_map_status"] == "novel_base_sequence"
    assert pd.isna(out.loc[2, "ncbi_position"]) or out.loc[2, "ncbi_position"] is None
    assert out.loc[2, "ncbi_gene_name"] == "cargoX" and out.loc[2, "ncbi_locus_tag"] == "CARGO_1"


def _write_cds_genome(tmp: Path) -> Path:
    # ATG + 10x AAA (Lys) + TAA stop, single + strand CDS.
    seq = "ATG" + "AAA" * 10 + "TAA"
    rec = SeqRecord(Seq(seq), id="v1", name="v1", description="")
    rec.annotations["molecule_type"] = "DNA"
    rec.features.append(SeqFeature(
        FeatureLocation(0, len(seq), strand=1), type="CDS",
        qualifiers={"gene": ["lysX"], "locus_tag": ["LYS_1"]},
    ))
    gbk = tmp / "cds.gbk"
    SeqIO.write(rec, str(gbk), "genbank")
    return gbk


def test_snp_validator_verified_and_mismatch(tmp_path):
    v = SnpValidator(_write_cds_genome(tmp_path))
    # Genomic pos 4 (1-based) is the first base of codon 2 (AAA=Lys). A->C => CAA=Gln.
    status, _ = v.validate("v1", 4, "C", strand_relative=1, exp_aa_ref="K", exp_aa_new="Q")
    assert status == "verified"
    # Wrong expected new AA -> flagged.
    status2, _ = v.validate("v1", 4, "C", 1, "K", "L")
    assert status2 == "aa_mismatch"
    # Wrong expected ref AA -> ref_codon_mismatch.
    status3, _ = v.validate("v1", 4, "C", 1, "W", "Q")
    assert status3 == "ref_codon_mismatch"


def test_snp_validator_intergenic(tmp_path):
    v = SnpValidator(_write_cds_genome(tmp_path))
    status, _ = v.validate("v1", 99, "C", 1, "K", "Q")  # beyond the CDS
    assert status in ("unverifiable_intergenic", "unverifiable")


def test_single_contig_seqid_fallback():
    # One base contig labelled 'X'; a query with a different label still resolves
    # (base .gbk internal names like '.' or 'NC_005966' can differ from breseq seq_id).
    cm = CoordinateMap([AnchorBlock('X', 1, 100, 'anc', 1, 100, 1)])
    assert cm.map_position('X', 50).anchor_position == 50            # exact
    r = cm.map_position('ACN2586_NSS', 50)                           # mismatched label
    assert r.status == 'mapped' and r.anchor_position == 50
    # Multi-contig map: a non-matching label must NOT silently fall back.
    cm2 = CoordinateMap([AnchorBlock('X', 1, 100, 'anc', 1, 100, 1),
                         AnchorBlock('Y', 1, 100, 'anc', 101, 200, 1)])
    assert cm2.map_position('Z', 50).status == 'unmappable'
    assert cm2.map_position('X', 50).anchor_position == 50


def test_region_spans_breakpoint():
    # IdentityMap: a region is always collinear (used for copy numbers whose base IS the anchor).
    idmap = IdentityMap()
    s, e = idmap.map_region("c", 100, 200)
    assert idmap.region_spans_breakpoint(s, e, 101) is False

    cm = CoordinateMap([AnchorBlock("c", 1, 1000, "anc", 1, 1000, 1)])
    s2, e2 = MapResult("anc", 100, 1, "mapped"), MapResult("anc", 200, 1, "mapped")
    assert cm.region_spans_breakpoint(s2, e2, 101) is False   # anchor span 101 == base_len
    assert cm.region_spans_breakpoint(s2, e2, 500) is True    # span mismatch -> breakpoint
    un = MapResult(None, None, None, "unmappable")
    assert cm.region_spans_breakpoint(s2, un, 101) is True    # an endpoint didn't map


@needs_minimap2
def test_remap_mutations_for_upload(tmp_path):
    from aisynbiopipeline.workflows.region_mapping import (
        remap_mutations_for_upload, coordinate_map_dir)
    base_gbk, anchor_gbk = _make_genomes(tmp_path)
    base_ref = base_gbk.name                      # 'base.gbk'
    maps = tmp_path / "maps"
    cm = build_coordinate_map(base_gbk, anchor_gbk, "ncbi")
    cm.save(coordinate_map_dir(maps, base_ref, "ncbi", "v1"))
    df = pd.DataFrame([{"seq_id": BASE_ID, "position": 400, "type": "SNP",
                        "gene_name": "", "locus_tag": ""}])
    out, cols = remap_mutations_for_upload(
        df, base_ref, anchors={"ncbi": str(anchor_gbk)}, maps_dir=str(maps))
    assert out.loc[0, "ncbi_position"] == 400 and out.loc[0, "ncbi_map_status"] == "mapped"
    assert out.loc[0, "remap_version"] == "v1"
    assert "ncbi_position" in cols and "remap_version" in cols


@needs_minimap2
def test_remap_copy_numbers_for_upload(tmp_path):
    from aisynbiopipeline.workflows.region_mapping import (
        remap_copy_numbers_for_upload, coordinate_map_dir)
    base_gbk, anchor_gbk = _make_genomes(tmp_path)
    base_ref = base_gbk.name
    maps = tmp_path / "maps"
    build_coordinate_map(base_gbk, anchor_gbk, "ncbi").save(
        coordinate_map_dir(maps, base_ref, "ncbi", "v1"))
    df = pd.DataFrame([{"Refgenome": BASE_ID, "Region_start": 100, "Region_stop": 300}])
    out, cols = remap_copy_numbers_for_upload(
        df, base_ref, anchors={"ncbi": str(anchor_gbk)}, maps_dir=str(maps))
    assert out.loc[0, "ncbi_region_start"] == 100 and out.loc[0, "ncbi_region_stop"] == 300
    assert out.loc[0, "ncbi_region_map_status"] == "mapped"
    assert "ncbi_region_start" in cols


def test_remap_for_upload_missing_map_is_noop(tmp_path):
    from aisynbiopipeline.workflows.region_mapping import remap_mutations_for_upload
    df = pd.DataFrame([{"seq_id": "x", "position": 1, "type": "SNP"}])
    out, cols = remap_mutations_for_upload(
        df, "no_such_base.gbk", anchors={"ncbi": str(tmp_path / "anchor.gbk")},
        maps_dir=str(tmp_path / "maps"), build_if_missing=False)
    assert cols == [] and out is df   # unchanged -> upload proceeds without anchor cols


def test_bulk_update_by_rowid(tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE T(a TEXT, ncbi_position TEXT, remap_version TEXT)")
    con.executemany("INSERT INTO T(a) VALUES(?)", [("x",), ("y",), ("z",)])
    con.commit()
    # rowids are 1,2,3; update 1 and 3 only.
    updates = {1: {"ncbi_position": "100", "remap_version": "v1"},
               3: {"ncbi_position": "300", "remap_version": "v1"}}
    n = bulk_update_by_rowid(con, "T", updates, ["ncbi_position", "remap_version"])
    assert n == 2
    got = dict(con.execute("SELECT rowid, ncbi_position FROM T").fetchall())
    assert got[1] == "100" and got[3] == "300" and got[2] is None
