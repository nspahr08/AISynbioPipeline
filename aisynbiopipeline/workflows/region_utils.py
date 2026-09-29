"""
Genomic region representation and export utilities for genome-browser
visualization (e.g. IGV via .bed files). Not tied to any particular data
source - a Breseq run, a reference-genome-wide scan, or any other process
producing (seq_id, start, stop) regions can all use this.

Regions are plain dicts: {'seq_id': str, 'start': int, 'stop': int,
'name': str?, 'score': float?, 'strand': str?}. start/stop are 1-based
inclusive, matching this codebase's other region conventions (e.g.
"seqid:start-stop" strings parsed by parse_region_string below).
"""

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Union


def parse_region_string(region: str) -> tuple:
    """Split a 'genome:start-stop' region string into (genome, start, stop).

    Returns (None, None, None) if the string cannot be parsed. Canonical
    implementation - Breseq._parse_region and breseq_summary_utils._parse_region
    delegate here (both used to duplicate this logic independently, unable to
    import from each other; this module has no dependency on either).
    """
    try:
        genome, coords = region.rsplit(':', 1)
        start_str, stop_str = coords.split('-')
        return genome, int(start_str), int(stop_str)
    except (ValueError, AttributeError):
        return None, None, None


def get_features_in_region(
    genbank_file: Union[str, Path],
    region: str,
) -> Dict[str, Dict[str, Any]]:
    """Retrieve all GenBank annotation features overlapping a region.

    A feature is included if its span overlaps the region at all (partial
    overlap counts, not just full containment) - e.g. for a duplicated or
    deleted region, this surfaces every gene affected by it, even ones only
    partially inside.

    Args:
        genbank_file: Path to a single-record GenBank file (loaded via
            Bio.SeqIO.read, matching reference_utils.py's convention - a
            multi-record file will raise).
        region: A 'genome:start-stop' region string (1-based inclusive),
            parsed via parse_region_string. 'genome' must match the GenBank
            record's name or id.

    Returns:
        Dict of {feature_id: feature_details}, one entry per overlapping
        feature. feature_id is the feature's 'locus_tag' qualifier if
        present, else its 'gene' qualifier, else '{type}_{start}' - with a
        '_{type}' (or further numeric) suffix appended on a collision (e.g.
        a gene and its CDS commonly share the same locus_tag, yielding
        'thrA' and 'thrA_CDS'). feature_details is {'type': str,
        'start': int, 'stop': int (1-based inclusive), 'strand': int|None,
        'qualifiers': dict} (qualifiers is Biopython's raw qualifiers dict,
        values as lists of strings).

    Raises:
        ValueError: If region cannot be parsed, or its seq_id doesn't match
            the GenBank record.
    """
    from Bio import SeqIO

    genome, start, stop = parse_region_string(region)
    if genome is None:
        raise ValueError(f"Could not parse region string: {region!r}")

    record = SeqIO.read(genbank_file, "genbank")
    if genome not in (record.name, record.id):
        raise ValueError(
            f"Region seq_id {genome!r} does not match GenBank record "
            f"name/id ({record.name!r}/{record.id!r})"
        )

    features: Dict[str, Dict[str, Any]] = {}
    for feature in record.features:
        feature_start = int(feature.location.start) + 1  # 0-based -> 1-based
        feature_stop = int(feature.location.end)  # end already inclusive in 1-based

        if feature_stop < start or feature_start > stop:
            continue  # no overlap

        qualifiers = feature.qualifiers
        locus_tag = qualifiers.get('locus_tag', [None])[0]
        gene = qualifiers.get('gene', [None])[0]
        feature_id = locus_tag or gene or f"{feature.type}_{feature_start}"

        if feature_id in features:
            candidate = f"{feature_id}_{feature.type}"
            suffix = 2
            while candidate in features:
                candidate = f"{feature_id}_{feature.type}_{suffix}"
                suffix += 1
            feature_id = candidate

        features[feature_id] = {
            'type': feature.type,
            'start': feature_start,
            'stop': feature_stop,
            'strand': feature.location.strand,
            'qualifiers': dict(qualifiers),
        }

    return features


