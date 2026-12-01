"""Tests for the KBase I/O workflow (KBUtilLib-based uploader).

All offline: KBReadsUtils is monkeypatched with a fake that records calls, so no
network or real KBase token is needed. The idempotency / hard-stop paths are
verified to make no upload calls.
"""

import json
import os
from pathlib import Path

import pytest

from aisynbiopipeline.workflows import kbase_io


# ---------------------------------------------------------------------------
# A fake KBReadsUtils + Reads recorder
# ---------------------------------------------------------------------------

class FakeReadsUtil:
    """Records upload_reads / list_ws_objects / set_ws / save_ws_object calls."""

    # Class-level registry so tests can inspect every instance the code made.
    instances = []

    def __init__(self, *a, **k):
        self.uploaded = []          # list of (reads_name, files, workspace, obj_name, seq_tech)
        self.ws_id = None
        self.ws_name = None
        self.saved_objects = []     # (objid, workspace, obj_json, obj_type)
        self._existing = {}         # name -> info, for list_ws_objects
        FakeReadsUtil.instances.append(self)

    def set_ws(self, workspace):
        self.ws_id = int(workspace) if str(workspace).isdigit() else None
        self.ws_name = str(workspace)

    def list_ws_objects(self, wsid_or_ref, type=None, include_metadata=True):
        return dict(self._existing)

    # --- primitives used by _upload_reads_corrected ---
    def upload_blob_file(self, filepath):
        return (f"shock-{os.path.basename(filepath)}", f"KBH-{os.path.basename(filepath)}")

    def _build_reads_object(self, reads, shock_ids, handle_ids, sequencing_tech,
                            insert_size_mean=None, insert_size_std_dev=None,
                            read_orientation_outward=None):
        # Mirror KBUtilLib's (buggy) builder: uses "lib" (not "lib1").
        obj = {"sequencing_tech": sequencing_tech, "single_genome": 1}
        if "fwd" in handle_ids:
            obj["lib"] = {"file": {"hid": handle_ids["fwd"]}, "type": "fq"}
        if reads.read_type == "paired" and "rev" in handle_ids:
            obj["lib2"] = {"file": {"hid": handle_ids["rev"]}, "type": "fq"}
        return obj

    def save_ws_object(self, objid, workspace, obj_json, obj_type):
        self.saved_objects.append((objid, workspace, obj_json, obj_type))
        # Record what the upload path produced, for assertions.
        self.uploaded.append({
            "name": objid, "obj_name": objid, "obj_type": obj_type,
            "workspace": workspace, "obj": obj_json,
            "read_type": "paired" if "lib2" in obj_json else "single",
            "files": obj_json,  # not the original file paths; see note in tests
            "sequencing_tech": obj_json.get("sequencing_tech"),
        })
        # Return the KBase save_objects info-tuple shape: [0]=id .. [4]=ver .. [6]=wsid
        info = [objid, objid, obj_type, "", 1, "", int(workspace) if str(workspace).isdigit() else 0]
        return [info]


class FakeReads:
    """Stand-in for kbutillib.Reads capturing the constructor args."""

    def __init__(self, name=None, read_type="single", files=None, metadata=None):
        self.name = name
        self.read_type = read_type
        self.files = files
        self.metadata = metadata


@pytest.fixture(autouse=True)
def _reset_fake():
    FakeReadsUtil.instances = []
    yield


def _patch_kbutillib(monkeypatch, existing=None, fail_upload=False):
    """Make kbase_io use FakeReadsUtil/FakeReads; optionally preload skip-list."""
    def factory(*a, **k):
        u = FakeReadsUtil()
        if existing:
            u._existing = {n: [0, n, "KBaseFile.PairedEndLibrary", "", 1] for n in existing}
        if fail_upload:
            def boom(*aa, **kk):
                raise RuntimeError("upload blew up")
            u.save_ws_object = boom
        return u
    monkeypatch.setattr(kbase_io, "KBReadsUtils", factory)
    monkeypatch.setattr(kbase_io, "Reads", FakeReads)


def _touch(d, name):
    (Path(d) / name).write_text("x")


# ---------------------------------------------------------------------------
# find_mate_file
# ---------------------------------------------------------------------------

