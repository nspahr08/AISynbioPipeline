#!/usr/bin/env python3
"""Add anchor (NCBI / Neidle) coordinate columns to the Mutations table.

For each mutation, resolve its base genome (via ``Breseq_registry_ID`` ->
``Breseq_registry.reference``), load the cached (base -> anchor) coordinate map,
and translate the mutation's position + gene into each anchor frame. Results are
written as additive ``ncbi_*`` / ``neidle_*`` columns (plus ``remap_version``);
the primary breseq-derived columns are never modified.

Additive-safety: the anchor columns are registered in
``limsapi.database.HASH_EXCLUDED_PREFIXES`` / ``HASH_EXCLUDED_COLUMNS``, so filling
them does not change a row's identity hash (no duplicate inserts on re-upload).
The write is a single rowid-keyed ``executemany`` in one transaction -- fast, and
gentle on the shared /storage lock (unlike per-row update_rows).

Prereqs (run in the real env): maps built by ``build_coordinate_maps.py``, and the
anchor ``.gbk`` files present in REF_GENOMES.

Usage:
    remap_mutations.py [--seqorder TFMN2 ...] [--anchors ncbi neidle]
        [--version v1] [--dry-run]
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
    AnchorAnnotation, CoordinateMap, IdentityMap, coordinate_map_dir,
    remap_run_records, anchor_columns, bulk_update_by_rowid,
)

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

# Columns pulled from Mutations for remapping (plus rowid).
LOAD_COLUMNS = [
    'seq_id', 'position', 'position_start', 'position_end', 'insert_position',
    'gene_name', 'locus_tag', 'Breseq_registry_ID',
]


def configure_logging() -> logging.Logger:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    logger = logging.getLogger(__name__)
    logger.info('Starting remap_mutations')
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Add anchor coordinate columns to Mutations.')
    parser.add_argument('--seqorder', nargs='+', default=None,
                        help='Restrict to these Seqorder values (e.g. TFMN2 TFMN3).')
    parser.add_argument('--anchors', nargs='+', default=['ncbi', 'neidle'],
                        choices=['ncbi', 'neidle'])
    parser.add_argument('--version', default='v1', help='Coordinate-map version to use.')
    parser.add_argument('--dry-run', action='store_true', help='Report without writing.')
    return parser.parse_args()


def load_mutations(conn, seqorders) -> pd.DataFrame:
    cols = ['rowid'] + LOAD_COLUMNS
    sql = f'SELECT {", ".join(cols)} FROM "Mutations" WHERE deleted=0'
    params: list = []
    if seqorders:
        placeholders = ",".join("?" for _ in seqorders)
        sql += f' AND Seqorder IN ({placeholders})'
        params = list(seqorders)
    cur = conn.execute(sql, params)
    rows = cur.fetchall()
    return pd.DataFrame(rows, columns=cols)


def main() -> None:
    args = parse_args()
    logger = configure_logging()

    db = DatabaseManager()
    conn = db.get_connection()

    df = load_mutations(conn, args.seqorder)
    logger.info('Loaded %d mutation rows', len(df))
    if df.empty:
        print('No mutations to remap.')
        return

    # Map Breseq_registry_ID -> base reference .gbk filename.
    reg = query_to_dataframe('Breseq_registry')[['ID', 'reference']]
    id2ref = dict(zip(reg['ID'].astype(str), reg['reference'].astype(str)))
    df['reference'] = df['Breseq_registry_ID'].astype(str).map(id2ref)

    maps_dir = get_maps_dir()
    anchors = get_anchor_paths()
    anchor_files = {k: Path(p).name for k, p in anchors.items()}

    updates: dict = defaultdict(dict)
    status_counts: dict = {k: Counter() for k in args.anchors}
    missing_map_refs: dict = {k: set() for k in args.anchors}

    for anchor_key in args.anchors:
        anno = AnchorAnnotation(anchors[anchor_key])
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
                    missing_map_refs[anchor_key].add(ref)
                    continue
            remapped = remap_run_records(sub, cmap, anno, prefix=anchor_key)
            cols = anchor_columns(anchor_key)
            for rowid, rec in zip(sub['rowid'], remapped[cols].to_dict('records')):
                updates[rowid].update(rec)
                status_counts[anchor_key][rec[f'{anchor_key}_map_status']] += 1

    for anchor_key in args.anchors:
        logger.info('%s: statuses %s', anchor_key, dict(status_counts[anchor_key]))
        if missing_map_refs[anchor_key]:
            logger.warning('%s: no cached map for %d base genome(s): %s (run build_coordinate_maps)',
                           anchor_key, len(missing_map_refs[anchor_key]),
                           sorted(missing_map_refs[anchor_key]))

    write_cols = [c for k in args.anchors for c in anchor_columns(k)] + ['remap_version']
    for rowid in updates:
        updates[rowid]['remap_version'] = args.version

    if args.dry_run:
        logger.info('dry-run: would update %d rows across columns %s', len(updates), write_cols)
        print(f'remap_mutations dry-run: {len(updates)} rows; statuses='
              f'{ {k: dict(status_counts[k]) for k in args.anchors} }')
        return

    db.sync_schema('Mutations', {c: 'TEXT' for c in write_cols})
    n = bulk_update_by_rowid(conn, 'Mutations', updates, write_cols)
    logger.info('Wrote anchor columns on %d Mutations rows (version %s)', n, args.version)
    print(f'remap_mutations: wrote {n} rows')


if __name__ == '__main__':
    main()
