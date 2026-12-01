"""
KBase I/O workflow module (Celery-agnostic).

Uploads sequencing reads into a KBase narrative via KBUtilLib. KBUtilLib's
``KBReadsUtils`` uploads each FASTQ straight to the KBase Blobstore (Shock) over
HTTPS, registers a handle, builds the ``KBaseFile.PairedEndLibrary`` structure in
Python, and saves it with ``Workspace.save_objects`` -- no staging area, no ee2
job, no Globus. A KBase narrative *is* a workspace, so an object saved into the
narrative's workspace appears in that narrative's Data panel on refresh.

These functions are called by Celery tasks but contain no Celery-specific code.
"""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone

from kbutillib import KBReadsUtils, Reads

# Where the KBase token lives (project_root/credentials/kbase.json). This file
# is two levels up from this module (workflows/ -> aisynbiopipeline/ -> root).
CREDENTIALS_FILE = Path(__file__).parent.parent.parent / "credentials" / "kbase.json"

# Allowed characters in a derived KBase object name; anything else is replaced.
_OBJECT_NAME_ALLOWED = re.compile(r"[^A-Za-z0-9_.-]")

# A clean read file must end in _R1 / _R2 before the .fastq[.gz] extension.
_CLEAN_READ_RE = re.compile(r"^(?P<stem>.+)_(?P<dir>R[12])\.fastq(?:\.gz)?$")


# ---------------------------------------------------------------------------
# Auth / client construction
# ---------------------------------------------------------------------------

def get_kbase_token() -> str:
    """
    Resolve the KBase auth token.

    Precedence:
      1. The ``KBASE_TOKEN`` environment variable.
      2. The ``KBASE_TOKEN`` key in credentials/kbase.json.

    Raises:
        RuntimeError: If no token can be found, with setup instructions.
    """
    env_token = os.environ.get("KBASE_TOKEN")
    if env_token:
        return env_token.strip()

    if not CREDENTIALS_FILE.exists():
        raise RuntimeError(
            f"No KBase token found. Set the KBASE_TOKEN environment variable, or "
            f"create {CREDENTIALS_FILE} containing "
            f'{{"KBASE_TOKEN": "<your token>"}}. Get a token at '
            f"https://narrative.kbase.us -> your name -> Developer Tokens "
            f"(see credentials/README.md)."
        )

    with open(CREDENTIALS_FILE, "r") as f:
        creds = json.load(f)

    token = creds.get("KBASE_TOKEN")
    if not token:
        raise RuntimeError(
            f'"KBASE_TOKEN" key is missing or empty in {CREDENTIALS_FILE}. '
            f"Get a token at https://narrative.kbase.us -> your name -> "
            f"Developer Tokens (see credentials/README.md)."
        )
    return token.strip()


def get_default_workspace() -> Optional[str]:
    """Return KBASE_DEFAULT_WORKSPACE from credentials/kbase.json, if set."""
    if not CREDENTIALS_FILE.exists():
        return None
    with open(CREDENTIALS_FILE, "r") as f:
        creds = json.load(f)
    ws = creds.get("KBASE_DEFAULT_WORKSPACE")
    return ws or None


def make_reads_util() -> KBReadsUtils:
    """
    Construct a KBReadsUtils with the project's token.

    Uses the DIRECT class (not the KBUtilLib facade, which skips token-file
    discovery) and passes ``token=`` explicitly so the project's
    credentials/kbase.json + $KBASE_TOKEN convention is honored.
    """
    return KBReadsUtils(token=get_kbase_token())


# ---------------------------------------------------------------------------
# Read-pair discovery / naming (reused by single + batch upload)
# ---------------------------------------------------------------------------

