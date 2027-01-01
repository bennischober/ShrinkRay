from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import stat
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from shrinkray.logger import log_error
from shrinkray.replace import swap_leftover

SCHEMA_VERSION = 32
# the copied-stream size measurement's version, part of the plan fingerprint
# (issue #1033): migration 32 adds the column with default 0, which no row
# written by this code matches, so a plan an older binary writes after a
# downgrade misses the lookup instead of being reused with its old split.
PLAN_MEASUREMENT_VERSION = 1

if TYPE_CHECKING:
    # engine is ABOVE db in the layer contract; the summary type arrives as
    # an annotation only (a runtime import here would be an upward edge)
    from shrinkray.engine.crop import CropSummary

# a missing file's row (and its encode history) is hard-deleted only when this
# many scans in a row did not find it AND it has been missing for this many days.
# The grace period also protects against accidental mass deletions (e.g. a
# renamed media folder). The scans alone do not: one start of the server with
# the backlog on scans the library three times (issue #874)
MISSING_GRACE = 3
MISSING_GRACE_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    hash TEXT,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    duration TEXT,
    duration_raw REAL,
    fps REAL,
    codec TEXT,
    bitrate REAL,
    aspect_ratio TEXT,
    width INTEGER,
    height INTEGER,
    crop INTEGER,
    hdr INTEGER,
    other_codecs TEXT,
    audio_languages TEXT,
    missing_scans INTEGER NOT NULL DEFAULT 0,
    missing_since TEXT,
    scanned_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- when the film was first seen: when it was catalogued, or earlier by the
    -- watcher while its copy was still in progress; NULL for a row older than
    -- the column (unknown, never guessed when it is next scanned, issue #945)
    first_seen TEXT,
    -- 1 when a swap wrote this row for the output it put at the path (issue
    -- #1037); a write with the same mtime and size keeps the mark (a scan of
    -- the unchanged output), any other write clears it, so a later scan/plan
    -- row of different bytes with the same size cannot pass as the swap's
    -- output
    from_swap INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);

CREATE TABLE IF NOT EXISTS failures (
    -- a new failure of the file replaces its row and gets a new id
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    error TEXT NOT NULL,
    -- an encode of the file has failed, which a plan does not settle
    encode_failed INTEGER NOT NULL,
    -- the failure is that the file's path stands empty, until it is filled again
    path_empty INTEGER NOT NULL,
    -- the scans in a row that did not find the file (prune_missing)
    missing_scans INTEGER NOT NULL DEFAULT 0,
    -- when it failed (UTC) and its kind (FailureKind); NULL: not recorded
    failed_at TEXT,
    kind TEXT,
    -- "no_space" only, and only when the check before an encode measured them
    free_bytes INTEGER,
    needed_bytes INTEGER
);

CREATE TABLE IF NOT EXISTS encodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    preset TEXT NOT NULL,
    encoder TEXT NOT NULL,
    input_size INTEGER NOT NULL,
    output_size INTEGER NOT NULL,
    saved_percent REAL NOT NULL,
    chosen_crf INTEGER,
    achieved_vmaf REAL,
    encoder_preset TEXT,
    probe_encoder_preset TEXT,
    encode_seconds REAL,
    probe_count INTEGER,
    probe_seconds REAL,
    hdr INTEGER,
    source_width INTEGER,
    source_height INTEGER,
    source_codec TEXT,
    source_bit_depth INTEGER,
    source_duration REAL,
    input_bitrate REAL,
    output_bitrate REAL,
    source_file TEXT,
    output_file TEXT,
    generation INTEGER NOT NULL DEFAULT 1,
    tool_versions TEXT,
    -- legacy columns from the removed full-file VMAF verification (issue
    -- #605): no longer written or read, kept so no stored measurement is
    -- destroyed (metadata.db is user data)
    verified_vmaf REAL,
    verified_at TEXT,
    verified_subsample INTEGER,
    crf_source TEXT,
    plan_created_at TEXT,
    -- what the encode's artifact became: 'applied' (swapped into the
    -- library), 'discarded' (the swap declined, the artifact thrown away,
    -- issue #625) or 'skipped' (a skip marker row). The decline reason
    -- rides outcome_reason so the UI can say WHY nothing was reclaimed.
    outcome TEXT NOT NULL DEFAULT 'applied',
    outcome_reason TEXT,
    encoded_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- what a finished encode was made from and with (engine.plan.encode_fingerprint);
    -- only the skip of an output that was not smaller names it
    encode_fingerprint TEXT,
    -- what led to the encode, kept here because the plan of the output
    -- replaces the source's (issue #804): the black bars removed
    -- ('top,bottom,left,right', zeros for none), the search's probes (as in
    -- plans.probes) and its quality target. NULL: not recorded
    crop TEXT,
    probes TEXT,
    target_vmaf REAL
);

CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    chosen_crf INTEGER,
    achieved_vmaf REAL,
    crop TEXT,
    probes TEXT,
    skipped_reason TEXT,
    estimated_size INTEGER,
    tested_size INTEGER,
    input_mtime REAL NOT NULL,
    input_size INTEGER NOT NULL,
    encoder TEXT NOT NULL,
    encoder_preset TEXT NOT NULL,
    target_vmaf REAL NOT NULL,
    crf_low INTEGER NOT NULL,
    crf_high INTEGER NOT NULL,
    sample_count INTEGER NOT NULL,
    sample_seconds REAL NOT NULL,
    crop_sample_count INTEGER NOT NULL DEFAULT 3,
    vmaf_statistic TEXT NOT NULL DEFAULT 'min',
    vmaf_recipe TEXT NOT NULL DEFAULT '',
    min_saving_percent INTEGER NOT NULL DEFAULT 0,
    audio_languages TEXT NOT NULL DEFAULT '*',
    subtitle_languages TEXT NOT NULL DEFAULT '*',
    measurement_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_plans_file ON plans(file_id);

CREATE TABLE IF NOT EXISTS crops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    bars TEXT,
    frame_width INTEGER NOT NULL,
    frame_height INTEGER NOT NULL,
    readings INTEGER NOT NULL,
    sustained_readings INTEGER NOT NULL,
    ratios TEXT NOT NULL DEFAULT '{}',
    input_mtime REAL NOT NULL,
    input_size INTEGER NOT NULL,
    detect_limit INTEGER NOT NULL DEFAULT 24,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_crops_file ON crops(file_id);

CREATE INDEX IF NOT EXISTS idx_encodes_file ON encodes(file_id);

