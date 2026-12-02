"""
Python module for managing breseq command-line parameters and execution.

This module provides two main classes:
- Breseq_params: Manages breseq parameter settings
- Breseq: Manages breseq execution for samples
"""

import os
import re
import json
import hashlib
import logging
import subprocess
import shlex
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Dict, Any, Union
import csv
import zlib
import base64
from aisynbiopipeline.workflows.reference_utils import get_ref_genomes_path
from aisynbiopipeline.workflows.seq_folder_utils import (
    SeqOrder,
    Library,
    SeqSample,
    get_seqorders_path,
)
import shutil


def compare_gdiff(reference, out_file, gdiffs, format='HTML', preserve_evidence=False):
    reference = os.path.join(get_ref_genomes_path(), reference)
    compare_cmd = [
        'gdtools', 'ANNOTATE',
        '-r', reference,
        '-o', out_file,
        '-f', format,
    ] + gdiffs
    if preserve_evidence:
        compare_cmd.append('--preserve-evidence')
    subprocess.run(compare_cmd, check=True)
    return out_file

# This function is also in reference_utils.py. I am keeping it here because some old jupyter notebooks pull it from the breseq module.
def list_reference_genomes() -> list:
    """List all available reference genomes."""
    return os.listdir(get_ref_genomes_path())
    

def _get_libraries_path() -> str:
    """Get LIB_DIR path from config.json file."""
    config_path = Path(__file__).parent / "config.json"
    # Load configuration
    with open(config_path, 'r') as f:
        config = json.load(f)
        lib_dir_path = config['LIB_DIR']
    return lib_dir_path


def _convert_param_name_to_python(name: str) -> str:
    """Convert breseq parameter name to Python attribute name.
    
    Examples:
        --polymorphism-prediction -> polymorphism_prediction
        -r -> reference
        --read-min-length -> read_min_length
    """
    # Remove leading dashes
    name = name.lstrip('-')
    # Replace hyphens with underscores
    name = name.replace('-', '_')
    return name


def _convert_python_name_to_param(name: str) -> str:
    """Convert Python attribute name back to breseq parameter format.
    
    Examples:
        polymorphism_prediction -> --polymorphism-prediction
        reference -> -r
        read_min_length -> --read-min-length
    """
    # Special case for short flags
    if name == 'reference':
        return '-r'
    elif name == 'name':
        return '-n'
    elif name == 'num_processors':
        return '-j'
    elif name == 'output':
        return '-o'
    elif name == 'polymorphism_prediction':
        return '-p'
    elif name == 'nanopore':
        return '-x'
    elif name == 'contig_reference':
        return '-c'
    elif name == 'junction_only_reference':
        return '-s'
    elif name == 'targeted_sequencing':
        return '-t'
    elif name == 'header_genome_diff':
        return '-g'
    elif name == 'keep_intermediates':
        return '-k'
    else:
        # Convert underscores to hyphens and add double dash
        return '--' + name.replace('_', '-')


class Breseq_params:
    """Manages breseq command-line parameters.
    
    Required parameters:
        - reference: Reference genome file from REF_GENOMES folder
        - polymorphism_prediction (bool): Whether to use polymorphism mode
    
    All other parameters are optional with defaults from breseq documentation.
    """
    
    # Required parameters
    REQUIRED_PARAMS = ['reference', 'polymorphism_prediction']
    
    def __init__(self, reference: str,
                 polymorphism_prediction: bool,
                 **kwargs):
        """Initialize Breseq_params.
        
        Can be created from existing Breseq object or built by hand.
        If built by hand, all required parameters must be provided.
        
        Args:
            reference: Reference genome filename (must be in REF_GENOMES)
            polymorphism_prediction: Whether to use polymorphism mode (True/False)
            **kwargs: Any other breseq parameters
        """
        self._ref_genomes_path = get_ref_genomes_path()

        # Set required parameters
        self.reference = reference
        self.polymorphism_prediction = polymorphism_prediction
        
        # Set optional parameters with defaults
        self._set_defaults()
        
        # Set any additional parameters from kwargs
        for key, value in kwargs.items():
            setattr(self, key, value)
        
        # Validate if all required params are set
        self._validate_required()
    
    def _set_defaults(self):
        """Set default values for all optional parameters."""
        # Basic options
        self.name = None  # -n, DEFAULT=<none>
        self.num_processors = 24  # -j,--num-processors, DEFAULT=24
        
        # Read file options
        self.limit_fold_coverage = 0  # -l, DEFAULT=OFF
        self.aligned_sam = False  # --aligned-sam
        self.read_min_length = 18  # --read-min-length, DEFAULT=18
        self.read_max_same_base_fraction = 0.9  # --read-max-same-base-fraction, DEFAULT=0.9
        self.read_max_N_fraction = 0.5  # --read-max-N-fraction, DEFAULT=0.5
        self.long_read_trigger_length = 1000  # --long-read-trigger-length, DEFAULT=1000
        self.long_read_split_length = 200  # --long-read-split-length, DEFAULT=200
        self.long_read_distribute_remainder = False  # --long-read-distribute-remainder
        self.genbank_field_for_seq_id = None  # --genbank-field-for-seq-id, DEFAULT=AUTOMATIC
        
        # Reference file options
        self.contig_reference = None  # -c, DEFAULT=0
        self.junction_only_reference = []  # -s, can be multiple, DEFAULT=0
        self.targeted_sequencing = False  # -t
        self.user_evidence_gd = None  # --user-evidence-gd
        
        # Read alignment options
        self.minimum_mapping_quality = 0  # -m, DEFAULT=0
        self.base_quality_cutoff = 3  # -b, DEFAULT=3
        self.quality_score_trim = False  # --quality-score-trim
        self.require_match_length = 0  # --require-match-length, DEFAULT=0
        self.require_match_fraction = 0.9  # --require-match-fraction, DEFAULT=0.9
        self.maximum_read_mismatches = None  # --maximum-read-mismatches, DEFAULT=OFF
        
        # Bowtie2 options
        self.bowtie2_scoring = "--ma 1 --mp 3 --np 0 --rdg 2,3 --rfg 2,3 --ignore-quals"  # DEFAULT
        self.bowtie2_stage1 = "--local -i S,1,0.25 --score-min L,1,0.9 -k 2000"  # DEFAULT
        self.bowtie2_stage2 = "--local -i S,1,0.25 --score-min L,6,0.2 -k 2000"  # DEFAULT
        self.bowtie2_junction = "--local -i S,1,0.25 --score-min L,1,0.70 -k 2000"  # DEFAULT
        
        # Junction evidence options
        self.no_junction_prediction = False  # --no-junction-prediction
        self.junction_indel_split_length = 3  # --junction-indel-split-length, DEFAULT=3
        self.junction_alignment_pair_limit = 100000  # --junction-alignment-pair-limit, DEFAULT=100000
        self.junction_minimum_candidates = 100  # --junction-minimum-candidates, DEFAULT=100
        self.junction_maximum_candidates = 5000  # --junction-maximum-candidates, DEFAULT=5000
        self.junction_candidate_length_factor = 0.1  # --junction-candidate-length-factor, DEFAULT=0.1
        self.junction_minimum_candidate_pos_hash_score = 2  # DEFAULT=2
        self.junction_score_cutoff = 3.0  # --junction-score-cutoff, DEFAULT=3.0
        self.junction_minimum_pos_hash_score = None  # DEFAULT varies by mode
        self.junction_minimum_side_match = None  # DEFAULT varies by mode
        self.junction_minimum_pr_no_read_start_per_position = 0.1  # DEFAULT=0.1
        self.junction_allow_suboptimal_matches = False  # --junction-allow-suboptimal-matches
        
        # Missing coverage options
        self.deletion_coverage_seed_cutoff = 0  # DEFAULT=0
        self.deletion_coverage_propagation_cutoff = 0  # DEFAULT=0
        self.call_mutations_overlapping_MC = False  # --call-mutations-overlapping-MC
        
        # Consensus RA evidence options
        self.consensus_score_cutoff = 10  # DEFAULT=10
        self.consensus_frequency_cutoff = 0.8  # DEFAULT=0.8
        self.consensus_minimum_variant_coverage = 0  # DEFAULT=0
        self.consensus_minimum_total_coverage = 0  # DEFAULT=0
        self.consensus_minimum_variant_coverage_each_strand = 0  # DEFAULT=0
        self.consensus_minimum_total_coverage_each_strand = 0  # DEFAULT=0
        self.consensus_reject_indel_homopolymer_length = 0  # DEFAULT=OFF
        self.consensus_reject_surrounding_homopolymer_length = 0  # DEFAULT=OFF
        
        # Polymorphism RA evidence options
        self.polymorphism_score_cutoff = None  # DEFAULT varies by mode
        self.polymorphism_frequency_cutoff = None  # DEFAULT varies by mode
        self.polymorphism_minimum_variant_coverage = 0  # DEFAULT=0
        self.polymorphism_minimum_total_coverage = 0  # DEFAULT=0
        self.polymorphism_minimum_variant_coverage_each_strand = None  # DEFAULT varies by mode
        self.polymorphism_minimum_total_coverage_each_strand = 0  # DEFAULT=0
        self.polymorphism_bias_cutoff = 0  # DEFAULT=OFF
        self.polymorphism_no_indels = False  # --polymorphism-no-indels
        self.polymorphism_reject_indel_homopolymer_length = None  # DEFAULT varies by mode
        self.polymorphism_reject_surrounding_homopolymer_length = None  # DEFAULT varies by mode
        
        # Output options
        self.max_displayed_reads = 100  # DEFAULT=100
        self.brief_html_output = False  # --brief-html-output
        self.header_genome_diff = None  # -g
        self.no_javascript = False  # --no-javascript
        
        # Pipeline control options
        self.skip_RA_MC_prediction = False  # --skip-RA-MC-prediction
        self.skip_JC_prediction = False  # --skip-JC-prediction
        self.skip_MC_prediction = False  # --skip-MC-prediction
        
        # Debugging options
        self.keep_intermediates = False  # -k
        self.per_position_file = False  # --per-position-file
        self.junction_debug = False  # --junction-debug
        
        # Experimental options
        self.cnv = False  # --cnv
        self.cnv_tile_size = 500  # DEFAULT=500
        self.cnv_ignore_redundant = False  # --cnv-ignore-redundant
        
        # Nanopore preset (affects multiple parameters)
        self.nanopore = False  # -x
    
    def _validate_required(self):
        """Validate that all required parameters are set."""
        missing = []
        for param in self.REQUIRED_PARAMS:
            if not hasattr(self, param) or getattr(self, param) is None:
                missing.append(param)
        
        if missing:
            raise ValueError(f"Missing required parameters: {', '.join(missing)}")
    
    def _validate_reference(self, ref_file: str):
        """Validate that reference file exist in REF_GENOMES folder."""
        ref_genomes_path = Path(self._ref_genomes_path)
        if not ref_genomes_path.exists():
            raise FileNotFoundError(f"REF_GENOMES directory does not exist: {ref_genomes_path}")
        
        ref_path = ref_genomes_path / ref_file
        if not ref_path.exists():
            raise FileNotFoundError(
                f"Reference file '{ref_file}' not found in REF_GENOMES directory: {ref_genomes_path}"
            )

    def __setattr__(self, name: str, value):
        """Intercept setting of `reference` to validate existence.
        """
        if name == 'reference' and value is not None:
            self._validate_reference(value)
        super().__setattr__(name, value)
    
    def _get_all_params_dict(self) -> Dict[str, Any]:
        """Get all parameters as a dictionary for hashing."""
        params = {}
        for key in dir(self):
            # Skip private/internal attributes
            if key.startswith('_'):
                continue

            # Skip class-level properties/descriptors (e.g., @property "version_name")
            cls_attr = getattr(self.__class__, key, None)
            if isinstance(cls_attr, property):
                continue

            # Safely get the attribute value; some descriptors may raise on access
            try:
                value = getattr(self, key)
            except Exception:
                # If accessing the attribute raises, skip it
                continue

            # Skip callables (methods)
            if callable(value):
                continue

            # Skip None values for optional params (they use defaults)
            if value is not None:
                params[key] = value
        return params
    
    def _generate_version_hash(self) -> str:
        """Generate a hash from all parameter values for version naming."""
        params_dict = self._get_all_params_dict()
        # Sort by key for consistent hashing
        sorted_params = sorted(params_dict.items())
        # Convert to string representation
        params_str = json.dumps(sorted_params, sort_keys=True)
        # Generate hash
        hash_obj = hashlib.sha256(params_str.encode())
        # Return first 10 characters of hex digest
        return hash_obj.hexdigest()[:10]
    
    @property
    def version_name(self) -> str:
        """Get version name as a short unique hash based on params.

        Returns a short hash (first 10 hex chars of SHA-256). Full params
        are recorded in a registry file in the breseq_folder for recovery.
        """
        params_dict = self._get_all_params_dict()
        # Sort by key for consistent hashing
        sorted_params = sorted(params_dict.items())
        # Convert to string representation
        params_str = json.dumps(sorted_params, sort_keys=True)
        # Generate hash
        hash_obj = hashlib.sha256(params_str.encode())
        # Return first 10 characters of hex digest (unique and short)
        return 'breseq_' + hash_obj.hexdigest()[:10]
    
    def to_command_args(self) -> List[str]:
        """Convert parameters to breseq command-line arguments list.
        
        Returns:
            List of command-line arguments (without 'breseq' command itself)
        """
        args = []
        
        # Required parameters
        # -r reference (single)
        if getattr(self, 'reference', None):
            args.extend(['-r', os.path.join(self._ref_genomes_path, self.reference)])
        
        # -p polymorphism_prediction (flag)
        if self.polymorphism_prediction:
            args.append('-p')
        
        # Optional parameters (only include if not default)
        # -n name
        if self.name is not None and self.name:
            args.extend(['-n', self.name])

        # -j num_processors
        if self.num_processors != 24:
            args.extend(['-j', str(self.num_processors)])
        
        # Read file options
        if self.limit_fold_coverage > 0:
            args.extend(['-l', str(self.limit_fold_coverage)])
        
        if self.aligned_sam:
            args.append('--aligned-sam')
        
        if self.read_min_length != 18:
            args.extend(['--read-min-length', str(self.read_min_length)])
        
        if self.read_max_same_base_fraction != 0.9:
            args.extend(['--read-max-same-base-fraction', str(self.read_max_same_base_fraction)])
        
        if self.read_max_N_fraction != 0.5:
            args.extend(['--read-max-N-fraction', str(self.read_max_N_fraction)])
        
        if self.long_read_trigger_length != 1000:
            args.extend(['--long-read-trigger-length', str(self.long_read_trigger_length)])
        
        if self.long_read_split_length != 200:
            args.extend(['--long-read-split-length', str(self.long_read_split_length)])
        
        if self.long_read_distribute_remainder:
            args.append('--long-read-distribute-remainder')
        
        if self.genbank_field_for_seq_id:
            args.extend(['--genbank-field-for-seq-id', self.genbank_field_for_seq_id])
        
        # Reference file options
        if self.contig_reference:
            args.extend(['-c', self.contig_reference])
        
        if self.junction_only_reference:
            for ref in self.junction_only_reference:
                args.extend(['-s', ref])
        
        if self.targeted_sequencing:
            args.append('-t')
        
        if self.user_evidence_gd:
            args.extend(['--user-evidence-gd', self.user_evidence_gd])
        
        # Read alignment options
        if self.minimum_mapping_quality != 0:
            args.extend(['-m', str(self.minimum_mapping_quality)])
        
        if self.base_quality_cutoff != 3:
            args.extend(['-b', str(self.base_quality_cutoff)])
        
        if self.quality_score_trim:
            args.append('--quality-score-trim')
        
        if self.require_match_length != 0:
            args.extend(['--require-match-length', str(self.require_match_length)])
        
        if self.require_match_fraction != 0.9:
            args.extend(['--require-match-fraction', str(self.require_match_fraction)])
        
        if self.maximum_read_mismatches is not None:
            args.extend(['--maximum-read-mismatches', str(self.maximum_read_mismatches)])
        
        # Bowtie2 options (only if different from defaults)
        default_bowtie2_scoring = "--ma 1 --mp 3 --np 0 --rdg 2,3 --rfg 2,3 --ignore-quals"
        if self.bowtie2_scoring != default_bowtie2_scoring:
            args.extend(['--bowtie2-scoring', self.bowtie2_scoring])
        
        default_bowtie2_stage1 = "--local -i S,1,0.25 --score-min L,1,0.9 -k 2000"
        if self.bowtie2_stage1 != default_bowtie2_stage1:
            args.extend(['--bowtie2-stage1', self.bowtie2_stage1])
        
        default_bowtie2_stage2 = "--local -i S,1,0.25 --score-min L,6,0.2 -k 2000"
        if self.bowtie2_stage2 != default_bowtie2_stage2:
            args.extend(['--bowtie2-stage2', self.bowtie2_stage2])
        
        default_bowtie2_junction = "--local -i S,1,0.25 --score-min L,1,0.70 -k 2000"
        if self.bowtie2_junction != default_bowtie2_junction:
            args.extend(['--bowtie2-junction', self.bowtie2_junction])
        
        # Junction evidence options
        if self.no_junction_prediction:
            args.append('--no-junction-prediction')
        
        if self.junction_indel_split_length != 3:
            args.extend(['--junction-indel-split-length', str(self.junction_indel_split_length)])
        
        if self.junction_alignment_pair_limit != 100000:
            args.extend(['--junction-alignment-pair-limit', str(self.junction_alignment_pair_limit)])
        
        if self.junction_minimum_candidates != 100:
            args.extend(['--junction-minimum-candidates', str(self.junction_minimum_candidates)])
        
        if self.junction_maximum_candidates != 5000:
            args.extend(['--junction-maximum-candidates', str(self.junction_maximum_candidates)])
        
        if self.junction_candidate_length_factor != 0.1:
            args.extend(['--junction-candidate-length-factor', str(self.junction_candidate_length_factor)])
        
        if self.junction_minimum_candidate_pos_hash_score != 2:
            args.extend(['--junction-minimum-candidate-pos-hash-score', str(self.junction_minimum_candidate_pos_hash_score)])
        
        if self.junction_score_cutoff != 3.0:
            args.extend(['--junction-score-cutoff', str(self.junction_score_cutoff)])
        
        if self.junction_minimum_pos_hash_score is not None:
            args.extend(['--junction-minimum-pos-hash-score', str(self.junction_minimum_pos_hash_score)])
        
        if self.junction_minimum_side_match is not None:
            args.extend(['--junction-minimum-side-match', str(self.junction_minimum_side_match)])
        
        if self.junction_minimum_pr_no_read_start_per_position != 0.1:
            args.extend(['--junction-minimum-pr-no-read-start-per-position', str(self.junction_minimum_pr_no_read_start_per_position)])
        
        if self.junction_allow_suboptimal_matches:
            args.append('--junction-allow-suboptimal-matches')
        
        # Missing coverage options
        if self.deletion_coverage_seed_cutoff != 0:
            args.extend(['--deletion-coverage-seed-cutoff', str(self.deletion_coverage_seed_cutoff)])
        
        if self.deletion_coverage_propagation_cutoff != 0:
            args.extend(['--deletion-coverage-propagation-cutoff', str(self.deletion_coverage_propagation_cutoff)])
        
        if self.call_mutations_overlapping_MC:
            args.append('--call-mutations-overlapping-MC')
        
        # Consensus RA evidence options
        if self.consensus_score_cutoff != 10:
            args.extend(['--consensus-score-cutoff', str(self.consensus_score_cutoff)])
        
        if self.consensus_frequency_cutoff != 0.8:
            args.extend(['--consensus-frequency-cutoff', str(self.consensus_frequency_cutoff)])
        
        if self.consensus_minimum_variant_coverage != 0:
            args.extend(['--consensus-minimum-variant-coverage', str(self.consensus_minimum_variant_coverage)])
        
        if self.consensus_minimum_total_coverage != 0:
            args.extend(['--consensus-minimum-total-coverage', str(self.consensus_minimum_total_coverage)])
        
        if self.consensus_minimum_variant_coverage_each_strand != 0:
            args.extend(['--consensus-minimum-variant-coverage-each-strand', str(self.consensus_minimum_variant_coverage_each_strand)])
        
        if self.consensus_minimum_total_coverage_each_strand != 0:
            args.extend(['--consensus-minimum-total-coverage-each-strand', str(self.consensus_minimum_total_coverage_each_strand)])
        
        if self.consensus_reject_indel_homopolymer_length != 0:
            args.extend(['--consensus-reject-indel-homopolymer-length', str(self.consensus_reject_indel_homopolymer_length)])
        
        if self.consensus_reject_surrounding_homopolymer_length != 0:
            args.extend(['--consensus-reject-surrounding-homopolymer-length', str(self.consensus_reject_surrounding_homopolymer_length)])
        
        # Polymorphism RA evidence options
        if self.polymorphism_score_cutoff is not None:
            args.extend(['--polymorphism-score-cutoff', str(self.polymorphism_score_cutoff)])
        
        if self.polymorphism_frequency_cutoff is not None:
            args.extend(['--polymorphism-frequency-cutoff', str(self.polymorphism_frequency_cutoff)])
        
        if self.polymorphism_minimum_variant_coverage != 0:
            args.extend(['--polymorphism-minimum-variant-coverage', str(self.polymorphism_minimum_variant_coverage)])
        
        if self.polymorphism_minimum_total_coverage != 0:
            args.extend(['--polymorphism-minimum-total-coverage', str(self.polymorphism_minimum_total_coverage)])
        
        if self.polymorphism_minimum_variant_coverage_each_strand is not None:
            args.extend(['--polymorphism-minimum-variant-coverage-each-strand', str(self.polymorphism_minimum_variant_coverage_each_strand)])
        
        if self.polymorphism_minimum_total_coverage_each_strand != 0:
            args.extend(['--polymorphism-minimum-total-coverage-each-strand', str(self.polymorphism_minimum_total_coverage_each_strand)])
        
        if self.polymorphism_bias_cutoff != 0:
            args.extend(['--polymorphism-bias-cutoff', str(self.polymorphism_bias_cutoff)])
        
        if self.polymorphism_no_indels:
            args.append('--polymorphism-no-indels')
        
        if self.polymorphism_reject_indel_homopolymer_length is not None:
            args.extend(['--polymorphism-reject-indel-homopolymer-length', str(self.polymorphism_reject_indel_homopolymer_length)])
        
        if self.polymorphism_reject_surrounding_homopolymer_length is not None:
            args.extend(['--polymorphism-reject-surrounding-homopolymer-length', str(self.polymorphism_reject_surrounding_homopolymer_length)])
        
        # Output options
        if self.max_displayed_reads != 100:
            args.extend(['--max-displayed-reads', str(self.max_displayed_reads)])
        
        if self.brief_html_output:
            args.append('--brief-html-output')
        
        if self.header_genome_diff:
            args.extend(['-g', self.header_genome_diff])
        
        if self.no_javascript:
            args.append('--no-javascript')
        
        # Pipeline control options
        if self.skip_RA_MC_prediction:
            args.append('--skip-RA-MC-prediction')
        
        if self.skip_JC_prediction:
            args.append('--skip-JC-prediction')
        
        if self.skip_MC_prediction:
            args.append('--skip-MC-prediction')
        
        # Debugging options
        if self.keep_intermediates:
            args.append('-k')
        
        if self.per_position_file:
            args.append('--per-position-file')
        
        if self.junction_debug:
            args.append('--junction-debug')
        
        # Experimental options
        if self.cnv:
            args.append('--cnv')
        
        if self.cnv_tile_size != 500:
            args.extend(['--cnv-tile-size', str(self.cnv_tile_size)])
        
        if self.cnv_ignore_redundant:
            args.append('--cnv-ignore-redundant')
        
        # Nanopore preset
        if self.nanopore:
            args.append('-x')
        
        return args