def find_mate_file(fwd_file: Path) -> Optional[Path]:
    """
    Given a forward (R1) FASTQ file, find its reverse (R2) mate, if present.

    Handles the common Illumina naming conventions where "R1" is swapped for
    "R2" (e.g. ``_R1_``/``_R2_``, ``_R1.``/``_R2.``). Returns None if no mate
    file exists next to the forward file (treated as single-end).

    Args:
        fwd_file: Path to the forward reads file.

    Returns:
        Path to the reverse mate file, or None.
    """
    name = fwd_file.name
    for r1, r2 in (("_R1_", "_R2_"), ("_R1.", "_R2."), ("_1.", "_2.")):
        if r1 in name:
            candidate = fwd_file.parent / name.replace(r1, r2)
            if candidate.exists():
                return candidate
            return None
    return None


def derive_object_name(stem: str) -> str:
    """
    Derive a KBase object name from a read-pair filename stem.

    The stem IS the sample name (e.g. "ACN2791_1"). Any character outside the
    KBase-allowed set (A-Z a-z 0-9 _ . -) is replaced with '_' as a safety net;
    clean stems pass through unchanged.

    Args:
        stem: The shared filename stem of an R1/R2 pair.

    Returns:
        A sanitized KBase object name.
    """
    name = _OBJECT_NAME_ALLOWED.sub("_", stem).strip("_")
    return name or "unnamed"


def scan_clean_pairs(directory: str) -> List[Dict[str, Any]]:
    """
    Scan a flat directory for clean R1/R2 FASTQ pairs.

    Only the top level of ``directory`` is scanned (no recursion). Each file
    must match "<stem>_R1.fastq[.gz]" / "<stem>_R2.fastq[.gz]". Files are grouped
    by stem and paired.

    Args:
        directory: Path to the flat directory of clean read pairs.

    Returns:
        A list of records sorted by stem, each a dict:
          - stem: the shared filename stem (== sample / object name source)
          - r1: path to the R1 file (or None)
          - r2: path to the R2 file (or None)
          - status: 'paired' | 'unpaired' | 'unrecognized'
          - error: human-readable reason when status != 'paired' (else None)
        'unrecognized' records carry the offending filename in 'stem'.

    Raises:
        FileNotFoundError: If the directory does not exist.
    """
    dir_path = Path(directory)
    if not dir_path.is_dir():
        raise FileNotFoundError(f"Directory not found: {directory}")

    # Collect top-level fastq files only.
    fastq_files = sorted(
        p for p in dir_path.iterdir()
        if p.is_file() and (p.name.endswith(".fastq.gz") or p.name.endswith(".fastq"))
    )

    by_stem: Dict[str, Dict[str, Any]] = {}
    unrecognized: List[Dict[str, Any]] = []

    for f in fastq_files:
        m = _CLEAN_READ_RE.match(f.name)
        if not m:
            unrecognized.append({
                "stem": f.name,
                "r1": None,
                "r2": None,
                "status": "unrecognized",
                "error": (
                    f"'{f.name}' does not match the expected "
                    f"<stem>_R1.fastq.gz / <stem>_R2.fastq.gz contract"
                ),
            })
            continue

        stem = m.group("stem")
        direction = m.group("dir")  # "R1" or "R2"
        entry = by_stem.setdefault(stem, {"stem": stem, "r1": None, "r2": None})
        key = "r1" if direction == "R1" else "r2"
        if entry[key] is not None:
            # Two files map to the same (stem, direction) -- off-contract.
            entry.setdefault("_dup", []).append(str(f))
        else:
            entry[key] = str(f)

    records: List[Dict[str, Any]] = []
    for stem in sorted(by_stem):
        entry = by_stem[stem]
        if entry.get("_dup"):
            status = "unrecognized"
            error = (
                f"multiple files map to the same read direction for stem "
                f"'{stem}': {entry['_dup']}"
            )
        elif entry["r1"] and entry["r2"]:
            status = "paired"
            error = None
        else:
            status = "unpaired"
            missing = "R2" if entry["r1"] else "R1"
            present = entry["r1"] or entry["r2"]
            error = f"missing {missing} mate for stem '{stem}' (have {present})"
        records.append({
            "stem": stem,
            "r1": entry["r1"],
            "r2": entry["r2"],
            "status": status,
            "error": error,
        })

    records.extend(unrecognized)
    return records


