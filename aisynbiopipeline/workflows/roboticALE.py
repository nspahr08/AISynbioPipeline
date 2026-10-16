"""
Robotic ALE data processing module.
"""

import pandas as pd
import numpy as np
from pathlib import Path
import shutil
import re
import os
import warnings
from datetime import datetime


PLATE_WELLS = [f"{row}{col}" for row in "ABCDEFGH" for col in range(1, 13)]
REQUIRED_PLATE_LAYOUT_COLUMNS = [
    'Name', 'Experiment', 'Type', 'Condition', 'Strain_name',
    'Transforming_DNA', 'Protocol', 'Parent_sample', 'Replicate_samples',
    'Plate_name', 'Microtiter_plate_well', 'Plotting_group_number',
    'Plotting_group_name', 'Blank'
]
REQUIRED_PROCESSED_DATA_COLUMNS = [
    'filename', 'experiment', 'file_ID', 'timestamp', 'series',
    'plate_index', 'transfer', 'reading', 'row', 'column', 'od', 'well',
    'datetime', 'Name', 'Experiment', 'Type', 'Condition', 'Strain_name',
    'Transforming_DNA', 'Protocol', 'Parent_sample', 'Replicate_samples',
    'Plate_name', 'Microtiter_plate_well', 'Plotting_group_number',
    'Plotting_group_name', 'Blank', 'background'#, 'innoculation_timestamp', 'timepoint'
    ]


def load_and_verify_plate_layout(path, write_to=None):
    """
    Load and verify a plate layout CSV file.
    
    Validates that the plate layout contains all required columns, properly
    formatted plate wells, and consistent naming across the layout.
    
    Args:
        path: Path to the plate_layout.csv file.
        write_to: Optional path to write the verified dataframe to a new location.
    
    Returns:
        pandas.DataFrame: The verified plate layout dataframe.
    
    Raises:
        ValueError: If the plate layout fails validation checks.
    """
    # Load CSV into dataframe
    df = pd.read_csv(path)
    
    # Required columns
    required_columns = REQUIRED_PLATE_LAYOUT_COLUMNS
    
    # Check for required columns
    missing_columns = set(required_columns) - set(df.columns)
    if missing_columns:
        raise ValueError(f"Missing required columns: {missing_columns}")
    
    # Check that all well values are valid
    invalid_wells = set(df['Microtiter_plate_well']) - set(PLATE_WELLS)
    if invalid_wells:
        raise ValueError(f"Invalid well coordinates found: {sorted(invalid_wells)}")
    
    # Verify each unique 'Plate_name' has 96 unique well coordinates
    wells_per_plate = df.groupby('Plate_name')['Microtiter_plate_well'].nunique()
    invalid_plates = wells_per_plate[wells_per_plate != 96]
    if len(invalid_plates) > 0:
        raise ValueError(
            f"Plates with incorrect number of wells (expected 96): "
            f"{invalid_plates.to_dict()}"
        )
    
    # Verify each 'Plate_name'-'Microtiter_plate_well' combination occurs only once
    plate_well_combo = df.groupby(['Plate_name', 'Microtiter_plate_well']).size()
    duplicates = plate_well_combo[plate_well_combo > 1]
    if len(duplicates) > 0:
        raise ValueError(
            f"Duplicate 'Plate_name'-'Microtiter_plate_well' combinations found: "
            f"{duplicates.to_dict()}"
        )
    
    # Verify each unique 'Name' has a unique 'Plate_name'-'Microtiter_plate_well' combination
    name_location = df.groupby('Name')[['Plate_name', 'Microtiter_plate_well']].nunique()
    duplicates_by_name = name_location[
        (name_location['Plate_name'] > 1) | (name_location['Microtiter_plate_well'] > 1)
    ]
    if len(duplicates_by_name) > 0:
        raise ValueError(
            f"Sample 'Name' values with multiple plate locations: "
            f"{duplicates_by_name.index.tolist()}"
        )
    
    # Write to new location if specified
    if write_to is not None:
        Path(write_to).parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(write_to, index=False)
    
    return df


