#!/usr/bin/env python3
"""Download an NCBI RefSeq GenBank and install it as an anchor reference genome.

Defaults to the A. baylyi ADP1 RefSeq chromosome ``NC_005966.1`` (the NCBI anchor
for the coordinate-remapping project), written into ``REF_GENOMES`` under the
filename configured as ``NCBI_ANCHOR`` (``NC_005966.gbk``).

Needs internet access (and, for the default output location, ``/storage``), so run
it in the real environment. NCBI asks that requests identify an email; pass
``--email`` or set ``NCBI_EMAIL`` (a default placeholder is used otherwise).

Usage:
    fetch_ncbi_reference.py [--accession NC_005966.1] [--out PATH] [--email you@lab.org] [--overwrite]
"""

from __future__ import annotations

import os
import sys
import argparse
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from Bio import Entrez, SeqIO

from aisynbiopipeline.workflows.reference_utils import load_workflow_config, get_ref_genomes_path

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
    logger.info('Starting fetch_ncbi_reference')
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Download an NCBI RefSeq GenBank anchor genome.')
    parser.add_argument('--accession', default='NC_005966.1', help='NCBI nucleotide accession.')
    parser.add_argument('--out', default=None,
                        help='Output .gbk path (default: REF_GENOMES/NCBI_ANCHOR).')
    parser.add_argument('--email', default=os.environ.get('NCBI_EMAIL', 'nspahr08@gmail.com'),
                        help='Contact email for NCBI Entrez (or set NCBI_EMAIL).')
    parser.add_argument('--api-key', default=os.environ.get('NCBI_API_KEY'),
                        help='Optional NCBI API key (or set NCBI_API_KEY).')
    parser.add_argument('--overwrite', action='store_true', help='Overwrite an existing output file.')
    return parser.parse_args()


def default_out() -> Path:
    config = load_workflow_config()
    return Path(get_ref_genomes_path()) / config.get('NCBI_ANCHOR', 'NC_005966.gbk')


def fetch(accession: str, out: Path, email: str, api_key: str | None, logger: logging.Logger) -> Path:
    import urllib.error

    Entrez.email = email
    if api_key:
        Entrez.api_key = api_key
    logger.info('Fetching %s from NCBI nuccore...', accession)
    try:
        handle = Entrez.efetch(db='nuccore', id=accession, rettype='gbwithparts', retmode='text')
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f'NCBI fetch failed ({exc}). Behind a TLS-intercepting proxy? Point OpenSSL at '
            f'your corporate CA bundle via SSL_CERT_FILE, e.g.\n'
            f'  SSL_CERT_FILE=/etc/ssl/certs/ca-bundle.crt {sys.argv[0]} ...\n'
            f'or download it manually with curl and pass --out:\n'
            f'  curl -s "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?'
            f'db=nuccore&id={accession}&rettype=gbwithparts&retmode=text" -o {out}'
        ) from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, 'w') as fh:
        fh.write(handle.read())
    handle.close()
    return out


def main() -> None:
    args = parse_args()
    logger = configure_logging()

    out = Path(args.out) if args.out else default_out()
    if out.exists() and not args.overwrite:
        raise FileExistsError(f'Output already exists (use --overwrite): {out}')

    fetch(args.accession, out, args.email, args.api_key, logger)

    # Validate the download parses as a single-record GenBank.
    record = SeqIO.read(str(out), 'genbank')
    n_features = len(record.features)
    logger.info('Wrote %s: id=%s, length=%d bp, %d features',
                out, record.id, len(record.seq), n_features)
    print(f'Wrote {out}: {record.id}, {len(record.seq)} bp, {n_features} features')


if __name__ == '__main__':
    main()