def _params_to_encoded_version_name(params: Dict[str, Any], prefix: str = 'breseq_params_') -> str:
    """Encode params dict into a compact, filesystem-safe version name.

    Method: deterministic JSON -> zlib.compress -> urlsafe base64 (no padding).
    The resulting string is safe for most filesystems (URL-safe base64 uses
    only letters, digits, '-', '_').
    """
    # Deterministic JSON representation
    j = json.dumps(params, sort_keys=True, separators=(',', ':')).encode('utf-8')
    # Compress to reduce length
    compressed = zlib.compress(j, level=6)
    # URL-safe base64 encode and strip padding
    b64 = base64.urlsafe_b64encode(compressed).decode('ascii').rstrip('=')
    return prefix + b64


def _encoded_version_name_to_params(version_name: str, prefix: str = 'breseq_params_') -> Dict[str, Any]:
    """Decode a version_name produced by _params_to_encoded_version_name back to params dict.

    Raises ValueError if the prefix is wrong or decoding fails.
    """
    if not version_name.startswith(prefix):
        raise ValueError(f"version_name does not start with expected prefix '{prefix}'")
    b64 = version_name[len(prefix):]
    # Restore padding for base64
    padding = '=' * ((4 - len(b64) % 4) % 4)
    try:
        compressed = base64.urlsafe_b64decode(b64 + padding)
        j = zlib.decompress(compressed)
        return json.loads(j.decode('utf-8'))
    except Exception as e:
        raise ValueError(f"Failed to decode version_name: {e}") from e


# Mutation types considered actual mutations (as opposed to evidence records
# like RA/JC/MC/UN) when parsing a genome diff's JSON entries.
MUTATION_TYPES = {'SNP', 'SUB', 'DEL', 'INS', 'MOB', 'AMP', 'CON', 'INV'}
MIN_MUTATION_FREQUENCY = 0.05

# Window functions accepted by `igvtools count -f` (used by coverage_to_tdf).
VALID_IGVTOOLS_WINDOW_FUNCTIONS = {'mean', 'min', 'max', 'median', 'percentile10', 'percentile90'}

# Schema for the LIMS 'Mutations' table. Mirrors the schema in
# aisynbiopipeline/pipeline/db_update_mutations.py, which upserts the same
# table from a CSV file - keep the two in sync if either changes.
MUTATIONS_SCHEMA: Dict[str, str] = {
    'Experiment': 'TEXT',
    'Seq_sample': 'TEXT',
    'Seqorder': 'TEXT',
    'Breseq_registry_ID': 'TEXT',
    'seq_id': 'TEXT',
    'aa_new_seq': 'TEXT',
    'aa_position': 'INTEGER',
    'aa_ref_seq': 'TEXT',
    'codon_new_seq': 'TEXT',
    'codon_position': 'INTEGER',
    'codon_ref_seq': 'TEXT',
    'evidence_ids': 'INTEGER',
    'frequency': 'REAL',
    'gene_name': 'TEXT',
    'gene_position': 'TEXT',
    'gene_product': 'TEXT',
    'gene_strand': 'TEXT',
    'genes_inactivated': 'TEXT',
    'genes_overlapping': 'TEXT',
    'genes_promoter': 'TEXT',
    'id': 'INTEGER',
    'locus_tag': 'TEXT',
    'locus_tags_inactivated': 'TEXT',
    'locus_tags_overlapping': 'TEXT',
    'locus_tags_promoter': 'TEXT',
    'mutation_category': 'TEXT',
    'new_seq': 'TEXT',
    'position': 'INTEGER',
    'position_end': 'INTEGER',
    'position_start': 'INTEGER',
    'ref_seq': 'TEXT',
    'snp_type': 'TEXT',
    'type': 'TEXT',
    'codon_number': 'INTEGER',
    'codon_position_is_indeterminate': 'TEXT',
    'transl_table': 'INTEGER',
    'insert_position': 'INTEGER',
    'repeat_length': 'BOOLEAN',
    'repeat_new_copies': 'INTEGER',
    'repeat_ref_copies': 'INTEGER',
    'repeat_seq': 'TEXT',
    'size': 'TEXT',
    'multiple_polymorphic_SNPs_in_same_codon': 'TEXT',
}

# Columns actually populated when formatting mutations from a Breseq run
# (excludes 'Experiment', which is filled in separately, e.g. via LIMS sync).
MUTATIONS_REQUIRED_COLUMNS = [col for col in MUTATIONS_SCHEMA if col != 'Experiment']