CREATE TABLE IF NOT EXISTS retained (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    source_path TEXT NOT NULL,
    retained_path TEXT NOT NULL,
    encode_id INTEGER REFERENCES encodes(id) ON DELETE SET NULL,
    size_before INTEGER NOT NULL,
    size_after INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_retained_file ON retained(file_id);

CREATE TABLE IF NOT EXISTS kept_originals (
    path TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    state TEXT NOT NULL,
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT,
    stage INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS probe_cache (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL,
    encoded_size INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


# migration v1 -> v2: record quality-mode decisions (chosen CRF, measured
# VMAF) and skipped movies so subsequent runs do not re-probe them
# migration v2 -> v3: stored paths must be absolute (relative paths created
# phantom duplicates when runs happened from different working directories)
def job_table_migration(connection: sqlite3.Connection) -> None:
    """Migration v3 -> v4: create the jobs table for the resident app."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL,
            state TEXT NOT NULL,
            result TEXT,
            error TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            started_at TEXT,
            finished_at TEXT
        );
        """
    )


def plans_table_migration(connection: sqlite3.Connection) -> None:
    """Migration v8 -> v9: create the plans table (plan-result reuse)."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            chosen_crf INTEGER,
            achieved_vmaf REAL,
            crop TEXT,
            probes TEXT,
            skipped_reason TEXT,
            estimated_size INTEGER,
            input_mtime REAL NOT NULL,
            input_size INTEGER NOT NULL,
            encoder TEXT NOT NULL,
            encoder_preset TEXT NOT NULL,
            target_vmaf REAL NOT NULL,
            crf_low INTEGER NOT NULL,
            crf_high INTEGER NOT NULL,
            sample_count INTEGER NOT NULL,
            sample_seconds REAL NOT NULL,
            remove_bars INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_plans_file ON plans(file_id);
        """
    )


def probe_cache_table_migration(connection: sqlite3.Connection) -> None:
    """Migration v9 -> v10: create the probe-encode cache table."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS probe_cache (
            key TEXT PRIMARY KEY,
            value REAL NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )


MIGRATIONS = {
    2: [
        "ALTER TABLE encodes ADD COLUMN chosen_crf INTEGER",
        "ALTER TABLE encodes ADD COLUMN achieved_vmaf REAL",
    ],
    3: ["__absolute_paths__"],  # handled specially in _migrate (needs Path)
    4: ["__job_table__"],  # handled specially in _migrate (creates a table)
    5: [
        # benchmark-grade encode records (see TODO: library-wide data runs)
        "ALTER TABLE encodes ADD COLUMN encoder_preset TEXT",
        "ALTER TABLE encodes ADD COLUMN encode_seconds REAL",
        "ALTER TABLE encodes ADD COLUMN probe_count INTEGER",
        "ALTER TABLE encodes ADD COLUMN probe_seconds REAL",
        "ALTER TABLE encodes ADD COLUMN hdr INTEGER",
        "ALTER TABLE encodes ADD COLUMN source_width INTEGER",
        "ALTER TABLE encodes ADD COLUMN source_height INTEGER",
        "ALTER TABLE encodes ADD COLUMN source_codec TEXT",
        "ALTER TABLE encodes ADD COLUMN source_duration REAL",
        "ALTER TABLE encodes ADD COLUMN tool_versions TEXT",
    ],
    6: [
        # soft-missing: deleted files are flagged first (history retained),
        # hard-deleted only after the grace period (prune_missing)
        "ALTER TABLE files ADD COLUMN missing_scans INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE files ADD COLUMN missing_since TEXT",
    ],
    7: [
        # generation tracking: encodes rows chained via source_file/output_file
        # so the drift across re-encode generations is documented per title
        "ALTER TABLE encodes ADD COLUMN input_bitrate REAL",
        "ALTER TABLE encodes ADD COLUMN output_bitrate REAL",
        "ALTER TABLE encodes ADD COLUMN source_file TEXT",
        "ALTER TABLE encodes ADD COLUMN output_file TEXT",
        "ALTER TABLE encodes ADD COLUMN generation INTEGER NOT NULL DEFAULT 1",
    ],
    8: [
        # full-file VMAF verification (opt-in --verify) added these columns;
        # the feature was removed in v0.8.0 (issue #605) and the columns are
        # kept UNREAD so no stored measurement is destroyed (metadata.db is
        # user data). A future decision can drop them with a rebuild migration.
        "ALTER TABLE encodes ADD COLUMN verified_vmaf REAL",
        "ALTER TABLE encodes ADD COLUMN verified_at TEXT",
        "ALTER TABLE encodes ADD COLUMN verified_subsample INTEGER",
    ],
    9: [
        # plan-result reuse ("quicksave"): plan_quality and the encode's
        # probe phase are the same computation - a valid plan lets the
        # encode skip probing entirely. The plans table stores one row per
        # file (upsert); crf_source/plan_created_at record whether an
        # encode's CRF decision was probed now or trusted from a plan.
        "__plans_table__",
        "ALTER TABLE encodes ADD COLUMN crf_source TEXT",
        "ALTER TABLE encodes ADD COLUMN plan_created_at TEXT",
    ],
    10: [
        # probe-encode cache (issue #24): individual probe measurements are
        # content-addressed (source identity, sample window, encoder settings,
        # crop, HDR measurement mode, tool versions), so a changed target
        # VMAF reuses the probes already measured and a re-run of the same
        # plan does not re-encode them. force_reprobe bypasses this cache.
        "__probe_cache_table__",
    ],
    11: [
        # two encoder presets (issue #22): the probe preset (a measurement
        # setting) and the final preset (an output setting) are recorded
        # separately, so a drift investigation can tell which number
        # produced which measurement. plans.encoder_preset keeps holding
        # the PROBE preset (a plan is a probe result; its fingerprint keys
        # on the probe preset only).
        "ALTER TABLE encodes ADD COLUMN probe_encoder_preset TEXT",
    ],
    12: [
        # the crop sample count is part of the decision: the crop is
        # monotone non-increasing in the sample count once the bars are the
        # ones common to every sample (issue #17), so a plan made with three
        # samples must not be reused by a run that samples ten
        "ALTER TABLE plans ADD COLUMN crop_sample_count INTEGER NOT NULL DEFAULT 3",
    ],
    13: [
        # the decision statistic is part of the fingerprint (issue #15):
        # a plan recorded under the min aggregation was a different
        # decision, so it must not be reused as if it were a mean one.
        # Existing rows default to 'min', which is what they measured.
        "ALTER TABLE plans ADD COLUMN vmaf_statistic TEXT NOT NULL DEFAULT 'min'",
    ],
    14: [
        # the retention ledger (issue #35): a source is never deleted, so a
        # swapped original is renamed aside and recorded here. The row is what
        # the operator reads to reclaim space manually; ShrinkRay itself never
        # deletes the retained file.
        """
        CREATE TABLE IF NOT EXISTS retained (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
            source_path TEXT NOT NULL,
            retained_path TEXT NOT NULL,
            encode_id INTEGER REFERENCES encodes(id) ON DELETE SET NULL,
            size_before INTEGER NOT NULL,
            size_after INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_retained_file ON retained(file_id)",
    ],
    15: [
        # bar removal is part of every re-encode, so remove_bars stopped being
        # a decision input (issue #128). A plan stored while the flag existed
        # was probed WITHOUT a crop when the flag was off, so reusing it would
        # encode the film with its bars kept - the exact thing the rule forbids.
        # Rebuilding the table drops every such row: the plans are re-probed on
        # the next run, which is the correct answer, not a guess.
        """
        CREATE TABLE plans_v15 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            chosen_crf INTEGER,
            achieved_vmaf REAL,
            crop TEXT,
            probes TEXT,
            skipped_reason TEXT,
            estimated_size INTEGER,
            input_mtime REAL NOT NULL,
            input_size INTEGER NOT NULL,
            encoder TEXT NOT NULL,
            encoder_preset TEXT NOT NULL,
            target_vmaf REAL NOT NULL,
            crf_low INTEGER NOT NULL,
            crf_high INTEGER NOT NULL,
            sample_count INTEGER NOT NULL,
            sample_seconds REAL NOT NULL,
            crop_sample_count INTEGER NOT NULL DEFAULT 3,
            vmaf_statistic TEXT NOT NULL DEFAULT 'min',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """,
        "DROP TABLE plans",
        "ALTER TABLE plans_v15 RENAME TO plans",
        "CREATE INDEX IF NOT EXISTS idx_plans_file ON plans(file_id)",
    ],
    16: [
        # the timeline crop detector's cache (issue #181): one keyframe-only
        # cropdetect pass per file VERSION, read by plan/encode and projected
        # into the scan's flag when present. A fresh table, no rewrites.
        """
        CREATE TABLE IF NOT EXISTS crops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            bars TEXT,
            frame_width INTEGER NOT NULL,
            frame_height INTEGER NOT NULL,
            readings INTEGER NOT NULL,
            sustained_readings INTEGER NOT NULL,
            ratios TEXT NOT NULL DEFAULT '{}',
            input_mtime REAL NOT NULL,
            input_size INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_crops_file ON crops(file_id)",
    ],
    17: [
        # the encoder choice follows the source's bit depth (issue #234):
        # the record snapshots what the decision was made from. A nullable
        # ADD COLUMN, no rewrites.
        "ALTER TABLE encodes ADD COLUMN source_bit_depth INTEGER",
    ],
    18: [
        # the probe cache records the encoded bytes next to the score (issue #314):
        # the chosen-CRF size decision reads the sizes the VMAF probes already
        # produced instead of re-encoding one window. Old rows keep NULL => a
        # size read misses rather than misleads.
        "ALTER TABLE probe_cache ADD COLUMN encoded_size INTEGER",
    ],
    19: [
        # the measurement recipe is part of the plan fingerprint (issue #308):
        # a plan measured with another model, scale, pixel format or tone-map is a
        # different measurement, so it must not be reused as if it were this one.
        # Old rows default to '' - a recipe the current code never produces, so
        # every pre-#308 plan misses and is re-probed. That is the correct
        # answer after a measurement change, not a guess.
        "ALTER TABLE plans ADD COLUMN vmaf_recipe TEXT NOT NULL DEFAULT ''",
    ],
    20: [
        # the minimum saving threshold is part of the plan fingerprint
        # (issue #316): a verdict decided under one threshold is not the
        # answer under another (the threshold only ever demands MORE saving,
        # but an encode verdict under 15 can be wrong under 25 - 16% < 25%).
        # Old rows default to 0 (the rule they were decided under: any real
        # shrink), so every pre-#316 plan misses the current lookup and is
        # re-probed - fail-safe to re-probe, never guess.
        "ALTER TABLE plans ADD COLUMN min_saving_percent INTEGER NOT NULL DEFAULT 0",
    ],
    21: [
        # cropdetect's blackness threshold follows the source's bit depth
        # (issue #637): the 8-bit value 24 found no black in limited-range
        # 10-bit video (black is code 64), so every deeper source read as
        # bar-free. Every existing crop row was measured at 24 (the constant
        # never changed), so the column defaults to it: an 8-bit row stays a
        # hit, a 10-bit row now misses and is measured again.
        "ALTER TABLE crops ADD COLUMN detect_limit INTEGER NOT NULL DEFAULT 24",
        # a stored plan carries the crop the encode reuses (pipeline's plan
        # path), so every measured plan of a deeper-than-8-bit source - the
        # recipe's analysis format is yuv420p10le exactly for those - encodes
        # with its bars kept. Dropping the rows re-probes them, as the v15
        # migration did for plans probed without bars; 8-bit plans are kept.
        "DELETE FROM plans WHERE vmaf_recipe LIKE '%;fmt=yuv420p10le;%'",
    ],
    22: [
        # an encode's outcome is part of its record (issue #625): a swap that
        # was declined (lost track, changed source, not smaller, SwapError)
        # discarded the artifact, but the row kept its sizes and saved_percent
        # and every surface reported the file as encoded - a reclaimed figure
        # for space that was never reclaimed. Existing rows are backfilled
        # from what they can still prove: a skip marker says so in its preset;
        # a row with a source_file but a nulled output_file was a post-v7
        # discarded attempt (#232). A row with NEITHER is a pre-v7 applied
        # encode - v7 introduced the chain columns without a backfill, so its
        # output_file was never written and proves nothing about the artifact.
        "ALTER TABLE encodes ADD COLUMN outcome TEXT NOT NULL DEFAULT 'applied'",
        "ALTER TABLE encodes ADD COLUMN outcome_reason TEXT",
        "UPDATE encodes SET outcome = 'skipped' WHERE preset LIKE 'skipped%'",
        "UPDATE encodes SET outcome = 'discarded' "
        "WHERE output_file IS NULL AND source_file IS NOT NULL AND outcome = 'applied'",
    ],
    23: [
        # the per-file stage rows (#602) need a real discriminator (issue
        # #799): the payload's ``pipeline`` marker is how the UI and the
        # resume path tell a stage row from a job, but the retention cap and
        # the history window must not count stage rows against real jobs.
        # Old rows are backfilled from the same marker the readers use today,
        # so pre-migration stage rows are excluded from both limits too. The
        # column is appended at the end, exactly where ALTER TABLE puts it.
        "ALTER TABLE jobs ADD COLUMN stage INTEGER NOT NULL DEFAULT 0",
        "UPDATE jobs SET stage = 1 WHERE json_extract(payload, '$.pipeline') IS NOT NULL",
        # the watcher marks its one-file jobs from now on. The older ones are the
        # encode jobs whose one path ends in a file extension and has no file of
        # the library below it. Asked of the name first, because the library can
        # be a link: its files are stored under their real paths. ('0' and ']'
        # follow '/' and '\\', so the ranges hold what is below the path.)
        """
        UPDATE jobs SET payload = json_set(payload, '$.watcher', json('true'))
        WHERE kind = 'encode' AND stage = 0 AND json_array_length(payload, '$.paths') = 1
        AND rtrim(
            lower(json_extract(payload, '$.paths[0]')), 'abcdefghijklmnopqrstuvwxyz0123456789'
        ) LIKE '%.'
        AND NOT EXISTS (
            SELECT 1 FROM files
            WHERE path > json_extract(payload, '$.paths[0]') || '/'
              AND path < json_extract(payload, '$.paths[0]') || '0'
        )
        AND NOT EXISTS (
            SELECT 1 FROM files
            WHERE path > json_extract(payload, '$.paths[0]') || '\\'
              AND path < json_extract(payload, '$.paths[0]') || ']'
        )
        """,
        # the dashboard's open failures: the job history cannot say them,
        # because it is pruned and names files without their folder. For the
        # same reason the table starts empty
        """
        CREATE TABLE IF NOT EXISTS failures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL UNIQUE,
            error TEXT NOT NULL,
            encode_failed INTEGER NOT NULL,
            path_empty INTEGER NOT NULL,
            missing_scans INTEGER NOT NULL DEFAULT 0
        )
        """,
    ],
    24: [
        # an encode that did not shrink its file is the answer only for these
        # bytes and the settings that shaped its output (issue #780). Older rows
        # cannot name theirs: they stay NULL, and such a file is encoded once
        # more, as before.
        "ALTER TABLE encodes ADD COLUMN encode_fingerprint TEXT",
    ],
    25: [
        # what the dashboard says about a failure besides its text (issue
        # #923). Older rows cannot say it: they stay NULL, which is unknown.
        "ALTER TABLE failures ADD COLUMN failed_at TEXT",
        "ALTER TABLE failures ADD COLUMN kind TEXT",
        "ALTER TABLE failures ADD COLUMN free_bytes INTEGER",
        "ALTER TABLE failures ADD COLUMN needed_bytes INTEGER",
        # a swap that failed halfway was stored as if the place were filled,
        # which would be sent as a fact; the swap's own text says otherwise
        "UPDATE failures SET path_empty = 1 WHERE error LIKE 'the swap was declined%' "
        "AND instr(error, 'the original is at')",
    ],
    26: [
        # what an encode removed and was decided by (issue #804). Older rows
        # cannot say bars and probes: NULL, which is unknown. Their target
        # stands in the preset label
        "ALTER TABLE encodes ADD COLUMN crop TEXT",
        "ALTER TABLE encodes ADD COLUMN probes TEXT",
        "ALTER TABLE encodes ADD COLUMN target_vmaf REAL",
        "UPDATE encodes SET target_vmaf = CAST(substr(preset, 6) AS REAL) "
        "WHERE preset LIKE 'VMAF>%'",
    ],
    27: [
        # when a film was first seen (issue #945): scanned_at is the last scan,
        # so it cannot say. Older rows keep NULL: unknown, never a guess.
        "ALTER TABLE files ADD COLUMN first_seen TEXT",
    ],
    28: [
        # the output size a search measured at a quality-passing CRF when it
        # left the film alone (issue #946); plans.estimated_size stays the
        # conversion prediction only, NULL on every skip. Older rows and gate
        # skips keep NULL: unknown, never a guess.
        "ALTER TABLE plans ADD COLUMN tested_size INTEGER",
    ],
    29: [
        # the language filters decide which copied tracks the encode keeps, so
        # they are part of the plan fingerprint (issue #778). Stored keys are
        # prefixed `lang:` (empty string means no filter), so the default '*'
        # is never a valid filter key: a row an older binary writes without
        # the columns at all misses the lookup even for a config naming '*'.
        "ALTER TABLE plans ADD COLUMN audio_languages TEXT NOT NULL DEFAULT '*'",
        "ALTER TABLE plans ADD COLUMN subtitle_languages TEXT NOT NULL DEFAULT '*'",
        # a plan stored before #778 predicted the output size as the WHOLE
        # file times the video-only factor, and its gate-8 verdict was
        # decided under that optimistic number: an old encode verdict can
        # encode below the minimum saving, and the old estimated_size is the
        # figure /api/movie, /api/library and /api/snapshot show. Dropping
        # the rows re-plans them, as v15 and v21 did for earlier changes to
        # the plan's meaning; the next plan run rewrites them.
        "DELETE FROM plans",
        # housekeeping: a finished plan job's result carries per-file
        # estimated_size and saved_percent entries computed with the same
        # pre-#778 whole-file formula, so clearing it keeps the job API from
        # serving those optimistic predictions (the new dashboard's plan
        # figures come from the plans row, not the job result). The job row
        # stays; only its result is cleared (issue #778 review).
        "UPDATE jobs SET result = NULL WHERE kind = 'plan' AND state = 'done' AND result IS NOT NULL",
    ],
    30: [
        # a restored original the operator kept (issue #776): keyed to the
        # file's bytes (path + size + mtime as read at restore time), so a
        # changed stat makes the row inactive without deleting it (the lookup
        # is read-only), and a scan that records different bytes clears it
        # (`upsert_file`) when the catalog row it replaced described the kept
        # bytes and the file on disk no longer matches them. A fresh table, no
        # rewrites.
        """
        CREATE TABLE IF NOT EXISTS kept_originals (
            path TEXT PRIMARY KEY,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """,
    ],
    31: [
        # mark the catalog row a swap wrote for its output (issue #1037), so
        # `is_swapped_in` cannot mistake a later scan/plan row of another file
        # with the same size for that output. Older rows default to 0: they
        # cannot prove a swap wrote them, and treating one as not swapped only
        # queues it once (its job finds it already encoded).
        "ALTER TABLE files ADD COLUMN from_swap INTEGER NOT NULL DEFAULT 0",
    ],
    32: [
        # the copied-stream size measurement changed (issue #1033): a plan
        # stored before this change could carry an inflated estimated_size
        # and a gate-8 verdict decided on it, so drop the stored plans and
        # clear old plan-job results as v29 did for #778; the next plan run
        # rewrites them. The measurement-version column's default 0 never
        # matches the current version (as v29's filter default '*' never
        # matches a filter key), so a row an older binary writes after a
        # downgrade misses the lookup too.
        "ALTER TABLE plans ADD COLUMN measurement_version INTEGER NOT NULL DEFAULT 0",
        "DELETE FROM plans",
        # a done plan job's whole result is old per-file predictions; an
        # unfinished plan job (cancelled, interrupted, running or queued)
        # keeps its resume ledger but loses the per-file plans list computed
        # with the old measurement.
        "UPDATE jobs SET result = NULL WHERE kind = 'plan' AND state = 'done' AND result IS NOT NULL",
        "UPDATE jobs SET result = json_remove(result, '$.plans') "
        "WHERE kind = 'plan' "
        "AND state IN ('cancelled', 'interrupted', 'running', 'queued') "
        "AND result IS NOT NULL AND json_valid(result) = 1",
    ],
}


def _migrate(connection: sqlite3.Connection) -> None:
    """Applies pending schema migrations and records the new version.

    Args:
        connection: The database connection.
    """
    stored = connection.execute("SELECT version FROM schema_version").fetchone()
    if stored is None:
        return
    current = int(stored[0])
    while current < SCHEMA_VERSION:
        current += 1
        for statement in MIGRATIONS.get(current, []):
            if statement == "__absolute_paths__":
                # rewrite relative file paths to absolute ones; a relative row
                # whose absolute twin already exists is merged into it (the
                # absolute row wins, the relative one is removed)
                rows = connection.execute("SELECT id, path FROM files").fetchall()
                for row in rows:
                    path = Path(row["path"])
                    if path.is_absolute():
                        continue
                    absolute = path.resolve()
                    twin = connection.execute(
                        "SELECT id FROM files WHERE path = ?", (str(absolute),)
                    ).fetchone()
                    if twin is not None:
                        # move encodes to the twin, then drop the relative row
                        connection.execute(
                            "UPDATE encodes SET file_id = ? WHERE file_id = ?",
                            (twin["id"], row["id"]),
                        )
                        connection.execute("DELETE FROM files WHERE id = ?", (row["id"],))
                    elif absolute.is_file():
                        connection.execute(
                            "UPDATE files SET path = ? WHERE id = ?",
                            (str(absolute), row["id"]),
                        )
                    else:
                        connection.execute("DELETE FROM files WHERE id = ?", (row["id"],))
            elif statement == "__job_table__":
                job_table_migration(connection)
            elif statement == "__plans_table__":
                plans_table_migration(connection)
            elif statement == "__probe_cache_table__":
                probe_cache_table_migration(connection)
            elif statement.startswith("ALTER TABLE") and " ADD COLUMN " in statement:
                # a column added by the current schema already exists on a
                # database created by this version: adding it twice is not
                # an error worth failing the open over
                try:
                    connection.execute(statement)
                except sqlite3.OperationalError as e:
                    if "duplicate column name" not in str(e):
                        raise
            else:
                connection.execute(statement)
        connection.execute("DELETE FROM schema_version")
        connection.execute("INSERT INTO schema_version (version) VALUES (?)", (current,))
    connection.commit()


def compute_hash(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Computes a fast hash of the first and last MB of a file.

    This is not a checksum of the whole file: above two chunks
    (``chunk_size``, 1 MB by default) only the first and last chunk are
    hashed, and the size is not mixed in, so two files that agree at
    both ends hash alike whatever lies between them. File identity stays
    size + mtime; a same-size, mtime-preserved byte swap is an accepted
    residual risk (issue #438).

    Args:
        path (Path): The file to hash.
        chunk_size (int): The size of the chunks to read.

    Returns:
        str: The hash as hex string.
    """
    hasher = hashlib.sha256()
    size = path.stat().st_size
    with open(path, "rb") as file:
        hasher.update(file.read(min(chunk_size, size)))
        if size > chunk_size:
            file.seek(max(0, size - chunk_size))
            hasher.update(file.read(chunk_size))
    return hasher.hexdigest()


@dataclass
class MovieRecord:
    """A movie record as stored in the database.

    Attributes:
        path (Path): Path of the movie file.
        mtime (float): Modification time as unix timestamp.
        size (int): Size in bytes.
        hash (str | None): Fast content hash (first/last MB), if computed.
        name (str): Movie name.
        category (str): Category name.
        duration (str | None): Duration as 'HH:MM:SS' string.
        duration_raw (float | None): Duration in seconds.
        fps (float | None): Frames per second.
        codec (str | None): Video codec name.
        bitrate (float | None): Bitrate in MBit/s.
        aspect_ratio (str | None): Aspect ratio as 'WxH' string.
        width (int | None): Width in pixels.
        height (int | None): Height in pixels.
        crop (int): 1 if black bars were detected.
        hdr (int): 1 if the video is HDR.
        other_codecs (str): Comma separated other codec names.
        audio_languages (str): Comma separated audio languages.
        scanned_at (str | None): ISO timestamp of the last scan.
        first_seen (str | None): When the film was first seen; None on insert
            means now. An update keeps the stored value, or takes an earlier
            known stamp, never moves it later, and never fills a stored NULL
            (unknown).
    """

    path: Path
    mtime: float
    size: int
    name: str
    category: str
    hash: str | None = None
    duration: str | None = None
    duration_raw: float | None = None
    fps: float | None = None
    codec: str | None = None
    bitrate: float | None = None
    aspect_ratio: str | None = None
    width: int | None = None
    height: int | None = None
    crop: int = 0
    hdr: int = 0
    other_codecs: str = ""
    audio_languages: str = ""
    scanned_at: str | None = None
    first_seen: str | None = None


@dataclass
class PruneResult:
    """Outcome of a disk/database reconciliation.

    Attributes:
        flagged (int): Rows newly flagged as missing (still within grace).
        recovered (int): Rows that reappeared on disk and were un-flagged.
        pruned (int): Rows hard-deleted (grace exhausted) with their encodes.
        missing_now (int): Total rows currently flagged as missing.
        mass (bool): True when an implausibly large share of the scope was
            flagged in one pass (likely a renamed folder / detached drive).
    """

    flagged: int = 0
    recovered: int = 0
    pruned: int = 0
    missing_now: int = 0
    mass: bool = False


class SharedConnection(sqlite3.Connection):
    """A connection with the lock that its threads hold while they use it.

    In the resident app the routes, the queue and the worker share one
    connection, and without the lock their transactions mix (issue #649).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Opens the connection, with the arguments of `sqlite3.connect`."""
        super().__init__(*args, **kwargs)
        self.lock = threading.RLock()


def connect(db_path: Path) -> SharedConnection:
    """Opens a connection to the database and ensures the schema.

    The connection is usable from any thread (check_same_thread=False) and
    the journal mode is WAL so that the resident app and CLI processes can
    access the database concurrently. Writes stay short (single statements
    with commit) so readers never block meaningfully.

    Args:
        db_path (Path): Path of the sqlite database file.

    Returns:
        SharedConnection: The connection (row_factory set to sqlite3.Row).
    """
    connection = sqlite3.connect(db_path, check_same_thread=False, factory=SharedConnection)
    # the caller only owns the connection once it is returned: a schema or
    # migration failure must not leave it to the garbage collector (issue #480)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA)
        # ensure the version row exists
        if connection.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 0:
            connection.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        _migrate(connection)
        connection.commit()
    except BaseException:
        connection.close()
        raise
    return connection


def is_unchanged(row: sqlite3.Row, path: Path) -> bool:
    """Checks if a stored file entry is still valid (mtime and size match).

    A row without probe metadata (`codec` NULL) is never valid: the stat-only
    row an unsettled file gets from the scan (issue #738) has no codec and
    must be re-probed on the next pass, or its nulls would freeze behind a
    mtime+size match forever. `codec`, not `duration_raw`, is the marker: a
    real probed Matroska file carries the duration tag and no frame-count
    tags, so `get_raw_duration` returns None for it (issue #897), and a
    successful probe that found no duration at all (codec set, both duration
    fields NULL) was still probed and is cached.

    Args:
        row (sqlite3.Row): The stored file row.
        path (Path): The current file on disk.

    Returns:
        bool: True if the file did not change since the last scan AND the row
            carries probe metadata.
    """
    stat = path.stat()
    return bool(
        row["mtime"] == stat.st_mtime and row["size"] == stat.st_size and row["codec"] is not None
    )


def upsert_file(
    connection: sqlite3.Connection, record: MovieRecord, *, from_swap: bool = False
) -> int:
    """Inserts or updates a movie record and returns the file id.

    `first_seen` is written on insert (None means now); an update keeps the
    stored value, takes an earlier one when both are known (a scan-written row
    and the watcher's earlier sighting), never moves it later, and never fills
    a stored NULL (unknown, issue #945). `from_swap` marks the row as the
    output row a swap wrote (issue #1037); a write with the same mtime and
    size keeps the mark (a scan of the unchanged output), any other write
    clears it.

    The row's own id is read back by path in the same transaction, before the
    commit; `lastrowid` is the connection's last insert, which on a conflict
    can be another table's row (issue #883).

    Args:
        connection (sqlite3.Connection): The database connection.
        record (MovieRecord): The record to store.
        from_swap (bool): Whether a swap wrote this row for the output it put
            at the path.

    Returns:
        int: The file id.
    """
    resolved = str(Path(record.path).resolve())
    # the catalog row the upsert is about to replace, read first: a kept row
    # is only cleared when that row described the kept bytes and the disk has
    # changed too (see the delete below)
    old_row = connection.execute(
        "SELECT mtime, size FROM files WHERE path IN (?, ?)", (str(record.path), resolved)
    ).fetchone()
    connection.execute(
        """
        INSERT INTO files (
            path, mtime, size, hash, name, category, duration, duration_raw, fps,
            codec, bitrate, aspect_ratio, width, height, crop, hdr,
            other_codecs, audio_languages, scanned_at, first_seen, from_swap
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), COALESCE(?, datetime('now')), ?)
        ON CONFLICT(path) DO UPDATE SET
            mtime = excluded.mtime,
            size = excluded.size,
            hash = excluded.hash,
            name = excluded.name,
            category = excluded.category,
            duration = excluded.duration,
            duration_raw = excluded.duration_raw,
            fps = excluded.fps,
            codec = excluded.codec,
            bitrate = excluded.bitrate,
            aspect_ratio = excluded.aspect_ratio,
            width = excluded.width,
            height = excluded.height,
            crop = excluded.crop,
            hdr = excluded.hdr,
            other_codecs = excluded.other_codecs,
            audio_languages = excluded.audio_languages,
            from_swap = CASE
                WHEN excluded.from_swap = 1 THEN 1
                WHEN files.mtime = excluded.mtime AND files.size = excluded.size
                    THEN files.from_swap
                ELSE 0
            END,
            missing_scans = 0,
            missing_since = NULL,
            first_seen = CASE
                WHEN first_seen IS NULL OR ? IS NULL THEN first_seen
                WHEN ? < first_seen THEN ?
                ELSE first_seen
            END,
            scanned_at = datetime('now')
        """,
        (
            str(record.path),
            record.mtime,
            record.size,
            record.hash,
            record.name,
            record.category,
            record.duration,
            record.duration_raw,
            record.fps,
            record.codec,
            record.bitrate,
            record.aspect_ratio,
            record.width,
            record.height,
            record.crop,
            record.hdr,
            record.other_codecs,
            record.audio_languages,
            record.first_seen,
            1 if from_swap else 0,
            record.first_seen,
            record.first_seen,
            record.first_seen,
        ),
    )
    # a changed file is a new question (issue #776): the kept version was
    # about the old bytes, so a scan that records other bytes clears it - but
    # only when the catalog row it replaces described those kept bytes AND
    # the file on disk no longer has them. A scan that read the smaller
    # version before a restore and writes its row after the kept record was
    # committed must not drop the fresh record (issue #776 review), and two
    # scans overlapping a restore in either order must not either: a stale
    # scan's catalog row can match the kept row while the file on disk still
    # holds the restored original (issue #776 review; a mismatched row is
    # already inert by its stat, so the row is kept when the disk cannot be
    # stat'ed, e.g. an unmounted share).
    if old_row is not None and (
        float(old_row["mtime"]) != record.mtime or int(old_row["size"]) != record.size
    ):
        try:
            on_disk = os.stat(record.path)
        except OSError:
            on_disk = None
        if on_disk is not None and (
            on_disk.st_mtime != float(old_row["mtime"]) or on_disk.st_size != int(old_row["size"])
        ):
            connection.execute(
                "DELETE FROM kept_originals WHERE path = ? AND mtime = ? AND size = ? "
                "AND (mtime != ? OR size != ?)",
                (resolved, old_row["mtime"], old_row["size"], record.mtime, record.size),
            )
    # the upsert holds SQLite's write lock until commit, so the row read here
    # is the one just written and no other connection can change it in between
    row = connection.execute("SELECT id FROM files WHERE path = ?", (str(record.path),)).fetchone()
    connection.commit()
    return int(row[0])


def get_file_by_path(connection: sqlite3.Connection, path: Path) -> sqlite3.Row | None:
    """Fetches a file row by path.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file path.

    Returns:
        sqlite3.Row | None: The row, or None if not stored (including a name
            sqlite cannot hold).
    """
    stored = _storable(str(path))
    if stored is None:
        return None
    return cast(
        "sqlite3.Row | None",
        connection.execute("SELECT * FROM files WHERE path = ?", (stored,)).fetchone(),
    )


def _probes_json(probes: list) -> str:
    """Serializes a search's probes for the `probes` columns.

    Args:
        probes (list): The sample probes ([SampleProbe]).

    Returns:
        str: [[crf, vmaf, measured_at, cached], ...] as JSON.
    """
    return json.dumps(
        [
            (p.crf, p.vmaf, getattr(p, "measured_at", None), bool(getattr(p, "cached", False)))
            for p in probes
        ]
    )


def _language_filter_key(languages: list[str] | None) -> str:
    """Canonical fingerprint string of a configured language filter.

    Order, case and surrounding whitespace do not change which tracks
    HandBrake keeps, so the fingerprint compares the sorted lower-case set;
    empty means no filter (every track is copied). Keys are prefixed with
    `lang:` so the column default `'*'` (migration 29) can never be produced
    by any configured value, not even a literal `'*'` (issue #778 review).

    Args:
        languages (list[str] | None): The configured ISO 639-2 codes.

    Returns:
        str: `lang:` followed by the comma-separated sorted codes, '' for no
            filter.
    """
    codes = sorted({lang.strip().lower() for lang in languages or [] if lang.strip()})
    if not codes:
        return ""
    return "lang:" + ",".join(codes)


def save_plan(
    connection: sqlite3.Connection,
    file_id: int,
    chosen_crf: int | None,
    achieved_vmaf: float | None,
    crop: tuple[int, int, int, int] | None,
    probes: list,
    skipped_reason: str | None,
    estimated_size: int | None,
    input_mtime: float,
    input_size: int,
    encoder: str,
    encoder_preset: str,
    target_vmaf: float,
    crf_low: int,
    crf_high: int,
    sample_count: int,
    sample_seconds: float,
    crop_sample_count: int = 3,
    vmaf_statistic: str = "mean",
    vmaf_recipe: str = "",
    min_saving_percent: int = 0,
    tested_size: int | None = None,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> int:
    """Stores (upserts) the plan decision for one file — one row per file.

    Plan history stays in the job payloads; this table holds only the
    LATEST decision per file, the thing an encode consults before probing.

    Args:
        connection (sqlite3.Connection): The database connection.
        file_id (int): The file id of the planned movie.
        chosen_crf (int | None): The planned CRF (None for some skips).
        achieved_vmaf (float | None): The VMAF measured at that CRF.
        crop (tuple | None): The crop rect (None when no bars removed).
        probes (list): The sample probes ([SampleProbe], JSON-serialized).
        skipped_reason (str | None): Skip verdict, e.g. 'no size gain'.
        estimated_size (int | None): The predicted output size for a plan that
            encodes; NULL on every skip (issue #946).
        input_mtime (float): The file's mtime at plan time (fingerprint).
        input_size (int): The file's size at plan time (fingerprint).
        encoder (str): The encoder used (fingerprint).
        encoder_preset (str): The PROBE's speed preset (fingerprint; a plan
            is a probe result, issue #22).
        target_vmaf (float): The VMAF target (fingerprint).
        crf_low (int): The search range's low bound (fingerprint).
        crf_high (int): The search range's high bound (fingerprint).
        sample_count (int): Samples per probe (fingerprint).
        sample_seconds (float): Sample length (fingerprint).
        crop_sample_count (int): The crop detector's sample count
            (fingerprint: more samples can only shrink the crop).
        vmaf_recipe (str): The measurement recipe's crop-independent part
            (fingerprint, issue #308: a plan measured another way is a
            different measurement). Empty means a plan stored before the
            recipe existed.
        min_saving_percent (int): The minimum-saving threshold the verdict
            was decided under (fingerprint, issue #316).
        tested_size (int | None): The output size a search measured at a
            quality-passing CRF when it left the film alone (issue #946); None
            when unknown (a plan that encodes, a gate skip, an unreachable
            search, an older record).
        audio_languages (list[str] | None): The audio language filter the
            verdict was decided under (fingerprint, issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.

    Returns:
        int: The plan row id.
    """
    connection.execute("DELETE FROM plans WHERE file_id = ?", (file_id,))
    cursor = connection.execute(
        """
        INSERT INTO plans (
            file_id, chosen_crf, achieved_vmaf, crop, probes, skipped_reason,
            estimated_size, tested_size, input_mtime, input_size, encoder,
            encoder_preset, target_vmaf, crf_low, crf_high, sample_count,
            sample_seconds, crop_sample_count, vmaf_statistic, vmaf_recipe,
            min_saving_percent, audio_languages, subtitle_languages,
            measurement_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_id,
            chosen_crf,
            achieved_vmaf,
            None if crop is None else ",".join(str(v) for v in crop),
            _probes_json(probes),
            skipped_reason,
            estimated_size,
            tested_size,
            input_mtime,
            input_size,
            encoder,
            encoder_preset,
            target_vmaf,
            crf_low,
            crf_high,
            sample_count,
            sample_seconds,
            crop_sample_count,
            vmaf_statistic,
            vmaf_recipe,
            min_saving_percent,
            _language_filter_key(audio_languages),
            _language_filter_key(subtitle_languages),
            PLAN_MEASUREMENT_VERSION,
        ),
    )
    connection.commit()
    return int(cursor.lastrowid or 0)


def save_probe_score(
    connection: sqlite3.Connection, key: str, value: float, encoded_size: int | None = None
) -> None:
    """Stores one probe measurement under its content-addressed key.

    The cache is an optimization, never a decision input on its own: a row
    is only read back when EVERY input that can change the measurement
    matches (see probe_cache_key in quality.py). Upsert: a re-measured probe
    overwrites its own entry.

    Args:
        connection (sqlite3.Connection): The database connection.
        key (str): The sha256 cache key (probe_cache_key).
        value (float): The measured VMAF score or size factor.
        encoded_size (int | None): The probe encode's byte size, recorded
            beside the score (issue #314): the chosen-CRF size decision
            reads these instead of re-encoding a window. None for the
            size-factor entries (they have no VMAF score, and their
            single-window size is not a total).
    """
    connection.execute(
        """
        INSERT INTO probe_cache (key, value, encoded_size) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                       encoded_size = excluded.encoded_size,
                                       created_at = datetime('now')
        """,
        (key, value, encoded_size),
    )
    connection.commit()


def get_probe_entry(connection: sqlite3.Connection, key: str) -> tuple[float, int | None] | None:
    """Returns a cache entry's (score, encoded_size), or None on a miss.

    Args:
        connection (sqlite3.Connection): The database connection.
        key (str): The sha256 cache key (probe_cache_key).

    Returns:
        tuple | None: (value, encoded_size) — the size is None for old rows
            (pre-#314) and for size-factor entries; the caller treats a None
            size as a MISS for size purposes, never as zero.
    """
    row = connection.execute(
        "SELECT value, encoded_size FROM probe_cache WHERE key = ?", (key,)
    ).fetchone()
    if row is None:
        return None
    size = int(row["encoded_size"]) if row["encoded_size"] is not None else None
    return float(row["value"]), size


def get_probe_measured_at(connection: sqlite3.Connection, key: str) -> str | None:
    """Returns a cache row's measured_at, or None on a miss.

    `created_at` is when this row was last measured: `save_probe_score` sets it on
    insert and refreshes it on a re-measure, so a cached probe can say how old its
    measurement is (the maintainer's 2026-11-14 cache-provenance requirement,
    issue #631). Kept separate from `get_probe_entry` so callers that only need the
    score/size keep their two-tuple contract.

    Args:
        connection (sqlite3.Connection): The database connection.
        key (str): The sha256 cache key (probe_cache_key).

    Returns:
        str | None: The row's measured_at, or None when the key is absent.
    """
    row = connection.execute("SELECT created_at FROM probe_cache WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["created_at"])


def get_valid_plan(
    connection: sqlite3.Connection,
    path: Path,
    *,
    encoder: str,
    encoder_preset: str,
    target_vmaf: float,
    crf_range: tuple[int, int],
    sample_count: int,
    sample_seconds: float,
    crop_sample_count: int = 3,
    vmaf_statistic: str = "mean",
    vmaf_recipe: str = "",
    min_saving_percent: int = 0,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> sqlite3.Row | None:
    """Returns the file's stored plan when the fingerprint matches.

    A plan is valid ONLY when every decision input matches: the file
    itself (mtime + size), the encoder settings, the quality target, the
    search range and the sampling parameters. ANY mismatch returns None —
    fail-safe to re-probe, never guess.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file path.
        encoder (str): The encoder of the pending encode.
        encoder_preset (str): The PROBE's speed preset of the pending
            encode (a plan is a probe result, issue #22).
        target_vmaf (float): The VMAF target of the pending encode.
        crf_range (tuple[int, int]): The pending encode's search range.
        sample_count (int): The pending encode's sample count.
        sample_seconds (float): The pending encode's sample length.
        crop_sample_count (int): The pending encode's crop sample count.
        vmaf_recipe (str): The pending encode's measurement recipe
            (crop-independent part, issue #308). A stored plan without one
            never matches: it was stored before the recipe existed, or it is
            the verdict of a gate, which measured nothing. The callers ask
            about a file that has passed the gates, so such a verdict comes
            from other settings (issue #780).
        min_saving_percent (int): The pending encode's minimum-saving
            threshold (issue #316).
        audio_languages (list[str] | None): The pending encode's audio
            language filter (fingerprint, issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.

    Returns:
        sqlite3.Row | None: The valid plan row, or None.
    """
    # measurement_version is part of the fingerprint (issue #1033): a plan
    # stored under another size measurement (or an older-binary row at the
    # column default 0) is a different answer and misses below.
    if not path.is_file():
        return None
    stored = _storable(str(path.resolve()))
    if stored is None:
        return None
    row = connection.execute(
        """
        SELECT p.*, f.mtime AS files_mtime, f.size AS files_size
        FROM plans p JOIN files f ON f.id = p.file_id
        WHERE f.path = ?
        """,
        (stored,),
    ).fetchone()
    if row is None:
        return None
    stat = path.stat()
    if (
        abs(stat.st_mtime - row["input_mtime"]) > 1.0
        or stat.st_size != row["input_size"]
        or row["encoder"] != encoder
        or row["encoder_preset"] != encoder_preset
        # the target compares exactly (issue #596): the validator caps the
        # target at one decimal, so a tolerance here would reuse a plan under
        # a target that never matches the requested one
        or row["target_vmaf"] != target_vmaf
        or row["crf_low"] != crf_range[0]
        or row["crf_high"] != crf_range[1]
        or row["sample_count"] != sample_count
        or abs(row["sample_seconds"] - sample_seconds) > 0.01
        or int(row["crop_sample_count"]) != crop_sample_count
        or str(row["vmaf_statistic"]) != vmaf_statistic
        or not row["vmaf_recipe"]
        or str(row["vmaf_recipe"]) != vmaf_recipe
        or int(row["min_saving_percent"]) != min_saving_percent
        or str(row["audio_languages"]) != _language_filter_key(audio_languages)
        or str(row["subtitle_languages"]) != _language_filter_key(subtitle_languages)
        or int(row["measurement_version"]) != PLAN_MEASUREMENT_VERSION
    ):
        return None
    return cast("sqlite3.Row", row)


def save_crop_summary(
    connection: sqlite3.Connection,
    movie: Path,
    summary: CropSummary,
    *,
    limit: int,
) -> None:
    """Stores (upserts) the timeline detector's summary for one file version.

    One row per file: the LATEST summary replaces the previous one, keyed on
    the file's identity at write time (size + mtime). The read side validates
    the identity exactly like the plan cache — a changed file is a miss.

    Args:
        connection: The database connection.
        movie (Path): The source movie file.
        summary (crop.CropSummary): The timeline detector's result.
        limit (int): The cropdetect threshold the summary was measured with
            (issue #637: part of the row's identity).
    """
    stored = _storable(str(movie))
    if stored is None:
        return
    row = connection.execute("SELECT id FROM files WHERE path = ?", (stored,)).fetchone()
    if row is None:
        # never scanned: the summary has no file to hang on (the scan owns
        # the file rows); compute-uncached callers lose the cache this run
        return
    file_id = int(row["id"])
    stat = movie.stat()
    bars = None if summary.bars is None else ",".join(str(v) for v in summary.bars)
    ratios = json.dumps([[list(rect), share] for rect, share in summary.ratios.items()])
    connection.execute("DELETE FROM crops WHERE file_id = ?", (file_id,))
    connection.execute(
        """
        INSERT INTO crops (
            file_id, bars, frame_width, frame_height, readings,
            sustained_readings, ratios, input_mtime, input_size, detect_limit
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_id,
            bars,
            summary.frame_width,
            summary.frame_height,
            summary.readings,
            summary.sustained_readings,
            ratios,
            stat.st_mtime,
            stat.st_size,
            limit,
        ),
    )
    connection.commit()


def get_crop_row(connection: sqlite3.Connection, movie: Path, *, limit: int) -> sqlite3.Row | None:
    """Returns the file's cached crop row when the file is unchanged.

    Identity is size + mtime (the scan cache's rule) plus the cropdetect
    threshold the row was measured with (issue #637): ANY change is a miss,
    fail-safe to recompute. The ROW is returned raw: interpreting it into a
    summary (bars, ratios) is the engine's job — db stores, engine decides.

    Args:
        connection: The database connection.
        movie (Path): The source movie file.
        limit (int): The threshold the caller would measure with now.

    Returns:
        sqlite3.Row | None: The raw crops row, or None.
    """
    if not movie.is_file():
        return None
    stored = _storable(str(movie))
    if stored is None:
        return None
    stat = movie.stat()
    row = connection.execute(
        """
        SELECT c.bars, c.frame_width, c.frame_height, c.readings,
               c.sustained_readings, c.ratios, c.input_mtime, c.input_size
        FROM crops c JOIN files f ON f.id = c.file_id
        WHERE f.path = ? AND c.detect_limit = ?
        """,
        (stored, limit),
    ).fetchone()
    if row is None:
        return None
    if abs(stat.st_mtime - row["input_mtime"]) > 1.0 or stat.st_size != row["input_size"]:
        return None
    return cast(sqlite3.Row, row)


def get_cached_records(connection: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    """Returns all stored file rows keyed by their path.

    Args:
        connection (sqlite3.Connection): The database connection.

    Returns:
        dict: Mapping of path string to file row.
    """
    rows = connection.execute("SELECT * FROM files").fetchall()
    return {row["path"]: row for row in rows}


@contextlib.contextmanager
def shared_write(connection: sqlite3.Connection) -> Iterator[None]:
    """Commits a write on a shared connection, or rolls it back.

    The worker writes through it while the routes and the watcher's enqueue use
    the same connection, so the write holds their lock. A refused write must not
    leave its transaction open: it would keep the next read's snapshot, and every
    later write on the connection would fail at once, for as long as the server
    runs (issue #660).

    Args:
        connection (sqlite3.Connection): The database connection.
    """
    lock = connection.lock if isinstance(connection, SharedConnection) else contextlib.nullcontext()
    with lock, connection:
        yield


def _storable(path: str) -> str | None:
    """The path, or None when its name is not valid UTF-8: sqlite takes no such text."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return path


# what a run with a database reports for a file whose path sqlite cannot hold;
# the odd bytes are escaped when the path is shown, and a one-shot run without
# a database handles the file like any other
UNSTORABLE_REASON = (
    "the path is not valid UTF-8, so ShrinkRay cannot handle it; "
    "rename the file or folder to a valid UTF-8 name and run again"
)


def escaped_text(value: str) -> str:
    """Text safe to write as UTF-8 and print: unencodable and control characters escaped.

    Lone surrogates (from file names that are not valid UTF-8), C0/C1 control
    characters, DEL and the Unicode line/paragraph separators are written as
    backslash escapes, so a name cannot forge a log line or send a terminal
    sequence. Valid non-ASCII text is kept as it is.

    Args:
        value (str): The text, which may carry lone surrogates or control characters.

    Returns:
        str: Text that encodes as UTF-8 and is safe for a message, log line or
            table cell.
    """
    escaped: list[str] = []
    for char in value:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            escaped.append(f"\\u{code:04x}")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            escaped.append(f"\\x{code:02x}")
        elif code in (0x2028, 0x2029):
            escaped.append(f"\\u{code:04x}")
        else:
            escaped.append(char)
    return "".join(escaped)


def _bad_path(path: Path) -> Path | None:
    """The path the database cannot hold: the file itself or what it resolves to.

    A link is stored under its target (the scan resolves links), so a valid link
    name can still name a target that sqlite cannot hold.
    """
    if _storable(str(path)) is None:
        return path
    real = Path(os.path.realpath(path))
    return real if _storable(str(real)) is None else None


def is_storable_path(path: Path | str) -> bool:
    """Whether the database can hold this path: sqlite text is valid UTF-8.

    Args:
        path (Path | str): A file or folder path.

    Returns:
        bool: True when the path, and the file it resolves to, encodes as
            UTF-8 text.
    """
    return _bad_path(Path(path)) is None


def unstorable_message(path: Path) -> str:
    """What a run reports for a file whose path sqlite cannot hold.

    Args:
        path (Path): The file.

    Returns:
        str: The message, naming the path with its odd bytes escaped.
    """
    bad = _bad_path(path) or path
    return f"'{escaped_text(str(bad))}': {UNSTORABLE_REASON}"


# what a failure is, as the dashboard words it (issue #923): too little disk
# space, a folder that cannot be written to, a finished encode that was not
# used, an interrupted swap that could not be undone, or anything else
FailureKind = Literal[
    "failed", "no_space", "folder_unusable", "not_used", "swap_interrupted", "after_replace"
]


def record_failure(
    connection: sqlite3.Connection,
    path: Path,
    error: str,
    *,
    encode_failed: bool = False,
    path_empty: bool = False,
    kind: FailureKind = "failed",
    free_bytes: int | None = None,
    needed_bytes: int | None = None,
) -> None:
    """Records that a file failed, in place of its earlier failure (issue #799).

    It stays open until something is decided about the file (`clear_failure`)
    or the file is gone (`prune_missing`, and the watcher's passes). A file
    whose name is not valid UTF-8 has no place in the database, so its failure
    is only logged: it must not end the run that reports it.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file.
        error (str): What went wrong.
        encode_failed (bool): An encode of the file failed, not a decision
            about it. That stays so when a decision fails afterwards.
        path_empty (bool): An interrupted swap left the path empty. The failure
            is over once something puts the file back, unless an encode of the
            file had failed before.
        kind (FailureKind): What the failure is, where the caller knows.
        free_bytes (int | None): The free space that was too little.
        needed_bytes (int | None): The space the encode could have needed.
    """
    # not Path.resolve: it raises for a link to itself before Python 3.13
    resolved = os.path.realpath(path)
    if _storable(resolved) is None:
        shown = escaped_text(resolved)
        message = escaped_text(error)
        if shown in message:
            log_error(f"{message} (not kept)")
        else:
            log_error(f"{message} (not kept: '{shown}' is not valid UTF-8)")
        return
    with shared_write(connection):
        connection.execute(
            "INSERT OR REPLACE INTO failures (path, error, encode_failed, path_empty, failed_at, "
            "kind, free_bytes, needed_bytes) VALUES (?, ?, ? OR EXISTS "
            "(SELECT 1 FROM failures WHERE path = ? AND encode_failed), ?, datetime('now'), "
            "?, ?, ?)",
            (
                resolved,
                # it can name another file, whose name is not valid UTF-8;
                # keep the prose (line breaks, tabs) for the dashboard, only
                # backslash-replacing what UTF-8 cannot encode
                error.encode("utf-8", "backslashreplace").decode("utf-8"),
                encode_failed,
                resolved,
                path_empty,
                kind,
                free_bytes,
                needed_bytes,
            ),
        )


def _failure_paths(path: Path) -> tuple[str | None, str | None]:
    """The paths a file's failure can stand under (see `clear_failure`).

    Args:
        path (Path): The movie file.

    Returns:
        tuple[str | None, str | None]: The target's path and the link's own;
            None for a name the database cannot hold.
    """
    own = os.path.join(os.path.realpath(path.parent), path.name)
    return _storable(os.path.realpath(path)), _storable(own)


def _has_open_failure(connection: sqlite3.Connection, path: Path) -> bool:
    """Whether the file's last failure is still open.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file.

    Returns:
        bool: True when nothing has settled it.
    """
    row = connection.execute(
        "SELECT 1 FROM failures WHERE path IN (?, ?)", _failure_paths(path)
    ).fetchone()
    return row is not None


def clear_failure(connection: sqlite3.Connection, path: Path, *, planned: bool = False) -> None:
    """Drops a file's open failure, because something was decided about it.

    The failure of a linked file stands under its target, or under the link's
    own path when that was empty at the time (an interrupted swap).

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file. A swap puts a file in the place of a link,
            so afterwards this must be the path as it resolved before.
        planned (bool): Only a plan was made, which says nothing about an
            encode that failed.
    """
    with shared_write(connection):
        settled = connection.execute(
            "SELECT id FROM failures WHERE path IN (?, ?) AND NOT (? AND encode_failed)",
            (*_failure_paths(path), planned),
        ).fetchall()
        # mostly none: a run over a finished library asks for every file, and a
        # DELETE takes the write lock for nothing
        for row in settled:
            connection.execute("DELETE FROM failures WHERE id = ?", (row["id"],))


def drop_failure(connection: sqlite3.Connection, failure_id: int) -> None:
    """Drops one open failure, because its file is gone, or back.

    Args:
        connection (sqlite3.Connection): The database connection.
        failure_id (int): The failure's id. Not the file's path, which can lead
            elsewhere by now.
    """
    with shared_write(connection):
        connection.execute("DELETE FROM failures WHERE id = ?", (failure_id,))


def drop_unwatched_failures(connection: sqlite3.Connection, roots: list[Path]) -> None:
    """Drops the open failures of files outside the watched folders (issue #799).

    Nothing decides about such a file again, and its path can lead nowhere: the
    operator moved the library, or watches other folders now. A link in the
    library can lead out of it, too; the failure of such a file is back when the
    file fails again.

    Args:
        connection (sqlite3.Connection): The database connection.
        roots (list[Path]): The watched folders, resolved.
    """
    with shared_write(connection):
        for row in connection.execute("SELECT id, path FROM failures").fetchall():
            if not any(_is_below(row["path"], str(root)) for root in roots):
                connection.execute("DELETE FROM failures WHERE id = ?", (row["id"],))


def open_failures(
    connection: sqlite3.Connection, limit: int
) -> tuple[list[int], list[sqlite3.Row]]:
    """Returns the files whose last failure nothing has settled.

    Args:
        connection (sqlite3.Connection): The database connection.
        limit (int): How many of them to return, the newest first; -1 for all.

    Returns:
        tuple[list[int], list[sqlite3.Row]]: The ids of all of them, and the
        rows (id, path, error, encode_failed, path_empty, failed_at, kind,
        free_bytes, needed_bytes).
    """
    ids = [row["id"] for row in connection.execute("SELECT id FROM failures ORDER BY id DESC")]
    rows = connection.execute(
        "SELECT id, path, error, encode_failed, path_empty, failed_at, kind, free_bytes, "
        "needed_bytes FROM failures ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return ids, rows


def emptied_failures(connection: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Returns those of the newest failures that left the file's path empty.

    Args:
        connection (sqlite3.Connection): The database connection.
        limit (int): How many of the newest failures to look at.

    Returns:
        list[sqlite3.Row]: The rows (id, path).
    """
    return connection.execute(
        "SELECT id, path FROM (SELECT id, path, path_empty FROM failures ORDER BY id DESC "
        "LIMIT ?) WHERE path_empty",
        (limit,),
    ).fetchall()


def add_encode(
    connection: sqlite3.Connection,
    file_id: int,
    preset: str,
    encoder: str,
    input_size: int,
    output_size: int,
    saved_percent: float,
    chosen_crf: int | None = None,
    achieved_vmaf: float | None = None,
    encoder_preset: str | None = None,
    probe_encoder_preset: str | None = None,
    encode_seconds: float | None = None,
    probe_count: int | None = None,
    probe_seconds: float | None = None,
    hdr: bool | None = None,
    source_width: int | None = None,
    source_height: int | None = None,
    source_codec: str | None = None,
    source_bit_depth: int | None = None,
    source_duration: float | None = None,
    tool_versions: str | None = None,
    input_bitrate: float | None = None,
    output_bitrate: float | None = None,
    source_file: str | None = None,
    output_file: str | None = None,
    generation: int = 1,
    crf_source: str | None = None,
    plan_created_at: str | None = None,
    outcome: str = "applied",
    outcome_reason: str | None = None,
    encode_fingerprint: str | None = None,
    crop: tuple[int, int, int, int] | None = None,
    probes: list | None = None,
    target_vmaf: float | None = None,
) -> int:
    """Records an encode in the history table.

    Args:
        connection (sqlite3.Connection): The database connection.
        file_id (int): The file id of the input movie.
        preset (str): The HandBrake preset used (or the quality target label).
        encoder (str): The encoder used.
        input_size (int): Input size in bytes.
        output_size (int): Output size in bytes.
        saved_percent (float): Saved percentage.
        chosen_crf (int | None): The CRF chosen by the quality search, if any.
        achieved_vmaf (float | None): The VMAF measured at the chosen CRF.
        encoder_preset (str | None): The FINAL encode's speed preset
            (an output setting, issue #22).
        probe_encoder_preset (str | None): The PROBE's speed preset (a
            measurement setting, issue #22) — which preset produced the
            measurements this encode's CRF decision rests on.
        input_bitrate (float | None): Source bitrate in MBit/s (drift data).
        output_bitrate (float | None): Encode bitrate in MBit/s (drift data).
        source_file (str | None): The absolute path of the encode's input.
        output_file (str | None): The absolute path of the encode's output —
            the chain link: a later encode of that file derives generation
            N+1 from this row.
        generation (int): 1 for an encode of an original source, N+1 when
            the input was itself produced by a previous encode row.
        crf_source (str | None): Provenance of the CRF decision: 'plan'
            when reused from a stored plan, 'probe' when measured now.
        plan_created_at (str | None): When the trusted plan was probed
            ('plan' provenance only).
        outcome (str): What the artifact became: 'applied' (the swap put it
            in the library), 'discarded' (the swap declined it) or 'skipped'
            (a skip marker row, written by add_skip).
        outcome_reason (str | None): Why the outcome is what it is - the
            decline's reason for a discarded attempt, the skip's reason for
            a skip marker.
        encode_fingerprint (str | None): What the output was made from and
            with (see add_skip).
        crop (tuple | None): The black bars removed, (top, bottom, left,
            right), all zero for none; None when not recorded.
        probes (list | None): The search's sample probes; None when not
            recorded.
        target_vmaf (float | None): The quality target of the search.

    Returns:
        int: The encode id.
    """
    cursor = connection.execute(
        """
        INSERT INTO encodes (
            file_id, preset, encoder, input_size, output_size, saved_percent,
            chosen_crf, achieved_vmaf, encoder_preset, probe_encoder_preset,
            encode_seconds,
            probe_count, probe_seconds, hdr, source_width, source_height,
            source_codec, source_bit_depth, source_duration, tool_versions,
            input_bitrate, output_bitrate, source_file, output_file, generation,
            crf_source, plan_created_at, outcome, outcome_reason, encode_fingerprint,
            crop, probes, target_vmaf
        )
        VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?
        )
        """,
        (
            file_id,
            preset,
            encoder,
            input_size,
            output_size,
            saved_percent,
            chosen_crf,
            achieved_vmaf,
            encoder_preset,
            probe_encoder_preset,
            encode_seconds,
            probe_count,
            probe_seconds,
            hdr,
            source_width,
            source_height,
            source_codec,
            source_bit_depth,
            source_duration,
            tool_versions,
            input_bitrate,
            output_bitrate,
            source_file,
            output_file,
            generation,
            crf_source,
            plan_created_at,
            outcome,
            outcome_reason,
            encode_fingerprint,
            None if crop is None else ",".join(str(v) for v in crop),
            None if probes is None else _probes_json(probes),
            target_vmaf,
        ),
    )
    connection.commit()
    return int(cursor.lastrowid or 0)


def set_encode_output(
    connection: sqlite3.Connection,
    encode_id: int,
    output_file: str | None,
    reason: str | None = None,
) -> None:
    """Sets (or clears) an encode row's output_file after the fact.

    The row is written before the swap that decides where the artifact ends
    up (issue #232): a swap that succeeds leaves the row's path standing, one
    that is declined discards the encode (in place, removed from the working
    folder at once while the source stands; a staging copy beside a vanished
    source stays for recovery), and the row must then record that the artifact
    no longer exists - otherwise `doctor` reports a vanished file for every
    declined swap and the generation chain links through a path that never
    held the artifact.

    Clearing the path IS the discard (issue #625): the outcome and its reason
    are written in the SAME statement, so a crash can never leave a row whose
    sizes and saved-percent still read as an applied encode. (Two updates
    committed separately left exactly that state for a kill between them:
    `('applied', None, None)` with schema already at 21, unrepairable by the
    backfill.)

    Args:
        connection (sqlite3.Connection): The database connection.
        encode_id (int): The encode row to update.
        output_file (str | None): The path that now holds the artifact, or
            None to record that the encode was discarded.
        reason (str | None): The decline's reason (the discard case).
    """
    if output_file is None:
        # clearing the path IS the discard: one statement, so a crash during
        # the DECLINE can never leave the sizes reading as an applied encode
        # (issue #625). The row is written 'applied' BEFORE the swap decides
        # (#232's design): a crash in that insert-to-swap window is the
        # pre-existing state doctor's vanished-output check reports.
        connection.execute(
            "UPDATE encodes SET output_file = NULL, outcome = 'discarded', "
            "outcome_reason = ? WHERE id = ?",
            (reason, encode_id),
        )
    else:
        connection.execute(
            "UPDATE encodes SET output_file = ? WHERE id = ?",
            (output_file, encode_id),
        )
    connection.commit()


def complete_encode(connection: sqlite3.Connection, encode_id: int, output_file: str) -> None:
    """Records that an encode's artifact stands at its output path.

    For an encode whose row was written as discarded until then (issue #837).

    Args:
        connection (sqlite3.Connection): The database connection.
        encode_id (int): The encode row to update.
        output_file (str): The path that now holds the artifact.
    """
    connection.execute(
        "UPDATE encodes SET output_file = ?, outcome = 'applied', outcome_reason = NULL "
        "WHERE id = ?",
        (output_file, encode_id),
    )
    connection.commit()


def add_skip(
    connection: sqlite3.Connection,
    file_id: int,
    reason: str,
    chosen_crf: int | None = None,
    achieved_vmaf: float | None = None,
    encode_fingerprint: str | None = None,
) -> int:
    """Records a skipped movie in the encode history.

    A skip is stored as an encode row with zero sizes and a 'skipped (...)'
    preset label so subsequent runs can recognize it (and e.g. not re-probe
    a movie known not to shrink).

    Args:
        connection (sqlite3.Connection): The database connection.
        file_id (int): The file id of the input movie.
        reason (str): Why the movie was skipped, e.g. 'no size gain'.
        chosen_crf (int | None): The CRF used in the probe, if any.
        achieved_vmaf (float | None): The VMAF measured in the probe, if any.
        encode_fingerprint (str | None): What the finished encode was made
            from and with, when its size was the reason (issue #780).

    Returns:
        int: The encode row id.
    """
    return add_encode(
        connection,
        file_id,
        f"skipped ({reason})",
        "none",
        0,
        0,
        0.0,
        chosen_crf=chosen_crf,
        achieved_vmaf=achieved_vmaf,
        outcome="skipped",
        outcome_reason=reason,
        encode_fingerprint=encode_fingerprint,
    )


def get_latest_encode(connection: sqlite3.Connection, file_id: int) -> sqlite3.Row | None:
    """Returns the most recent encode (or skip) row of a file.

    Args:
        connection (sqlite3.Connection): The database connection.
        file_id (int): The file id.

    Returns:
        sqlite3.Row | None: The newest row, or None if never encoded.
    """
    rows = get_encodes_for_file(connection, file_id)
    return rows[0] if rows else None


def get_latest_encode_output(connection: sqlite3.Connection, file_id: int) -> Path | None:
    """Returns the latest encode row's output_file as a path (None when unset).

    Args:
        connection (sqlite3.Connection): The database connection.
        file_id (int): The file id.

    Returns:
        Path | None: The recorded artifact path, or None when the latest row
            is a skip marker or records no output.
    """
    latest = get_latest_encode(connection, file_id)
    if latest is None or latest["output_size"] <= 0 or not latest["output_file"]:
        return None
    return Path(latest["output_file"])


# the reason of a skip that a finished encode showed, not the search before it
OUTPUT_NOT_SMALLER = "output not smaller"


def recorded_skip(connection: sqlite3.Connection, path: Path) -> sqlite3.Row | None:
    """Returns the skip that was decided last, when it is about the file's bytes.

    The skip marker does not say about which size and modification time it was
    decided; the stored plan does, when it names the same reason. A file with an
    open failure is not decided: something went wrong since.

    The skip holds for the settings it was made under; the caller checks them.
    After a finished encode the plan says "encode", also a plan that is newer than
    the skip: there the caller compares the row's `encode_fingerprint` with the
    encode the plan asks for (issue #780).

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file.

    Returns:
        sqlite3.Row | None: The skip's encode row, or None when the file
            changed, failed or was never skipped.

    Raises:
        OSError: When the file cannot be stat'ed.
    """
    row = get_file_by_path(connection, path.resolve())
    latest = get_latest_encode(connection, int(row["id"])) if row is not None else None
    if latest is None or latest["outcome"] != "skipped" or _has_open_failure(connection, path):
        return None
    found = path.stat()
    plan = connection.execute(
        "SELECT skipped_reason FROM plans WHERE file_id = ? AND input_mtime = ? AND input_size = ?",
        (latest["file_id"], found.st_mtime, found.st_size),
    ).fetchone()
    if plan is None:
        return None
    reason = latest["outcome_reason"]
    planned = None if reason == OUTPUT_NOT_SMALLER else reason
    return latest if plan["skipped_reason"] == planned else None


def plan_skip_rows(connection: sqlite3.Connection, reason: str) -> list[sqlite3.Row]:
    """Returns files whose stored plan is a skip with `reason`.

    The stored plan is the latest verdict on a file (one row per file). A plan
    job records only this row for a gate skip; an encode job records the
    encode skip row too. The row carries the plan's byte pin (`input_mtime`,
    `input_size`), which `plan_skip_matches` checks against the file.

    Args:
        connection (sqlite3.Connection): The database connection.
        reason (str): The skip reason to look for.

    Returns:
        list[sqlite3.Row]: The matching rows (path, plan_id, input_mtime,
            input_size).
    """
    return connection.execute(
        """
        SELECT f.path AS path, p.id AS plan_id, p.input_mtime, p.input_size
        FROM files f
        JOIN plans p ON p.file_id = f.id
        WHERE p.skipped_reason = ?
        """,
        (reason,),
    ).fetchall()


def plan_skip_matches(
    connection: sqlite3.Connection, path: Path, input_mtime: float, input_size: int
) -> bool:
    """Whether the stored skip still describes these bytes and stands unbroken.

    The plan matches while its input size and mtime equal the file's current
    stat, and an open failure means something went wrong since, so the skip is
    not a verdict to retry (the checks `recorded_skip` makes for an encode row,
    applied to the plan itself). The watcher uses this to retry films left
    alone by a failed kept-original lookup once the database can be read again
    (issue #1047).

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file.
        input_mtime (float): The plan's recorded mtime.
        input_size (int): The plan's recorded size.

    Returns:
        bool: True when the file still has those bytes and no failure is open.
    """
    if _has_open_failure(connection, path):
        return False
    try:
        found = path.stat()
    except OSError:
        return False
    return found.st_size == input_size and found.st_mtime == input_mtime


def delete_plan(connection: sqlite3.Connection, plan_id: int) -> None:
    """Deletes one stored plan row by its id (issue #1047).

    The watcher uses this to drop the stale kept-original failure plan of its
    own swapped-in output, which it never re-decides. Matching the row id
    keeps a newer plan from a concurrent job.

    Args:
        connection (sqlite3.Connection): The database connection.
        plan_id (int): The plan row id.
    """
    with shared_write(connection):
        connection.execute("DELETE FROM plans WHERE id = ?", (plan_id,))


def retag_plan_skip(connection: sqlite3.Connection, plan_id: int, reason: str) -> bool:
    """Changes one stored plan's skip reason by row id (issue #1047).

    The watcher uses this to turn the stale kept-original failure plan into
    the `too short` verdict it just recorded, without touching a newer plan a
    concurrent job may have stored. The byte pin and the rest of the plan row
    stay as recorded.

    Args:
        connection (sqlite3.Connection): The database connection.
        plan_id (int): The plan row id.
        reason (str): The new skip reason.

    Returns:
        bool: True when the row was updated; False when the row no longer
            exists (a concurrent decision replaced or cleared it).
    """
    with shared_write(connection):
        cursor = connection.execute(
            "UPDATE plans SET skipped_reason = ? WHERE id = ?", (reason, plan_id)
        )
        updated = cursor.rowcount > 0
    return updated


def is_swapped_in(connection: sqlite3.Connection, path: Path) -> bool:
    """Whether the file is an output that a swap put at its path (issue #780).

    The ledger names the path and the output's size, and the file's row, which
    the swap rewrote, its modification time and `from_swap` mark. The row alone
    is not enough: any scan writes one, also for a file that nothing has
    decided, and a later scan row of different bytes with the same size as the
    retained original must not pass as the swap's output (issue #1037).

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The movie file.

    Returns:
        bool: True when the file is that output, unchanged.

    Raises:
        OSError: When the file cannot be stat'ed.
    """
    resolved, own = _storable(str(path.resolve())), _storable(str(path))
    if resolved is None or own is None:
        return False  # the database holds no such name, so no swap recorded it
    found = path.stat()
    row = connection.execute(
        """
        SELECT 1 FROM files f JOIN retained r ON r.size_after = f.size
        WHERE f.path = ? AND f.mtime = ? AND f.size = ? AND f.from_swap = 1
          AND r.source_path IN (?, ?)
        """,
        (resolved, found.st_mtime, found.st_size, own, resolved),
    ).fetchone()
    return row is not None


def latest_ancestry(
    connection: sqlite3.Connection, output_file: str, size: int
) -> sqlite3.Row | None:
    """Returns the latest encode row whose output the file at `output_file`
    carries (the identity rule, issue #647).

    The encodes table chains generations via `output_file`: a row's
    `output_file` is the path of the file it produced. A path claim alone is
    not enough - in-place encoding (#232) made the output path equal the
    source path, so a restored original still carries the stale row's path
    claim. The row counts as ancestry only when it is APPLIED (a discarded
    attempt is history even when it carries a path claim) and its recorded
    `output_size` matches the file's size; anything else is history, not the
    current state, and the file's generation starts at 1 again.

    Args:
        connection (sqlite3.Connection): The database connection.
        output_file (str): The path whose ancestry is asked about.
        size (int): The file's size (the identity half) - the actual stat
            when the caller holds the file, the scan's record when it holds
            a file row.

    Returns:
        sqlite3.Row | None: The latest ancestry row, or None.
    """
    stored = _storable(output_file)
    if stored is None:
        return None
    row = connection.execute(
        """
        SELECT * FROM encodes
        WHERE output_file = ? AND output_size = ? AND outcome = 'applied'
        ORDER BY id DESC LIMIT 1
        """,
        (stored, size),
    ).fetchone()
    return cast("sqlite3.Row | None", row)


def has_output_for_latest_encode(
    connection: sqlite3.Connection,
    file_id: int,
    output_file: Path,
) -> bool:
    """Checks whether the latest encode entry produced the file at the path.

    Used for batch resume: a movie whose encode was recorded AND whose output
    file still exists AT THE RECORDED SIZE is considered finished (issue
    #647's identity rule: the record is history, not the state - in-place
    encoding (#232) made the output path equal the source path, so a restored
    original must not pass); anything else (no record, deleted output, a
    different file at the path) must be (re-)encoded.

    Args:
        connection (sqlite3.Connection): The database connection.
        file_id (int): The file id.
        output_file (Path): The output path this run would write.

    Returns:
        bool: True if the movie can be considered already encoded.
    """
    latest = get_latest_encode(connection, file_id)
    if latest is None:
        return False
    if latest["outcome"] != "applied":
        return False  # a skip marker or a discarded attempt: not an encode
    if latest["output_size"] <= 0:
        return False  # a skip marker, not a real encode
    # the identity rule (issue #647): the file at the path must BE the
    # recorded output. In-place encoding (#232) made the output path equal
    # the source path, so a restored original passes a bare existence check -
    # the record is history, not the state, and the movie must be re-decided.
    try:
        found = output_file.stat()
    except OSError:
        # gone, or in a folder that may not be entered: this asks for a whole
        # batch at once, so the file is left to the encode loop, which names
        # the path it cannot read (issue #837)
        return False
    return stat.S_ISREG(found.st_mode) and found.st_size == int(latest["output_size"])


def output_claim_is_current(
    outcome: str,
    output_file: str,
    file_path: str,
    output_size: int,
    actual_size: int | None,
) -> bool:
    """Checks whether an encode row's output claim still describes the bytes
    at the claimed path (the identity rule, issue #647).

    A row's ``output_file`` is a claim, not a state: in-place encoding (#232)
    made the output path equal the source path, so a restored original still
    carries an applied row's own-path claim while the bytes at the path are
    the original's. The claim is current only when the row is APPLIED, claims
    the file's own path, and the file's actual size matches the row's
    recorded ``output_size`` - the same predicate ``latest_ancestry`` applies
    (``WHERE output_file = ? AND output_size = ? AND outcome = 'applied'``).
    A row pointing elsewhere cannot be identity-checked against its file row
    and reads as not current; doctor keeps today's existence verdict for
    those (issue #706).

    Args:
        outcome (str): The row's outcome - only an applied row's claim can
            be current.
        output_file (str): The path the row claims as its output.
        file_path (str): The owning file row's own path.
        output_size (int): The size the row recorded for its output.
        actual_size (int | None): The size of the file actually at the
            claimed path (None when nothing is there).

    Returns:
        bool: True when the claim still describes the bytes at the path.
    """
    if outcome != "applied":
        return False
    if output_file != file_path:
        return False
    if actual_size is None:
        return False
    return int(output_size) == int(actual_size)


def get_encodes_for_file(connection: sqlite3.Connection, file_id: int) -> list[sqlite3.Row]:
    """Returns all encodes for a file, newest first.

    Args:
        connection (sqlite3.Connection): The database connection.
        file_id (int): The file id.

    Returns:
        list: The encode rows.
    """
    return connection.execute(
        "SELECT * FROM encodes WHERE file_id = ? ORDER BY id DESC",
        (file_id,),
    ).fetchall()


def add_retained(
    connection: sqlite3.Connection,
    source_path: Path,
    retained_path: Path,
    encode_id: int | None,
    size_before: int,
    size_after: int,
) -> int:
    """Records a swapped original in the retention ledger (issue #35).

    A source is never deleted: a swapped original is renamed aside and this
    row is what the operator reads to reclaim the space. ShrinkRay itself
    never removes the retained file.

    Args:
        connection (sqlite3.Connection): The database connection.
        source_path (Path): The path that now holds the new file.
        retained_path (Path): Where the original was moved.
        encode_id (int | None): The encode that superseded it.
        size_before (int): The original's size in bytes.
        size_after (int): The new file's size in bytes.

    Returns:
        int: The new ledger row's id.
    """
    row = connection.execute("SELECT id FROM files WHERE path = ?", (str(source_path),)).fetchone()
    file_id = row["id"] if row is not None else None
    cursor = connection.execute(
        """
        INSERT INTO retained (
            file_id, source_path, retained_path, encode_id, size_before, size_after
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (file_id, str(source_path), str(retained_path), encode_id, size_before, size_after),
    )
    connection.commit()
    return int(cursor.lastrowid or 0)


def record_kept_original(
    connection: sqlite3.Connection,
    path: Path,
    mtime: float,
    size: int,
    *,
    created_at: str | None = None,
) -> None:
    """Records that the operator kept the original now at `path` (issue #776).

    The record is version-keyed: the file's path, size and modification time as
    read at restore time. A file whose stat no longer matches is a different
    question; the record is inactive then. `upsert_file` clears the row when a
    scan records different bytes and the catalog row it replaces described the
    kept bytes while the file on disk has already changed.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The restored library file.
        mtime (float): Its modification time as restored.
        size (int): Its size in bytes as restored.
        created_at (str | None): The row's creation time to keep (a failed
            restore restores the row that was there before); None: now.

    Raises:
        ValueError: The path is not valid UTF-8 and cannot be stored.
    """
    stored = _storable(str(path.resolve()))
    if stored is None:
        raise ValueError(unstorable_message(path))
    connection.execute(
        """
        INSERT INTO kept_originals (path, mtime, size, created_at)
        VALUES (?, ?, ?, COALESCE(?, datetime('now')))
        ON CONFLICT(path) DO UPDATE SET
            mtime = excluded.mtime,
            size = excluded.size,
            created_at = excluded.created_at
        """,
        (stored, mtime, size, created_at),
    )
    connection.commit()


def kept_original_for(connection: sqlite3.Connection, path: Path) -> sqlite3.Row | None:
    """Returns the stored kept-original row for a path, without checking disk.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The library file.

    Returns:
        sqlite3.Row | None: The row, or None when there is none.
    """
    stored = _storable(str(path.resolve()))
    if stored is None:
        return None
    return cast(
        "sqlite3.Row | None",
        connection.execute("SELECT * FROM kept_originals WHERE path = ?", (stored,)).fetchone(),
    )


def drop_kept_original(connection: sqlite3.Connection, path: Path) -> None:
    """Removes the kept-original record for a path, if one exists.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The library file.
    """
    stored = _storable(str(path.resolve()))
    if stored is None:
        return
    connection.execute("DELETE FROM kept_originals WHERE path = ?", (stored,))
    connection.commit()


def kept_original_active(connection: sqlite3.Connection, path: Path) -> sqlite3.Row | None:
    """Returns the kept-original record only while the file's stat still matches.

    A mismatch means the file's bytes changed, so the record is inactive (issue
    #776). This lookup is read-only: it never deletes the row (a concurrent
    lookup during a restore must not drop the record the restore just wrote,
    and `doctor` reads it too). `upsert_file` clears the row when a scan
    records different bytes and the catalog row it replaces described the kept
    bytes while the file on disk has already changed. A file that cannot be
    stat'ed (a missing path, an unmounted share) is not a match and is left
    for a later return of the same bytes.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The library file.

    Returns:
        sqlite3.Row | None: The matching row, or None.
    """
    row = kept_original_for(connection, path)
    if row is None:
        return None
    try:
        found = path.stat()
    except OSError:
        return None
    if found.st_size != int(row["size"]) or found.st_mtime != float(row["mtime"]):
        return None
    return row


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Opens an existing database read-only for a lookup that must not write.

    No schema setup, pragma or migration runs: a database that predates the
    table simply has no record, and a database the system refuses to read
    raises (the caller reports the failure instead of writing).

    A database with no `-wal` sidecar beside it (a cleanly closed database, or
    only a stale `-shm` left behind) is opened `immutable=1`: SQLite would
    otherwise create sidecar files, which leaves them behind in a writable
    folder and fails with `attempt to write a readonly database` in a
    read-only one (issue #776 review). A database with a `-wal` sidecar (a
    live writer or a crash-left WAL) opens `mode=ro` and needs the folder to
    allow the shared-memory file; when the folder refuses it the open fails
    and the caller treats the lookup as unreadable (fail-closed, `plan` and
    `encode` leave the file alone as `kept-original check failed`).

    Args:
        db_path (Path): Path of an existing sqlite database file.

    Returns:
        sqlite3.Connection: A read-only connection with row_factory set.
    """
    resolved = db_path.resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    wal = Path(f"{resolved}-wal")
    # a stale -shm without a -wal carries no WAL content: only a -wal file
    # means the main database may be missing committed data (issue #776 review)
    if not wal.exists():
        uri += "&immutable=1"
    connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    return connection


def kept_original_active_in(db_path: Path, path: Path) -> bool:
    """Whether an existing database file holds an active kept-original record.

    Read-only for the stateless CLI's keep check (issue #776): no database is
    created or migrated, and a database without the `kept_originals` table has
    no record.

    Args:
        db_path (Path): An existing sqlite database file.
        path (Path): The library file.

    Returns:
        bool: True when the database records an active keep for these bytes.
    """
    connection = connect_readonly(db_path)
    try:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kept_originals'"
        ).fetchone()
        return table is not None and kept_original_active(connection, path) is not None
    finally:
        connection.close()


def list_kept_originals(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Returns every kept-original record, newest first.

    Args:
        connection (sqlite3.Connection): The database connection.

    Returns:
        list[sqlite3.Row]: The stored records.
    """
    return connection.execute(
        "SELECT * FROM kept_originals ORDER BY created_at DESC, path"
    ).fetchall()


def list_retained(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    """Returns every retained original, newest first.

    Args:
        connection (sqlite3.Connection): The database connection.

    Returns:
        list[sqlite3.Row]: The ledger rows.
    """
    return connection.execute("SELECT * FROM retained ORDER BY id DESC").fetchall()


def _is_below(path: str, directory: str) -> bool:
    """Whether `path` is strictly inside `directory` (not the directory itself).

    Separator-agnostic by construction: both operands are built from
    Path.resolve(), so the comparison runs on each platform's own separator
    (a literal "/" suffix would never match a backslash-separated Windows
    path - the prefix test db.py used before was POSIX-only).
    """
    prefix = directory.rstrip("/\\")
    return path.startswith(prefix) and len(path) > len(prefix) and path[len(prefix)] in "/\\"


def _is_missing(path: Path) -> bool:
    """Whether nothing stands at a path.

    The disk says so: a scan's list misses a file that has arrived since.
    """
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        pass  # a folder that cannot be read hides its files
    return False


def missing_paths(connection: sqlite3.Connection) -> list[str]:
    """Returns the paths of the files that are flagged as missing."""
    return [
        row["path"] for row in connection.execute("SELECT path FROM files WHERE missing_scans > 0")
    ]


def reset_missing(connection: sqlite3.Connection, paths: list[str]) -> None:
    """Makes flagged files normal ones again, because they were found.

    Args:
        connection (sqlite3.Connection): The database connection.
        paths (list[str]): Their paths, as `missing_paths` returns them.
    """
    with connection:
        connection.executemany(
            "UPDATE files SET missing_scans = 0, missing_since = NULL WHERE path = ?",
            [(path,) for path in paths],
        )


def prune_missing(
    connection: sqlite3.Connection,
    existing_paths: set[str],
    scope: str | None = None,
    only: set[str] | None = None,
    except_paths: set[str] | None = None,
) -> PruneResult:
    """Reconciles the database with what is actually on disk.

    Files of the scanned scope that are no longer on disk are not deleted
    immediately: they are flagged (missing_scans incremented, missing_since
    recorded) and hard-deleted — including their encode history — only when
    MISSING_GRACE consecutive scans did not see them and MISSING_GRACE_DAYS
    have passed since the first of these (issue #874). Files that
    reappear while flagged are reset to normal, here or by the watcher
    (`reset_missing`), which sees them without a scan. The grace period also acts
    as a guard against accidents (e.g. a renamed media folder flags instead
    of wiping the whole scope). The open failure of a file goes with its row,
    or after MISSING_GRACE scans, whatever the time, when the file has none.

    With a scope, only rows inside the given scope directory are
    considered: a scan of one folder must never touch the history of files
    stored elsewhere (e.g. a scan of test_media/movies_two must leave the
    records of test_media/movies alone).

    With ``only`` (an explicit file/glob scan, issue #453), ONLY those rows
    are reconciled — an explicit scan inspected exactly its files and has no
    opinion about the rest of the scope: an enumerated-but-gone file is
    flagged (grace applies), an unenumerated row is never touched.
    ``only`` beats ``scope`` when both are given.

    With ``except_paths`` (the implicit walk's dot-directories, issue
    #439), rows strictly INSIDE those directories are skipped ENTIRELY -
    their missing/recovery fields are left exactly as they are: the walk
    did not look there, so it has no opinion about them either way (a
    scope prefix cannot express this gap - it is an inclusion rule, the
    exclusion is per-subtree). ``except_paths`` beats ``only``: a row that
    is both enumerated and inside an excluded subtree is skipped (no
    caller combines them today). A row at EXACTLY an excluded path (the
    directory itself, never a media file) is still reconciled - the
    comparison is strict-below.

    Args:
        connection (sqlite3.Connection): The database connection.
        existing_paths (set[str]): Paths that are still on disk.
        scope (str | None): Only reconcile rows under this directory path.
        only (set[str] | None): Only reconcile exactly these paths (an
            explicit file/glob scan's enumerated files).
        except_paths (set[str] | None): Never reconcile rows strictly below
            these directory paths (the implicit walk's excluded subtrees).

    Returns:
        PruneResult: What was flagged, recovered and hard-deleted.
    """
    rows = connection.execute(
        "SELECT id, path, missing_scans, "
        "COALESCE(missing_since <= datetime('now', ?), 0) AS days_over FROM files",
        (f"-{MISSING_GRACE_DAYS} days",),
    ).fetchall()
    # the db stores absolute paths; a relative scan root must resolve or the
    # prefix match would silently never fire (no flagging, no pruning)
    scope_normalized = str(Path(scope).resolve()) if scope is not None else None
    only_normalized = {str(Path(p).resolve()) for p in only} if only is not None else None
    except_normalized = (
        {str(Path(p).resolve()) for p in except_paths} if except_paths is not None else None
    )
    # the disk is asked before the first write: it can take long for thousands of
    # files, and no other process could write meanwhile
    failures = []
    gone: set[str] = set()
    set_aside: set[str] = set()
    for failure in connection.execute("SELECT id, path, missing_scans FROM failures").fetchall():
        path = failure["path"]
        if only_normalized is not None:
            if path not in only_normalized:
                continue
        elif scope_normalized is not None and not _is_below(path, scope_normalized):
            continue
        failures.append(failure)
        if path not in existing_paths and _is_missing(Path(path)):
            # a swap that failed halfway leaves the path empty, and only the
            # failure says so
            (set_aside if swap_leftover(Path(path)) else gone).add(path)
    result = PruneResult()
    pruned: set[str] = set()
    flagged: set[str] = set()
    in_scope = 0
    for row in rows:
        path = row["path"]
        if only_normalized is not None:
            # an explicit scan reconciles exactly its enumerated files (issue
            # #453): rows it did not enumerate are out of its opinion
            if path not in only_normalized:
                continue
        elif scope_normalized is not None and not _is_below(path, scope_normalized):
            continue
        if except_normalized is not None and any(_is_below(path, ex) for ex in except_normalized):
            continue
        in_scope += 1
        if path in existing_paths:
            if row["missing_scans"]:
                connection.execute(
                    "UPDATE files SET missing_scans = 0, missing_since = NULL WHERE id = ?",
                    (row["id"],),
                )
                result.recovered += 1
            continue
        scans = int(row["missing_scans"] or 0) + 1
        if scans >= MISSING_GRACE and row["days_over"]:
            connection.execute("DELETE FROM encodes WHERE file_id = ?", (row["id"],))
            connection.execute("DELETE FROM files WHERE id = ?", (row["id"],))
            pruned.add(path)
            result.pruned += 1
        else:
            connection.execute(
                """
                UPDATE files
                SET missing_scans = ?,
                    missing_since = COALESCE(missing_since, datetime('now'))
                WHERE id = ?
                """,
                (scans, row["id"]),
            )
            flagged.add(path)
            result.flagged += 1
    for failure in failures:
        path = failure["path"]
        # a file that could not be read has no row that goes, so its failure
        # counts the scans itself
        scans = failure["missing_scans"] + 1 if path in gone else 0
        if (scans >= MISSING_GRACE and path not in flagged) or (
            path in pruned and path not in set_aside
        ):
            connection.execute("DELETE FROM failures WHERE id = ?", (failure["id"],))
        elif scans != failure["missing_scans"]:
            connection.execute(
                "UPDATE failures SET missing_scans = ? WHERE id = ?", (scans, failure["id"])
            )
    result.missing_now = int(
        connection.execute("SELECT COUNT(*) FROM files WHERE missing_scans > 0").fetchone()[0]
    )
    # many flags in one pass look like an accident (renamed folder, detached
    # drive) — the scanner turns this into a loud warning
    result.mass = in_scope > 0 and result.flagged >= max(5, in_scope * 0.2)
    connection.commit()
    return result
