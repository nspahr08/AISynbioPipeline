"""
Ingestion of hand-made spreadsheets.

Hand-made spreadsheets (CSV/Excel typed up by people) arrive with inconsistent
whitespace, mixed data types, stray empty columns, and the occasional missing
value.  This module parses such sheets, validates and reformats them against a
light-weight, per-sheet specification, and writes a cleaned copy back out next
to the original.

The design is intentionally additive: each kind of hand-made sheet gets a
``SpreadsheetSpec`` (a list of ``ColumnSpec`` entries) registered in ``SPECS``.
New sheets are supported by adding a new spec, not by touching the ingest logic.
If no spec is supplied, the sheet is still parsed and cleaned (whitespace
trimmed, types inferred) and a report is produced -- just without the
spec-driven validation.

Typical use::

    from aisynbiopipeline.workflows import spreadsheet_ingest as si

    result = si.ingest(
        "/path/to/TFMN7verAB_ampliconSeq_sampleSelection.csv",
        spec="amplicon_sample_selection",
    )
    print(result.report_text)        # unique-value / null summary + issues
    # cleaned file written to ..._cleaned.csv; report is printed, not saved

or from the command line::

    python -m aisynbiopipeline.workflows.spreadsheet_ingest \\
        /path/to/sheet.csv --spec amplicon_sample_selection
"""

import argparse
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

import pandas as pd


# ---------------------------------------------------------------------------
# Specification types
# ---------------------------------------------------------------------------

# Map our short dtype names to pandas-friendly handling.  Integers and booleans
# use pandas' nullable types so that a column can be a proper int while still
# tolerating missing cells (reported separately as nulls).
_DTYPES = {"str", "int", "float", "bool"}


@dataclass
class ColumnSpec:
    """Expected shape of a single column in a hand-made spreadsheet.

    Attributes
    ----------
    name : str
        Column header exactly as it should appear (after header whitespace is
        trimmed).
    dtype : str
        One of ``"str"``, ``"int"``, ``"float"``, ``"bool"``.
    required : bool
        If True, missing/empty cells in this column are reported as issues.
    allowed : sequence, optional
        If given, values outside this set are reported as issues.
    pattern : str, optional
        Regex (full-match) a string value must satisfy; violations are reported.
    min_value, max_value : number, optional
        Inclusive numeric bounds for ``int``/``float`` columns.
    strip : bool
        Trim leading/trailing whitespace from string cells (default True).
    """

    name: str
    dtype: str = "str"
    required: bool = False
    allowed: Optional[Sequence[Any]] = None
    pattern: Optional[str] = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    strip: bool = True

    def __post_init__(self):
        if self.dtype not in _DTYPES:
            raise ValueError(
                f"ColumnSpec '{self.name}': dtype must be one of {sorted(_DTYPES)}, "
                f"got '{self.dtype}'"
            )


@dataclass
class SpreadsheetSpec:
    """Specification for one kind of hand-made spreadsheet.

    Attributes
    ----------
    name : str
        Short identifier used to look the spec up in ``SPECS``.
    columns : list of ColumnSpec
        Expected columns, in no particular order.
    allow_extra_columns : bool
        If False, columns present in the sheet but not in the spec are reported.
    unique_keys : list of (list of str)
        Each entry is a set of column names whose combined value must be unique
        across rows. Rows that collide are reported as duplicates. Rows with any
        blank key component are skipped (missing values are reported separately
        by ``required`` checks).
    consistency_checks : list of callables
        Arbitrary cross-column checks. Each callable takes the cleaned dataframe
        and returns a list of issue strings. Use the ``well_consistency_check``
        factory for plate well/row/column agreement.
    description : str
        Human-readable note about where this sheet comes from.
    """

    name: str
    columns: List[ColumnSpec]
    allow_extra_columns: bool = True
    unique_keys: List[Sequence[str]] = field(default_factory=list)
    consistency_checks: List[Callable[[pd.DataFrame], List[str]]] = field(
        default_factory=list
    )
    description: str = ""

    def column(self, name: str) -> Optional[ColumnSpec]:
        for c in self.columns:
            if c.name == name:
                return c
        return None


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------


@dataclass
class IngestResult:
    """Outcome of an ingest run."""

    dataframe: pd.DataFrame
    issues: List[str] = field(default_factory=list)
    report_text: str = ""
    unique_counts: Dict[str, int] = field(default_factory=dict)
    source_path: Optional[Path] = None
    output_path: Optional[Path] = None

    @property
    def ok(self) -> bool:
        """True when no validation issues were found."""
        return not self.issues


# ---------------------------------------------------------------------------
# Core ingest logic
# ---------------------------------------------------------------------------


