"""
Curated gene names for the LIMS ``Genes`` table.

Ellen Neidle's hand-curated spreadsheet
(``locus tags and genes A.-baylyi-ADP1 v2.xlsx``) carries a gene-name column
(column E, the NCBI/BioCyc-reconciled name with lab-preferred synonyms) keyed by
locus tag (column A, ``ACIAD_RS...``). This module extracts that column and
aligns it to the ``Genes`` table's ``ID`` (locus_tag) so it can be added as a new
``Gene_name_curated`` column.

Two downstream uses:
  * Write a CSV the user pastes into the Google Sheet ``Genes`` worksheet
    (``build_gene_name_curated_update``), adding the ``Gene_name_curated`` column.
  * Pull ``Genes.Gene_name_curated`` into the ``Mutations`` / ``Copy_numbers``
    tables, joined on the base-genome ``locus_tag`` (see
    ``pipeline/enrich_gene_names.py``).

The spreadsheet is strict-OOXML (openpyxl reads 0 sheets); it is parsed via
``spreadsheet_ingest.read_strict_xlsx``. The gene name and locus tag are read
*positionally* (the sheet's header row is not a clean set of column names), so
the column indices below match the v2 layout:
``A=locus_tag | B,C=BioCyc coords | D=(blank) | E=gene name | F=NCBI coord range``.
"""

from pathlib import Path
from typing import Union

import pandas as pd

from aisynbiopipeline.workflows.spreadsheet_ingest import read_strict_xlsx

# Positional columns in the v2 Excel (0-based), after the header row is consumed.
LOCUS_TAG_COL = 0   # column A
GENE_NAME_COL = 4   # column E
LOCUS_TAG_PREFIX = "ACIAD_RS"


def _clean(value) -> str:
    """Return a trimmed string, or '' for NaN/None."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(value).strip()


def extract_curated_gene_names(
    excel_path: Union[str, Path],
    locus_col: int = LOCUS_TAG_COL,
    name_col: int = GENE_NAME_COL,
    locus_prefix: str = LOCUS_TAG_PREFIX,
) -> pd.DataFrame:
    """Extract (locus_tag, gene_name) pairs from the curated Excel.

    Only rows whose locus tag starts with ``locus_prefix`` are kept. Where the
    gene-name cell merely repeats the locus tag (a placeholder, not a real
    symbol), the name is blanked -- the locus tag already lives in the Genes
    table's ``ID`` column, so a placeholder adds nothing.

    Returns a DataFrame with columns ``['locus_tag', 'gene_name']``.
    """
    df = read_strict_xlsx(excel_path, sheet=0)
    records = []
    for values in df.itertuples(index=False, name=None):
        locus = _clean(values[locus_col]) if locus_col < len(values) else ""
        name = _clean(values[name_col]) if name_col < len(values) else ""
        if not locus.startswith(locus_prefix):
            continue
        if name == locus:  # placeholder -> treat as no curated name
            name = ""
        records.append((locus, name))
    return pd.DataFrame(records, columns=["locus_tag", "gene_name"])


def build_gene_name_curated_update(
    genes_df: pd.DataFrame,
    excel_path: Union[str, Path],
    id_col: str = "ID",
    include_aliases: bool = True,
) -> pd.DataFrame:
    """Align curated gene names onto the Genes table rows.

    Produces a DataFrame in ``genes_df`` row order with:
      * ``ID``                -- the Genes table locus tag (join key),
      * ``Gene_name_curated`` -- curated name (blank where none / placeholder),
      * ``Aliases``           -- the existing Genes alias (review column), if present.

    The result is written to CSV for a by-hand Google Sheet update (the
    ``Genes`` worksheet is maintained there, not by code).
    """
    curated = extract_curated_gene_names(excel_path)
    name_map = dict(zip(curated["locus_tag"], curated["gene_name"]))

    ids = genes_df[id_col].astype(str)
    out = pd.DataFrame({id_col: ids.values})
    out["Gene_name_curated"] = [name_map.get(i, "") for i in ids]
    if include_aliases and "Aliases" in genes_df.columns:
        out["Aliases"] = genes_df["Aliases"].fillna("").astype(str).values
    return out


# ---------------------------------------------------------------------------
# Pulling curated names into data tables (Mutations / Copy_numbers)
# ---------------------------------------------------------------------------

CURATED_COLUMN = "gene_name_curated"


def build_curated_name_map(
    genes_df: pd.DataFrame,
    id_col: str = "ID",
    name_col: str = "Gene_name_curated",
) -> dict:
    """Map locus_tag -> curated gene name from the Genes table.

    Only non-blank curated names are included, so a lookup miss is unambiguous.
    Requires the Genes table to already carry ``Gene_name_curated`` (added by the
    by-hand Google Sheet update from ``build_gene_name_curated_update``).
    """
    if name_col not in genes_df.columns:
        raise KeyError(
            f"Genes table has no {name_col!r} column yet -- update the Google "
            f"Sheet Genes worksheet (see build_gene_name_curated_csv) and re-sync first."
        )
    name_map = {}
    for locus, name in zip(genes_df[id_col].astype(str), genes_df[name_col]):
        name = _clean(name)
        if name:
            name_map[locus] = name
    return name_map


def enrich_with_curated_names(
    records_df: pd.DataFrame,
    name_map: dict,
    locus_col: str,
    out_col: str = CURATED_COLUMN,
) -> pd.DataFrame:
    """Return a copy of ``records_df`` with a curated-gene-name column added.

    Joins on the base-genome ``locus_col`` (e.g. ``Mutations.locus_tag``). A row
    whose locus tag has no curated name (or whose locus_tag is blank/compound,
    e.g. an intergenic ``A/B`` pair) gets an empty string.
    """
    out = records_df.copy()
    out[out_col] = [name_map.get(_clean(v), "") for v in records_df[locus_col]]
    return out
