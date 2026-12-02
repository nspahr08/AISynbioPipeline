"""Tests for Breseq_registry upload / rebuild (one row per registry ID)."""

import json
from pathlib import Path

from aisynbiopipeline.limsapi.database import DatabaseManager
from aisynbiopipeline.pipeline.rebuild_breseq_registry import (
    collect_registry_rows,
    rebuild_table,
)
from aisynbiopipeline.workflows.breseq import (
    BRESEQ_REGISTRY_REQUIRED_COLUMNS,
    BRESEQ_REGISTRY_SCHEMA,
    Breseq,
    format_registry_row,
)

PARAMS = {
    'REQUIRED_PARAMS': ['reference', 'polymorphism_prediction'],
    'reference': 'ACN3500_NSS.gbk',
    'polymorphism_prediction': True,
    'consensus_reject_indel_homopolymer_length': 0,
    'junction_only_reference': ['a.gbk', 'b.gbk'],
}


def _db(tmp_path):
    db = DatabaseManager({'database': {'db_path': str(tmp_path / 'lims.db')}})
    db.sync_schema('Breseq_registry', BRESEQ_REGISTRY_SCHEMA)
    return db


def _write_registry(sample_dir: Path, registry: dict) -> Path:
    sample_dir.mkdir(parents=True)
    path = sample_dir / '.breseq_params_registry.json'
    path.write_text(json.dumps(registry))
    return path


def test_format_registry_row():
    row = format_registry_row('breseq_x', PARAMS)
    assert list(row) == BRESEQ_REGISTRY_REQUIRED_COLUMNS
    assert row['ID'] == 'breseq_x'
    assert 'REQUIRED_PARAMS' not in row
    assert row['junction_only_reference'] == '["a.gbk", "b.gbk"]'
    assert row['polymorphism_frequency_cutoff'] == 0.05  # default when unset
    assert row['nanopore'] is None


def test_format_registry_row_normalizes_legacy_values():
    legacy = dict(
        PARAMS,
        reference='/storage/synbio/ai_synbio_data/reference_data/genomes/ACN2586_NSS_2.gbk',
        polymorphism_prediction='pop',
    )
    row = format_registry_row('breseq_x', legacy)
    assert row['reference'] == 'ACN2586_NSS_2.gbk'
    assert row['polymorphism_prediction'] is True
    modern = dict(PARAMS, reference='ACN2586_NSS_2.gbk')
    assert format_registry_row('breseq_x', modern) == row
    assert format_registry_row('b', dict(PARAMS, polymorphism_prediction='false'))[
        'polymorphism_prediction'] is False


def test_insert_rows_if_key_absent_skips_existing_id(tmp_path):
    db = _db(tmp_path)
    row = format_registry_row('breseq_x', PARAMS)
    junk = dict(row, consensus_reject_indel_homopolymer_length=271103054)

    assert db.insert_rows_if_key_absent('Breseq_registry', 'ID', [row]) == (1, 0)
    # Same ID, different content (the old duplicate-producing case) -> skipped.
    assert db.insert_rows_if_key_absent('Breseq_registry', 'ID', [junk]) == (0, 1)
    conn = db.get_connection()
    assert conn.execute('SELECT count(*) FROM Breseq_registry').fetchone()[0] == 1

    # A soft-deleted row does not count as present.
    conn.execute('UPDATE Breseq_registry SET deleted=1')
    conn.commit()
    assert db.insert_rows_if_key_absent('Breseq_registry', 'ID', [row]) == (1, 0)
    db.disconnect()


class _JunkParams:
    """Stands in for params rebuilt from summary.json with junk values."""

    def _get_all_params_dict(self):
        return dict(PARAMS, consensus_reject_indel_homopolymer_length=271103054)


def _breseq_stub(sample_dir: Path, registry_id: str) -> Breseq:
    b = Breseq.__new__(Breseq)
    b.breseq_folder = sample_dir
    b.output_folder = sample_dir / registry_id
    b.params = _JunkParams()
    return b


def test_format_registry_prefers_on_disk_entry(tmp_path):
    sample_dir = tmp_path / 'sampleA'
    _write_registry(sample_dir, {'breseq_x': PARAMS})
    row = _breseq_stub(sample_dir, 'breseq_x').format_registry().iloc[0]
    assert row['ID'] == 'breseq_x'
    assert row['consensus_reject_indel_homopolymer_length'] == 0


def test_format_registry_falls_back_to_params(tmp_path):
    sample_dir = tmp_path / 'sampleB'
    sample_dir.mkdir()
    row = _breseq_stub(sample_dir, 'breseq_y').format_registry().iloc[0]
    assert row['ID'] == 'breseq_y'
    assert row['consensus_reject_indel_homopolymer_length'] == 271103054


def test_collect_registry_rows_dedupes_and_flags_conflicts(tmp_path):
    other = dict(PARAMS, reference='ACN2586_NSS.gbk')
    files = [
        _write_registry(tmp_path / 's1', {'breseq_x': PARAMS}),
        _write_registry(tmp_path / 's2', {'breseq_x': PARAMS, 'breseq_z': PARAMS}),
        _write_registry(tmp_path / 's3', {'breseq_z': other}),
    ]
    rows, conflicts, sources = collect_registry_rows(files)
    assert sorted(rows) == ['breseq_x', 'breseq_z']
    assert len(sources['breseq_x']) == 2
    assert conflicts == {'breseq_z': ['reference']}


def test_rebuild_table_replaces_rows_and_drops_old(tmp_path):
    db = _db(tmp_path)
    conn = db.get_connection()
    conn.execute('ALTER TABLE Breseq_registry ADD COLUMN Database_ID TEXT')
    conn.execute('CREATE TABLE Breseq_registry_old (ID TEXT)')
    conn.commit()
    junk = dict(format_registry_row('breseq_x', PARAMS), consensus_reject_indel_homopolymer_length=1)
    for i in range(3):
        db.upsert_rows('Breseq_registry', [dict(junk, consensus_reject_indel_homopolymer_length=i)])

    rows = [format_registry_row('breseq_x', PARAMS), format_registry_row('breseq_z', PARAMS)]
    rebuild_table(conn, rows)

    ids = [r[0] for r in conn.execute('SELECT ID FROM Breseq_registry ORDER BY ID')]
    assert ids == ['breseq_x', 'breseq_z']
    cols = [r[1] for r in conn.execute('PRAGMA table_info(Breseq_registry)')]
    assert 'Database_ID' not in cols
    assert not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='Breseq_registry_old'"
    ).fetchone()
    db.disconnect()