def _col_to_index(col_ref: str) -> int:
    """Convert a spreadsheet column reference ('A', 'B', ..., 'AA') to a 0-based index."""
    idx = 0
    for ch in col_ref:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def read_strict_xlsx(path: Union[str, Path], sheet: Union[int, str] = 0) -> pd.DataFrame:
    """Read a *strict*-OOXML (ISO conformance="strict") .xlsx that openpyxl can't.

    Some editors (notably Apple Numbers' "Export to Excel") write the ISO-strict
    OOXML variant, which openpyxl silently reads as having zero worksheets -- so
    ``pd.read_excel`` yields nothing. This reads the workbook's XML parts directly
    (shared strings + the chosen worksheet), placing each cell by its real column
    reference so blank cells don't shift later columns. The first row is used as
    the header (matching ``pd.read_excel`` defaults); blank headers become
    ``Unnamed: N``. Values are returned as strings/objects (no type coercion here;
    ``ingest`` handles that per-spec).

    Parameters
    ----------
    path : str or Path
        Path to the .xlsx file.
    sheet : int or str
        Worksheet to read -- 0-based position in workbook order, or the sheet name.
    """
    import zipfile
    from xml.etree import ElementTree as ET

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared: List[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")):
                shared.append("".join(t.text or "" for t in si.iter() if local(t.tag) == "t"))

        # Resolve worksheet order via workbook.xml -> rels Target.
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        rid_to_target = {r.get("Id"): r.get("Target") for r in rels}
        sheets = []  # (name, worksheet_path)
        for s in wb.iter():
            if local(s.tag) != "sheet":
                continue
            rid = next((v for k, v in s.attrib.items() if local(k) == "id"), None)
            target = rid_to_target.get(rid, "")
            target = target if target.startswith("xl/") else "xl/" + target.lstrip("/")
            sheets.append((s.get("name"), target))
        if not sheets:
            raise ValueError(f"No worksheets found in {path}")
        if isinstance(sheet, int):
            _, target = sheets[sheet]
        else:
            target = next((t for n, t in sheets if n == sheet), None)
            if target is None:
                raise KeyError(f"Sheet {sheet!r} not found in {path}; have {[n for n, _ in sheets]}")

        ws = ET.fromstring(z.read(target))
        grid: Dict[int, Dict[int, Any]] = {}
        max_col = -1
        for row in ws.iter():
            if local(row.tag) != "row":
                continue
            rnum = int(row.get("r"))
            for c in row:
                if local(c.tag) != "c":
                    continue
                ref = c.get("r", "")
                col_letters = "".join(ch for ch in ref if ch.isalpha())
                cidx = _col_to_index(col_letters)
                ctype = c.get("t")
                val: Any = None
                for child in c:
                    if local(child.tag) == "v":
                        val = child.text
                    elif local(child.tag) == "is":
                        val = "".join(t.text or "" for t in child.iter() if local(t.tag) == "t")
                if ctype == "s" and val is not None:
                    val = shared[int(val)]
                grid.setdefault(rnum, {})[cidx] = val
                max_col = max(max_col, cidx)

        if not grid:
            return pd.DataFrame()
        ordered_rows = sorted(grid)
        matrix = [[grid[r].get(c) for c in range(max_col + 1)] for r in ordered_rows]
        header_raw = matrix[0]
        header = [
            (str(h).strip() if h not in (None, "") else f"Unnamed: {i}")
            for i, h in enumerate(header_raw)
        ]
        return pd.DataFrame(matrix[1:], columns=header, dtype=object)


def _read_table(path: Path) -> pd.DataFrame:
    """Read a CSV or Excel file into strings (BOM-safe), preserving blanks.

    Everything is read as string first so that whitespace trimming happens
    before any type coercion -- otherwise pandas may silently coerce or choke
    on the raw, untrimmed values.
    """
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xls"}:
        # Excel: read all as object, keep empty cells as NaN. Fall back to a
        # direct strict-OOXML reader when openpyxl yields nothing (strict .xlsx).
        try:
            df = pd.read_excel(path, dtype=object)
            if df.shape[1] > 0:
                return df
        except Exception:
            pass
        return read_strict_xlsx(path)
    # CSV/TSV. utf-8-sig transparently strips a leading BOM if present.
    sep = "\t" if suffix in {".tsv", ".tab"} else ","
    return pd.read_csv(path, dtype=str, sep=sep, encoding="utf-8-sig", keep_default_na=True)


def _is_blank(series: pd.Series) -> pd.Series:
    """Boolean mask of cells that are NaN or empty/whitespace-only strings."""
    stripped = series.astype("string").str.strip()
    return series.isna() | stripped.isna() | (stripped == "")


def _coerce_column(series: pd.Series, col: ColumnSpec, issues: List[str]) -> pd.Series:
    """Trim whitespace and coerce a single column to its declared dtype.

    Coercion failures (e.g. a non-numeric value in an int column) are recorded
    in ``issues`` and left as NaN rather than raising, so that one bad cell does
    not abort ingestion of the whole sheet.
    """
    # Trim string cells first (skip genuine NaN).
    if col.strip:
        series = series.map(lambda v: v.strip() if isinstance(v, str) else v)
    # Normalise empty strings to NaN so they count as missing, not as a value.
    series = series.replace(r"^\s*$", pd.NA, regex=True)

    if col.dtype == "str":
        return series.astype("string")

    if col.dtype in {"int", "float"}:
        coerced = pd.to_numeric(series, errors="coerce")
        # A cell that was non-blank but failed to parse is a real problem.
        bad = coerced.isna() & ~_is_blank(series)
        for idx in series.index[bad]:
            issues.append(
                f"[{col.name}] row {idx + 2}: value {series[idx]!r} is not a valid "
                f"{col.dtype}"
            )
        if col.dtype == "int":
            # Nullable integer: keeps ints as ints while allowing missing cells.
            return coerced.astype("Int64")
        return coerced.astype("Float64")

    if col.dtype == "bool":
        truthy = {"true", "t", "yes", "y", "1"}
        falsy = {"false", "f", "no", "n", "0"}

        def to_bool(v):
            if not isinstance(v, str):
                return pd.NA
            lv = v.strip().lower()
            if lv in truthy:
                return True
            if lv in falsy:
                return False
            return pd.NA

        coerced = series.map(to_bool)
        bad = coerced.isna() & ~_is_blank(series)
        for idx in series.index[bad]:
            issues.append(
                f"[{col.name}] row {idx + 2}: value {series[idx]!r} is not a valid bool"
            )
        return coerced.astype("boolean")

    return series  # unreachable given _DTYPES check


def _validate_column(series: pd.Series, col: ColumnSpec, issues: List[str]) -> None:
    """Run required/allowed/pattern/range checks on an already-coerced column."""
    blank = _is_blank(series)

    if col.required:
        for idx in series.index[blank]:
            issues.append(f"[{col.name}] row {idx + 2}: required value is missing")

    present = series[~blank]

    if col.allowed is not None:
        allowed_set = set(col.allowed)
        bad = present[~present.isin(allowed_set)]
        for idx, val in bad.items():
            issues.append(
                f"[{col.name}] row {idx + 2}: value {val!r} not in allowed set "
                f"{sorted(map(str, allowed_set))}"
            )

    if col.pattern is not None and col.dtype == "str":
        rx = re.compile(col.pattern)
        for idx, val in present.items():
            if not rx.fullmatch(str(val)):
                issues.append(
                    f"[{col.name}] row {idx + 2}: value {val!r} does not match "
                    f"pattern /{col.pattern}/"
                )

    if col.dtype in {"int", "float"}:
        numeric = pd.to_numeric(present, errors="coerce")
        if col.min_value is not None:
            for idx in numeric.index[numeric < col.min_value]:
                issues.append(
                    f"[{col.name}] row {idx + 2}: value {series[idx]} < min "
                    f"{col.min_value}"
                )
        if col.max_value is not None:
            for idx in numeric.index[numeric > col.max_value]:
                issues.append(
                    f"[{col.name}] row {idx + 2}: value {series[idx]} > max "
                    f"{col.max_value}"
                )


def _check_unique_keys(
    df: pd.DataFrame, unique_keys: Sequence[Sequence[str]], issues: List[str]
) -> None:
    """Report rows that collide on any composite unique key."""
    for key in unique_keys:
        key = list(key)
        if not all(k in df.columns for k in key):
            missing = [k for k in key if k not in df.columns]
            issues.append(
                f"[duplicate] cannot check unique key {key}: missing column(s) {missing}"
            )
            continue
        # Only consider rows where every key component is present.
        present = pd.concat([~_is_blank(df[k]) for k in key], axis=1).all(axis=1)
        sub = df.loc[present, key]
        dup_mask = sub.duplicated(keep=False)
        for idx in sub.index[dup_mask]:
            vals = tuple(
                v.item() if hasattr(v, "item") else v
                for v in (df.loc[idx, k] for k in key)
            )
            issues.append(
                f"[duplicate] row {idx + 2}: duplicate {key} = {vals}"
            )


def well_consistency_check(
    well_col: str, row_col: str, column_col: str
) -> Callable[[pd.DataFrame], List[str]]:
    """Build a check that a plate well equals its row letter + column number.

    e.g. well ``"B2"`` must have row ``"B"`` and column ``2``. Rows with a blank
    or unparseable well are skipped (those are caught by the well's ``pattern``
    check).
    """

    def check(df: pd.DataFrame) -> List[str]:
        issues: List[str] = []
        if not all(c in df.columns for c in (well_col, row_col, column_col)):
            return issues
        for idx in df.index:
            well = df.at[idx, well_col]
            row = df.at[idx, row_col]
            col = df.at[idx, column_col]
            if pd.isna(well) or pd.isna(row) or pd.isna(col):
                continue
            m = re.fullmatch(r"([A-Za-z]+)(\d+)", str(well).strip())
            if not m:
                continue  # malformed well already reported by the pattern check
            well_row, well_col_num = m.group(1), int(m.group(2))
            if well_row != str(row):
                issues.append(
                    f"[consistency] row {idx + 2}: well {well!r} row-letter "
                    f"{well_row!r} != {row_col} {row!r}"
                )
            if well_col_num != int(col):
                issues.append(
                    f"[consistency] row {idx + 2}: well {well!r} column "
                    f"{well_col_num} != {column_col} {col}"
                )
        return issues

    return check


def _build_report(
    df: pd.DataFrame,
    issues: List[str],
    source_path: Path,
    spec: Optional[SpreadsheetSpec],
) -> str:
    """Render a short text report: per-column cardinality, nulls, and issues."""
    lines: List[str] = []
    lines.append("Spreadsheet ingest report")
    lines.append("=" * 60)
    lines.append(f"Source : {source_path}")
    lines.append(f"Spec   : {spec.name if spec else '(none - inferred)'}")
    lines.append(f"Rows   : {len(df)}")
    lines.append(f"Columns: {len(df.columns)}")
    lines.append("")
    lines.append("Per-column summary")
    lines.append("-" * 60)
    header = f"{'column':<34}{'dtype':<10}{'unique':>8}{'nulls':>8}"
    lines.append(header)
    for c in df.columns:
        blank = _is_blank(df[c])
        n_unique = df[c][~blank].nunique(dropna=True)
        n_null = int(blank.sum())
        lines.append(f"{str(c):<34}{str(df[c].dtype):<10}{n_unique:>8}{n_null:>8}")
    lines.append("")
    if issues:
        lines.append(f"Validation issues ({len(issues)})")
        lines.append("-" * 60)
        lines.extend(issues)
    else:
        lines.append("Validation issues: none")
    lines.append("")
    return "\n".join(lines)


def ingest(
    path: Union[str, Path],
    spec: Optional[Union[str, SpreadsheetSpec]] = None,
    suffix: str = "_cleaned",
    out_path: Optional[Union[str, Path]] = None,
    write: bool = True,
    print_report: bool = True,
) -> IngestResult:
    """Parse, validate, reformat, and (optionally) write back a hand-made sheet.

    The short per-column report is printed to stdout (never written to disk).
    Only the cleaned spreadsheet is written out.

    Parameters
    ----------
    path : str or Path
        Path to the input spreadsheet (``.csv``, ``.tsv``, ``.xlsx``, ``.xls``).
    spec : str or SpreadsheetSpec, optional
        A registered spec name (see ``SPECS``) or a ``SpreadsheetSpec`` instance.
        If omitted, the sheet is cleaned and reported without validation.
    suffix : str
        Appended to the stem of the cleaned output file (default ``"_cleaned"``).
    out_path : str or Path, optional
        Explicit path for the cleaned file. Defaults to the input directory with
        ``suffix`` applied.
    write : bool
        If False, the cleaned file is not written to disk (df/report still
        returned).
    print_report : bool
        If True (default), print the report to stdout. The report is always
        available on the returned result as ``report_text``.

    Returns
    -------
    IngestResult
        Cleaned dataframe, list of issues, rendered report, and output path.
    """
    src = Path(path)
    if not src.exists():
        raise FileNotFoundError(f"Spreadsheet not found: {src}")

    if isinstance(spec, str):
        if spec not in SPECS:
            raise KeyError(
                f"Unknown spec '{spec}'. Registered specs: {sorted(SPECS)}"
            )
        spec = SPECS[spec]

    df = _read_table(src)
    # Trim header whitespace regardless of spec.
    df.columns = [c.strip() if isinstance(c, str) else c for c in df.columns]

    issues: List[str] = []

    if spec is not None:
        # Column presence checks.
        present_cols = set(df.columns)
        expected = {c.name for c in spec.columns}
        for missing in sorted(expected - present_cols):
            issues.append(f"[schema] expected column '{missing}' is absent")
        if not spec.allow_extra_columns:
            for extra in sorted(present_cols - expected):
                issues.append(f"[schema] unexpected column '{extra}' present")

        # Coerce + validate each known column.
        for col in spec.columns:
            if col.name not in df.columns:
                continue
            df[col.name] = _coerce_column(df[col.name], col, issues)
            _validate_column(df[col.name], col, issues)

        # Trim any columns not covered by the spec (string-clean only).
        for c in df.columns:
            if spec.column(c) is None and df[c].dtype == object:
                df[c] = df[c].map(lambda v: v.strip() if isinstance(v, str) else v)

        # Cross-row and cross-column checks.
        _check_unique_keys(df, spec.unique_keys, issues)
        for check in spec.consistency_checks:
            issues.extend(check(df))
    else:
        # No spec: trim all string cells, leave types inferred by pandas.
        for c in df.columns:
            if df[c].dtype == object:
                df[c] = df[c].map(lambda v: v.strip() if isinstance(v, str) else v)

    unique_counts = {c: int(df[c][~_is_blank(df[c])].nunique()) for c in df.columns}
    report_text = _build_report(df, issues, src, spec)

    result = IngestResult(
        dataframe=df,
        issues=issues,
        report_text=report_text,
        unique_counts=unique_counts,
        source_path=src,
    )

    if print_report:
        print(report_text)

    if write:
        if out_path is not None:
            out = Path(out_path)
        else:
            out = src.with_name(f"{src.stem}{suffix}{src.suffix}")

        if out.suffix.lower() in {".xlsx", ".xls"}:
            df.to_excel(out, index=False)
        else:
            sep = "\t" if out.suffix.lower() in {".tsv", ".tab"} else ","
            df.to_csv(out, index=False, sep=sep)

        result.output_path = out

    return result


# ---------------------------------------------------------------------------
# Spec registry -- add new hand-made sheets here
# ---------------------------------------------------------------------------

# TFMN amplicon-seq sample selection sheet, e.g.
# TFMN7verAB_ampliconSeq_sampleSelection.csv
AMPLICON_SAMPLE_SELECTION = SpreadsheetSpec(
    name="amplicon_sample_selection",
    description="Hand-made amplicon-seq sample selection (robotic run -> seq order).",
    allow_extra_columns=True,
    # A physical sample is uniquely located by run + plate + well.
    unique_keys=[
        ["Robotic run", "Robotic run plate", "Robotic run plate well"],
    ],
    # The well label must agree with its separate row-letter and column-number.
    consistency_checks=[
        well_consistency_check(
            "Robotic run plate well",
            "Robotic run plate well row",
            "Robotic run plate well column",
        ),
    ],
    columns=[
        ColumnSpec("Robotic run", dtype="str", required=True),
        ColumnSpec("Robotic run plate", dtype="int", required=True, min_value=1),
        ColumnSpec(
            "Robotic run plate well",
            dtype="str",
            required=True,
            pattern=r"[A-H](?:[1-9]|1[0-2])",
        ),
        ColumnSpec(
            "Robotic run plate well row",
            dtype="str",
            required=True,
            allowed=list("ABCDEFGH"),
        ),
        ColumnSpec(
            "Robotic run plate well column",
            dtype="int",
            required=True,
            min_value=1,
            max_value=12,
        ),
        ColumnSpec("Tube label", dtype="str", required=True),
        ColumnSpec("Seqorder", dtype="str", required=False),
        ColumnSpec("Item code", dtype="str", required=False),
        ColumnSpec("Notes", dtype="str", required=False),
    ],
)

SPECS: Dict[str, SpreadsheetSpec] = {
    AMPLICON_SAMPLE_SELECTION.name: AMPLICON_SAMPLE_SELECTION,
}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest (parse, validate, reformat) a hand-made spreadsheet."
    )
    parser.add_argument("path", help="Path to the input spreadsheet (csv/tsv/xlsx).")
    parser.add_argument(
        "--spec",
        default=None,
        help=f"Registered spec name. One of: {sorted(SPECS)}. "
        "Omit to clean/report without validation.",
    )
    parser.add_argument("--suffix", default="_cleaned", help="Cleaned-file stem suffix.")
    parser.add_argument(
        "--no-write", action="store_true", help="Do not write output files."
    )
    args = parser.parse_args(argv)

    result = ingest(
        args.path,
        spec=args.spec,
        suffix=args.suffix,
        write=not args.no_write,
        print_report=True,
    )
    if result.output_path:
        print(f"Cleaned file: {result.output_path}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(_main())
