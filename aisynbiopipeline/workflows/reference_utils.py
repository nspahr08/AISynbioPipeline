import os
from pathlib import Path
import json
from Bio import SeqIO
from Bio.Seq import Seq


def list_reference_genomes() -> list:
    """List all available reference genomes."""
    return os.listdir(get_ref_genomes_path())


def load_workflow_config() -> dict:
    """Load workflows/config.json as a dict."""
    config_path = Path(__file__).parent / "config.json"
    with open(config_path, 'r') as f:
        return json.load(f)


def get_ref_genomes_path() -> str:
    """Get REF_GENOMES path from config.json file."""
    return load_workflow_config()['REF_GENOMES']


def get_maps_dir() -> str:
    """Get the coordinate-maps directory (MAPS_DIR) from config.json."""
    return load_workflow_config()['MAPS_DIR']


def get_anchor_paths() -> dict:
    """Return {'ncbi': path, 'neidle': path} for the two anchor genomes.

    Anchor filenames come from config (NCBI_ANCHOR / NEIDLE_ANCHOR) and are
    resolved against REF_GENOMES.
    """
    config = load_workflow_config()
    ref_dir = Path(config['REF_GENOMES'])
    return {
        'ncbi': str(ref_dir / config['NCBI_ANCHOR']),
        'neidle': str(ref_dir / config['NEIDLE_ANCHOR']),
    }


def genomic_region_from_features(genbank_file, feature1, feature2):
    """
    Given a GenBank file and two feature identifiers, return the genomic
    start and stop loci spanning both features.

    Parameters
    ----------
    genbank_file : str
        Path to GenBank file.
    feature1 : str
        Identifier for first feature (e.g., gene name or locus_tag).
    feature2 : str
        Identifier for second feature.

    Returns
    -------
    tuple[int, int]
        (start, stop) genomic coordinates (1-based, inclusive).

    Raises
    ------
    ValueError
        If one or both features are not found.
    """

    record = SeqIO.read(genbank_file, "genbank")

    feature_coords = {}

    for feature in record.features:
        qualifiers = feature.qualifiers

        # Collect all qualifier values into a flat list of strings
        qualifier_values = []
        for values in qualifiers.values():
            qualifier_values.extend(values)

        for target in (feature1, feature2):
            if target in qualifier_values and target not in feature_coords:
                start = int(feature.location.start) + 1  # convert to 1-based
                end = int(feature.location.end)          # end is already inclusive
                feature_coords[target] = (start, end)

    missing = {feature1, feature2} - feature_coords.keys()
    if missing:
        raise ValueError(f"Feature(s) not found in GenBank file: {', '.join(missing)}")

    starts, ends = zip(*feature_coords.values())
    return record.name, min(starts), max(ends)


def get_genome_length(genbank_file):
    record = SeqIO.read(genbank_file, "genbank")
    genome_length = len(record.seq)
    return genome_length


def get_sequence_from_region(genbank_file, start, stop):
    """
    Given a GenBank file and a start/stop locus, return the sequence
    spanning that region.

    Parameters
    ----------
    genbank_file : str
        Path to GenBank file.
    start : int
        Start locus (1-based, inclusive).
    stop : int
        Stop locus (1-based, inclusive).

    Returns
    -------
    str
        Sequence spanning the region [start, stop].
    """

    record = SeqIO.read(genbank_file, "genbank")
    return str(record.seq[start - 1:stop])


def get_region_from_sequence(genbank_file, sequence):
    """
    Given a GenBank file and a sequence, return the start and stop loci
    of the region matching that sequence.

    Searches both the forward strand and the reverse complement. If the
    match is on the reverse strand, start/stop are still reported relative
    to the forward strand (start < stop).

    Parameters
    ----------
    genbank_file : str
        Path to GenBank file.
    sequence : str
        Sequence to locate within the genome.

    Returns
    -------
    tuple[int, int]
        (start, stop) genomic coordinates (1-based, inclusive).

    Raises
    ------
    ValueError
        If the sequence is not found in the genome.
    """

    record = SeqIO.read(genbank_file, "genbank")
    genome_seq = str(record.seq)
    sequence = sequence.upper()

    index = genome_seq.upper().find(sequence)
    if index == -1:
        rc_sequence = str(Seq(sequence).reverse_complement())
        index = genome_seq.upper().find(rc_sequence)

    if index == -1:
        raise ValueError("Sequence not found in GenBank file.")

    start = index + 1  # convert to 1-based
    stop = index + len(sequence)
    return start, stop
