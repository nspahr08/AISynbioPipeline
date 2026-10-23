#!/usr/bin/env python3
"""Build and cache (base genome -> anchor) coordinate maps.

For every distinct base reference genome used in ``Breseq_registry`` (or a given
subset), builds a minimap2 coordinate map onto each anchor (NCBI ``NC_005966`` and
the lab ``ADP1_Neidle_CDM``) and caches it under ``MAPS_DIR`` for reuse by
``remap_mutations`` / ``remap_copy_numbers``. Maps are regenerable, so re-running
with ``--overwrite`` rebuilds them.

Needs ``/storage`` (REF_GENOMES, MAPS_DIR) and ``minimap2``; run in the real env.

Usage:
    build_coordinate_maps.py [--base REF.gbk ...] [--anchors ncbi neidle]
        [--version v1] [--preset asm5] [--overwrite]
"""

from __future__ import annotations

import sys
import argparse
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.limsapi.query import query_to_dataframe
from aisynbiopipeline.workflows.reference_utils import (
    get_ref_genomes_path, get_maps_dir, get_anchor_paths,
)
from aisynbiopipeline.workflows.region_mapping import build_coordinate_map, coordinate_map_dir

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'


def configure_logging() -> logging.Logger:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    logger = logging.getLogger(__name__)
    logger.info('Starting build_coordinate_maps')
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Build/cache base->anchor coordinate maps.')
    parser.add_argument('--base', nargs='+', default=None,
                        help='Base .gbk filename(s) to map (default: all distinct in Breseq_registry).')
    parser.add_argument('--anchors', nargs='+', default=['ncbi', 'neidle'],
                        choices=['ncbi', 'neidle'], help='Anchor(s) to map onto.')
    parser.add_argument('--version', default='v1', help='Mapping version tag (cache subdir).')
    parser.add_argument('--preset', default='asm5', help='minimap2 preset (asm5/asm10/asm20).')
    parser.add_argument('--overwrite', action='store_true', help='Rebuild existing maps.')
    return parser.parse_args()


def distinct_base_references() -> list:
    reg = query_to_dataframe('Breseq_registry')
    refs = reg['reference'].dropna().astype(str).str.strip()
    return sorted(r for r in refs.unique() if r)


def main() -> None:
    args = parse_args()
    logger = configure_logging()

    ref_dir = Path(get_ref_genomes_path())
    maps_dir = Path(get_maps_dir())
    anchors = get_anchor_paths()  # {'ncbi': path, 'neidle': path}
    anchor_files = {k: Path(p).name for k, p in anchors.items()}

    bases = args.base if args.base else distinct_base_references()
    logger.info('Base genomes: %d; anchors: %s; version: %s', len(bases), args.anchors, args.version)

    built = skipped = failed = 0
    for base_ref in bases:
        base_path = ref_dir / base_ref
        if not base_path.exists():
            logger.warning('Base genome not found, skipping: %s', base_path)
            failed += 1
            continue
        for anchor_key in args.anchors:
            if base_ref == anchor_files[anchor_key]:
                logger.info('%s is the %s anchor itself (identity); no map needed', base_ref, anchor_key)
                continue
            out_dir = coordinate_map_dir(maps_dir, base_ref, anchor_key, args.version)
            if (out_dir / 'blocks.csv').exists() and not args.overwrite:
                logger.info('Map exists, skipping (use --overwrite): %s', out_dir)
                skipped += 1
                continue
            try:
                cmap = build_coordinate_map(
                    base_path, anchors[anchor_key], anchor_name=anchor_key,
                    mapping_version=args.version, preset=args.preset,
                )
                cmap.save(out_dir)
                logger.info('Built %s -> %s: %d blocks, %d bp mapped -> %s',
                            base_ref, anchor_key, len(cmap.blocks),
                            cmap.meta.get('base_bp_mapped', 0), out_dir)
                built += 1
            except Exception as exc:
                logger.error('Failed %s -> %s: %s', base_ref, anchor_key, exc)
                failed += 1

    logger.info('Done build_coordinate_maps: built=%d skipped=%d failed=%d', built, skipped, failed)
    print(f'build_coordinate_maps: built={built} skipped={skipped} failed={failed}')


if __name__ == '__main__':
    main()
