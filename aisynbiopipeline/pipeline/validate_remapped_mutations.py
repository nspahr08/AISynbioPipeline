#!/usr/bin/env python3
"""Validate remapped mutations by re-encoding each SNP's amino-acid change.

For every SNP that carries codon info, confirm that the same change, re-encoded
against the anchor CDS at the remapped position, still produces the stored
amino-acid change. Classifies each mutation (verified / aa_mismatch /
ref_codon_mismatch / unverifiable) and writes a per-mutation report CSV plus a
summary. Insertions, deletions, structural variants, and intergenic SNPs are
reported as unverifiable with a reason.

Run after remap_mutations.py has populated the ``ncbi_*`` columns. Needs the NCBI
anchor ``.gbk`` in REF_GENOMES; run in the real env.

Usage:
    validate_remapped_mutations.py [--anchor ncbi] [--seqorder TFMN2 ...]
        [--out validation_report.csv]
"""

from __future__ import annotations

import sys
import argparse
import logging
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pandas as pd

from aisynbiopipeline.limsapi.query import query_to_dataframe
from aisynbiopipeline.workflows.reference_utils import get_anchor_paths
from aisynbiopipeline.workflows.region_mapping import SnpValidator

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'

# Mutation types that cannot be AA-validated (length-changing / structural).
UNVERIFIABLE_TYPES = {'INS', 'DEL', 'MOB', 'AMP', 'CON', 'INV', 'SUB'}


def configure_logging() -> logging.Logger:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    logger = logging.getLogger(__name__)
    logger.info('Starting validate_remapped_mutations')
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Validate remapped SNP amino-acid changes.')
    parser.add_argument('--anchor', default='ncbi', choices=['ncbi', 'neidle'])
    parser.add_argument('--seqorder', nargs='+', default=None)
    parser.add_argument('--out', default='validation_report.csv')
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    logger = configure_logging()

    prefix = args.anchor
    anchor_gbk = get_anchor_paths()[prefix]
    validator = SnpValidator(anchor_gbk)

    df = query_to_dataframe('Mutations')
    if args.seqorder and 'Seqorder' in df.columns:
        df = df[df['Seqorder'].isin(args.seqorder)]
    logger.info('Validating %d mutations against %s anchor', len(df), prefix)

    pos_col = f'{prefix}_position'
    seqid_col = f'{prefix}_seq_id'
    status_col = f'{prefix}_map_status'
    if pos_col not in df.columns:
        raise KeyError(f'{pos_col} not found -- run remap_mutations.py first.')

    reasons = Counter()
    records = []
    for _, m in df.iterrows():
        mtype = str(m.get('type', '')).strip()
        rec = {
            'Experiment': m.get('Experiment'), 'Seq_sample': m.get('Seq_sample'),
            'seq_id': m.get('seq_id'), 'position': m.get('position'), 'type': mtype,
            'gene_name': m.get('gene_name'), f'{prefix}_position': m.get(pos_col),
            f'{prefix}_gene_name': m.get(f'{prefix}_gene_name'),
        }
        map_status = str(m.get(status_col, '')).strip()
        if map_status and map_status != 'mapped':
            status, detail = 'unverifiable', f'map_status={map_status}'
        elif mtype != 'SNP':
            status, detail = 'unverifiable', f'type={mtype or "?"}'
        else:
            anchor_pos = m.get(pos_col)
            try:
                anchor_pos = int(float(anchor_pos))
            except (TypeError, ValueError):
                anchor_pos = None
            if anchor_pos is None:
                status, detail = 'unverifiable', 'no anchor position'
            else:
                try:
                    table = int(float(m.get('transl_table'))) if str(m.get('transl_table')).strip() else 11
                except (TypeError, ValueError):
                    table = 11
                strand_rel = m.get(f'{prefix}_strand_relative')
                try:
                    strand_rel = int(float(strand_rel))
                except (TypeError, ValueError):
                    strand_rel = 1
                status, detail = validator.validate(
                    str(m.get(seqid_col) or ''), anchor_pos, str(m.get('new_seq') or ''),
                    strand_rel, str(m.get('aa_ref_seq') or ''), str(m.get('aa_new_seq') or ''),
                    transl_table=table,
                )
        rec['validation_status'] = status
        rec['validation_detail'] = detail
        reasons[status] += 1
        records.append(rec)

    report = pd.DataFrame(records)
    out = Path(args.out)
    report.to_csv(out, index=False)

    total = len(report)
    verified = reasons.get('verified', 0)
    logger.info('Validation summary (%s anchor): %s', prefix, dict(reasons))
    logger.info('Report written to %s', out.resolve())
    print(f'validate_remapped_mutations ({prefix}): {total} mutations')
    for k, v in reasons.most_common():
        print(f'  {k}: {v}')
    flagged = report[report['validation_status'].isin(['aa_mismatch', 'ref_codon_mismatch'])]
    if not flagged.empty:
        print(f'  -> {len(flagged)} need human review (aa_mismatch / ref_codon_mismatch); see {out}')


if __name__ == '__main__':
    main()
