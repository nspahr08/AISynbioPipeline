"""Shared per-run pipeline summary stats for the dgoA mapping/calling/matching
pipeline, plus notebook-facing visualization helpers.

map_reads.py, call_dgoA_haplotypes.py, and match_dgoA_alleles.py are
independently runnable (so calling/denoising logic can be iterated on without
re-mapping, and DB writes can be re-run without re-calling), so no single
script ever sees the whole per-sample picture on its own. Each of the three
calls update_summary() to add its own stage's section to one shared
dgoA_pipeline_summary.json living in the pipeline's output_dir, without
clobbering the other stages' sections -- whether the scripts are run
separately (in any order) or via the dgoA_codon_screen.py wrapper, the same
file accumulates the same information.

Load-merge-write pattern mirrors workflows/breseq.py's
Breseq._load_registry/_save_registry/_update_registry
(.breseq_params_registry.json), the existing precedent in this codebase for a
JSON file that multiple independent runs update incrementally.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

import matplotlib.pyplot as plt
import pandas as pd

SUMMARY_FILENAME = 'dgoA_pipeline_summary.json'

DENOISE_STATUS_ORDER = ['partial_coverage', 'failed_no_consensus', 'corrected', 'unchanged']
_DENOISE_COLORS = {
    'partial_coverage': '#b0b0b0',
    'failed_no_consensus': '#c44e52',
    'corrected': '#dd8452',
    'unchanged': '#55a868',
}


def _summary_path(output_dir) -> Path:
    return Path(output_dir) / SUMMARY_FILENAME


def load_summary(output_dir) -> Dict[str, Any]:
    """Load the shared summary JSON for `output_dir`, or {} if absent/corrupt."""
    path = _summary_path(output_dir)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def save_summary(output_dir, summary: Dict[str, Any]) -> None:
    path = _summary_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2))


def update_summary(
    output_dir,
    run_info: Optional[Dict[str, Any]] = None,
    samples: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Merge `run_info` and per-sample stage data into the shared summary JSON.

    `samples` is {sample_name: {stage_name: {...}}} with exactly one stage key
    per call (e.g. {'mapping': {...}} from map_reads.py, {'calling': {...}}
    from call_dgoA_haplotypes.py, {'matching': {...}} from
    match_dgoA_alleles.py). Each sample's dict is shallow-updated, so
    re-running one stage overwrites only its own stage key, never the other
    stages' already-recorded data -- this is what lets the three pipeline
    scripts run in any order, separately or via the wrapper, and still
    accumulate into one file.
    """
    summary = load_summary(output_dir)
    summary.setdefault('run_info', {}).update(run_info or {})
    summary.setdefault('samples', {})
    for sample_name, stage_data in (samples or {}).items():
        summary['samples'].setdefault(sample_name, {}).update(stage_data)
    save_summary(output_dir, summary)
    return summary


def filter_to_samples(summary: Dict[str, Any], sample_names) -> Dict[str, Any]:
    """Return a copy of `summary` restricted to the given sample name(s).

    Lets plot_pipeline_summary()/the individual plot_*() functions be used for
    a single sample exactly the same way they're used for a whole seqrun --
    every panel is just a per-sample bar chart, so restricting to one sample
    key is all "per-sample view" requires.
    """
    if isinstance(sample_names, str):
        sample_names = [sample_names]
    sample_names = set(sample_names)
    return {
        'run_info': summary.get('run_info', {}),
        'samples': {k: v for k, v in summary.get('samples', {}).items() if k in sample_names},
    }


def _samples_df(summary: Dict[str, Any], stage: str) -> pd.DataFrame:
    rows = []
    for sample_name, stages in summary.get('samples', {}).items():
        stats = stages.get(stage)
        if stats:
            rows.append({'Sample': sample_name, **stats})
    return pd.DataFrame(rows)


def plot_mapping_rates(summary: Dict[str, Any], ax=None):
    """Per-sample overall bowtie2 alignment rate (%)."""
    df = _samples_df(summary, 'mapping')
    if ax is None:
        _, ax = plt.subplots(figsize=(max(6, 0.5 * len(df)), 4))
    if df.empty:
        ax.set_title('Mapping rate (no data)')
        return ax
    ax.bar(df['Sample'], df['overall_alignment_rate_pct'], color='#4c72b0')
    ax.set_ylabel('Overall alignment rate (%)')
    ax.set_ylim(0, 100)
    ax.set_title('Per-sample mapping rate')
    ax.tick_params(axis='x', rotation=90)
    return ax


def plot_denoise_breakdown(summary: Dict[str, Any], ax=None, normalize: bool = False):
    """Per-sample stacked bar of denoise_status counts (or fractions if normalize=True)."""
    rows = []
    for sample_name, stages in summary.get('samples', {}).items():
        calling = stages.get('calling')
        if not calling:
            continue
        counts = calling.get('denoise_status_counts', {})
        rows.append({'Sample': sample_name, **{k: counts.get(k, 0) for k in DENOISE_STATUS_ORDER}})
    df = pd.DataFrame(rows)
    if ax is None:
        _, ax = plt.subplots(figsize=(max(6, 0.5 * len(df)), 4))
    if df.empty:
        ax.set_title('Denoise status breakdown (no data)')
        return ax
    df = df.set_index('Sample')[DENOISE_STATUS_ORDER]
    if normalize:
        df = df.div(df.sum(axis=1), axis=0)
    df.plot(kind='bar', stacked=True, ax=ax, color=[_DENOISE_COLORS[c] for c in DENOISE_STATUS_ORDER])
    ax.set_ylabel('Fraction of reads' if normalize else 'Read count')
    ax.set_title('Per-sample denoise status breakdown')
    ax.legend(title='denoise_status', bbox_to_anchor=(1.05, 1), loc='upper left', fontsize=9)
    ax.tick_params(axis='x', rotation=90)
    return ax


def plot_new_alleles(summary: Dict[str, Any], ax=None):
    """Per-sample count of newly-discovered alleles in this run."""
    df = _samples_df(summary, 'matching')
    if ax is None:
        _, ax = plt.subplots(figsize=(max(6, 0.5 * len(df)), 4))
    if df.empty:
        ax.set_title('New alleles (no data)')
        return ax
    ax.bar(df['Sample'], df['n_new_alleles'], color='#c44e52')
    for i, row in df.reset_index(drop=True).iterrows():
        ax.annotate(f"{int(row['n_reads_in_new_alleles'])} reads", (i, row['n_new_alleles']),
                    textcoords='offset points', xytext=(0, 3), ha='center', fontsize=8)
    ax.set_ylabel('New alleles discovered')
    ax.set_title('Per-sample newly-discovered alleles (this run)')
    ax.tick_params(axis='x', rotation=90)
    return ax


def plot_pipeline_summary(summary: Dict[str, Any], output_pdf=None):
    """Combined mapping/denoise/new-allele overview across every sample in `summary`.

    Works equally for a single sample (pass filter_to_samples(summary, name))
    or a whole seqrun (pass the full summary) -- each panel is just a
    per-sample bar/stacked-bar chart, so it scales to however many sample
    keys are present.
    """
    fig, axes = plt.subplots(3, 1, figsize=(10, 12))
    plot_mapping_rates(summary, ax=axes[0])
    plot_denoise_breakdown(summary, ax=axes[1])
    plot_new_alleles(summary, ax=axes[2])
    fig.tight_layout()
    if output_pdf:
        fig.savefig(output_pdf, format='pdf', bbox_inches='tight')
    return fig
