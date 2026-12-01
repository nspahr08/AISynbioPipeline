#!/usr/bin/env python3
"""Upload sequencing data to a KBase Narrative from the command line.

This is a thin standalone wrapper over the Celery-agnostic KBase I/O workflow
(aisynbiopipeline.workflows.kbase_io), so uploads can be run by hand or from
cron without a running Celery worker + Redis. It mirrors the ergonomics of
globus_transfer.py, but KBase tokens are long-lived so there is no OAuth login
flow: you create a token once and store it (see credentials/README.md).

A KBase Narrative *is* a Workspace; uploading an object into a workspace makes
it appear in that Narrative's data panel. Open your Narrative in the browser:
the URL is https://narrative.kbase.us/narrative/<NNNNN> where <NNNNN> is the
numeric workspace id; the workspace *name* is usually
<username>:narrative_<timestamp>. Pass either to --workspace.

Uploads go straight to the KBase Blobstore via KBUtilLib (no staging area, no
ee2 job, no Globus) and save a KBaseFile.PairedEndLibrary into the workspace.

Subcommands:

  check     Verify the token authenticates and the target workspace is
            accessible. Prints the workspace id/name. Run this first.

  upload    Upload a FASTQ reads file (and its R2 mate, if present) into a
            workspace as a KBase Reads object.

  batch     Upload every clean <stem>_R1/<stem>_R2 pair in a flat directory.

Setup (one time):
  1. Log into https://narrative.kbase.us -> your name -> Developer Tokens.
  2. Create a token and copy the string.
  3. Put it in credentials/kbase.json as {"KBASE_TOKEN": "<token>"}
     (or export KBASE_TOKEN=<token>), then: chmod 600 credentials/kbase.json
  4. python kbase_transfer.py check --workspace <id>
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# Add workspace root to path so aisynbiopipeline can be imported.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from aisynbiopipeline.workflows.kbase_io import (
    upload_reads_to_kbase,
    upload_reads_batch,
    make_reads_util,
    get_default_workspace,
)

LOG_FILE = Path(__file__).resolve().parent / 'pipeline.log'


def configure_logging():
    """Set up logging to the shared pipeline log and the console (append-only)."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.touch(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()],
    )
    return logging.getLogger(__name__)


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description='Upload sequencing data to a KBase Narrative',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = parser.add_subparsers(dest='command', required=True)

    # check -------------------------------------------------------------
    p_check = sub.add_parser('check', help='Verify the KBase token and workspace access')
    p_check.add_argument(
        '--workspace', default=None,
        help='Workspace name or numeric id to verify access against (defaults to '
             'KBASE_DEFAULT_WORKSPACE from credentials/kbase.json)',
    )

    # upload ------------------------------------------------------------
    p_up = sub.add_parser('upload', help='Upload a FASTQ reads file into a workspace')
    p_up.add_argument(
        '--workspace', default=None,
        help='Target workspace name or numeric id (defaults to '
             'KBASE_DEFAULT_WORKSPACE from credentials/kbase.json)',
    )
    p_up.add_argument('--object-name', required=True, help='Name for the KBase Reads object')
    p_up.add_argument('--path', required=True, help='Path to the forward (R1) FASTQ file')
    p_up.add_argument(
        '--read-type', choices=['short', 'long'], default='short',
        help='short = paired-end Illumina (looks for an R2 mate); '
             'long = single-end Nanopore (default: short)',
    )
    p_up.add_argument('--library-name', required=True, help='Sequencing library name (for records)')
    p_up.add_argument('--sample-name', required=True, help='Sample name (for records)')

    # batch -------------------------------------------------------------
    p_batch = sub.add_parser(
        'batch',
        help='Upload every clean R1/R2 pair in a flat directory',
        description=(
            'Upload every read pair in a flat directory to one workspace. '
            'Input contract: a single flat directory (no subfolders) containing '
            'only paired FASTQs named "<stem>_R1.fastq.gz" and '
            '"<stem>_R2.fastq.gz"; each pair becomes a KBase PairedEndLibrary '
            'named "<stem>". If ANY file is unpaired or off-contract, nothing is '
            'uploaded (hard-stop). Files upload directly to the KBase Blobstore '
            '(no staging/ee2). Object names already present in the workspace are '
            'skipped, so the run is resumable. Pairs upload concurrently up to '
            '--jobs. Per-collection cleanup/renaming is a separate preprocessing '
            'step, not this command.'
        ),
    )
    p_batch.add_argument('--dir', required=True, help='Flat directory of clean <stem>_R1/<stem>_R2 pairs')
    p_batch.add_argument(
        '--workspace', default=None,
        help='Target workspace name or numeric id (defaults to '
             'KBASE_DEFAULT_WORKSPACE from credentials/kbase.json)',
    )
    p_batch.add_argument(
        '--read-type', choices=['short', 'long'], default='short',
        help='short = paired-end Illumina (default); long = Nanopore',
    )
    p_batch.add_argument('--library-name', required=True, help='Sequencing library name (for records)')
    p_batch.add_argument(
        '--jobs', type=int, default=4,
        help='Max pairs uploaded concurrently to the Blobstore (default: 4); '
             '--jobs 1 runs serially. A fresh client is used per worker.',
    )
    p_batch.add_argument(
        '--make-readsset', action='store_true',
        help='After uploading, group all libraries into one KBaseSets.ReadsSet',
    )
    p_batch.add_argument(
        '--dry-run', action='store_true',
        help='Report the pairs that would be uploaded without uploading anything',
    )

    return parser.parse_args()