def dataframe_to_regions(
    df,
    seq_id_col: str = 'seq_id',
    start_col: str = 'start',
    stop_col: str = 'stop',
    name_col: Optional[str] = None,
    score_col: Optional[str] = None,
    strand_col: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Convert a DataFrame's rows into region dicts for write_bed().

    Column names are configurable since different sources name them
    differently (e.g. Breseq.get_junction_copy_numbers()'s 'seq_id'/'start'/
    'stop' vs. Breseq.format_copy_numbers()'s 'Refgenome'/'Region_start'/
    'Region_stop').
    """
    regions = []
    for _, row in df.iterrows():
        region: Dict[str, Any] = {
            'seq_id': row[seq_id_col],
            'start': int(row[start_col]),
            'stop': int(row[stop_col]),
        }
        if name_col is not None:
            region['name'] = row[name_col]
        if score_col is not None:
            region['score'] = row[score_col]
        if strand_col is not None:
            region['strand'] = row[strand_col]
        regions.append(region)
    return regions


def write_bed(
    regions: Iterable[Dict[str, Any]],
    output_path: Union[str, Path],
    track_name: Optional[str] = None,
    track_description: Optional[str] = None,
    sort: bool = True,
) -> Path:
    """Write region dicts to a BED file for viewing in a genome browser (e.g. IGV).

    Converts each region's 1-based inclusive (start, stop) to BED's 0-based
    half-open (chromStart, chromEnd). If only some regions set 'name'/'score'/
    'strand', missing earlier columns are filled with BED-valid placeholders
    ('.' for name, 0 for score) so the file stays well-formed (BED requires
    every row to have the same number of columns, and later optional columns
    can't be present without earlier ones). Sorted by (seq_id, start) by
    default for a sane browser display order.

    Args:
        regions: Iterable of region dicts (see module docstring for shape).
        output_path: Where to write the .bed file. Always explicit - this
            module has no notion of a run/folder structure to infer one from.
        track_name: Optional UCSC/IGV track "name" attribute (shown as the
            track's label when loaded).
        track_description: Optional UCSC/IGV track "description" attribute.
        sort: If True (default), sort rows by (seq_id, start) before writing.

    Returns:
        The output_path, as a Path.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    region_list = list(regions)
    if sort:
        region_list = sorted(region_list, key=lambda r: (r['seq_id'], r['start']))

    with open(output_path, 'w') as f:
        if track_name or track_description:
            header_parts = ['track']
            if track_name:
                header_parts.append(f'name="{track_name}"')
            if track_description:
                header_parts.append(f'description="{track_description}"')
            f.write(' '.join(header_parts) + '\n')

        for region in region_list:
            chrom_start = region['start'] - 1
            chrom_end = region['stop']
            fields = [str(region['seq_id']), str(chrom_start), str(chrom_end)]

            name = region.get('name')
            score = region.get('score')
            strand = region.get('strand')

            # BED requires every row to have the same column count, and a
            # later optional column can't appear without the earlier ones -
            # fill gaps with placeholders rather than produce a malformed file.
            if strand is not None and score is None:
                score = 0
            if (score is not None or strand is not None) and name is None:
                name = '.'

            if name is not None:
                fields.append(str(name))
            if score is not None:
                fields.append(str(int(round(min(1000, max(0, score))))))
            if strand is not None:
                fields.append(strand)

            f.write('\t'.join(fields) + '\n')

    return output_path


def junction_copy_numbers_to_bed(
    df,
    output_path: Union[str, Path],
    name_prefix: str = 'JC',
    track_name: Optional[str] = None,
) -> Path:
    """Write Breseq.get_junction_copy_numbers()'s output directly to a BED file.

    Each feature is named '{name_prefix}{junction_id}_CN{copy_number:.2f}'
    (e.g. 'JC12_CN3.05') so the junction and its copy number are visible
    directly in IGV without a separate score/color legend.

    Args:
        df: DataFrame as returned by Breseq.get_junction_copy_numbers()
            (columns: 'seq_id', 'start', 'stop', 'copy_number', 'junction_id',
            among others).
        output_path: Where to write the .bed file.
        name_prefix: Prefix for each feature's name label.
        track_name: Optional track name (defaults to 'junction_copy_numbers').

    Returns:
        The output_path, as a Path.
    """
    regions = []
    for _, row in df.iterrows():
        regions.append({
            'seq_id': row['seq_id'],
            'start': int(row['start']),
            'stop': int(row['stop']),
            'name': f"{name_prefix}{row['junction_id']}_CN{row['copy_number']:.2f}",
        })
    return write_bed(regions, output_path, track_name=track_name or 'junction_copy_numbers')
