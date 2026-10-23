#!/usr/bin/env python3
"""Add anchor (NCBI / Neidle) coordinates to the Copy_numbers table.

Copy-number region bounds (``Region_start`` / ``Region_stop`` on contig
``Refgenome``) are stored relative to the base genome breseq ran against. This
translates each region's endpoints into the anchor frame(s), writing additive
``{anchor}_region_seq_id / _region_start / _region_stop / _region_map_status``
columns (+ ``remap_version``). A region whose two endpoints don't land on one
collinear anchor span (a large indel between them) is flagged
``spans_breakpoint`` rather than given a bogus span.

Same additive-safety and single-transaction write as remap_mutations. Needs maps
from build_coordinate_maps.py; run in the real env.

Usage:
    remap_copy_numbers.py [--seqorder TFMN2 ...] [--anchors ncbi neidle] [--version v1] [--dry-run]
"""

from __future__ import annotations

import sys
import argparse
import logging
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pandas as pd

from aisynbiopipeline.limsapi.database import DatabaseManager
from aisynbiopipeline.limsapi.query import query_to_dataframe
from aisynbiopipeline.workflows.reference_utils import get_maps_dir, get_anchor_paths
from aisynbiopipeline.workflows.region_mapping import (
    CoordinateMap, IdentityMap, coordinate_map_dir, bulk_update_by_rowid,
    copy_number_anchor_columns, remap_copy_number_row,
)

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

LOAD_COLUMNS = ['Refgenome', 'Region_start', 'Region_stop', 'Breseq_registry_ID']


def configure_logging() -> logging.Logger:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    logger = logging.getLogger(__name__)
    logger.info('Starting remap_copy_numbers')
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Add anchor coordinates to Copy_numbers.')
    parser.add_argument('--seqorder', nargs='+', default=None)
    parser.add_argument('--anchors', nargs='+', default=['ncbi', 'neidle'], choices=['ncbi', 'neidle'])
    parser.add_argument('--version', default='v1')
    parser.add_argument('--dry-run', action='store_true')
    return parser.parse_args()


def load_copy_numbers(conn, seqorders) -> pd.DataFrame:
    cols = ['rowid'] + LOAD_COLUMNS
    sql = f'SELECT {", ".join(cols)} FROM "Copy_numbers" WHERE deleted=0'
    params: list = []
    if seqorders:
        sql += f' AND Seqorder IN ({",".join("?" for _ in seqorders)})'
        params = list(seqorders)
    return pd.DataFrame(conn.execute(sql, params).fetchall(), columns=cols)


def main() -> None:
    args = parse_args()
    logger = configure_logging()

    db = DatabaseManager()
    conn = db.get_connection()

    df = load_copy_numbers(conn, args.seqorder)
    logger.info('Loaded %d copy-number rows', len(df))
    if df.empty:
        print('No copy-number rows to remap.')
        return

    reg = query_to_dataframe('Breseq_registry')[['ID', 'reference']]
    id2ref = dict(zip(reg['ID'].astype(str), reg['reference'].astype(str)))
    df['reference'] = df['Breseq_registry_ID'].astype(str).map(id2ref)

    maps_dir = get_maps_dir()
    anchor_files = {k: Path(p).name for k, p in get_anchor_paths().items()}

    updates: dict = defaultdict(dict)
    status_counts = {k: Counter() for k in args.anchors}
    missing = {k: set() for k in args.anchors}

    for anchor_key in args.anchors:
        map_cache: dict = {}
        for ref, sub in df.groupby('reference', dropna=True):
            if ref in (None, '', 'nan'):
                continue
            if ref == anchor_files[anchor_key]:
                cmap = IdentityMap()
            else:
                if ref not in map_cache:
                    d = coordinate_map_dir(maps_dir, ref, anchor_key, args.version)
                    map_cache[ref] = CoordinateMap.load(d) if (d / 'blocks.csv').exists() else None
                cmap = map_cache[ref]
                if cmap is None:
                    missing[anchor_key].add(ref)
                    continue
            for rowid, row in zip(sub['rowid'], sub.to_dict('records')):
                rec = remap_copy_number_row(row, cmap, anchor_key)
                updates[rowid].update(rec)
                status_counts[anchor_key][rec[f'{anchor_key}_region_map_status']] += 1

    for anchor_key in args.anchors:
        logger.info('%s: statuses %s', anchor_key, dict(status_counts[anchor_key]))
        if missing[anchor_key]:
            logger.warning('%s: no cached map for %d base genome(s): %s',
                           anchor_key, len(missing[anchor_key]), sorted(missing[anchor_key]))

    write_cols = [c for k in args.anchors for c in copy_number_anchor_columns(k)] + ['remap_version']
    for rowid in updates:
        updates[rowid]['remap_version'] = args.version

    if args.dry_run:
        logger.info('dry-run: would update %d copy-number rows', len(updates))
        print(f'remap_copy_numbers dry-run: {len(updates)} rows; '
              f'statuses={ {k: dict(status_counts[k]) for k in args.anchors} }')
        return

    db.sync_schema('Copy_numbers', {c: 'TEXT' for c in write_cols})
    n = bulk_update_by_rowid(conn, 'Copy_numbers', updates, write_cols)
    logger.info('Wrote anchor coords on %d Copy_numbers rows', n)
    print(f'remap_copy_numbers: wrote {n} rows')


if __name__ == '__main__':
    main()