def build_per_well_layout(data):
    """
    Synthesize a minimal plate layout from the data itself.

    Used when no plate_layout file is supplied: each (plate, well) becomes its
    own sample (``Name``) and its own plotting group, so downstream processing
    and plotting run unchanged and produce one growth curve per well per plate.

    Args:
        data: The extracted robotic OD dataframe (output of
            ``extract_robotic_od_data_to_df``), containing at least the
            ``series`` (plate) and ``well`` columns.

    Returns:
        pandas.DataFrame: A layout dataframe with all
        ``REQUIRED_PLATE_LAYOUT_COLUMNS``, ready for
        ``map_plate_layout_to_data``.
    """
    wells = (
        data[['series', 'well']]
        .drop_duplicates()
        .sort_values(['series', 'well'])
        .reset_index(drop=True)
    )
    tag = wells['series'].astype(str) + '_' + wells['well'].astype(str)
    return pd.DataFrame({
        'Name': tag,
        'Experiment': pd.NA,
        'Type': pd.NA,
        'Condition': pd.NA,
        'Strain_name': tag,  # non-null so no well is treated as a media/background well
        'Transforming_DNA': pd.NA,
        'Protocol': pd.NA,
        'Parent_sample': pd.NA,
        'Replicate_samples': pd.NA,
        'Plate_name': wells['series'],
        'Microtiter_plate_well': wells['well'],
        'Plotting_group_number': range(len(wells)),
        'Plotting_group_name': wells['well'],
        'Blank': False,
    })


def load_and_verify_robotic_od_data(data_folder, file_name_pattern, destination_folder=None, copy_to_destination=False):
    """
    Load and verify robotic OD data files.
    
    Copies all .txt files from the data folder to the destination folder,
    validating that filenames match the pattern and data is properly formatted.
    Copying is optional via the `copy_to_destination` flag.
    
    Args:
        data_folder: Path to the folder containing .txt data files.
        file_name_pattern: Regex pattern that filenames must match with named groups.
        destination_folder: Optional path to copy verified files to. Required if copy_to_destination=True.
        copy_to_destination: Whether to copy validated files to destination folder.
    
    Returns:
        list: List of paths to the copied files, or input files if copy disabled.
    
    Raises:
        ValueError: If any file fails validation.
    """
    data_path = Path(data_folder)
    dest_path = None
    if copy_to_destination:
        if destination_folder is None:
            raise ValueError("destination_folder must be provided when copy_to_destination is True")
        dest_path = Path(destination_folder)
        dest_path.mkdir(parents=True, exist_ok=True)
    
    copied_files = []
    
    # Find all .txt files
    txt_files = list(data_path.glob("*.txt"))
    
    if not txt_files:
        raise ValueError(f"No .txt files found in {data_folder}")
    
    # file_name_pattern is expected to be a regex with named groups
    regex = re.compile(file_name_pattern)
    required_groups = {'experiment', 'timestamp', 'uniqueID', 'series', 'transfer', 'timepoint'}
    if not required_groups.issubset(regex.groupindex.keys()):
        missing = required_groups - set(regex.groupindex.keys())
        raise ValueError(
            f"file_name_pattern regex must define named groups {sorted(required_groups)}, missing: {sorted(missing)}"
        )

    for txt_file in txt_files:
        # Check filename regex and named groups
        match = regex.match(txt_file.name)
        if not match:
            raise ValueError(f"Filename {txt_file.name} does not match regex pattern {file_name_pattern}")
        if not required_groups.issubset(match.groupdict().keys()):
            raise ValueError(
                f"Filename {txt_file.name} match does not include required groups: {sorted(required_groups)}"
            )

        # Load and verify data
        try:
            df = pd.read_csv(txt_file, sep=',', header=None)
        except Exception as e:
            raise ValueError(f"Failed to read {txt_file.name} as comma-delimited: {e}")
        
        # Check shape: 8 rows x 12 columns
        if df.shape != (8, 12):
            raise ValueError(f"File {txt_file.name} has shape {df.shape}, expected (8, 12)")
        
        # Check all values are floats
        try:
            df.astype(float)
        except ValueError as e:
            raise ValueError(f"File {txt_file.name} contains non-numeric values: {e}")
        
        # Copy to destination if requested
        if copy_to_destination:
            dest_file = dest_path / txt_file.name
            shutil.copy2(txt_file, dest_file)
            copied_files.append(str(dest_file))
        else:
            copied_files.append(str(txt_file))

    # Ensure that there are any files that passed validation checks
    if len(copied_files) == 0:
        raise ValueError("No files passed validation checks.")
    
    return copied_files