# ---------------------------------------------------------------------------
# Single-pair upload
# ---------------------------------------------------------------------------

def _resolve_reads(local_path: str, read_type: str, rev_path: Optional[str]):
    """Determine (kb_read_type, files_dict, sequencing_tech) for a FASTQ.

    short -> paired Illumina (single if no mate found), long -> single Nanopore.
    """
    local_file = Path(local_path)
    if read_type == "long":
        return "single", {"fwd": str(local_file)}, "OxfordNanopore"

    # short / Illumina
    if rev_path is not None:
        rev = Path(rev_path)
    else:
        rev = find_mate_file(local_file)
    if rev is not None:
        return "paired", {"fwd": str(local_file), "rev": str(rev)}, "Illumina"
    return "single", {"fwd": str(local_file)}, "Illumina"


def _upload_reads_corrected(
    client: KBReadsUtils,
    reads: Reads,
    workspace: str,
    object_name: str,
    sequencing_tech: str,
) -> str:
    """Upload reads via KBUtilLib primitives, fixing the lib/lib1 field bug.

    KBUtilLib's ``upload_reads`` builds the library object with the field ``lib``,
    but KBase's ``KBaseFile.PairedEndLibrary`` / ``SingleEndLibrary`` types
    require ``lib1`` (confirmed by the Workspace type checker: "required fields:
    [lib1]"). This reuses KBUtilLib's working Shock-upload (`upload_blob_file`)
    and object builder (`_build_reads_object`), renames ``lib`` -> ``lib1`` on the
    built object, and saves it -- without modifying the installed library.

    TODO(upstream): report to Chris (KBUtilLib) -- _build_reads_object writes
    ``obj["lib"]`` where it should write ``obj["lib1"]``. Remove this shim once
    the library is fixed and switch back to ``client.upload_reads(...)``.
    """
    client.set_ws(workspace)

    shock_ids: Dict[str, str] = {}
    handle_ids: Dict[str, str] = {}
    fwd = reads.files.get("fwd")
    if not fwd:
        raise ValueError("no forward reads file to upload")
    sid, hid = client.upload_blob_file(fwd)
    shock_ids["fwd"], handle_ids["fwd"] = sid, hid
    if reads.read_type == "paired" and reads.files.get("rev"):
        sid, hid = client.upload_blob_file(reads.files["rev"])
        shock_ids["rev"], handle_ids["rev"] = sid, hid

    obj = client._build_reads_object(
        reads=reads, shock_ids=shock_ids, handle_ids=handle_ids,
        sequencing_tech=sequencing_tech,
    )
    # The one-field fix: KBase requires lib1, not lib.
    if "lib" in obj and "lib1" not in obj:
        obj["lib1"] = obj.pop("lib")

    obj_type = ("KBaseFile.SingleEndLibrary" if reads.read_type == "single"
                else "KBaseFile.PairedEndLibrary")
    result = client.save_ws_object(object_name, workspace, obj, obj_type)
    info = result[0]
    return f"{info[6]}/{info[0]}/{info[4]}"


