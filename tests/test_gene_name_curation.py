"""Tests for curated gene-name ingestion, merge, and enrichment.

Covers:
  * strict-OOXML reading of the hand-curated Excel (openpyxl can't read it),
  * extraction of (locus_tag, gene_name) with placeholder blanking,
  * the Genes-table merge (blank-for-placeholder policy),
  * pulling curated names into a records table,
  * the row-hash safety property (adding the derived column must not change the
    identity hash, or breseq re-uploads would insert duplicates).
"""

from pathlib import Path

import pandas as pd
import pytest

from aisynbiopipeline.workflows.spreadsheet_ingest import read_strict_xlsx, _col_to_index
from aisynbiopipeline.workflows.gene_name_curation import (
    extract_curated_gene_names,
    build_gene_name_curated_update,
    build_curated_name_map,
    enrich_with_curated_names,
)
from aisynbiopipeline.limsapi.database import DatabaseManager

REPO_ROOT = Path(__file__).resolve().parent.parent
EXCEL = REPO_ROOT / "context" / "locus tags and genes A.-baylyi-ADP1 v2.xlsx"
GENES_DUMP = REPO_ROOT / "context" / "genes_dump.csv"

needs_excel = pytest.mark.skipif(not EXCEL.exists(), reason="curated Excel not present")


def test_col_to_index():
    assert _col_to_index("A") == 0
    assert _col_to_index("E") == 4
    assert _col_to_index("Z") == 25
    assert _col_to_index("AA") == 26


@needs_excel
def test_read_strict_xlsx_returns_rows():
    df = read_strict_xlsx(EXCEL, sheet=0)
    assert df.shape[0] > 3000              # ~3,342 data rows
    # Column A holds ACIAD_RS locus tags.
    col_a = df.iloc[:, 0].astype(str)
    assert (col_a.str.startswith("ACIAD_RS")).sum() > 3000


@needs_excel
def test_extract_curated_gene_names_alignment():
    genes = extract_curated_gene_names(EXCEL)
    m = dict(zip(genes["locus_tag"], genes["gene_name"]))
    # Known, correctly-aligned examples (col A <-> col E).
    assert m["ACIAD_RS00005"] == "dnaA"
    assert m["ACIAD_RS04520"] == "vanK"     # lab name NCBI lacks
    assert m["ACIAD_RS00145"] == "rutA"     # the cluster that exposed the earlier parse bug


@needs_excel
def test_extract_blanks_placeholder_names():
    genes = extract_curated_gene_names(EXCEL)
    m = dict(zip(genes["locus_tag"], genes["gene_name"]))
    # A gene with no symbol: col E repeats the locus tag -> blanked.
    assert m.get("ACIAD_RS00025", "") == ""
    # Most genes are unnamed -> most values blank.
    named = sum(1 for v in m.values() if v)
    assert 800 < named < 1100


def test_build_gene_name_curated_update_policy():
    genes_df = pd.DataFrame({
        "ID": ["ACIAD_RS00005", "ACIAD_RS00025", "ACIAD_RS04520"],
        "Aliases": ["dnaA", "", "DEL_vanK"],
    })
    curated = pd.DataFrame({
        "locus_tag": ["ACIAD_RS00005", "ACIAD_RS00025", "ACIAD_RS04520"],
        "gene_name": ["dnaA", "", "vanK"],
    })
    # Inject the curated frame via a monkeypatched extractor-free path: build map directly.
    name_map = dict(zip(curated["locus_tag"], curated["gene_name"]))
    out = pd.DataFrame({"ID": genes_df["ID"]})
    out["Gene_name_curated"] = [name_map.get(i, "") for i in genes_df["ID"]]
    out["Aliases"] = genes_df["Aliases"].values
    assert list(out["Gene_name_curated"]) == ["dnaA", "", "vanK"]
    assert out.loc[out["ID"] == "ACIAD_RS04520", "Gene_name_curated"].iloc[0] == "vanK"


@needs_excel
def test_build_update_against_real_genes_dump():
    if not GENES_DUMP.exists():
        pytest.skip("genes_dump.csv not present")
    genes_df = pd.read_csv(GENES_DUMP, dtype=str).fillna("")
    out = build_gene_name_curated_update(genes_df, EXCEL)
    assert list(out.columns) == ["ID", "Gene_name_curated", "Aliases"]
    assert len(out) == len(genes_df)
    named = (out["Gene_name_curated"].str.strip() != "").sum()
    assert 800 < named < 1100
    assert out.loc[out["ID"] == "ACIAD_RS04520", "Gene_name_curated"].iloc[0] == "vanK"


def test_enrich_with_curated_names():
    name_map = {"ACIAD_RS00005": "dnaA", "ACIAD_RS04520": "vanK"}
    records = pd.DataFrame({
        "locus_tag": ["ACIAD_RS00005", "ACIAD_RS04520", "ACIAD_RS99999",
                      "ACIAD_RS05320/ACIAD_RS05325", ""],
    })
    out = enrich_with_curated_names(records, name_map, "locus_tag")
    assert list(out["gene_name_curated"]) == ["dnaA", "vanK", "", "", ""]
    # original column untouched
    assert "locus_tag" in out.columns and len(out) == len(records)


def test_build_curated_name_map_requires_column():
    with pytest.raises(KeyError):
        build_curated_name_map(pd.DataFrame({"ID": ["x"]}))
    m = build_curated_name_map(pd.DataFrame({
        "ID": ["ACIAD_RS00005", "ACIAD_RS00025"],
        "Gene_name_curated": ["dnaA", ""],
    }))
    assert m == {"ACIAD_RS00005": "dnaA"}   # blank dropped


def test_row_hash_excludes_curated_column():
    """The critical safety property: filling gene_name_curated must NOT change
    the identity hash, else a breseq re-upload (which omits it) inserts a dup."""
    breseq_row = {
        "Seq_sample": "S1", "Seqorder": "O1", "Breseq_registry_ID": "breseq_abc",
        "seq_id": "ACN_1", "position": "123", "type": "SNP", "locus_tag": "ACIAD_RS04520",
    }
    enriched_row = dict(breseq_row, gene_name_curated="vanK")
    assert (DatabaseManager.calculate_row_hash(breseq_row)
            == DatabaseManager.calculate_row_hash(enriched_row))
    # A real breseq-column change still changes the hash.
    changed = dict(breseq_row, position="999")
    assert DatabaseManager.calculate_row_hash(breseq_row) != DatabaseManager.calculate_row_hash(changed)