# Row-major (row outer, column inner) order of the 8x12 plate, matching how each
# plate-reader file is flattened below. Precomputed once since it never changes.
_PLATE_ROW_IDX = np.repeat(np.arange(8), 12)      # 0,0,...,0,1,1,...  (len 96)
_PLATE_COL_IDX = np.tile(np.arange(12), 8)        # 0,1,...,11,0,1,...  (len 96)
_PLATE_WELLS = ["ABCDEFGH"[r] + str(c + 1)        # A1,A2,...,A12,B1,... (len 96)
                for r, c in zip(_PLATE_ROW_IDX, _PLATE_COL_IDX)]


def extract_robotic_od_data_to_df(
    data_files: list[str],
    fname_pattern,
):
    # Define file pattern for plate reader files
    fname_pattern = re.compile(fname_pattern)

    # Build one tidy frame per file, then concat once at the end. Concatenating
    # inside the per-well loop is quadratic (each step copies the whole growing
    # frame); a single concat of per-file frames is linear.
    per_file_frames = []
    for f in data_files:
        match = fname_pattern.match(os.path.basename(f))

        # Read the 8x12 plate and flatten it row-major to align with the
        # precomputed row/column/well indices.
        datafile = pd.read_csv(f, header=None)
        od = datafile.iloc[0:8, 0:12].to_numpy().flatten()

        # Parse the filename once; scalars broadcast across all 96 wells.
        timestamp = int(match.group('timestamp'))
        per_file_frames.append(pd.DataFrame({
            'filename': f,
            'experiment': str(match.group('experiment')),
            'file_ID': str(match.group('uniqueID')),
            'timestamp': timestamp,
            'series': str(match.group('series')),
            'plate_index': int(match.group('transfer')),
            'transfer': int(match.group('transfer')),
            'reading': str(match.group('timepoint')),
            'row': _PLATE_ROW_IDX,
            'column': _PLATE_COL_IDX,
            'od': od,
            'well': _PLATE_WELLS,
            # Same local-time conversion as before; one call per file (all 96
            # wells share the file's timestamp) instead of one call per well.
            'datetime': datetime.fromtimestamp(timestamp).isoformat(),
        }))

    if not per_file_frames:
        return pd.DataFrame()

    data = pd.concat(per_file_frames, ignore_index=True)
    data['datetime'] = pd.to_datetime(data['datetime'])

    return data


EXCLUSION_COLUMNS = ['series', 'file_ID', 'plate_index', 'reading']
# plate_index and reading may be left blank in an exclusion row to mean "any".
EXCLUSION_WILDCARD_COLUMNS = ['plate_index', 'reading']