def upload_reads_to_kbase(
    local_path: str,
    workspace: str,
    object_name: str,
    library_name: str,
    sample_name: str,
    read_type: str,
    rev_path: Optional[str] = None,
    metadata: Optional[Dict] = None,
    sequencing_tech: Optional[str] = None,
    util: Optional[KBReadsUtils] = None,
) -> Dict[str, Any]:
    """
    Upload one read library to a KBase workspace via KBUtilLib.

    The FASTQ(s) are uploaded directly to the Blobstore and a
    KBaseFile.PairedEndLibrary (or SingleEndLibrary) object is saved into the
    target workspace. No staging area / ee2 job is involved.

    Args:
        local_path: Path to the local forward (R1) FASTQ file (.gz ok).
        workspace: KBase workspace name or numeric id (the narrative).
        object_name: Name for the KBase object.
        library_name: Sequencing library name (for records).
        sample_name: Sample name (for records).
        read_type: 'short' (Illumina) or 'long' (Nanopore).
        rev_path: Explicit reverse (R2) FASTQ path; if None, short reads try
            find_mate_file() next to local_path.
        metadata: Optional extra metadata stored on the Reads object.
        sequencing_tech: Override the sequencing tech (else derived from
            read_type: Illumina / OxfordNanopore).
        util: An existing KBReadsUtils to reuse (batch supplies a per-worker
            instance); constructed if None.

    Returns:
        Dict with: success, kbase_ref (the 'ws/obj/ver' string on success),
        library_name, sample_name, read_type, local_path, workspace,
        object_name, metadata, and error (on failure).
    """
    start_time = datetime.now(timezone.utc)
    local_file = Path(local_path)

    try:
        if not local_file.exists():
            raise FileNotFoundError(f"FASTQ file not found: {local_path}")

        file_size = os.path.getsize(local_file)
        kb_read_type, files, derived_tech = _resolve_reads(local_path, read_type, rev_path)
        seq_tech = sequencing_tech or derived_tech

        reads = Reads(
            name=object_name,
            read_type=kb_read_type,
            files=files,
            metadata=metadata or None,
        )

        client = util or make_reads_util()
        ref = _upload_reads_corrected(client, reads, workspace, object_name, seq_tech)
        if not ref:
            raise RuntimeError(f"KBReadsUtils upload returned no reference")

        end_time = datetime.now(timezone.utc)
        return {
            'success': True,
            'kbase_ref': ref,
            'library_name': library_name,
            'sample_name': sample_name,
            'read_type': read_type,
            'local_path': str(local_file),
            'workspace': workspace,
            'object_name': object_name,
            'metadata': {
                'start_time': start_time.isoformat(),
                'end_time': end_time.isoformat(),
                'duration_seconds': (end_time - start_time).total_seconds(),
                'file_size': file_size,
                'sequencing_tech': seq_tech,
                'kb_read_type': kb_read_type,
            },
        }

    except Exception as e:
        end_time = datetime.now(timezone.utc)
        return {
            'success': False,
            'library_name': library_name,
            'sample_name': sample_name,
            'read_type': read_type,
            'local_path': str(local_file) if local_file else None,
            'workspace': workspace,
            'object_name': object_name,
            'error': str(e),
            'metadata': {
                'start_time': start_time.isoformat(),
                'end_time': end_time.isoformat(),
                'duration_seconds': (end_time - start_time).total_seconds(),
            },
        }


# ---------------------------------------------------------------------------
# Batch upload of a clean, flat directory of read pairs
# ---------------------------------------------------------------------------

def _list_existing_object_names(util: KBReadsUtils, workspace: str) -> set:
    """Return the set of existing PairedEndLibrary object names in a workspace."""
    try:
        objs = util.list_ws_objects(workspace, type="KBaseFile.PairedEndLibrary")
        return set(objs.keys())
    except Exception:
        # If listing fails (e.g. empty/new ws), treat as nothing present.
        return set()