def test_find_mate_file_detects_r2(tmp_path):
    r1 = tmp_path / "S1_L001_R1_001.fastq.gz"
    r2 = tmp_path / "S1_L001_R2_001.fastq.gz"
    r1.write_text("x")
    r2.write_text("x")
    assert kbase_io.find_mate_file(r1) == r2


def test_find_mate_file_single_end_returns_none(tmp_path):
    r1 = tmp_path / "S1_L001_R1_001.fastq.gz"
    r1.write_text("x")
    assert kbase_io.find_mate_file(r1) is None


# ---------------------------------------------------------------------------
# derive_object_name
# ---------------------------------------------------------------------------

def test_derive_object_name_preserves_clean_stems():
    assert kbase_io.derive_object_name("ACN2791_1") == "ACN2791_1"
    assert kbase_io.derive_object_name("ACN3246-A_3") == "ACN3246-A_3"
    assert kbase_io.derive_object_name("ACN2821_S89") == "ACN2821_S89"


def test_derive_object_name_sanitizes_bad_chars():
    assert kbase_io.derive_object_name("ACN 2791/1") == "ACN_2791_1"
    assert kbase_io.derive_object_name("__weird__") == "weird"


# ---------------------------------------------------------------------------
# scan_clean_pairs
# ---------------------------------------------------------------------------

def test_scan_clean_pairs_groups_pairs(tmp_path):
    for stem in ("ACN2791_1", "ACN2791_2", "ACN3015"):
        _touch(tmp_path, f"{stem}_R1.fastq.gz")
        _touch(tmp_path, f"{stem}_R2.fastq.gz")
    records = kbase_io.scan_clean_pairs(str(tmp_path))
    paired = {r["stem"]: r for r in records if r["status"] == "paired"}
    assert set(paired) == {"ACN2791_1", "ACN2791_2", "ACN3015"}
    assert all(r["status"] == "paired" for r in records)


def test_scan_clean_pairs_flags_unpaired(tmp_path):
    _touch(tmp_path, "ACN1_R1.fastq.gz")
    _touch(tmp_path, "ACN1_R2.fastq.gz")
    _touch(tmp_path, "ACN2_R1.fastq.gz")  # no R2 mate
    by_stem = {r["stem"]: r for r in kbase_io.scan_clean_pairs(str(tmp_path))}
    assert by_stem["ACN1"]["status"] == "paired"
    assert by_stem["ACN2"]["status"] == "unpaired"
    assert "R2" in by_stem["ACN2"]["error"]


def test_scan_clean_pairs_flags_offcontract(tmp_path):
    _touch(tmp_path, "ACN1_R1.fastq.gz")
    _touch(tmp_path, "ACN1_R2.fastq.gz")
    _touch(tmp_path, "ACN2_1R1.fastq.gz")  # jammed name: off-contract
    statuses = {r["stem"]: r["status"] for r in kbase_io.scan_clean_pairs(str(tmp_path))}
    assert statuses["ACN1"] == "paired"
    assert statuses["ACN2_1R1.fastq.gz"] == "unrecognized"


def test_scan_clean_pairs_ignores_subfolders(tmp_path):
    _touch(tmp_path, "ACN1_R1.fastq.gz")
    _touch(tmp_path, "ACN1_R2.fastq.gz")
    sub = tmp_path / "nested"
    sub.mkdir()
    _touch(sub, "ACN9_R1.fastq.gz")
    assert {r["stem"] for r in kbase_io.scan_clean_pairs(str(tmp_path))} == {"ACN1"}


# ---------------------------------------------------------------------------
# token resolution
# ---------------------------------------------------------------------------

def test_get_kbase_token_prefers_env(monkeypatch):
    monkeypatch.setenv("KBASE_TOKEN", "envtok")
    assert kbase_io.get_kbase_token() == "envtok"


def test_get_kbase_token_from_file(monkeypatch, tmp_path):
    monkeypatch.delenv("KBASE_TOKEN", raising=False)
    creds = tmp_path / "kbase.json"
    creds.write_text(json.dumps({"KBASE_TOKEN": "filetok"}))
    monkeypatch.setattr(kbase_io, "CREDENTIALS_FILE", creds)
    assert kbase_io.get_kbase_token() == "filetok"