def exclude_obsolete_data(df, exclusions):
    """
    Drop obsolete/duplicate readings produced when the robot restarts a run
    phase from an earlier plate.

    When the robot fails mid-plate and, on restart, resumes a series from an
    earlier plate under a new ``file_ID``, the earlier run phase's overlapping
    readings become obsolete duplicates (data files are never overwritten). This
    removes explicitly listed readings **before** ``compute_cumulative_transfer``
    runs, so each phase's maximum ``plate_index`` — and therefore the cumulative
    transfer offsets — reflect only the kept data. Run it right after
    ``extract_robotic_od_data_to_df`` (while ``plate_index`` still equals the raw
    per-phase index from the filename) and before ``compute_cumulative_transfer``.

    Args:
        df: Extracted robotic OD dataframe (output of
            ``extract_robotic_od_data_to_df``), with ``series``, ``file_ID``,
            ``plate_index`` and ``reading`` columns.
        exclusions: Rows to drop, as a pandas.DataFrame, a path to a CSV
            (str/Path), or None. Must have columns ``series``, ``file_ID``,
            ``plate_index`` and ``reading``. ``series``/``file_ID`` are always
            required; ``plate_index`` and ``reading`` may each be left blank/NA
            to mean "any", e.g.:
              - both blank: drops every reading of that ``(series, file_ID)``
                run phase;
              - ``plate_index`` blank, ``reading`` given: drops that reading
                type across every plate of the phase;
              - ``reading`` blank, ``plate_index`` given: drops that plate
                across every reading type;
              - both given: drops the exact
                ``(series, file_ID, plate_index, reading)`` match.
            None or an empty table is a no-op.

    Returns:
        pandas.DataFrame: ``df`` with the matching rows removed (index reset).
        All columns, including the raw ``plate_index``, are otherwise unchanged.

    Raises:
        ValueError: If ``exclusions`` is missing a required column.
    """
    if exclusions is None:
        return df
    if isinstance(exclusions, (str, Path)):
        exclusions = pd.read_csv(exclusions)
    if len(exclusions) == 0:
        return df

    missing = set(EXCLUSION_COLUMNS) - set(exclusions.columns)
    if missing:
        raise ValueError(
            f"exclusions is missing required columns: {sorted(missing)}"
        )

    SEP = '\x00'

    def as_key(s):
        # Extracted columns can be object dtype; compare as stripped strings.
        return s.astype(str).str.strip()

    def plate_key(s):
        return pd.to_numeric(s, errors='coerce').astype('Int64').astype(str)

    # Data-side keys, one per combination of which fields are pinned.
    df_s, df_f = as_key(df['series']), as_key(df['file_ID'])
    df_p, df_r = plate_key(df['plate_index']), as_key(df['reading'])
    df_phase = df_s + SEP + df_f
    df_by_reading = df_phase + SEP + df_r
    df_by_plate = df_phase + SEP + df_p
    df_full = df_by_plate + SEP + df_r

    # Exclusion-side keys, split by which of plate_index/reading are blank.
    ex_s, ex_f = as_key(exclusions['series']), as_key(exclusions['file_ID'])
    ex_p_num = pd.to_numeric(exclusions['plate_index'], errors='coerce')
    ex_r = as_key(exclusions['reading'])
    no_plate = ex_p_num.isna()
    no_reading = exclusions['reading'].isna() | (ex_r == '') | (ex_r.str.lower() == 'nan')

    ex_p = ex_p_num.astype('Int64').astype(str)
    both_blank = no_plate & no_reading
    only_reading = no_plate & ~no_reading
    only_plate = ~no_plate & no_reading
    neither_blank = ~no_plate & ~no_reading

    drop_phase_keys = set(ex_s[both_blank] + SEP + ex_f[both_blank])
    drop_reading_keys = set(
        ex_s[only_reading] + SEP + ex_f[only_reading] + SEP + ex_r[only_reading]
    )
    drop_plate_keys = set(
        ex_s[only_plate] + SEP + ex_f[only_plate] + SEP + ex_p[only_plate]
    )
    drop_full_keys = set(
        ex_s[neither_blank] + SEP + ex_f[neither_blank] + SEP
        + ex_p[neither_blank] + SEP + ex_r[neither_blank]
    )

    # Warn on exclusion rows that match nothing (likely a mistyped
    # file_ID / plate_index / reading), so silent no-ops don't hide user error.
    unmatched = (
        [k for k in drop_phase_keys if k not in set(df_phase)]
        + [k for k in drop_reading_keys if k not in set(df_by_reading)]
        + [k for k in drop_plate_keys if k not in set(df_by_plate)]
        + [k for k in drop_full_keys if k not in set(df_full)]
    )
    if unmatched:
        warnings.warn(
            "exclude_obsolete_data: %d exclusion(s) matched no readings "
            "(check series/file_ID/plate_index/reading): %s"
            % (len(unmatched), sorted(k.replace(SEP, '|') for k in unmatched))
        )

    drop = (
        df_phase.isin(drop_phase_keys)
        | df_by_reading.isin(drop_reading_keys)
        | df_by_plate.isin(drop_plate_keys)
        | df_full.isin(drop_full_keys)
    )
    return df.loc[~drop].reset_index(drop=True)