def upload_reads_batch(
    directory: str,
    workspace: str,
    library_name: str,
    read_type: str = "short",
    dry_run: bool = False,
    jobs: int = 4,
    sequencing_tech: str = "Illumina",
    manifest_path: Optional[str] = None,
    make_readsset: bool = False,
    readsset_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Upload every clean R1/R2 pair in a flat directory to a KBase workspace.

    Enforces a strict input contract (see scan_clean_pairs): the directory must
    contain only paired "<stem>_R1"/"<stem>_R2" FASTQs. If ANY file is unpaired
    or off-contract, the batch is rejected and nothing is uploaded ("hard-stop").
    Each pair becomes a KBase PairedEndLibrary named after its stem (via
    derive_object_name), uploaded directly to the Blobstore (no staging/ee2).

    Idempotency: object names already present in the target workspace are skipped
    (workspace skip-list via list_ws_objects), so the batch is resumable.

    Args:
        directory: Flat directory of clean read pairs.
        workspace: Target KBase workspace name or numeric id.
        library_name: Sequencing library name (recorded on each object).
        read_type: 'short' (paired Illumina, default) or 'long'.
        dry_run: If True, report the plan (one read-only skip-list call) and
            upload nothing.
        jobs: Max pairs uploaded concurrently (bounded Blobstore uploads). A
            fresh KBReadsUtils is built per worker to avoid set_ws races.
            jobs=1 runs serially.
        sequencing_tech: Sequencing platform recorded on each object.
        manifest_path: Where to write the running results manifest (name -> ref).
            Defaults to <directory>/upload_manifest.json.
        make_readsset: After upload, group all refs into a KBaseSets.ReadsSet.
        readsset_name: Name for that ReadsSet (default "<dir basename>.readsset").

    Returns:
        Summary dict: success, dry_run, directory, workspace, counts{...},
        problems, and (real runs) uploaded / skipped_already / failed lists,
        plus readsset_ref when make_readsset.
    """
    records = scan_clean_pairs(directory)
    paired = [r for r in records if r["status"] == "paired"]
    problems = [r for r in records if r["status"] != "paired"]

    base = {
        "dry_run": dry_run,
        "directory": str(directory),
        "workspace": workspace,
    }

    # Hard-stop: refuse the whole batch if anything is off-contract.
    if problems:
        return {
            **base,
            "success": False,
            "error": (
                f"Directory is not a clean set of read pairs: "
                f"{len(problems)} problem file(s). Nothing was uploaded."
            ),
            "counts": {
                "total_pairs": len(paired),
                "uploaded": 0,
                "skipped_already": 0,
                "failed": 0,
                "problems": len(problems),
            },
            "problems": problems,
        }

    # Build the workspace skip-list once (read-only; also used in dry-run for a
    # truthful plan).
    skiplist_util = make_reads_util()
    existing = _list_existing_object_names(skiplist_util, workspace)

    if dry_run:
        plan = []
        for r in paired:
            obj = derive_object_name(r["stem"])
            plan.append({
                "stem": r["stem"],
                "object_name": obj,
                "r1": r["r1"],
                "r2": r["r2"],
                "already_uploaded": obj in existing,
            })
        return {
            **base,
            "success": True,
            "counts": {
                "total_pairs": len(paired),
                "uploaded": 0,
                "skipped_already": sum(1 for p in plan if p["already_uploaded"]),
                "failed": 0,
                "problems": 0,
            },
            "problems": [],
            "plan": plan,
        }

    manifest = Path(manifest_path) if manifest_path else Path(directory) / "upload_manifest.json"

    uploaded: List[Dict[str, Any]] = []
    skipped_already: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    manifest_data: Dict[str, Any] = {}

    def write_manifest():
        try:
            manifest.write_text(json.dumps(manifest_data, indent=2))
        except OSError:
            pass  # manifest is best-effort progress tracking

    # Partition into to-upload vs already-present.
    to_upload = []
    for r in paired:
        obj = derive_object_name(r["stem"])
        if obj in existing:
            skipped_already.append({"stem": r["stem"], "object_name": obj,
                                    "kbase_ref": "skipped-already-present"})
            manifest_data[obj] = "skipped-already-present"
        else:
            to_upload.append((r, obj))
    write_manifest()

    def process_pair(record_obj):
        r, obj = record_obj
        # Fresh util per worker: set_ws mutates instance state, so sharing one
        # across threads would race.
        worker_util = make_reads_util()
        result = upload_reads_to_kbase(
            local_path=r["r1"],
            workspace=workspace,
            object_name=obj,
            library_name=library_name,
            sample_name=r["stem"],
            read_type=read_type,
            rev_path=r["r2"],
            sequencing_tech=sequencing_tech,
            util=worker_util,
        )
        return r, obj, result

    results_iter = []
    if jobs <= 1:
        results_iter = (process_pair(ro) for ro in to_upload)
        for r, obj, result in results_iter:
            _record_upload(result, r, obj, uploaded, failed, manifest_data)
            write_manifest()
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(process_pair, ro): ro for ro in to_upload}
            for fut in as_completed(futures):
                r, obj, result = fut.result()
                _record_upload(result, r, obj, uploaded, failed, manifest_data)
                write_manifest()

    summary = {
        **base,
        "success": len(failed) == 0,
        "counts": {
            "total_pairs": len(paired),
            "uploaded": len(uploaded),
            "skipped_already": len(skipped_already),
            "failed": len(failed),
            "problems": 0,
        },
        "problems": [],
        "uploaded": uploaded,
        "skipped_already": skipped_already,
        "failed": failed,
        "manifest": str(manifest),
    }

    # Optionally group everything into a KBaseSets.ReadsSet.
    if make_readsset and len(failed) == 0:
        refs = {u["object_name"]: u["kbase_ref"] for u in uploaded}
        # Include already-present objects too, by resolving their refs.
        set_name = readsset_name or f"{Path(directory).name}.readsset"
        try:
            readsset_ref = _create_readsset(skiplist_util, workspace, set_name,
                                            refs, library_name)
            summary["readsset_ref"] = readsset_ref
            summary["readsset_name"] = set_name
        except Exception as e:
            summary["readsset_error"] = str(e)

    return summary


def _record_upload(result, r, obj, uploaded, failed, manifest_data):
    """Classify one upload result into the uploaded/failed buckets + manifest."""
    if result.get("success"):
        uploaded.append({"stem": r["stem"], "object_name": obj,
                         "kbase_ref": result.get("kbase_ref")})
        manifest_data[obj] = result.get("kbase_ref")
    else:
        failed.append({"stem": r["stem"], "object_name": obj,
                       "error": result.get("error")})
        manifest_data[obj] = None


def _create_readsset(util: KBReadsUtils, workspace: str, set_name: str,
                     refs: Dict[str, str], description: str) -> str:
    """Build a KBaseSets.ReadsSet from uploaded reads refs and save it."""
    items = [{"ref": ref, "label": name}
             for name, ref in sorted(refs.items())
             if ref and "/" in str(ref)]
    readsset = {"description": description, "items": items}
    util.save_ws_object(set_name, workspace, readsset, "KBaseSets.ReadsSet")
    return set_name


# ---------------------------------------------------------------------------
# Download (not yet wired to KBUtilLib)
# ---------------------------------------------------------------------------

def download_reads_from_kbase(
    kbase_ref: str,
    library_name: str,
    sample_name: str,
    read_type: str,
    data_root: str = "ai_synbio_data",
) -> Dict[str, Any]:
    """
    Download reads from KBase to local storage.

    Not yet implemented against KBUtilLib's KBReadsUtils.download_reads; the
    previous ee2-based implementation was removed with the dead staging route.
    """
    raise NotImplementedError(
        "download_reads_from_kbase is not yet wired to KBUtilLib. "
        "Use KBReadsUtils.download_reads once its signature is confirmed."
    )


def get_received_directory(library_name: str, read_type: str, data_root: str = "ai_synbio_data") -> Path:
    """
    Get the 'received' directory for downloaded reads.

    Args:
        library_name: Name of the sequencing library
        read_type: Type of reads ('short' or 'long')
        data_root: Root directory for data

    Returns:
        Path to the received directory
    """
    from aisynbiopipeline.data import get_received_path

    received_dir = get_received_path(library_name, read_type, data_root)
    received_dir.mkdir(parents=True, exist_ok=True)
    return received_dir