# Schema for the LIMS 'Copy_numbers' table. Mirrors the schema in
# aisynbiopipeline/pipeline/db_update_copy_numbers.py - keep the two in sync.
COPY_NUMBER_SCHEMA: Dict[str, str] = {
    'Seqsample': 'TEXT NOT NULL',
    'Seqorder': 'TEXT',
    'Breseq_registry_ID': 'TEXT',
    'Refgenome': 'TEXT',
    'Refgenome_avg_cov': 'FLOAT',
    'Region_name': 'TEXT',
    'Region_start': 'INTEGER',
    'Region_stop': 'INTEGER',
    'Region_avg_cov': 'FLOAT',
    'Region_CN': 'FLOAT',
}
COPY_NUMBER_REQUIRED_COLUMNS = list(COPY_NUMBER_SCHEMA)

# Schema for the LIMS 'Breseq_registry' table. Unlike Mutations/Copy_numbers,
# this table is keyed purely by parameter set ('ID' = a run's version_name
# hash) with no Seq_sample/Seqorder columns - multiple samples run with
# identical Breseq_params share one row. Historically populated by manually
# pasting a params DataFrame into the LIMS Google Sheet and running
# sync_all_sheets() (see e.g. ChantyEASy_WGS_Processing.ipynb); no schema was
# ever defined in code, so this mirrors Breseq_params._set_defaults()'s
# fields (REQUIRED_PARAMS excluded - it's a class attribute artifact of
# _get_all_params_dict's dir()-based enumeration, not a real breseq param).
BRESEQ_REGISTRY_SCHEMA: Dict[str, str] = {
    'ID': 'TEXT',
    'reference': 'TEXT',
    'polymorphism_prediction': 'BOOLEAN',
    'polymorphism_frequency_cutoff': 'REAL',
    'limit_fold_coverage': 'REAL',
    'name': 'TEXT',
    'num_processors': 'INTEGER',
    'aligned_sam': 'BOOLEAN',
    'read_min_length': 'INTEGER',
    'read_max_same_base_fraction': 'REAL',
    'read_max_N_fraction': 'REAL',
    'long_read_trigger_length': 'INTEGER',
    'long_read_split_length': 'INTEGER',
    'long_read_distribute_remainder': 'BOOLEAN',
    'genbank_field_for_seq_id': 'TEXT',
    'contig_reference': 'TEXT',
    'junction_only_reference': 'TEXT',
    'targeted_sequencing': 'BOOLEAN',
    'user_evidence_gd': 'TEXT',
    'minimum_mapping_quality': 'INTEGER',
    'base_quality_cutoff': 'INTEGER',
    'quality_score_trim': 'BOOLEAN',
    'require_match_length': 'INTEGER',
    'require_match_fraction': 'REAL',
    'maximum_read_mismatches': 'INTEGER',
    'bowtie2_scoring': 'TEXT',
    'bowtie2_stage1': 'TEXT',
    'bowtie2_stage2': 'TEXT',
    'bowtie2_junction': 'TEXT',
    'no_junction_prediction': 'BOOLEAN',
    'junction_indel_split_length': 'INTEGER',
    'junction_alignment_pair_limit': 'INTEGER',
    'junction_minimum_candidates': 'INTEGER',
    'junction_maximum_candidates': 'INTEGER',
    'junction_candidate_length_factor': 'REAL',
    'junction_minimum_candidate_pos_hash_score': 'INTEGER',
    'junction_score_cutoff': 'REAL',
    'junction_minimum_pos_hash_score': 'INTEGER',
    'junction_minimum_side_match': 'INTEGER',
    'junction_minimum_pr_no_read_start_per_position': 'REAL',
    'junction_allow_suboptimal_matches': 'BOOLEAN',
    'deletion_coverage_seed_cutoff': 'REAL',
    'deletion_coverage_propagation_cutoff': 'REAL',
    'call_mutations_overlapping_MC': 'BOOLEAN',
    'consensus_score_cutoff': 'REAL',
    'consensus_frequency_cutoff': 'REAL',
    'consensus_minimum_variant_coverage': 'INTEGER',
    'consensus_minimum_total_coverage': 'INTEGER',
    'consensus_minimum_variant_coverage_each_strand': 'INTEGER',
    'consensus_minimum_total_coverage_each_strand': 'INTEGER',
    'consensus_reject_indel_homopolymer_length': 'INTEGER',
    'consensus_reject_surrounding_homopolymer_length': 'INTEGER',
    'polymorphism_score_cutoff': 'REAL',
    'polymorphism_minimum_variant_coverage': 'INTEGER',
    'polymorphism_minimum_total_coverage': 'INTEGER',
    'polymorphism_minimum_variant_coverage_each_strand': 'INTEGER',
    'polymorphism_minimum_total_coverage_each_strand': 'INTEGER',
    'polymorphism_bias_cutoff': 'REAL',
    'polymorphism_no_indels': 'BOOLEAN',
    'polymorphism_reject_indel_homopolymer_length': 'INTEGER',
    'polymorphism_reject_surrounding_homopolymer_length': 'INTEGER',
    'max_displayed_reads': 'INTEGER',
    'brief_html_output': 'BOOLEAN',
    'header_genome_diff': 'TEXT',
    'no_javascript': 'BOOLEAN',
    'skip_RA_MC_prediction': 'BOOLEAN',
    'skip_JC_prediction': 'BOOLEAN',
    'skip_MC_prediction': 'BOOLEAN',
    'keep_intermediates': 'BOOLEAN',
    'per_position_file': 'BOOLEAN',
    'junction_debug': 'BOOLEAN',
    'cnv': 'BOOLEAN',
    'cnv_tile_size': 'INTEGER',
    'cnv_ignore_redundant': 'BOOLEAN',
    'nanopore': 'BOOLEAN',
}
BRESEQ_REGISTRY_REQUIRED_COLUMNS = list(BRESEQ_REGISTRY_SCHEMA)