def compute_cumulative_transfer(df):
    """
    Overwrite ``transfer`` with a cumulative transfer number that is
    continuous across robot run-phase restarts.

    A dataset may contain multiple ``series`` (plates) that run in parallel and
    may be on different transfers; each continuous run phase of a series has its
    own unique ``file_ID``, and on a restart the robot resets that series'
    within-phase index (``plate_index``) back to 1. The cumulative transfer is
    therefore computed **independently per series**: within each
    ``(experiment, series)`` the run phases are ordered by their earliest
    ``timestamp`` and each phase is offset by the total number of transfers
    completed in that series' earlier phases (the sum of every earlier phase's
    maximum ``plate_index``). ``plate_index`` is left untouched as the raw
    per-phase index. When a series has a single run phase, its ``transfer`` is
    unchanged.
    """
    # The extracted dataframe is built from per-row Series, so timestamp /
    # plate_index can arrive as object dtype; coerce before numeric groupby ops.
    phases = (
        df.assign(_ts=pd.to_numeric(df['timestamp']),
                  _plate_index=pd.to_numeric(df['plate_index']))
          .groupby(['experiment', 'series', 'file_ID'])
          .agg(start=('_ts', 'min'),
               phase_transfers=('_plate_index', 'max'))
          .reset_index()
          .sort_values(['experiment', 'series', 'start'])
    )
    # Offset = cumulative transfers of all *earlier* run phases of the same
    # series (series run in parallel and are numbered independently).
    phases['offset'] = (
        phases.groupby(['experiment', 'series'])['phase_transfers'].cumsum()
        - phases['phase_transfers']
    )
    df = df.merge(phases[['experiment', 'series', 'file_ID', 'offset']],
                  on=['experiment', 'series', 'file_ID'], how='left')
    df['transfer'] = df['offset'] + pd.to_numeric(df['plate_index'])
    df.drop(columns=['offset'], inplace=True)
    return df


def normalize_transfer_start(df):
    """Shift each series' cumulative transfer numbers so the smallest is 0.

    When an experiment is restarted *in the middle* of a robotic run, its data
    begins partway through (``plate_index`` > 1), so after
    ``compute_cumulative_transfer`` the earliest ``transfer`` present for a
    series can be > 0 with no earlier transfers in the data. This renumbers
    **independently per ``(experiment, series)``**: the minimum ``transfer`` of
    each series is its offset, subtracted from every ``transfer`` in that series
    (min 3 -> offset 3 -> 0,1,2,...; min 0 -> offset 0 -> unchanged). ``plate_index``
    and all other columns are untouched. Run after ``compute_cumulative_transfer``.
    """
    df = df.copy()
    transfer = pd.to_numeric(df['transfer'])
    offset = transfer.groupby([df['experiment'], df['series']]).transform('min')
    df['transfer'] = transfer - offset
    return df


def map_plate_layout_to_data(robotic_od_data_df, verified_plate_layout_df):
    df = robotic_od_data_df.merge(
        verified_plate_layout_df,
        left_on=['series', 'well'],
        right_on=['Plate_name', 'Microtiter_plate_well'],
        how='left'
        )
    return df


def compute_background(df):  # DOUBLE CHECK THAT THIS IS CORRECT!!!
    
    # Calculate a background value for each plate reader measurement
    # (based on the wells that only contain media)
    
    df['background'] = pd.NA
    df['background'] = df.groupby(
        ['experiment', 'series', 'plate_index', 'timestamp']
        )['od'].transform(
        lambda x: x[df.loc[x.index, 'Strain_name'].isna()].mean()
        )
    
    return df