def test_get_kbase_token_missing_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("KBASE_TOKEN", raising=False)
    monkeypatch.setattr(kbase_io, "CREDENTIALS_FILE", tmp_path / "nope.json")
    with pytest.raises(RuntimeError, match="No KBase token"):
        kbase_io.get_kbase_token()


# ---------------------------------------------------------------------------
# upload_reads_to_kbase (single)
# ---------------------------------------------------------------------------

def test_upload_paired_calls_upload_reads_with_fwd_rev(tmp_path, monkeypatch):
    r1 = tmp_path / "ACN1_R1.fastq.gz"
    r2 = tmp_path / "ACN1_R2.fastq.gz"
    r1.write_text("x")
    r2.write_text("x")
    _patch_kbutillib(monkeypatch)

    result = kbase_io.upload_reads_to_kbase(
        local_path=str(r1), workspace="275692", object_name="ACN1",
        library_name="lib", sample_name="ACN1", read_type="short", rev_path=str(r2),
    )
    assert result["success"] is True
    assert result["kbase_ref"] == "275692/ACN1/1"
    saved = FakeReadsUtil.instances[-1].saved_objects[-1]
    objid, ws, obj, obj_type = saved
    assert obj_type == "KBaseFile.PairedEndLibrary"
    assert objid == "ACN1"
    assert obj["sequencing_tech"] == "Illumina"
    # The lib/lib1 fix: the saved object must use lib1 (KBase-required), not lib.
    assert "lib1" in obj and "lib" not in obj
    assert "lib2" in obj  # reverse mate present


def test_upload_single_end_long(tmp_path, monkeypatch):
    r1 = tmp_path / "ACN1_R1.fastq.gz"
    r1.write_text("x")
    _patch_kbutillib(monkeypatch)

    result = kbase_io.upload_reads_to_kbase(
        local_path=str(r1), workspace="7", object_name="ACN1",
        library_name="lib", sample_name="ACN1", read_type="long",
    )
    assert result["success"] is True
    objid, ws, obj, obj_type = FakeReadsUtil.instances[-1].saved_objects[-1]
    assert obj_type == "KBaseFile.SingleEndLibrary"
    assert obj["sequencing_tech"] == "OxfordNanopore"
    # Single-end: lib1 present (fixed), no reverse mate.
    assert "lib1" in obj and "lib" not in obj
    assert "lib2" not in obj


def test_upload_missing_file_fails(tmp_path, monkeypatch):
    _patch_kbutillib(monkeypatch)
    result = kbase_io.upload_reads_to_kbase(
        local_path=str(tmp_path / "missing.fastq.gz"), workspace="7",
        object_name="x", library_name="lib", sample_name="s", read_type="short",
    )
    assert result["success"] is False
    assert "not found" in result["error"].lower()


def test_upload_failure_reported(tmp_path, monkeypatch):
    r1 = tmp_path / "ACN1_R1.fastq.gz"
    r2 = tmp_path / "ACN1_R2.fastq.gz"
    r1.write_text("x")
    r2.write_text("x")
    _patch_kbutillib(monkeypatch, fail_upload=True)

    result = kbase_io.upload_reads_to_kbase(
        local_path=str(r1), workspace="7", object_name="ACN1",
        library_name="lib", sample_name="ACN1", read_type="short", rev_path=str(r2),
    )
    assert result["success"] is False
    assert "blew up" in result["error"]


# ---------------------------------------------------------------------------
# upload_reads_batch
# ---------------------------------------------------------------------------

def test_batch_hard_stops_on_unpaired_no_network(tmp_path, monkeypatch):
    _touch(tmp_path, "ACN1_R1.fastq.gz")
    _touch(tmp_path, "ACN1_R2.fastq.gz")
    _touch(tmp_path, "ACN2_R1.fastq.gz")  # unpaired -> hard stop

    def boom(*a, **k):
        raise AssertionError("no client should be built on hard-stop")
    monkeypatch.setattr(kbase_io, "KBReadsUtils", boom)

    result = kbase_io.upload_reads_batch(
        directory=str(tmp_path), workspace="7", library_name="lib"
    )
    assert result["success"] is False
    assert result["counts"]["problems"] == 1
    assert result["counts"]["uploaded"] == 0