def format_registry_row(registry_id: str, params_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Build one 'Breseq_registry' row from an ID and its params dict.

    ``params_dict`` is an entry of a ``.breseq_params_registry.json`` file
    (or ``Breseq_params._get_all_params_dict()``). List values are
    JSON-encoded (SQLite can't store lists), 'REQUIRED_PARAMS' and any key
    not in BRESEQ_REGISTRY_SCHEMA are dropped, missing columns are None, and
    'polymorphism_frequency_cutoff' defaults to 0.05 when unset (the prior
    manual-upload convention).

    Two legacy on-disk spellings are normalized so every row looks the same:
    'reference' given as a full path is reduced to the .gbk filename (what
    the remap / coordinate-map scripts look up), and string values in
    BOOLEAN columns (e.g. polymorphism_prediction='pop', from runs that did
    pass -p) become True/False.
    """
    row = {col: None for col in BRESEQ_REGISTRY_REQUIRED_COLUMNS}
    for key, value in params_dict.items():
        if key not in row or key == 'ID':
            continue
        if isinstance(value, list):
            value = json.dumps(value)
        elif isinstance(value, str) and BRESEQ_REGISTRY_SCHEMA[key] == 'BOOLEAN':
            value = value.strip().lower() not in ('', '0', 'false', 'no', 'consensus')
        row[key] = value
    if isinstance(row['reference'], str):
        row['reference'] = os.path.basename(row['reference'])
    row['ID'] = registry_id
    if row['polymorphism_frequency_cutoff'] is None:
        row['polymorphism_frequency_cutoff'] = 0.05
    return row


class Breseq:
    """Manages breseq execution for a sample.
    
    Can be created from an existing run or for a new run.
    """
    
    def __init__(
        self,
        read_paths: Optional[List[str]|List[Path]] = None,
        params: Optional[Breseq_params] = None,
        breseq_folder: Optional[Path|str] = None
    ):
        """Initialize Breseq for a new run.
        
        Args:
            read_paths: Path to input read files
            params: Breseq_params object with all required parameters
        """
        if read_paths is None or params is None:
            raise ValueError("For new runs, both read_paths and params must be provided. "
                           "Use Breseq.from_existing() to load from existing run.")
        
        self.read_paths = [Path(x) for x in read_paths]
        for p in self.read_paths:
            if not p.exists():
                raise FileNotFoundError(f"Sample path does not exist: {p}")
        
        self.params = params
        self.params._validate_required()

        self.seqsample = self._infer_seqsample(self.read_paths)

        self.reference = self.params.reference
        self.reference_path = Path(get_ref_genomes_path()) / self.params.reference

        # Compute output folder. Derive the sample name by stripping the fastq
        # extension and any platform/read/stage suffix. Handles both Illumina
        # (_illumina_R1[_trimmed]) and Nanopore (_nanopore[_filtered]) naming;
        # the old code only stripped the Illumina trimmed suffix, which left the
        # full filename (incl. extension) as the folder name for Nanopore reads.
        read_name = os.path.basename(self.read_paths[0])
        sample_name = read_name
        for suffix in (
            "_illumina_R1_trimmed.fastq.gz", "_illumina_R2_trimmed.fastq.gz",
            "_illumina_R1.fastq.gz", "_illumina_R2.fastq.gz",
            "_nanopore_filtered.fastq.gz", "_nanopore.fastq.gz",
            "_R1_trimmed.fastq.gz", "_R2_trimmed.fastq.gz",
            "_R1.fastq.gz", "_R2.fastq.gz",
            ".fastq.gz", ".fastq",
        ):
            if read_name.endswith(suffix):
                sample_name = read_name[:-len(suffix)]
                break
        if not breseq_folder:
            breseq_folder = Path(self.read_paths[0]).parent.parent / 'breseq' / sample_name
        breseq_folder = Path(breseq_folder)
        self.breseq_folder = breseq_folder
        self.output_folder = breseq_folder / Path(self.params.version_name)
        self.exists = self.output_folder.exists() and (self.output_folder / 'output' / 'output.done').exists()
        self.gd_file = os.path.join(str(self.output_folder), 'data', 'output.gd')
        self.bam_path = Path(self.output_folder) / 'data' / 'reference.bam'
        self.title = os.path.basename(self.breseq_folder)
        # Per-instance cache of region average coverage values
        # Key: sanitized region string (e.g., "NC_005966_1_1000") -> float or None
        self.region_average_cov = {}
        try:
            self._load_region_average_cov()
        except Exception:
            # Non-fatal if BAM2COV tab files are missing or malformed
            pass

        # Average coverage for the run's reference (populated from data/summary.json)
        self.avg_coverage = None
        try:
            self._load_avg_coverage()
        except Exception:
            # Non-fatal if summary.json is missing or malformed
            pass
    
    @classmethod
    def from_existing(cls, output_folder: Union[str, Path]) -> 'Breseq':
        """Create Breseq object from existing breseq run.
        
        Args:
            output_folder: Path to breseq output folder (e.g., breseq_params_v1)
            
        Returns:
            Breseq object with parameters loaded from log.txt and summary.json
        """
        output_folder = Path(output_folder)
        
        # Find log.txt
        log_path = output_folder / 'output' / 'log.txt'

        # Find output.done
        done_path = output_folder / 'output' / 'output.done'
        if not done_path.exists():
            raise FileNotFoundError(f"Could not find output.done in {output_folder}")
        
        # summary.json is stored under data/ for this run
        summary_path = output_folder / 'data' / 'summary.json'
        
        # Parse parameters
        params = cls._parse_params_from_log(log_path)
        
        # If summary.json exists, use it to fill in missing parameters
        if summary_path.exists():
            cls._parse_params_from_summary(summary_path, params)
        
        # Infer read_paths from log.txt or output folder structure
        read_paths = cls._infer_read_paths(log_path, output_folder)
        
        # Create Breseq object
        breseq = cls.__new__(cls)
        breseq.read_paths = [Path(x) for x in read_paths]
        breseq.params = params
        try:
            breseq.seqsample = cls._infer_seqsample_from_output_folder(output_folder)
        except ValueError:
            breseq.seqsample = cls._infer_seqsample(breseq.read_paths)
        # Keep a copy of the reference on the Breseq object for easy
        # access.
        breseq.reference = breseq.params.reference
        breseq.reference_path = Path(get_ref_genomes_path()) / breseq.reference
        breseq.output_folder = output_folder
        breseq.breseq_folder = output_folder.parent
        breseq.gd_file = os.path.join(str(breseq.output_folder), 'data', 'output.gd')
        breseq.bam_path = Path(breseq.output_folder) / 'data' / 'reference.bam'
        breseq.title = os.path.basename(breseq.breseq_folder)

        breseq.exists = breseq.output_folder.exists() and (breseq.output_folder / 'output' / 'output.done').exists()
        # Initialize per-instance cache for region coverage, then eagerly
        # load any coverage already computed by a prior get_region_average_coverage() call.
        breseq.region_average_cov = {}
        try:
            breseq._load_region_average_cov()
        except Exception:
            # Non-fatal if BAM2COV tab files are missing or malformed
            print("Couldn't load region average coverage.")

        # Average coverage for the run's reference (populated from data/summary.json)
        breseq.avg_coverage = None
        try:
            breseq._load_avg_coverage()
        except Exception:
            # Non-fatal if summary.json is missing or malformed
            print("Couldn't parse average genome coverage.")

        # # Update the registry with this params mapping
        # breseq._update_registry()

        # Parse run time from output/summary.html if present
        summary_html = output_folder / 'output' / 'summary.html'
        run_time_minutes = None
        if summary_html.exists():
            try:
                with open(summary_html, 'r') as f:
                    html = f.read()
                # Look for Execution Times > Total (minutes)
                # Example: <td>Total</td><td>123.45</td>
                match = re.search(r'<b>Total</b></td>\s<td><b>(?:(\d+)&nbsp;hours?&nbsp;)?(?:(\d+)&nbsp;minutes?&nbsp;)?(?:(\d+)&nbsp;seconds?)?</b>', html)
                # match = re.search(r'<td>\s*Total\s*</td>\s*<td>([0-9.]+)</td>', html)
                if match:
                    if match.group(1):
                        hours = float(match.group(1))
                    else:
                        hours = 0
                    if match.group(2):
                        minutes = float(match.group(2))
                    else:
                        minutes = 0
                    if match.group(3):
                        seconds = float(match.group(3))
                    else:
                        seconds = 0
                    run_time_minutes = round(hours*60 + minutes + seconds/60)
            except Exception:
                run_time_minutes = None
        breseq.breseq_run_time_minutes = run_time_minutes

        return breseq
    
    def _get_registry_path(self) -> Path:
        """Get the registry file path: <breseq_folder>/.breseq_params_registry.json"""
        return Path(self.breseq_folder) / '.breseq_params_registry.json'

    def _load_registry(self) -> Dict[str, Any]:
        """Load registry from disk. Returns empty dict if not yet created."""
        registry_path = self._get_registry_path()
        if not registry_path.exists():
            return {}
        try:
            with open(registry_path, 'r') as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_registry(self, registry: Dict[str, Any]) -> None:
        """Save registry to disk."""
        registry_path = self._get_registry_path()
        with open(registry_path, 'w') as f:
            json.dump(registry, f, indent=2)

    def _update_registry(self) -> None:
        """Add/update current params in the registry with the current version_name hash."""
        version_hash = self.params.version_name
        params_dict = self.params._get_all_params_dict()
        registry = self._load_registry()
        # Store the hash -> params mapping
        registry[version_hash] = params_dict
        self._save_registry(registry)
    
    @staticmethod
    def _parse_params_from_log(log_path: Path) -> Breseq_params:
        """Parse breseq parameters from log.txt file.
        
        Args:
            log_path: Path to log.txt file
            
        Returns:
            Breseq_params object with parsed parameters
        """
        with open(log_path, 'r') as f:
            content = f.read()
        
        # Find the breseq command line
        # Look for line starting with "breseq"
        lines = content.split('\n')
        command_line = None
        for line in lines:
            if line.strip().startswith('breseq'):
                command_line = line.strip()
                break
        
        if not command_line:
            raise ValueError(f"Could not find breseq command in {log_path}")
        
        # Parse command line arguments
        # Use shlex to properly handle quoted arguments
        try:
            parts = shlex.split(command_line)
        except ValueError:
            # Fallback: simple split if shlex fails
            parts = command_line.split()
        
        # Remove 'breseq' command
        if parts[0] == 'breseq':
            parts = parts[1:]
        
        # Parse arguments into a dictionary
        args_dict = {}
        ref_genomes_path = get_ref_genomes_path()
        i = 0
        while i < len(parts):
            arg = parts[i]
            
            # Handle flags (no value)
            if arg in ['-p', '--polymorphism-prediction']:
                args_dict['polymorphism_prediction'] = True
                i += 1
            elif arg in ['-t', '--targeted-sequencing']:
                args_dict['targeted_sequencing'] = True
                i += 1
            elif arg in ['-x', '--nanopore']:
                args_dict['nanopore'] = True
                i += 1
            elif arg == '--aligned-sam':
                args_dict['aligned_sam'] = True
                i += 1
            elif arg == '--long-read-distribute-remainder':
                args_dict['long_read_distribute_remainder'] = True
                i += 1
            elif arg == '--quality-score-trim':
                args_dict['quality_score_trim'] = True
                i += 1
            elif arg == '--no-junction-prediction':
                args_dict['no_junction_prediction'] = True
                i += 1
            elif arg == '--junction-allow-suboptimal-matches':
                args_dict['junction_allow_suboptimal_matches'] = True
                i += 1
            elif arg == '--call-mutations-overlapping-MC':
                args_dict['call_mutations_overlapping_MC'] = True
                i += 1
            elif arg == '--polymorphism-no-indels':
                args_dict['polymorphism_no_indels'] = True
                i += 1
            elif arg == '--brief-html-output':
                args_dict['brief_html_output'] = True
                i += 1
            elif arg == '--no-javascript':
                args_dict['no_javascript'] = True
                i += 1
            elif arg in ['--skip-RA-MC-prediction', '--skip-RA-MC-prediction']:
                args_dict['skip_RA_MC_prediction'] = True
                i += 1
            elif arg == '--skip-JC-prediction':
                args_dict['skip_JC_prediction'] = True
                i += 1
            elif arg == '--skip-MC-prediction':
                args_dict['skip_MC_prediction'] = True
                i += 1
            elif arg in ['-k', '--keep-intermediates']:
                args_dict['keep_intermediates'] = True
                i += 1
            elif arg == '--per-position-file':
                args_dict['per_position_file'] = True
                i += 1
            elif arg == '--junction-debug':
                args_dict['junction_debug'] = True
                i += 1
            elif arg == '--cnv':
                args_dict['cnv'] = True
                i += 1
            elif arg == '--cnv-ignore-redundant':
                args_dict['cnv_ignore_redundant'] = True
                i += 1
            # Handle parameters with values
            elif arg in ['-r', '--reference']:
                # Only a single reference is supported. If multiple -r are
                # present in the log, raise an error.
                if i + 1 < len(parts):
                    ref_path = parts[i + 1]
                    # Extract filename from full path
                    if ref_genomes_path in ref_path:
                        ref_file = os.path.relpath(ref_path, ref_genomes_path)
                    else:
                        ref_file = os.path.basename(ref_path)
                    if 'reference' in args_dict:
                        raise ValueError('Multiple -r/--reference entries found; only one reference is supported')
                    args_dict['reference'] = ref_file
                    i += 2
                else:
                    i += 1
            elif arg in ['-n', '--name']:
                if i + 1 < len(parts):
                    args_dict['name'] = parts[i + 1]
                    i += 2
                else:
                    i += 1
            elif arg in ['-j', '--num-processors']:
                if i + 1 < len(parts):
                    args_dict['num_processors'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg in ['-o', '--output']:
                # Skip output path (not stored in params)
                if i + 1 < len(parts):
                    i += 2
                else:
                    i += 1
            elif arg in ['-c', '--contig-reference']:
                if i + 1 < len(parts):
                    args_dict['contig_reference'] = parts[i + 1]
                    i += 2
                else:
                    i += 1
            elif arg in ['-s', '--junction-only-reference']:
                if 'junction_only_reference' not in args_dict:
                    args_dict['junction_only_reference'] = []
                if i + 1 < len(parts):
                    args_dict['junction_only_reference'].append(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--user-evidence-gd':
                if i + 1 < len(parts):
                    args_dict['user_evidence_gd'] = parts[i + 1]
                    i += 2
                else:
                    i += 1
            elif arg in ['-l', '--limit-fold-coverage']:
                if i + 1 < len(parts):
                    args_dict['limit_fold_coverage'] = float(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--read-min-length':
                if i + 1 < len(parts):
                    args_dict['read_min_length'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--read-max-same-base-fraction':
                if i + 1 < len(parts):
                    args_dict['read_max_same_base_fraction'] = float(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--read-max-N-fraction':
                if i + 1 < len(parts):
                    args_dict['read_max_N_fraction'] = float(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--long-read-trigger-length':
                if i + 1 < len(parts):
                    args_dict['long_read_trigger_length'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--long-read-split-length':
                if i + 1 < len(parts):
                    args_dict['long_read_split_length'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--genbank-field-for-seq-id':
                if i + 1 < len(parts):
                    args_dict['genbank_field_for_seq_id'] = parts[i + 1]
                    i += 2
                else:
                    i += 1
            elif arg in ['-m', '--minimum-mapping-quality']:
                if i + 1 < len(parts):
                    args_dict['minimum_mapping_quality'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg in ['-b', '--base-quality-cutoff']:
                if i + 1 < len(parts):
                    args_dict['base_quality_cutoff'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--require-match-length':
                if i + 1 < len(parts):
                    args_dict['require_match_length'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--require-match-fraction':
                if i + 1 < len(parts):
                    args_dict['require_match_fraction'] = float(parts[i + 1])
                    i += 2
                else:
                    i += 1
            elif arg == '--maximum-read-mismatches':
                if i + 1 < len(parts):
                    args_dict['maximum_read_mismatches'] = int(parts[i + 1])
                    i += 2
                else:
                    i += 1
            # Skip FASTQ file arguments (they're not parameters)
            elif arg.endswith('.fastq') or arg.endswith('.fastq.gz') or arg.endswith('.fq') or arg.endswith('.fq.gz'):
                i += 1
            else:
                # Try to handle other arguments generically
                # Check if it's a known parameter format
                if arg.startswith('--'):
                    param_name = _convert_param_name_to_python(arg)
                    if i + 1 < len(parts) and not parts[i + 1].startswith('-'):
                        # Has a value
                        try:
                            # Try to convert to appropriate type
                            value = parts[i + 1]
                            # Try int
                            try:
                                value = int(value)
                            except ValueError:
                                # Try float
                                try:
                                    value = float(value)
                                except ValueError:
                                    pass  # Keep as string
                            args_dict[param_name] = value
                            i += 2
                        except:
                            i += 1
                    else:
                        # Boolean flag
                        args_dict[param_name] = True
                        i += 1
                else:
                    i += 1
        
        # Ensure polymorphism_prediction is set (default to False if not found)
        if 'polymorphism_prediction' not in args_dict:
            args_dict['polymorphism_prediction'] = False
        
        # Create Breseq_params object
        return Breseq_params(**args_dict)
    
    @staticmethod
    def _parse_params_from_summary(summary_path: Path, params: Breseq_params):
        """Parse additional parameters from summary.json and update params.
        
        Args:
            summary_path: Path to summary.json file
            params: Breseq_params object to update
        """
        with open(summary_path, 'r') as f:
            summary = json.load(f)
        
        if 'options' not in summary:
            return
        
        options = summary['options']
        
        # Map summary.json structure to parameters
        # workflow section
        if 'workflow' in options:
            wf = options['workflow']
            if 'num_processors' in wf and not hasattr(params, 'num_processors'):
                params.num_processors = wf['num_processors']
            if 'genbank_field_for_seq_id' in wf:
                params.genbank_field_for_seq_id = wf['genbank_field_for_seq_id']
            if 'polymorphism_prediction' in wf:
                params.polymorphism_prediction = wf.get('polymorphism_prediction', False)
        
        # mutation_identification section
        if 'mutation_identification' in options:
            mi = options['mutation_identification']
            if 'polymorphism_prediction' in mi:
                params.polymorphism_prediction = mi['polymorphism_prediction']
            if 'base_quality_cutoff' in mi:
                params.base_quality_cutoff = mi['base_quality_cutoff']
            if 'mutation_log10_e_value_cutoff' in mi:
                params.consensus_score_cutoff = mi['mutation_log10_e_value_cutoff']
            if 'consensus_frequency_cutoff' in mi:
                params.consensus_frequency_cutoff = mi['consensus_frequency_cutoff']
            if 'consensus_minimum_variant_coverage' in mi:
                params.consensus_minimum_variant_coverage = mi['consensus_minimum_variant_coverage']
            if 'consensus_minimum_total_coverage' in mi:
                params.consensus_minimum_total_coverage = mi['consensus_minimum_total_coverage']
            if 'consensus_minimum_variant_coverage_each_strand' in mi:
                params.consensus_minimum_variant_coverage_each_strand = mi['consensus_minimum_variant_coverage_each_strand']
            if 'consensus_minimum_total_coverage_each_strand' in mi:
                params.consensus_minimum_total_coverage_each_strand = mi['consensus_minimum_total_coverage_each_strand']
            if 'consensus_reject_indel_homopolymer_length' in mi:
                params.consensus_reject_indel_homopolymer_length = mi['consensus_reject_indel_homopolymer_length']
            if 'consensus_reject_surrounding_homopolymer_length' in mi:
                params.consensus_reject_surrounding_homopolymer_length = mi['consensus_reject_surrounding_homopolymer_length']
            if 'polymorphism_log10_e_value_cutoff' in mi:
                params.polymorphism_score_cutoff = mi['polymorphism_log10_e_value_cutoff']
            if 'polymorphism_frequency_cutoff' in mi:
                params.polymorphism_frequency_cutoff = mi['polymorphism_frequency_cutoff']
            if 'polymorphism_minimum_variant_coverage' in mi:
                params.polymorphism_minimum_variant_coverage = mi['polymorphism_minimum_variant_coverage']
            if 'polymorphism_minimum_total_coverage' in mi:
                params.polymorphism_minimum_total_coverage = mi['polymorphism_minimum_total_coverage']
            if 'polymorphism_minimum_variant_coverage_each_strand' in mi:
                params.polymorphism_minimum_variant_coverage_each_strand = mi['polymorphism_minimum_variant_coverage_each_strand']
            if 'polymorphism_minimum_total_coverage_each_strand' in mi:
                params.polymorphism_minimum_total_coverage_each_strand = mi['polymorphism_minimum_total_coverage_each_strand']
            if 'polymorphism_bias_p_value_cutoff' in mi:
                params.polymorphism_bias_cutoff = mi['polymorphism_bias_p_value_cutoff']
            if 'no_indel_polymorphisms' in mi:
                params.polymorphism_no_indels = mi['no_indel_polymorphisms']
            if 'polymorphism_reject_indel_homopolymer_length' in mi:
                params.polymorphism_reject_indel_homopolymer_length = mi['polymorphism_reject_indel_homopolymer_length']
            if 'polymorphism_reject_surrounding_homopolymer_length' in mi:
                params.polymorphism_reject_surrounding_homopolymer_length = mi['polymorphism_reject_surrounding_homopolymer_length']
            if 'deletion_coverage_seed_cutoff' in mi:
                params.deletion_coverage_seed_cutoff = mi['deletion_coverage_seed_cutoff']
            if 'deletion_coverage_propagation_cutoff' in mi:
                params.deletion_coverage_propagation_cutoff = mi['deletion_coverage_propagation_cutoff']
            if 'targeted_sequencing' in mi:
                params.targeted_sequencing = mi['targeted_sequencing']
            if 'quality_score_trim' in mi:
                params.quality_score_trim = bool(mi['quality_score_trim'])
        
        # read_alignment section
        if 'read_alignment' in options:
            ra = options['read_alignment']
            if 'bowtie2_scoring' in ra:
                params.bowtie2_scoring = ra['bowtie2_scoring']
            if 'bowtie2_stage1' in ra:
                params.bowtie2_stage1 = ra['bowtie2_stage1']
            if 'bowtie2_stage2' in ra:
                params.bowtie2_stage2 = ra['bowtie2_stage2']
            if 'bowtie2_junction' in ra:
                params.bowtie2_junction = ra['bowtie2_junction']
            if 'minimum_mapping_quality' in ra:
                params.minimum_mapping_quality = ra['minimum_mapping_quality']
            if 'require_match_fraction' in ra:
                params.require_match_fraction = ra['require_match_fraction']
            if 'require_match_length' in ra:
                params.require_match_length = ra['require_match_length']
            if 'maximum_read_mismatches' in ra and ra['maximum_read_mismatches'] >= 0:
                params.maximum_read_mismatches = ra['maximum_read_mismatches']
        
        # read_file section
        if 'read_file' in options:
            rf = options['read_file']
            if 'read_file_read_length_min' in rf:
                params.read_min_length = rf['read_file_read_length_min']
            if 'read_file_max_same_base_fraction' in rf:
                params.read_max_same_base_fraction = rf['read_file_max_same_base_fraction']
            if 'read_file_max_N_fraction' in rf:
                params.read_max_N_fraction = rf['read_file_max_N_fraction']
            if 'read_file_long_read_trigger_length' in rf:
                params.long_read_trigger_length = rf['read_file_long_read_trigger_length']
            if 'read_file_long_read_split_length' in rf:
                params.long_read_split_length = rf['read_file_long_read_split_length']
            if 'read_file_long_read_distribute_remainder' in rf:
                params.long_read_distribute_remainder = rf['read_file_long_read_distribute_remainder']
            if 'read_file_coverage_fold_limit' in rf and rf['read_file_coverage_fold_limit'] > 0:
                params.limit_fold_coverage = rf['read_file_coverage_fold_limit']
            if 'aligned_sam_mode' in rf:
                params.aligned_sam = rf['aligned_sam_mode']
        
        # candidate_junction section
        if 'candidate_junction' in options:
            cj = options['candidate_junction']
            if 'preprocess_junction_min_indel_split_length' in cj:
                params.junction_indel_split_length = cj['preprocess_junction_min_indel_split_length']
            if 'maximum_junction_sequence_passed_alignment_pairs_to_consider' in cj:
                params.junction_alignment_pair_limit = cj['maximum_junction_sequence_passed_alignment_pairs_to_consider']
            if 'minimum_candidate_junctions' in cj:
                params.junction_minimum_candidates = cj['minimum_candidate_junctions']
            if 'maximum_candidate_junctions' in cj:
                params.junction_maximum_candidates = cj['maximum_candidate_junctions']
            if 'maximum_candidate_junction_length_factor' in cj:
                params.junction_candidate_length_factor = cj['maximum_candidate_junction_length_factor']
            if 'minimum_candidate_junction_pos_hash_score' in cj:
                params.junction_minimum_candidate_pos_hash_score = cj['minimum_candidate_junction_pos_hash_score']
        
        # alignment_resolution section
        if 'alignment_resolution' in options:
            ar = options['alignment_resolution']
            if 'junction_pos_hash_neg_log10_p_value_cutoff' in ar:
                params.junction_score_cutoff = ar['junction_pos_hash_neg_log10_p_value_cutoff']
            if 'minimum_alignment_resolution_pos_hash_score' in ar:
                params.junction_minimum_pos_hash_score = ar['minimum_alignment_resolution_pos_hash_score']
            if 'junction_minimum_side_match' in ar:
                params.junction_minimum_side_match = ar['junction_minimum_side_match']
            if 'minimum_pr_no_read_start_per_position' in ar:
                params.junction_minimum_pr_no_read_start_per_position = ar['minimum_pr_no_read_start_per_position']
            if 'junction_allow_suboptimal_matches' in ar:
                params.junction_allow_suboptimal_matches = ar['junction_allow_suboptimal_matches']
        
        # output section
        if 'output' in options:
            out = options['output']
            if 'max_displayed_reads' in out:
                params.max_displayed_reads = out['max_displayed_reads']
            if 'header_genome_diff_file_name' in out and out['header_genome_diff_file_name']:
                params.header_genome_diff = out['header_genome_diff_file_name']
            if 'no_javascript' in out:
                params.no_javascript = out['no_javascript']
        
        # Add more mappings as needed
    
    @staticmethod
    def _infer_read_paths(log_path: Path, output_folder: Path) -> str:
        """Infer sample path from log.txt or output folder structure.
        
        Args:
            log_path: Path to log.txt
            output_folder: Path to breseq output folder
            
        Returns:
            Inferred sample path
        """
        # Try to extract from log.txt first
        with open(log_path, 'r') as f:
            content = f.read()
        
        # Look for FASTQ file paths in the command
        fastq_pattern = r'([^\s]+\.(fastq|fq)(\.gz)?)'
        matches = re.findall(fastq_pattern, content)
        if matches:
            read_paths = []
            for i in matches:
                read_paths.append(i[0])
            return read_paths
        else:
            raise("Failed to infer read paths from log file.")

    @staticmethod
    def _infer_seqsample_from_output_folder(output_folder: Path) -> SeqSample:
        """Infer the SeqSample from the breseq output folder's location.

        Assumes the standard SeqOrder/Library/SeqSample folder layout:
        <SEQ_ORDERS>/<seqorder_name>/<library_name>/breseq/<sample_name>/<version_name>

        Unlike `_infer_seqsample`, this doesn't depend on the read paths
        recorded in log.txt at run time, so it stays correct even if the
        SeqSample was renamed (via `SeqSample.rename()`) after this breseq
        run was recorded - the on-disk breseq folder is renamed along with
        the sample, but log.txt is not.

        Args:
            output_folder: Path to breseq output folder (e.g., breseq_params_v1)

        Returns:
            SeqSample the output_folder belongs to.

        Raises:
            ValueError: If the SeqSample cannot be inferred from output_folder.
        """
        output_folder = Path(output_folder).resolve()
        breseq_folder = output_folder.parent
        sample_name = breseq_folder.name

        if breseq_folder.parent.name != 'breseq':
            raise ValueError(
                f"Cannot infer SeqSample from output_folder: expected "
                f"{output_folder} to live under a 'breseq/<sample_name>' "
                f"folder, but found '{breseq_folder.parent.name}'."
            )

        library_path = breseq_folder.parent.parent
        seqorder_path = library_path.parent
        library_name = library_path.name
        seqorder_name = seqorder_path.name

        if library_name.endswith('_Illumina'):
            platform = 'Illumina'
        elif library_name.endswith('_Nanopore'):
            platform = 'Nanopore'
        else:
            raise ValueError(
                f"Cannot infer SeqSample from output_folder: library folder "
                f"'{library_name}' does not end with '_Illumina' or '_Nanopore' "
                f"({library_path})."
            )

        expected_seqorder_path = (Path(get_seqorders_path()) / seqorder_name).resolve()
        if expected_seqorder_path != seqorder_path:
            raise ValueError(
                f"Cannot infer SeqSample from output_folder: {output_folder} does "
                f"not live under the configured sequencing orders directory "
                f"({get_seqorders_path()})."
            )

        try:
            seqorder = SeqOrder(seqorder_name)
            library = Library(seqorder, platform, name=library_name)
        except FileNotFoundError as e:
            raise ValueError(f"Cannot infer SeqSample from output_folder {output_folder}: {e}") from e

        return SeqSample(library, sample_name)

    @staticmethod
    def _infer_seqsample(read_paths: List[Path]) -> SeqSample:
        """Infer the SeqSample these read_paths belong to.

        Assumes the standard SeqOrder/Library/SeqSample folder layout:
        <SEQ_ORDERS>/<seqorder_name>/<library_name>/<received|trimmed|filtered>/<fastq files>

        Args:
            read_paths: Paths to the input read files used for this breseq run.

        Returns:
            SeqSample the read_paths belong to.

        Raises:
            ValueError: If the SeqSample cannot be inferred from read_paths.
        """
        read_paths = [Path(p).resolve() for p in read_paths]
        subfolder_path = read_paths[0].parent
        subfolder_name = subfolder_path.name
        if subfolder_name not in ('received', 'trimmed', 'filtered'):
            raise ValueError(
                f"Cannot infer SeqSample from read_paths: expected the reads to be "
                f"in a 'received', 'trimmed', or 'filtered' folder, but found "
                f"'{subfolder_name}' ({read_paths[0]})."
            )

        library_path = subfolder_path.parent
        seqorder_path = library_path.parent
        library_name = library_path.name
        seqorder_name = seqorder_path.name

        if library_name.endswith('_Illumina'):
            platform = 'Illumina'
        elif library_name.endswith('_Nanopore'):
            platform = 'Nanopore'
        else:
            raise ValueError(
                f"Cannot infer SeqSample from read_paths: library folder "
                f"'{library_name}' does not end with '_Illumina' or '_Nanopore' "
                f"({library_path})."
            )

        expected_seqorder_path = (Path(get_seqorders_path()) / seqorder_name).resolve()
        if expected_seqorder_path != seqorder_path:
            raise ValueError(
                f"Cannot infer SeqSample from read_paths: {read_paths[0]} does not "
                f"live under the configured sequencing orders directory "
                f"({get_seqorders_path()})."
            )

        try:
            seqorder = SeqOrder(seqorder_name)
            library = Library(seqorder, platform, name=library_name)
        except FileNotFoundError as e:
            raise ValueError(f"Cannot infer SeqSample from read_paths {read_paths}: {e}") from e

        try:
            manifest = library.create_manifest(subfolder_name)
        except FileNotFoundError as e:
            raise ValueError(f"Cannot infer SeqSample from read_paths {read_paths}: {e}") from e

        read_path_set = {str(p) for p in read_paths}
        matched_sample_names = set()
        for _, row in manifest.iterrows():
            row_paths = set()
            for col in ('R1', 'R2', 'fastq_file'):
                value = row.get(col)
                if value:
                    row_paths.add(str(Path(value).resolve()))
            if row_paths & read_path_set:
                matched_sample_names.add(row['sample_name'])

        if len(matched_sample_names) != 1:
            raise ValueError(
                f"Cannot infer SeqSample from read_paths {read_paths}: found "
                f"{len(matched_sample_names)} matching samples in "
                f"{library.path / subfolder_name} (expected exactly 1)."
            )

        sample_name = matched_sample_names.pop()
        return SeqSample(library, sample_name)

    def _load_avg_coverage(self) -> Optional[float]:
        """Load average coverage for the run's reference from data/summary.json.

        Assumptions:
        - summary.json always lives at <run>/data/summary.json
        - There is only one reference entry under
          summary['references']['reference']; take the first entry's
          'coverage_average' value without attempting to match keys.

        Sets self.avg_coverage to the parsed float or None and returns it.
        """
        summary_path = Path(self.output_folder) / 'data' / 'summary.json'
        if not summary_path.exists():
            self.avg_coverage = None
            return None

        try:
            with open(summary_path, 'r') as fh:
                summary = json.load(fh)
        except Exception:
            self.avg_coverage = None
            return None

        refs = summary.get('references')
        if not isinstance(refs, dict):
            self.avg_coverage = None
            return None

        ref_block = refs.get('reference')
        if not isinstance(ref_block, dict) or len(ref_block) == 0:
            self.avg_coverage = None
            return None

        first_entry = next(iter(ref_block.values()))
        if not isinstance(first_entry, dict):
            self.avg_coverage = None
            return None

        cov = first_entry.get('coverage_average')
        if cov is None:
            self.avg_coverage = None
            return None

        try:
            cov_val = float(cov)
        except Exception:
            self.avg_coverage = None
            return None

        self.avg_coverage = cov_val
        return cov_val
    
    def run(self, overwrite: bool = False):
        """Run breseq with the configured parameters.
        
        Args:
            overwrite: If True, overwrite existing results. If False, raise error if exists.
        
        Raises:
            FileExistsError: If output exists and overwrite=False
            RuntimeError: If breseq command fails
        """
        # Check if output already exists
        if self.exists and not overwrite:
            raise FileExistsError(
                f"Breseq output already exists at {self.output_folder}. "
                "Set overwrite=True to overwrite."
            )
        
        # Create output directory
        self.output_folder.mkdir(parents=True, exist_ok=True)

        # Sort FASTQ files for consistent ordering
        read_paths = sorted(self.read_paths)
        
        # Build command
        cmd = ['breseq'] + self.params.to_command_args()
        cmd.extend([str(f) for f in read_paths])
        cmd.extend(['-o', str(self.output_folder)])

        # Run breseq
        try:
                # Time only the subprocess.run call (wall-clock) so users can
                # inspect how long breseq itself took vs Python-side overhead.
                start = time.perf_counter()
                try:
                    subprocess.run(
                        cmd,
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    elapsed = time.perf_counter() - start
                    # Attach timing (in minutes) to object for later inspection
                    self.breseq_run_time_minutes = elapsed / 60.0
                    self.exists = True
                except subprocess.CalledProcessError as e:
                    elapsed = time.perf_counter() - start
                    # Still record elapsed time even on failure (minutes)
                    self.breseq_run_time_minutes = elapsed / 60.0
                    raise RuntimeError(
                        f"Breseq command failed with return code {e.returncode}.\n"
                        f"Command: {' '.join(cmd)}\n"
                        f"Error output: {e.stderr}"
                    ) from e

        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"Breseq command failed with return code {e.returncode}.\n"
                f"Command: {' '.join(cmd)}\n"
                f"Error output: {e.stderr}"
            ) from e

        print(f"Adding {self.title} to {self.gd_file}")
        # Add #=TITLE sample_name to genome diff file
        # Read the existing content
        with open(self.gd_file, 'r') as f:
            content = f.readlines()
        # Add the title line at the beginning
        title_line = f'#=TITLE\t{self.title}\n'
        content.insert(0, title_line)
        print(content)
        # Write back the modified content
        with open(self.gd_file, 'w') as f:
            f.writelines(content)
            
        # Update the registry with this version_name and params
        self._update_registry()

    def _run_bam2cov(self, region: str) -> str:
        """Private method: Run breseq BAM2COV for a region and return tab path.

        This is called internally by get_region_average_coverage().
        """
        if not getattr(self, 'exists', False):
            raise RuntimeError(
                "Breseq output not found for this object. Run "
                "breseq_obj.run() to produce results before running BAM2COV."
            )

        # Use the run's output folder for BAM2COV outputs
        bam2cov_dir = Path(self.output_folder) / 'BAM2COV'
        bam2cov_dir.mkdir(parents=True, exist_ok=True)

        # Ensure bam exists
        if not self.bam_path.exists():
            raise FileNotFoundError(
                f"BAM file not found for this run: {self.bam_path}. "
                "Ensure the Breseq run produced the BAM file."
            )

        # Determine fasta input path from the run output
        fasta_path = Path(self.output_folder) / 'data' / 'reference.fasta'
        if not fasta_path.exists():
            raise FileNotFoundError(
                f"FASTA file not found for this run: {fasta_path}. "
                "Ensure there is a reference.fasta file in the data dir."
            )

        # Build output base name and path
        outfile_base = region.replace(':', '_').replace('-', '_')
        outfile = bam2cov_dir / outfile_base

        bam2cov_cmd = [
            'breseq', 'BAM2COV',
            '-b', str(self.bam_path),
            '-o', str(outfile),
            '-r', region,
            '-f', str(fasta_path),
            '-t',
        ]

        try:
            subprocess.run(
                bam2cov_cmd,
                check=True,
                cwd=str(self.breseq_folder),
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"BAM2COV command failed (rc={e.returncode}).\n"
                f"Command: {' '.join(bam2cov_cmd)}\n"
                f"stderr: {e.stderr}"
            ) from e

        return str(outfile) + '.tab'

    @staticmethod
    def _parse_region(region: str) -> tuple:
        """Split a 'genome:start-stop' region string into (genome, start, stop).

        Returns (None, None, None) if the string cannot be parsed. See
        region_utils.parse_region_string (canonical implementation).
        """
        from aisynbiopipeline.workflows.region_utils import parse_region_string
        return parse_region_string(region)

    @staticmethod
    def _parse_region_average_cov_tab(path: Union[str, Path]) -> Optional[float]:
        """Extract the 'region_average_cov' value from a BAM2COV .tab file."""
        p = Path(path)
        if not p.exists():
            return None
        try:
            with open(p, 'r') as fh:
                for line in fh:
                    if 'region_average_cov' in line:
                        parts = line.strip().split('\t')
                        if parts:
                            try:
                                return float(parts[-1])
                            except ValueError:
                                return None
        except Exception:
            return None
        return None

    def _load_region_average_cov(self) -> None:
        """Populate self.region_average_cov from any existing BAM2COV tab files.

        Keyed by each file's stem (the same sanitized form
        ``get_region_average_coverage`` uses, e.g. "NC_005966_1_1000"), since
        that sanitization is lossy (colons and dashes both collapse to
        underscores) and the original region string can't be reliably
        recovered from the filename alone.
        """
        bam2cov_dir = Path(self.output_folder) / 'BAM2COV'
        if not bam2cov_dir.exists():
            return
        for tab_path in bam2cov_dir.glob('*.tab'):
            self.region_average_cov[tab_path.stem] = self._parse_region_average_cov_tab(tab_path)

    def get_region_average_coverage(
        self,
        region: str,
        run_if_missing: bool = True,
    ) -> Optional[float]:
        """Return average coverage for a region and cache it on this object.

        Behavior:
          - If the coverage .tab file for ``region`` exists under
            ``<output_folder>/BAM2COV``, the file is parsed, cached, and
            returned.
          - If not present and ``run_if_missing`` is True, BAM2COV is
            run to produce the file, which is then parsed and cached.
          - If not present and ``run_if_missing`` is False, None is cached
            and returned.

        The parsed value is stored in ``self.region_average_cov[cache_key]``,
        where ``cache_key`` is ``region`` with ':' and '-' replaced by '_'
        (matching the BAM2COV tab filename, so this cache lines up with the
        one ``_load_region_average_cov`` eagerly populates from disk).
        """
        cache_key = region.replace(':', '_').replace('-', '_')

        # Return cached value if present
        if cache_key in self.region_average_cov:
            return self.region_average_cov[cache_key]

        bam2cov_dir = Path(self.output_folder) / 'BAM2COV'
        tab_path = bam2cov_dir / (cache_key + '.tab')

        if tab_path.exists():
            val = self._parse_region_average_cov_tab(tab_path)
            self.region_average_cov[cache_key] = val
            return val

        if not run_if_missing:
            self.region_average_cov[cache_key] = None
            return None

        # Run BAM2COV to create the .tab file, then parse
        tabfile = self._run_bam2cov(region)
        val = self._parse_region_average_cov_tab(tabfile)
        self.region_average_cov[cache_key] = val
        return val

    def get_junction_copy_numbers(
        self,
        frequency_threshold: float,
        cn_deviation_threshold: float,
        run_if_missing: bool = True,
    ):
        """Find new-junction (JC) regions with copy number far from 1.

        Parses this run's genome diff for JC entries at or above
        frequency_threshold. For each one where both breakpoints land on the
        same seq_id (reference genome), computes the average coverage of the region
        spanned by the two breakpoints (via get_region_average_coverage) and
        divides by this run's reference genome average coverage
        (self.avg_coverage) to get a copy number. Junctions whose two
        breakpoints land on different seq_ids have no well-defined single
        region and are skipped, not erred on.

        Args:
            frequency_threshold: Minimum junction frequency to consider.
            cn_deviation_threshold: Only junctions whose copy number differs
                from 1 by more than this (abs(copy_number - 1) > threshold)
                are returned.
            run_if_missing: Passed through to get_region_average_coverage -
                if True (default), BAM2COV is run for regions with no
                cached/on-disk coverage yet; if False, only already-known
                coverage is used.

        Returns:
            pandas.DataFrame, one row per flagged junction, columns:
            'region' (in the same "seqid:start-stop" format used as a
            region_names key by format_copy_numbers/upload_copy_numbers),
            'seq_id', 'start', 'stop', 'frequency', 'region_avg_cov',
            'refgenome_avg_cov', 'copy_number', 'junction_id'. Empty if
            none qualify.
        """
        import pandas as pd

        gdiff = self.parse_gdiff()
        refgenome_avg_cov = self.avg_coverage
        columns = ['region', 'seq_id', 'start', 'stop', 'frequency',
                   'region_avg_cov', 'refgenome_avg_cov', 'copy_number', 'junction_id']

        rows = []
        for entry in gdiff.get('entries', []):
            if entry.get('type') != 'JC':
                continue
            try:
                frequency = float(entry.get('frequency', 0))
                if frequency < frequency_threshold:
                    continue

                seq_id_1 = entry['side_1_seq_id']
                seq_id_2 = entry['side_2_seq_id']
                if seq_id_1 != seq_id_2:
                    continue  # no well-defined span across different seq_ids

                pos_1 = int(entry['side_1_position'])
                pos_2 = int(entry['side_2_position'])
                start, stop = min(pos_1, pos_2), max(pos_1, pos_2)
                region = f"{seq_id_1}:{start}-{stop}"

                region_avg_cov = self.get_region_average_coverage(region, run_if_missing=run_if_missing)
            except (KeyError, ValueError, TypeError):
                continue  # malformed/unexpected entry shape - skip it

            if region_avg_cov is not None and refgenome_avg_cov:
                copy_number = region_avg_cov / refgenome_avg_cov
            else:
                copy_number = None

            if copy_number is None or abs(copy_number - 1) <= cn_deviation_threshold:
                continue

            rows.append({
                'region': region,
                'seq_id': seq_id_1,
                'start': start,
                'stop': stop,
                'frequency': frequency,
                'region_avg_cov': region_avg_cov,
                'refgenome_avg_cov': refgenome_avg_cov,
                'copy_number': copy_number,
                'junction_id': entry.get('id'),
            })

        return pd.DataFrame(rows, columns=columns)

    def count_mutations(
        self,
        output_csv: Optional[Union[str, Path]] = None,
        detailed_output: Optional[Union[str, Path]] = None,
        verbose: bool = False,
    ) -> Dict[str, Optional[int]]:
        """Run `gdtools COUNT` on the run's GenomeDiff and parse totals.

        Writes CSV outputs under the run folder when paths are not provided.

        Args:
            output_csv: Path for the consensus COUNT CSV (optional).
            detailed_output: Path for the polymorphism COUNT CSV (optional).
            verbose: If True, run gdtools with -v.

        Returns:
            Dict with keys 'consensus' and 'polymorphisms' mapping to counts
            (or None if not available).
        """
        # Only consider the run's main genome-diff file: data/output.gd
        gd_path = Path(self.output_folder) / 'data' / 'output.gd'
        if not gd_path.exists():
            raise FileNotFoundError(f"Could not find data/output.gd in {self.output_folder}")

        def _run_count(out_path: Path, extra_args: Optional[List[str]] = None):
            cmd = ['gdtools', 'COUNT']
            cmd.extend(['-r', str(self.reference_path)])
            if verbose:
                cmd.append('-v')
            if extra_args:
                cmd.extend(extra_args)
            cmd.extend(['-o', str(out_path)])
            cmd.append(str(gd_path))
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as e:
                raise RuntimeError(
                    f"gdtools COUNT failed (rc={e.returncode}).\n"
                    f"cmd: {' '.join(cmd)}\n"
                    f"stderr: {e.stderr}"
                ) from e

        def _parse_count_csv(path: Path) -> Optional[int]:
            if not path.exists():
                return None
            with open(path, 'r') as fh:
                reader = csv.DictReader(fh)
                if not reader.fieldnames:
                    return None
                key = None
                for h in reader.fieldnames:
                    if h and h.lower() == 'total':
                        key = h
                        break
                if key is None:
                    return None
                total = 0
                for row in reader:
                    v = row.get(key)
                    if not v:
                        continue
                    try:
                        total += int(float(v))
                    except Exception:
                        continue
                return total

        out_cons = Path(output_csv) if output_csv else Path(self.output_folder) / 'gdtools_count.csv'
        _run_count(out_cons)
        cons_total = _parse_count_csv(out_cons)
        self.consensus_mutation_count = cons_total
        self.gdtools_count_csv = str(out_cons)

        poly_total: Optional[int] = None
        if getattr(self.params, 'polymorphism_prediction', False):
            out_poly = Path(detailed_output) if detailed_output else Path(self.output_folder) / 'gdtools_count_polymorphisms.csv'
            _run_count(out_poly, extra_args=['-p'])
            poly_total = _parse_count_csv(out_poly) - cons_total
            self.polymorphism_mutation_count = poly_total
            self.gdtools_count_polymorphisms_csv = str(out_poly)
        else:
            self.polymorphism_mutation_count = None

        return {'consensus': cons_total, 'polymorphisms': poly_total}

    def count_reads(self) -> Dict[str, Optional[int]]:
        """Parse input, used, and mapped read counts from data/output.gd.

        Looks for header lines in the GenomeDiff file like:
        #=INPUT-READS\t<integer>
        #=CONVERTED-READS\t<integer>
        #=MAPPED-READS\t<integer>

        Stores the parsed values on the Breseq object as
        ``self.input_read_count``, ``self.used_read_count``, and ``self.mapped_read_count`` and also
        returns them in a dict: {'input': int|None, 'used': int|None, 'mapped': int|None}.

        Raises:
            FileNotFoundError: if data/output.gd does not exist for this run.
        """
        gd_path = Path(self.output_folder) / 'data' / 'output.gd'
        if not gd_path.exists():
            raise FileNotFoundError(f"Could not find data/output.gd in {self.output_folder}")

        input_reads: Optional[int] = None
        used_reads: Optional[int] = None
        mapped_reads: Optional[int] = None

        # Read header-style lines that start with '#=' and parse key/value
        try:
            with open(gd_path, 'r') as fh:
                for line in fh:
                    if not line.startswith('#='):
                        # Once we pass headers, stop parsing for performance
                        # (GenomeDiff puts headers at the top)
                        break
                    # Remove leading '#=' then split on whitespace or tab
                    rest = line[2:].strip()
                    if not rest:
                        continue
                    parts = re.split(r"\s+", rest, maxsplit=1)
                    if len(parts) < 2:
                        continue
                    key = parts[0].upper()
                    val = parts[1].strip()
                    # Some keys may include underscores; normalize
                    key = key.replace('_', '-')
                    # Try to parse integer value
                    try:
                        num = int(float(val))
                    except Exception:
                        continue

                    if key == 'INPUT-READS' and input_reads is None:
                        input_reads = num
                    elif key == 'CONVERTED-READS' and used_reads is None:
                        used_reads = num
                    elif key == 'MAPPED-READS' and mapped_reads is None:
                        mapped_reads = num
        except Exception:
            # If anything goes wrong reading, leave values as None
            input_reads = input_reads
            used_reads = used_reads
            mapped_reads = mapped_reads

        # Attach to object for convenience
        self.input_read_count = input_reads
        self.used_read_count = used_reads
        self.mapped_read_count = mapped_reads

        return {'input': input_reads, 'used': used_reads, 'mapped': mapped_reads}

    def _validate_coverage_inputs(self, window_function: str) -> Path:
        """Shared setup for raw_coverage_to_tdf/normalized_coverage_to_tdf.

        Validates window_function, checks this run's BAM/reference FASTA
        exist, and indexes the BAM via samtools if no .bai exists yet
        (breseq's own pipeline doesn't produce one - mirrors mapping.py's
        sort_and_index_bam samtools index call).

        Returns:
            This run's reference FASTA path.

        Raises:
            ValueError: If window_function isn't a recognized igvtools
                window function.
            FileNotFoundError: If this run's BAM or reference FASTA is missing.
            RuntimeError: If samtools index fails.
        """
        if window_function not in VALID_IGVTOOLS_WINDOW_FUNCTIONS:
            raise ValueError(
                f"window_function must be one of {sorted(VALID_IGVTOOLS_WINDOW_FUNCTIONS)}, "
                f"got {window_function!r}"
            )

        if not self.bam_path.exists():
            raise FileNotFoundError(
                f"BAM file not found for this run: {self.bam_path}. "
                "Ensure the Breseq run produced the BAM file."
            )

        fasta_path = Path(self.output_folder) / 'data' / 'reference.fasta'
        if not fasta_path.exists():
            raise FileNotFoundError(
                f"FASTA file not found for this run: {fasta_path}. "
                "Ensure there is a reference.fasta file in the data dir."
            )

        bai_path = Path(str(self.bam_path) + '.bai')
        if not bai_path.exists():
            index_cmd = ['samtools', 'index', str(self.bam_path)]
            try:
                subprocess.run(index_cmd, check=True, capture_output=True, text=True)
            except subprocess.CalledProcessError as e:
                raise RuntimeError(
                    f"samtools index failed (rc={e.returncode}).\n"
                    f"Command: {' '.join(index_cmd)}\n"
                    f"stderr: {e.stderr}"
                ) from e

        return fasta_path

    def raw_coverage_to_tdf(
        self,
        output_path: Optional[Union[str, Path]] = None,
        zoom: int = 7,
        window_function: str = 'mean',
        window_size: int = 25,
    ) -> Path:
        """Generate an IGV .tdf coverage track for this run's BAM via igvtools count.

        Equivalent to IGV desktop's Tools > Run igvtools > Count. Defaults
        match the manual workflow this replaces (Zoom Level 7, Window
        Function Mean, Window Size 25). Requires `igvtools` and `samtools`
        on PATH - igvtools is not currently declared in environment.yml,
        install separately (e.g. via bioconda) if not already available.

        This is raw, unnormalized read depth - not directly comparable
        across samples with different total sequencing yield. See
        normalized_coverage_to_tdf for a version scaled by this run's
        average genome coverage.

        Args:
            output_path: Where to write the .tdf file. Defaults to
                '<output_folder>/<title>_coverage.tdf'.
            zoom: Max zoom level to precompute (igvtools -z).
            window_function: One of VALID_IGVTOOLS_WINDOW_FUNCTIONS (igvtools -f).
            window_size: Window size in bp (igvtools -w).

        Returns:
            The output path, as a Path.

        Raises:
            ValueError: If window_function isn't a recognized igvtools
                window function.
            FileNotFoundError: If this run's BAM or reference FASTA is missing.
            RuntimeError: If samtools index or igvtools count fails
                (including igvtools not being found on PATH at all).
        """
        fasta_path = self._validate_coverage_inputs(window_function)

        if output_path is None:
            output_path = Path(self.output_folder) / f'{self.title}_coverage.tdf'
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        igvtools_cmd = [
            'igvtools', 'count',
            '-z', str(zoom),
            '-w', str(window_size),
            '-f', window_function,
            str(self.bam_path),
            str(output_path),
            str(fasta_path),
        ]
        try:
            subprocess.run(igvtools_cmd, check=True, capture_output=True, text=True)
        except FileNotFoundError as e:
            raise RuntimeError(
                "igvtools not found on PATH. Install IGV/igvtools (e.g. via "
                "bioconda) to use raw_coverage_to_tdf()."
            ) from e
        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"igvtools count failed (rc={e.returncode}).\n"
                f"Command: {' '.join(igvtools_cmd)}\n"
                f"stderr: {e.stderr}"
            ) from e

        return output_path

    def normalized_coverage_to_tdf(
        self,
        output_path: Optional[Union[str, Path]] = None,
        zoom: int = 7,
        window_function: str = 'mean',
        window_size: int = 25,
    ) -> Path:
        """Generate an IGV .tdf coverage track normalized by this run's average
        genome coverage, so tracks from different samples are comparable
        regardless of differing total sequencing depth.

        igvtools count has no cross-sample normalization option, so this
        runs igvtools count to a .wig file (raw windowed coverage; .bedgraph
        was tried first but this igvtools build silently writes nothing for
        that extension), divides every value by self.avg_coverage (1.0 in
        the resulting track means "this sample's own average coverage" -
        the same basis format_copy_numbers/get_junction_copy_numbers
        already use for copy-number calculations), then converts the
        normalized .wig to .tdf via igvtools totdf.

        Args:
            output_path: Where to write the .tdf file. Defaults to
                '<output_folder>/<title>_coverage_normalized.tdf'.
            zoom: Max zoom level to precompute (igvtools totdf -z).
            window_function: One of VALID_IGVTOOLS_WINDOW_FUNCTIONS
                (igvtools count -f).
            window_size: Window size in bp (igvtools count -w).

        Returns:
            The output path, as a Path.

        Raises:
            ValueError: If window_function isn't recognized, or this run's
                average coverage is unknown (self.avg_coverage is None/0).
            FileNotFoundError: If this run's BAM or reference FASTA is missing.
            RuntimeError: If samtools index, igvtools count, or igvtools
                totdf fails (including igvtools not being found on PATH at
                all, or silently producing no output file).
        """
        fasta_path = self._validate_coverage_inputs(window_function)

        if not self.avg_coverage:
            raise ValueError(
                f"Cannot normalize: this run's average coverage is unknown "
                f"(self.avg_coverage={self.avg_coverage!r}). Ensure "
                "data/summary.json exists and was parsed successfully."
            )

        if output_path is None:
            output_path = Path(self.output_folder) / f'{self.title}_coverage_normalized.tdf'
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory() as tmp_dir:
            raw_wig = Path(tmp_dir) / 'raw.wig'
            normalized_wig = Path(tmp_dir) / 'normalized.wig'

            count_cmd = [
                'igvtools', 'count',
                '-w', str(window_size),
                '-f', window_function,
                str(self.bam_path),
                str(raw_wig),
                str(fasta_path),
            ]
            try:
                subprocess.run(count_cmd, check=True, capture_output=True, text=True)
            except FileNotFoundError as e:
                raise RuntimeError(
                    "igvtools not found on PATH. Install IGV/igvtools (e.g. via "
                    "bioconda) to use normalized_coverage_to_tdf()."
                ) from e
            except subprocess.CalledProcessError as e:
                raise RuntimeError(
                    f"igvtools count failed (rc={e.returncode}).\n"
                    f"Command: {' '.join(count_cmd)}\n"
                    f"stderr: {e.stderr}"
                ) from e
            if not raw_wig.exists():
                raise RuntimeError(
                    f"igvtools count did not produce an output file (rc=0, but "
                    f"{raw_wig} is missing).\nCommand: {' '.join(count_cmd)}"
                )

            # igvtools count writes WIG as "track ..."/"variableStep chrom=... "
            # header lines (no tabs - the whole line fails the float() parse
            # below and is passed through unchanged) followed by
            # "position\tvalue" lines - only the last tab-separated column is
            # ever a numeric value.
            with open(raw_wig, 'r') as src, open(normalized_wig, 'w') as dst:
                for line in src:
                    parts = line.rstrip('\n').split('\t')
                    try:
                        value = float(parts[-1])
                    except (ValueError, IndexError):
                        dst.write(line)
                        continue
                    parts[-1] = f"{value / self.avg_coverage:.6g}"
                    dst.write('\t'.join(parts) + '\n')

            totdf_cmd = [
                'igvtools', 'totdf',
                '-z', str(zoom),
                str(normalized_wig),
                str(output_path),
                str(fasta_path),
            ]
            try:
                subprocess.run(totdf_cmd, check=True, capture_output=True, text=True)
            except FileNotFoundError as e:
                raise RuntimeError(
                    "igvtools not found on PATH. Install IGV/igvtools (e.g. via "
                    "bioconda) to use normalized_coverage_to_tdf()."
                ) from e
            except subprocess.CalledProcessError as e:
                raise RuntimeError(
                    f"igvtools totdf failed (rc={e.returncode}).\n"
                    f"Command: {' '.join(totdf_cmd)}\n"
                    f"stderr: {e.stderr}"
                ) from e
            if not output_path.exists():
                raise RuntimeError(
                    f"igvtools totdf did not produce an output file (rc=0, but "
                    f"{output_path} is missing).\nCommand: {' '.join(totdf_cmd)}"
                )

        return output_path

    def apply_mutations(
        self,
        output_path: Union[str, Path],
        format: str = 'GENBANK',
        seq_ids: Optional[List[str]] = None,
        polymorphism_mode: Optional[bool] = False,
        applied_gd: Optional[Union[str, Path]] = None,
        verbose: bool = False,
        locus: Optional[str] = None,
        accession: Optional[str] = None,
        version: Optional[str] = None,
    ) -> str:
        """Apply mutations from data/output.gd to the reference using gdtools APPLY.

        By default this writes a GenBank file with the applied reference.

        Args:
            output_path: where to write the applied reference. If None, a
                sensible default under the run folder is used.
            format: Output format: one of 'GENBANK', 'FASTA', 'GFF3'.
            seq_ids: Optional list of sequence IDs to keep (passed with -s).
            polymorphism_mode: If True, include polymorphic mutations. If
                False, only apply polymorphisms with 100% frequency.
            applied_gd: Optional path to write an updated GenomeDiff file
                (gdtools --applied-gd).
            verbose: If True, pass -v to gdtools.
            locus: Optional value for the GenBank LOCUS name field. gdtools
                APPLY has no flag for this, so when provided the output
                GenBank file is post-processed to set it. Ignored for
                non-GENBANK formats.
            accession: Optional value for the GenBank ACCESSION field.
                Post-processed like `locus`. Ignored for non-GENBANK formats.
            version: Optional integer version for the GenBank VERSION field
                (rendered as ``ACCESSION.version``). Post-processed like
                `locus`. Ignored for non-GENBANK formats.

        Returns:
            The path to the applied reference file (string).
        """
        # Locate the run's GenomeDiff
        gd_path = Path(self.output_folder) / 'data' / 'output.gd'
        if not gd_path.exists():
            raise FileNotFoundError(f"Could not find data/output.gd in {self.output_folder}")

        # Normalize format
        fmt = (format or 'GENBANK').upper()
        if fmt not in ('GENBANK', 'FASTA', 'GFF3'):
            raise ValueError("format must be one of 'GENBANK', 'FASTA', or 'GFF3'")

        # output_path is mandatory; normalize to Path
        out_path = Path(output_path)

        # Build command
        cmd = ['gdtools', 'APPLY']
        cmd.extend(['-r', str(self.reference_path)])
        cmd.extend(['-o', str(out_path)])
        cmd.extend(['-f', fmt])
        if seq_ids:
            for sid in seq_ids:
                cmd.extend(['-s', sid])
        if polymorphism_mode:
            cmd.append('-p')
        if applied_gd:
            cmd.extend(['--applied-gd', str(applied_gd)])
        if verbose:
            cmd.append('-v')
        cmd.append(str(gd_path))

        # Ensure output folder exists
        out_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"gdtools APPLY failed (rc={e.returncode}).\n"
                f"cmd: {' '.join(cmd)}\n"
                f"stderr: {e.stderr}"
            ) from e

        # Optionally override GenBank LOCUS / ACCESSION / VERSION fields.
        # gdtools APPLY has no flags for these, so post-process the file.
        if fmt == 'GENBANK' and (locus or accession or version):
            from Bio import SeqIO

            records = list(SeqIO.parse(str(out_path), 'genbank'))
            for record in records:
                if locus:
                    record.name = locus
                if accession:
                    record.id = accession
                    record.annotations['accessions'] = [accession]
                if version:
                    record.annotations['sequence_version'] = [version]
            SeqIO.write(records, str(out_path), 'genbank')

        # Record attributes on the object
        self.applied_reference = str(out_path)
        if applied_gd:
            self.applied_gd_path = str(applied_gd)

        return str(out_path)

    def to_vcf(self, output_path: Optional[Union[str, Path]] = None) -> Path:
        """Convert this run's genome diff to VCF via gdtools GD2VCF.

        VCF is a community-standard format loadable into other variant
        viewers and downstream tools.

        Args:
            output_path: Where to write the .vcf file. Defaults to
                '<output_folder>/output.vcf'.

        Returns:
            The output path, as a Path.

        Raises:
            FileNotFoundError: If this run's genome diff file doesn't exist.
            RuntimeError: If gdtools GD2VCF fails (including gdtools not
                being found on PATH at all).
        """
        gd_path = Path(self.gd_file)
        if not gd_path.exists():
            raise FileNotFoundError(f"Could not find genome diff file: {gd_path}")

        if output_path is None:
            output_path = Path(self.output_folder) / 'output.vcf'
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        cmd = [
            'gdtools', 'GD2VCF',
            '-r', str(self.reference_path),
            '-o', str(output_path),
            str(gd_path),
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
        except FileNotFoundError as e:
            raise RuntimeError(
                "gdtools not found on PATH. Ensure breseq/gdtools is installed."
            ) from e
        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"gdtools GD2VCF failed (rc={e.returncode}).\n"
                f"cmd: {' '.join(cmd)}\n"
                f"stderr: {e.stderr}"
            ) from e

        return output_path

    def parse_gdiff(self):
        
        out_file = self.gd_file.replace(".gd", ".json")
        
        if os.path.exists(out_file):
            with open(out_file, 'r') as f:
                gdiff = json.load(f)            

        else:
            json_path = compare_gdiff(
                self.reference,
                out_file,
                [self.gd_file],
                format='JSON',
                preserve_evidence=True
            )
        
            with open(json_path, 'r') as f:
                gdiff = json.load(f)

        return gdiff

    def format_mutations(self, min_frequency: float = MIN_MUTATION_FREQUENCY):
        """Parse this run's genome diff into a Mutations-table-ready DataFrame.

        Filters the parsed genome diff (``self.parse_gdiff()``) down to actual
        mutation entries (``MUTATION_TYPES``, excluding evidence records like
        RA/JC/MC/UN) at or above ``min_frequency``, and tags each row with the
        identifying columns the Mutations table expects: 'Seq_sample',
        'Seqorder' (from ``self.seqsample``), and 'Breseq_registry_ID' (this
        run's output folder name). Every column in ``MUTATIONS_REQUIRED_COLUMNS``
        is guaranteed to be present, filled with None where this run's
        mutations didn't populate it (e.g. no indels -> no repeat_* columns).

        Args:
            min_frequency: Minimum mutation frequency to include.

        Returns:
            pandas.DataFrame with one row per mutation, columns ordered per
            MUTATIONS_REQUIRED_COLUMNS. Empty (no rows) if no mutations in
            this run's genome diff pass the type/frequency filter.
        """
        import pandas as pd

        gdiff = self.parse_gdiff()

        mutation_frames = []
        for entry in gdiff.get('entries', []):
            if entry.get('type') not in MUTATION_TYPES:
                continue
            if float(entry.get('frequency', 1.0)) < min_frequency:
                continue
            mutation = {
                'Seq_sample': self.seqsample.sample_name,
                'Seqorder': self.seqsample.library.seqorder.name,
                'Breseq_registry_ID': os.path.basename(str(self.output_folder)),
            }
            mutation.update(entry)
            mutation_frames.append(pd.DataFrame(mutation))

        if not mutation_frames:
            return pd.DataFrame(columns=MUTATIONS_REQUIRED_COLUMNS)

        mutations = pd.concat(mutation_frames, ignore_index=True)
        for col in MUTATIONS_REQUIRED_COLUMNS:
            if col not in mutations.columns:
                mutations[col] = None

        return mutations[MUTATIONS_REQUIRED_COLUMNS]

    def upload_mutations(self, min_frequency: float = MIN_MUTATION_FREQUENCY) -> tuple:
        """Format this run's mutations and upsert them into the LIMS 'Mutations' table.

        Before uploading any mutation rows, ensures this run's parameter set
        is registered in 'Breseq_registry' (see ``upload_registry``) - every
        mutation row's 'Breseq_registry_ID' must reference an existing
        'Breseq_registry.ID' row, so the registry upload happens first and
        any failure there aborts before mutation rows are written.

        Args:
            min_frequency: Minimum mutation frequency to include (see
                ``format_mutations``).

        Returns:
            Tuple of (rows_inserted, rows_updated). (0, 0) if this run has no
            mutations passing the type/frequency filter - nothing is
            uploaded, and the registry is left untouched too.
        """
        from aisynbiopipeline.limsapi.config import load_config
        from aisynbiopipeline.limsapi.database import DatabaseManager

        mutations = self.format_mutations(min_frequency=min_frequency)
        if mutations.empty:
            return (0, 0)

        self.upload_registry()

        # Additively enrich with anchor coordinate columns (NCBI / Neidle). Best
        # effort: a failure or a not-yet-built map leaves the primary upload intact
        # (anchors backfill via pipeline/remap_mutations.py). The columns are
        # hash-excluded, so dedup/re-upload behaviour is unchanged.
        mutations, anchor_cols = self._maybe_remap_for_upload(mutations, 'mutations')

        rows = mutations.to_dict('records')

        config = load_config()
        db_manager = DatabaseManager(config)
        db_manager.connect()
        try:
            schema = dict(MUTATIONS_SCHEMA)
            schema.update({c: 'TEXT' for c in anchor_cols})
            db_manager.sync_schema('Mutations', schema)
            return db_manager.upsert_rows('Mutations', rows)
        finally:
            db_manager.disconnect()

    def _maybe_remap_for_upload(self, df, kind: str):
        """Return (df_with_anchor_columns, anchor_column_names), or (df, []).

        Config-gated (workflows/config.json ``AUTO_REMAP``, default on) and fully
        best-effort: any error is logged and the original df is uploaded unchanged.
        ``kind`` is 'mutations' or 'copy_numbers'.
        """
        try:
            from aisynbiopipeline.workflows.reference_utils import load_workflow_config
            if not load_workflow_config().get('AUTO_REMAP', True):
                return df, []
            from aisynbiopipeline.workflows import region_mapping
            fn = (region_mapping.remap_mutations_for_upload if kind == 'mutations'
                  else region_mapping.remap_copy_numbers_for_upload)
            return fn(df, self.reference)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                'auto-remap of %s failed (%s); uploading without anchor columns', kind, exc)
            return df, []

    def delete_mutations(self, soft: bool = True) -> int:
        """Delete this run's mutations from the LIMS 'Mutations' table.

        Matches rows by the same identifying columns ``upload_mutations``
        tags them with: 'Seq_sample', 'Seqorder' (from ``self.seqsample``),
        and 'Breseq_registry_ID' (this run's output folder name).

        Args:
            soft: If True (default), soft-delete (sets deleted=1); if False,
                permanently remove the rows. See
                ``DatabaseManager.delete_rows_where``.

        Returns:
            Number of rows affected.
        """
        from aisynbiopipeline.limsapi.config import load_config
        from aisynbiopipeline.limsapi.database import DatabaseManager

        conditions = {
            'Seq_sample': self.seqsample.sample_name,
            'Seqorder': self.seqsample.library.seqorder.name,
            'Breseq_registry_ID': os.path.basename(str(self.output_folder)),
        }

        config = load_config()
        db_manager = DatabaseManager(config)
        db_manager.connect()
        try:
            return db_manager.delete_rows_where('Mutations', conditions, soft=soft)
        finally:
            db_manager.disconnect()

    @classmethod
    def delete_mutations_batch(cls, breseq_objects: List['Breseq'], soft: bool = True) -> int:
        """Delete mutations for many Breseq runs in a single DB connection/query.

        Equivalent to calling delete_mutations() on each object in
        breseq_objects, but opens one DatabaseManager connection and issues
        one UPDATE/DELETE statement (one commit) instead of one
        connection+commit per object - much faster for large batches, since
        delete_mutations() opens a fresh connection and does a
        full-table-scan delete for every single call.

        Args:
            breseq_objects: Breseq instances whose mutations should be deleted.
            soft: If True (default), soft-delete; if False, permanently
                remove. See DatabaseManager.delete_rows_where_any.

        Returns:
            Total number of rows affected across all objects. 0 if
            breseq_objects is empty.
        """
        from aisynbiopipeline.limsapi.config import load_config
        from aisynbiopipeline.limsapi.database import DatabaseManager

        if not breseq_objects:
            return 0

        conditions_list = [
            {
                'Seq_sample': b.seqsample.sample_name,
                'Seqorder': b.seqsample.library.seqorder.name,
                'Breseq_registry_ID': os.path.basename(str(b.output_folder)),
            }
            for b in breseq_objects
        ]

        config = load_config()
        db_manager = DatabaseManager(config)
        db_manager.connect()
        try:
            return db_manager.delete_rows_where_any('Mutations', conditions_list, soft=soft)
        finally:
            db_manager.disconnect()

    def format_copy_numbers(self, region_names: Dict[str, str]):
        """Build a Copy_numbers-table-ready DataFrame from this run's region coverage.

        Args:
            region_names: Maps each region string (e.g. "NC_005966:1-1000", the
                same format breseq_summary_utils.get_region_parameter() returns)
                to a human-readable region name (e.g. "dgoA-Star"). Only the
                regions named here are uploaded; any other coverage data this run
                happens to have on disk (stale BAM2COV .tab files) is ignored.
                Every region named here must already have coverage data computed
                for it (i.e. its key, sanitized with ':' and '-' -> '_', must be
                present in self.region_average_cov) - run
                get_region_average_coverage() for a region first if it does not.

        Returns:
            pandas.DataFrame with one row per region in region_names, columns
            ordered per COPY_NUMBER_REQUIRED_COLUMNS. Empty if region_names is
            empty.

        Raises:
            ValueError: If a region in region_names has no coverage data on this
                run (no matching entry in self.region_average_cov).
        """
        import pandas as pd

        refgenome_avg_cov = self.avg_coverage

        rows = []
        for region_string, region_name in region_names.items():
            sanitized_key = region_string.replace(':', '_').replace('-', '_')
            if sanitized_key not in self.region_average_cov:
                raise ValueError(
                    f"Region '{region_string}' (named '{region_name}') has no "
                    f"coverage data on this Breseq run. Run "
                    f"get_region_average_coverage('{region_string}') for it "
                    f"before uploading copy numbers."
                )
            region_avg_cov = self.region_average_cov[sanitized_key]
            genome, start, stop = self._parse_region(region_string)

            if region_avg_cov is not None and refgenome_avg_cov:
                region_cn = region_avg_cov / refgenome_avg_cov
            else:
                region_cn = None

            rows.append({
                'Seqsample': self.seqsample.sample_name,
                'Seqorder': self.seqsample.library.seqorder.name,
                'Breseq_registry_ID': os.path.basename(str(self.output_folder)),
                'Refgenome': genome,
                'Refgenome_avg_cov': refgenome_avg_cov,
                'Region_name': region_name,
                'Region_start': start,
                'Region_stop': stop,
                'Region_avg_cov': region_avg_cov,
                'Region_CN': region_cn,
            })

        return pd.DataFrame(rows, columns=COPY_NUMBER_REQUIRED_COLUMNS)

    def upload_copy_numbers(self, region_names: Dict[str, str]) -> tuple:
        """Format this run's copy numbers and upsert them into the LIMS 'Copy_numbers' table.

        Before uploading any copy number rows, ensures this run's parameter
        set is registered in 'Breseq_registry' (see ``upload_registry``) -
        every copy number row's 'Breseq_registry_ID' must reference an
        existing 'Breseq_registry.ID' row, so the registry upload happens
        first and any failure there aborts before copy number rows are
        written.

        Args:
            region_names: See format_copy_numbers.

        Returns:
            Tuple of (rows_inserted, rows_updated). (0, 0) if region_names is
            empty - nothing is uploaded, and the registry is left untouched too.
        """
        from aisynbiopipeline.limsapi.config import load_config
        from aisynbiopipeline.limsapi.database import DatabaseManager

        copy_numbers = self.format_copy_numbers(region_names)
        if copy_numbers.empty:
            return (0, 0)

        self.upload_registry()

        copy_numbers, anchor_cols = self._maybe_remap_for_upload(copy_numbers, 'copy_numbers')

        rows = copy_numbers.to_dict('records')

        config = load_config()
        db_manager = DatabaseManager(config)
        db_manager.connect()
        try:
            schema = dict(COPY_NUMBER_SCHEMA)
            schema.update({c: 'TEXT' for c in anchor_cols})
            db_manager.sync_schema('Copy_numbers', schema)
            return db_manager.upsert_rows('Copy_numbers', rows)
        finally:
            db_manager.disconnect()

    def delete_copy_numbers(self, soft: bool = True) -> int:
        """Delete this run's copy numbers from the LIMS 'Copy_numbers' table.

        Matches rows by the same identifying columns used for mutations
        (see ``delete_mutations``): 'Seqsample' (note: no underscore, unlike
        the Mutations table's 'Seq_sample'), 'Seqorder' (from
        ``self.seqsample``), and 'Breseq_registry_ID' (this run's output
        folder name).

        Args:
            soft: If True (default), soft-delete (sets deleted=1); if False,
                permanently remove the rows. See
                ``DatabaseManager.delete_rows_where``.

        Returns:
            Number of rows affected.
        """
        from aisynbiopipeline.limsapi.config import load_config
        from aisynbiopipeline.limsapi.database import DatabaseManager

        conditions = {
            'Seqsample': self.seqsample.sample_name,
            'Seqorder': self.seqsample.library.seqorder.name,
            'Breseq_registry_ID': os.path.basename(str(self.output_folder)),
        }

        config = load_config()
        db_manager = DatabaseManager(config)
        db_manager.connect()
        try:
            return db_manager.delete_rows_where('Copy_numbers', conditions, soft=soft)
        finally:
            db_manager.disconnect()

    @classmethod
    def delete_copy_numbers_batch(cls, breseq_objects: List['Breseq'], soft: bool = True) -> int:
        """Delete copy numbers for many Breseq runs in a single DB connection/query.

        Equivalent to calling delete_copy_numbers() on each object in
        breseq_objects, but opens one DatabaseManager connection and issues
        one UPDATE/DELETE statement (one commit) instead of one
        connection+commit per object.

        Args:
            breseq_objects: Breseq instances whose copy numbers should be deleted.
            soft: If True (default), soft-delete; if False, permanently
                remove. See DatabaseManager.delete_rows_where_any.

        Returns:
            Total number of rows affected across all objects. 0 if
            breseq_objects is empty.
        """
        from aisynbiopipeline.limsapi.config import load_config
        from aisynbiopipeline.limsapi.database import DatabaseManager

        if not breseq_objects:
            return 0

        conditions_list = [
            {
                'Seqsample': b.seqsample.sample_name,
                'Seqorder': b.seqsample.library.seqorder.name,
                'Breseq_registry_ID': os.path.basename(str(b.output_folder)),
            }
            for b in breseq_objects
        ]

        config = load_config()
        db_manager = DatabaseManager(config)
        db_manager.connect()
        try:
            return db_manager.delete_rows_where_any('Copy_numbers', conditions_list, soft=soft)
        finally:
            db_manager.disconnect()

    def format_registry(self):
        """Build a Breseq_registry-table-ready DataFrame for this run's parameters.

        Unlike format_mutations/format_copy_numbers, Breseq_registry rows
        aren't tagged with Seq_sample/Seqorder - this table is keyed purely
        by parameter set ('ID' = this run's output folder name / version
        hash), since multiple samples run with identical Breseq_params share
        the same ID/row.

        Returns:
            pandas.DataFrame with exactly one row, columns ordered per
            BRESEQ_REGISTRY_REQUIRED_COLUMNS. List-valued params (e.g.
            junction_only_reference) are JSON-encoded to strings, since
            SQLite can't store a list directly. 'REQUIRED_PARAMS' - a class
            attribute artifact of Breseq_params._get_all_params_dict()'s
            dir()-based enumeration, not a real breseq parameter - is
            excluded. 'polymorphism_frequency_cutoff' defaults to 0.05 when
            unset, matching the prior manual-upload convention.

        The parameters come from this run's entry in the on-disk
        ``.breseq_params_registry.json`` (written at run time, and the source
        the ID hash was computed from). Only if that entry is missing does it
        fall back to ``self.params``. For runs loaded with ``from_existing``,
        ``self.params`` is rebuilt from log.txt + summary.json, and
        summary.json carries per-run junk values for unset options (e.g.
        consensus_reject_*_homopolymer_length), so it differs from sample to
        sample even under the same ID.
        """
        import pandas as pd

        registry_id = os.path.basename(str(self.output_folder))
        params_dict = self._load_registry().get(registry_id)
        if params_dict is None:
            params_dict = self.params._get_all_params_dict()

        row = format_registry_row(registry_id, params_dict)
        return pd.DataFrame([row], columns=BRESEQ_REGISTRY_REQUIRED_COLUMNS)

    def upload_registry(self) -> tuple:
        """Insert this run's parameter set into the LIMS 'Breseq_registry' table if absent.

        The table is code-owned and keyed by 'ID' (a hash of the params), so
        a live row with this ID already means the same parameter set is
        registered - e.g. from another sample run with identical
        Breseq_params - and nothing is written.

        Returns:
            Tuple of (rows_inserted, rows_skipped) - (1, 0) or (0, 1).
        """
        from aisynbiopipeline.limsapi.config import load_config
        from aisynbiopipeline.limsapi.database import DatabaseManager

        rows = self.format_registry().to_dict('records')

        config = load_config()
        db_manager = DatabaseManager(config)
        db_manager.connect()
        try:
            db_manager.sync_schema('Breseq_registry', BRESEQ_REGISTRY_SCHEMA)
            return db_manager.insert_rows_if_key_absent('Breseq_registry', 'ID', rows)
        finally:
            db_manager.disconnect()

    def delete(self):

        registry = self._load_registry()
        registry.pop(os.path.basename(self.output_folder))
        self._save_registry(registry)
        shutil.rmtree(self.output_folder)
        self.exists = False
        
        print(f"{self.output_folder} has been deleted and {os.path.basename(self.output_folder)} has been removed from this sample's breseq params registry.")