def compute_inoculation(df, first_reading_is_blank=False):
    """
    Assign an inoculation timestamp to each reading and compute the
    timepoint (in hours) of every reading relative to it.

    The inoculation timestamp is the oldest timestamp within each
    ``(experiment, series, Name, transfer)`` group, where ``transfer`` is the
    cumulative transfer number (see ``compute_cumulative_transfer``) so that
    run phases separated by a robot restart are not merged. When
    ``first_reading_is_blank`` is True the oldest reading of each group
    was taken before inoculation (a blank/media reading) and is skipped:
    the second-oldest timestamp is used as the inoculation timestamp
    instead. Blank readings therefore end up with a negative timepoint.
    Groups with only a single timestamp fall back to that timestamp.
    """

    if first_reading_is_blank:
        def inoc_time_function(x):
            unique_times = x.drop_duplicates().sort_values()
            # Can't skip the first reading if it's the only one.
            if len(unique_times) == 1:
                return unique_times.iloc[0]
            return unique_times.iloc[1]
    else:
        def inoc_time_function(x):
            return x.min()

    df['inoculation_timestamp'] = pd.NA
    live_t = df['reading'] != 'contam'  # Only consider readings taken at or after inoculation
    df.loc[live_t, 'inoculation_timestamp'] = df.loc[live_t].groupby(
            ['experiment', 'series', 'Name', 'transfer']
            )['datetime'].transform(inoc_time_function)

    def calc_timepoint(time_0, time):
        # time_0/time may be pandas Timestamps or ISO-format strings;
        # pd.Timestamp handles both.
        if pd.isna(time_0) or pd.isna(time):
            return pd.NA
        delta = pd.Timestamp(time) - pd.Timestamp(time_0)
        return delta.total_seconds() / 3600

    df['timepoint'] = df.apply(
        lambda x: calc_timepoint(x['inoculation_timestamp'], x['datetime']),
        axis=1
    )

    return df


def correct_timestamps(df, path_to_ats_folder):
    # Accurate timestamps become available after completion of the robotic run.
    ats_df = pd.DataFrame()
    for filename in os.listdir(path_to_ats_folder):
        if filename.endswith('.csv'):
            ats_df = pd.concat([ats_df, pd.read_csv(os.path.join(path_to_ats_folder, filename))])

    # Match each reading file to its accurate timestamp by basename. Compute the
    # two mismatch sets directly so we can warn about either side failing to
    # match, then inner-merge to keep only readings that have a timestamp.
    df['file_basename'] = df['filename'].transform(lambda x: os.path.basename(x))
    reading_files = set(df['file_basename'].dropna())
    ats_files = set(ats_df['bmg filename'].dropna())

    # Readings with no accurate timestamp (dropped below): warn so a missing or
    # not-yet-available ATS file doesn't silently discard data.
    no_ats = sorted(reading_files - ats_files)
    if no_ats:
        warnings.warn(
            "correct_timestamps: %d reading file(s) have no accurate timestamp "
            "and were dropped: %s" % (len(no_ats), no_ats)
        )

    # Accurate timestamps with no corresponding reading (ignored below): warn so
    # an extra/stale ATS entry doesn't go unnoticed.
    no_reading = sorted(ats_files - reading_files)
    if no_reading:
        warnings.warn(
            "correct_timestamps: %d accurate-timestamp entr(y/ies) have no "
            "corresponding reading in the data and were ignored: %s"
            % (len(no_reading), no_reading)
        )

    # Inner merge keeps only reading files that matched an accurate timestamp.
    # Unlike an outer merge it introduces no NaN rows, so integer columns such
    # as `transfer` keep their int dtype instead of being upcast to float.
    df = pd.merge(df, ats_df, left_on='file_basename', right_on='bmg filename',
                  how='inner')
    df.drop(columns=['datetime'], inplace=True)

    df['utc timestamp'].transform(lambda x: datetime.strptime(x, '%Y-%m-%d %H:%M:%S.%f'))
    df.rename(columns={'utc timestamp': 'datetime'}, inplace=True)
    df['datetime'] = pd.to_datetime(df['datetime'])

    return df


def verify_and_write_processed_data(df, output_path=None):
    # Verify that all required columns are present
    for col in REQUIRED_PROCESSED_DATA_COLUMNS:
        if col not in df.columns:
            raise ValueError(f"Column '{col}' is missing from the processed data.")

    if output_path:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(output_path, index=False)