def test_batch_dry_run_reports_plan(tmp_path, monkeypatch):
    for stem in ("ACN1", "ACN2"):
        _touch(tmp_path, f"{stem}_R1.fastq.gz")
        _touch(tmp_path, f"{stem}_R2.fastq.gz")
    _patch_kbutillib(monkeypatch, existing={"ACN1"})

    result = kbase_io.upload_reads_batch(
        directory=str(tmp_path), workspace="7", library_name="lib", dry_run=True
    )
    assert result["success"] is True
    assert result["counts"]["total_pairs"] == 2
    # ACN1 already present per the skip-list.
    assert result["counts"]["skipped_already"] == 1
    # Dry run uploads nothing.
    assert all(not inst.uploaded for inst in FakeReadsUtil.instances)


def test_batch_real_run_and_manifest(tmp_path, monkeypatch):
    for stem in ("ACN1", "ACN2"):
        _touch(tmp_path, f"{stem}_R1.fastq.gz")
        _touch(tmp_path, f"{stem}_R2.fastq.gz")
    _patch_kbutillib(monkeypatch)

    result = kbase_io.upload_reads_batch(
        directory=str(tmp_path), workspace="7", library_name="lib", jobs=1
    )
    assert result["success"] is True
    assert result["counts"]["uploaded"] == 2
    assert {u["object_name"] for u in result["uploaded"]} == {"ACN1", "ACN2"}
    # Manifest written with name -> ref.
    manifest = json.loads((tmp_path / "upload_manifest.json").read_text())
    assert manifest["ACN1"] == "7/ACN1/1"
    assert manifest["ACN2"] == "7/ACN2/1"


def test_batch_skiplist_skips_present(tmp_path, monkeypatch):
    for stem in ("ACN1", "ACN2"):
        _touch(tmp_path, f"{stem}_R1.fastq.gz")
        _touch(tmp_path, f"{stem}_R2.fastq.gz")
    _patch_kbutillib(monkeypatch, existing={"ACN1"})

    result = kbase_io.upload_reads_batch(
        directory=str(tmp_path), workspace="7", library_name="lib", jobs=1
    )
    assert result["counts"]["uploaded"] == 1
    assert result["counts"]["skipped_already"] == 1
    # Only ACN2 was actually uploaded (across all worker instances).
    all_uploaded = [u["obj_name"] for inst in FakeReadsUtil.instances for u in inst.uploaded]
    assert all_uploaded == ["ACN2"]


def test_batch_parallel_uploads_all(tmp_path, monkeypatch):
    for stem in ("ACN1", "ACN2", "ACN3", "ACN4"):
        _touch(tmp_path, f"{stem}_R1.fastq.gz")
        _touch(tmp_path, f"{stem}_R2.fastq.gz")
    _patch_kbutillib(monkeypatch)

    result = kbase_io.upload_reads_batch(
        directory=str(tmp_path), workspace="7", library_name="lib", jobs=3
    )
    assert result["success"] is True
    assert result["counts"]["uploaded"] == 4
    assert {u["object_name"] for u in result["uploaded"]} == {"ACN1", "ACN2", "ACN3", "ACN4"}


def test_batch_make_readsset(tmp_path, monkeypatch):
    for stem in ("ACN1", "ACN2"):
        _touch(tmp_path, f"{stem}_R1.fastq.gz")
        _touch(tmp_path, f"{stem}_R2.fastq.gz")
    _patch_kbutillib(monkeypatch)

    result = kbase_io.upload_reads_batch(
        directory=str(tmp_path), workspace="7", library_name="lib", jobs=1,
        make_readsset=True,
    )
    assert result["success"] is True
    assert result.get("readsset_name", "").endswith(".readsset")
    # A KBaseSets.ReadsSet was saved with both items (filter from the reads saves).
    sets = [s for inst in FakeReadsUtil.instances for s in inst.saved_objects
            if s[3] == "KBaseSets.ReadsSet"]
    assert len(sets) == 1
    objid, ws, obj_json, obj_type = sets[0]
    assert len(obj_json["items"]) == 2