def run_check(args, logger):
    """Confirm the token authenticates and the target workspace is accessible."""
    util = make_reads_util()  # raises if no token
    workspace = getattr(args, 'workspace', None) or get_default_workspace()
    if not workspace:
        logger.info('Token resolved; no workspace given to verify access against.')
        print('OK: KBase token resolved. Pass --workspace <id> to verify access.')
        return
    util.set_ws(workspace)
    logger.info('Workspace accessible: id=%s name=%s', util.ws_id, util.ws_name)
    print(f'OK: workspace {util.ws_id} ({util.ws_name}) accessible with your token.')


def run_upload(args, logger):
    """Upload one reads file into the target workspace."""
    workspace = args.workspace or get_default_workspace()
    if not workspace:
        logger.error(
            'No workspace given and no KBASE_DEFAULT_WORKSPACE set. Pass '
            '--workspace <name-or-id>.'
        )
        raise SystemExit(2)

    logger.info(
        'Uploading %s -> workspace %s as %s (%s reads)',
        args.path, workspace, args.object_name, args.read_type,
    )
    result = upload_reads_to_kbase(
        local_path=args.path,
        workspace=workspace,
        object_name=args.object_name,
        library_name=args.library_name,
        sample_name=args.sample_name,
        read_type=args.read_type,
    )

    if result.get('success'):
        logger.info('Upload succeeded: kbase_ref=%s', result.get('kbase_ref'))
        print(f"Uploaded: {result['kbase_ref']}")
    else:
        logger.error('Upload failed: %s', result.get('error'))
        print(f"FAILED: {result.get('error')}", file=sys.stderr)
        raise SystemExit(1)


def run_batch(args, logger):
    """Upload every clean read pair in a flat directory into one workspace."""
    workspace = args.workspace or get_default_workspace()
    if not workspace and not args.dry_run:
        logger.error(
            'No workspace given and no KBASE_DEFAULT_WORKSPACE set. Pass '
            '--workspace <name-or-id>.'
        )
        raise SystemExit(2)

    logger.info(
        'Batch %s: dir=%s workspace=%s (%s reads, jobs=%s)',
        'dry-run' if args.dry_run else 'upload', args.dir, workspace,
        args.read_type, args.jobs,
    )
    result = upload_reads_batch(
        directory=args.dir,
        workspace=workspace or '',
        library_name=args.library_name,
        read_type=args.read_type,
        dry_run=args.dry_run,
        jobs=args.jobs,
        make_readsset=args.make_readsset,
    )
    counts = result.get('counts', {})

    # Hard-stop: the directory was not a clean set of pairs. Nothing uploaded.
    if not result.get('success') and result.get('problems'):
        logger.error('Batch rejected: %s', result.get('error'))
        print(f"HARD-STOP: {result.get('error')}", file=sys.stderr)
        print(f"Problem files ({len(result['problems'])}):", file=sys.stderr)
        for p in result['problems']:
            print(f"  - {p['stem']}: {p['error']}", file=sys.stderr)
        raise SystemExit(3)

    if args.dry_run:
        print(f"DRY RUN: {counts.get('total_pairs', 0)} clean pair(s) found in {args.dir}")
        for p in result.get('plan', []):
            mark = ' [already uploaded]' if p['already_uploaded'] else ''
            print(f"  {p['object_name']}{mark}")
            print(f"      R1: {p['r1']}")
            print(f"      R2: {p['r2']}")
        print(
            f"Summary: would_upload="
            f"{counts.get('total_pairs', 0) - counts.get('skipped_already', 0)} "
            f"already_uploaded={counts.get('skipped_already', 0)}"
        )
        return

    # Real run summary.
    for u in result.get('uploaded', []):
        logger.info('Uploaded %s -> %s', u['object_name'], u['kbase_ref'])
    for s in result.get('skipped_already', []):
        logger.info('Skipped (already uploaded) %s -> %s', s['object_name'], s['kbase_ref'])
    for f in result.get('failed', []):
        logger.error('Failed %s: %s', f['object_name'], f['error'])

    print(
        f"Done: uploaded={counts.get('uploaded', 0)} "
        f"skipped_already={counts.get('skipped_already', 0)} "
        f"failed={counts.get('failed', 0)} "
        f"(of {counts.get('total_pairs', 0)} pairs)"
    )
    if result.get('readsset_ref'):
        logger.info('Created ReadsSet: %s', result['readsset_ref'])
        print(f"ReadsSet: {result['readsset_ref']}")
    elif result.get('readsset_error'):
        logger.error('ReadsSet creation failed: %s', result['readsset_error'])
        print(f"ReadsSet FAILED: {result['readsset_error']}", file=sys.stderr)
    if counts.get('failed', 0):
        raise SystemExit(1)


def main():
    """Main entry point."""
    args = parse_args()
    logger = configure_logging()

    try:
        if args.command == 'check':
            run_check(args, logger)
        elif args.command == 'upload':
            run_upload(args, logger)
        elif args.command == 'batch':
            run_batch(args, logger)
    except Exception as exc:
        logger.error('KBase error: %s', exc)
        print(f'ERROR: {exc}', file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
