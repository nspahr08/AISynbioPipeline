#!/usr/bin/env python3
"""Build candidate rows for sub-libraries of a Library_candidates library.

Usage:
  build_sublibrary_candidates.py <sublibraries_txt> [--large-library NAME] [--output CSV]

Reads a text file listing sub-library membership, one line per sub-library:

  Library 1: 2, 20, 21, 28, 63, ...
  Library 2: 50, 56, 61, 69, ...

Each "Library N" becomes sub-library name "<large-library>_sub_N" (default
large library: verABLib_large). The numbers are Feature_number values that
must already exist in Library_candidates under the large library with
Feature_type == 'verA'.

The script builds a (Library, Feature_type='verA', Feature_number) table from
the text file, left-joins it with Library_candidates on (Feature_type,
Feature_number) where Library == <large-library>, then adds every verB row
from the large library to each sub-library (verB features are shared across
all sub-libraries). The result is written to a CSV for manual review. Nothing
is written to the database by this script - review the CSV, then load it with
db_update_library_candidates.py.
___________________________
My prompt:
My goal is to add information contained in /scratch1/fliu/hub_scratch/nspahr/tmp/sublibraries.txt to the database table Library_candidates. sublibraries.txt lists library names (e.g., verABLib_sub_1) followed by numbers. These numbers correspond to the numbers in the Feature_number column of library verABLib_large in the Library_candidates table. Make a table from these lists with columns Library and Feature_number. Then merge this table with Library_candidates on Feature_number where Library equals verABLib_large and write the output to a csv (same location as the sublibraries.txt file) for manual review. After I review it, you can add it to the database table.

Make a change to the script: The numbers in sublibraries.txt correspond to the numbers in the Feature_number column of library verABLib_large in the Library_candidates table where Library equals verABLib_large and Feature_type equals verA. So sub_df should also have the column Feature_type. Then do a left join with Library_candidates on Feature_type and Feature_number. To each sublibrary, add all verB candidates from verABLib_large. Everything else remains the same.
____________________________
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from limsapi.query import query_table


LINE_RE = re.compile(r'^\s*Library\s+(\d+)\s*:\s*(.+)$', re.IGNORECASE)

OUTPUT_COLUMNS = [
    'Library',
    'Feature_type',
    'Feature_number',
    'Feature_alias',
    'Feature_name',
    'Barcode',
    'Sequence',
    'AI_generated',
]


def parse_args():
    parser = argparse.ArgumentParser(
        description='Build sub-library candidate rows for manual review'
    )
    parser.add_argument('sublibraries_txt', help='Path to the sub-libraries text file')
    parser.add_argument(
        '--large-library',
        default='verABLib_large',
        help="Library_candidates.Library value to pull features from (default: verABLib_large)",
    )
    parser.add_argument(
        '--output',
        default=None,
        help='Output CSV path (default: <sublibraries_txt dir>/sublibrary_candidates_review.csv)',
    )
    return parser.parse_args()


def parse_sublibraries(path: Path, large_library: str) -> pd.DataFrame:
    """Parse the sub-libraries text file into a (Library, Feature_number) table."""
    # e.g. "verABLib_large" -> "verABLib", so sub-libraries are named
    # "verABLib_sub_1", "verABLib_sub_2", ... rather than "verABLib_large_sub_1".
    base_name = large_library[: -len('_large')] if large_library.endswith('_large') else large_library

    rows = []
    with open(path) as f:
        for lineno, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            match = LINE_RE.match(line)
            if not match:
                raise ValueError(f'{path}:{lineno}: could not parse line: {line!r}')
            sub_index, numbers_str = match.groups()
            sub_library = f'{base_name}_sub_{sub_index}'
            for num_str in numbers_str.split(','):
                num_str = num_str.strip()
                if not num_str:
                    continue
                rows.append({
                    'Library': sub_library,
                    'Feature_type': 'verA',
                    'Feature_number': str(int(num_str)),
                })
    return pd.DataFrame(rows, columns=['Library', 'Feature_type', 'Feature_number'])


def normalize_feature_number(value) -> str:
    """Normalize a Feature_number value to a plain integer string for merging."""
    text = str(value).strip()
    try:
        return str(int(text))
    except (TypeError, ValueError):
        return text


def main():
    args = parse_args()
    sublibraries_txt = Path(args.sublibraries_txt)

    if not sublibraries_txt.exists():
        raise FileNotFoundError(f'File not found: {sublibraries_txt}')

    output_path = (
        Path(args.output)
        if args.output
        else sublibraries_txt.parent / 'sublibrary_candidates_review.csv'
    )

    sub_df = parse_sublibraries(sublibraries_txt, args.large_library)
    print(f'Parsed {len(sub_df)} (Library, Feature_number) rows from {sublibraries_txt}')

    large_rows = query_table('Library_candidates', filters={'Library': args.large_library})
    if not large_rows:
        raise ValueError(
            f"No rows found in Library_candidates for Library == '{args.large_library}'"
        )
    large_df = pd.DataFrame(large_rows)
    large_df['Feature_number'] = large_df['Feature_number'].map(normalize_feature_number)
    large_df = large_df.drop(columns=['Library'])

    sub_df['Feature_number'] = sub_df['Feature_number'].map(normalize_feature_number)

    verA_matches = sub_df.merge(large_df, on=['Feature_type', 'Feature_number'], how='left')

    check_col = next(c for c in OUTPUT_COLUMNS if c not in ('Library', 'Feature_type', 'Feature_number'))
    missing = verA_matches[verA_matches[check_col].isna()]
    if not missing.empty:
        print(
            f"WARNING: {len(missing)} verA Feature_number(s) had no match in "
            f"Library_candidates for Library == '{args.large_library}': "
            f"{sorted(missing['Feature_number'].tolist(), key=int)}",
            file=sys.stderr,
        )

    # Every sub-library also gets all verB candidates from the large library,
    # since verB features are shared reference material rather than being
    # split across sub-libraries.
    verB_rows = large_df[large_df['Feature_type'] == 'verB']
    verB_matches = pd.concat(
        [verB_rows.assign(Library=sub_library) for sub_library in sub_df['Library'].unique()],
        ignore_index=True,
    )

    merged = pd.concat([verA_matches, verB_matches], ignore_index=True)
    merged = merged[[c for c in OUTPUT_COLUMNS if c in merged.columns]]
    merged.to_csv(output_path, index=False)
    print(f'Wrote {len(merged)} rows to {output_path} for manual review')


if __name__ == '__main__':
    main()
