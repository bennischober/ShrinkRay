"""Database layer tests. Split from tests/test_shrinkray.py (2026-10-23)."""

import contextlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import patch

from shrinkray import config as config_helper
from shrinkray import db
from shrinkray.engine import watch
from shrinkray.server import jobs
from shrinkray.server.jobs import JobQueue


def grace_days_pass(connection: sqlite3.Connection) -> None:
    """The days of the grace period are over for every file that is missing now.

    The first miss moves to a fixed date, long ago: a limit of 0 days instead
    would compare two readings of a clock that can step back (issue #885).
    """
    connection.execute(
        "UPDATE files SET missing_since = '2000-01-01 00:00:00' WHERE missing_since IS NOT NULL"
    )
    connection.commit()


def long_missing(test: Callable[..., None]) -> Callable[..., None]:
    """Decorates a test in which only the number of the scans decides."""
    prune_missing = db.prune_missing

    def prune(connection: sqlite3.Connection, *args: Any, **kwargs: Any) -> db.PruneResult:
        grace_days_pass(connection)
        return prune_missing(connection, *args, **kwargs)

    return patch.object(db, "prune_missing", prune)(test)


class TestDb(unittest.TestCase):
    def test_the_config_route_is_gone(self) -> None:
        """Issue #134: the dashboard is a status view, not a control surface.

        PUT /api/config let a browser rewrite config.json. The operator edits the
        file on the mounted volume instead, so the route is removed - and a removed
        route must answer 405, not silently accept the write.
        """
        from fastapi.testclient import TestClient

        from shrinkray.server import app as app_module

        client = TestClient(app_module.app)
        response = client.put("/api/config", json={"language": "de"})
        self.assertIn(response.status_code, (404, 405))

    def setUp(self):

        self.tmp = tempfile.TemporaryDirectory()
        self.connection = db.connect(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.connection.close()
        self.tmp.cleanup()

    def _record(self, path: str) -> db.MovieRecord:
        return db.MovieRecord(path=Path(path), mtime=100.0, size=1000, name="test", category="Cat")

    def test_connect_creates_schema(self):
        tables = {
            row["name"]
            for row in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertIn("files", tables)
        self.assertIn("encodes", tables)
        self.assertIn("schema_version", tables)
        version = self.connection.execute("SELECT version FROM schema_version").fetchone()
        self.assertEqual(version["version"], db.SCHEMA_VERSION)

    def test_a_failed_schema_setup_closes_the_connection(self):
        """Issue #480: a migration that raises inside connect() must not leave
        the half-set-up connection to the garbage collector - the caller never
        received it, so nothing else could close it."""
        opened: list[sqlite3.Connection] = []
        real_connect = sqlite3.connect

        def recording_connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            opened.append(connection)
            return connection

        db_file = Path(self.tmp.name) / "failing.db"
        with (
            patch("shrinkray.db.sqlite3.connect", side_effect=recording_connect),
            patch("shrinkray.db._migrate", side_effect=sqlite3.OperationalError("disk I/O error")),
            self.assertRaises(sqlite3.OperationalError),
        ):
            db.connect(db_file)
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError, msg="the connection was left open"):
            opened[0].execute("SELECT 1")

    def test_a_failed_queue_setup_closes_the_connection(self) -> None:
        """Issue #487: a failure in AppState.__init__ after db.connect (here the
        JobQueue constructor) must close the connection before re-raising - no
        caller holds the AppState to call shutdown() on, so the constructor
        owns the cleanup."""
        from shrinkray.server.app import AppState

        opened: list[sqlite3.Connection] = []
        real_connect = db.connect

        def recording_connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            opened.append(connection)
            return connection

        db_file = Path(self.tmp.name) / "appstate-queue.db"
        with (
            patch("shrinkray.db.connect", side_effect=recording_connect),
            patch(
                "shrinkray.server.app.JobQueue",
                side_effect=RuntimeError("queue setup failed"),
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            AppState(db_file)
        # the ORIGINAL exception, re-raised unchanged (acceptance 1)
        self.assertEqual(str(ctx.exception), "queue setup failed")
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError, msg="the connection was left open"):
            opened[0].execute("SELECT 1")

    def test_a_failed_stale_job_recovery_closes_the_connection(self) -> None:
        """Issue #487: the other post-connect failure seam, _recover_stale_jobs
        (already holding the db lock), must leave the connection closed too."""
        from shrinkray.server.app import AppState

        opened: list[sqlite3.Connection] = []
        real_connect = db.connect

        def recording_connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            opened.append(connection)
            return connection

        db_file = Path(self.tmp.name) / "appstate-recovery.db"
        with (
            patch("shrinkray.db.connect", side_effect=recording_connect),
            patch.object(
                AppState,
                "_recover_stale_jobs",
                side_effect=RuntimeError("recovery failed"),
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            AppState(db_file)
        self.assertEqual(str(ctx.exception), "recovery failed")
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError, msg="the connection was left open"):
            opened[0].execute("SELECT 1")

    def test_migration_v1_to_v2(self):
        # simulate a v1 database: current schema without the quality columns

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v1.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (1);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                CREATE TABLE encodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                    preset TEXT NOT NULL,
                    encoder TEXT NOT NULL,
                    input_size INTEGER NOT NULL,
                    output_size INTEGER NOT NULL,
                    saved_percent REAL NOT NULL
                );
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            # the quality columns exist and are usable
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(encodes)").fetchall()
            }
            self.assertIn("chosen_crf", columns)
            self.assertIn("achieved_vmaf", columns)
            migrated.close()

    def test_migration_v19_to_v20_min_saving(self):
        """Issue #316: the threshold column lands on the plans table; old rows
        default to 0 (the rule their verdicts were decided under), so every
        pre-#316 measured plan misses the current lookup and is re-probed."""

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v19.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (19);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                CREATE TABLE plans (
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
                    vmaf_recipe TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO files (path, mtime, size, name, category)
                VALUES ('/tmp/movie.mkv', 1.0, 100, 'movie', 'cat');
                INSERT INTO plans (file_id, input_mtime, input_size, encoder,
                    encoder_preset, target_vmaf, crf_low, crf_high,
                    sample_count, sample_seconds)
                VALUES (1, 1.0, 100, 'svt_av1', '5', 96.0, 14, 45, 2, 10.0);
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            columns = {
                row["name"]: row for row in migrated.execute("PRAGMA table_info(plans)").fetchall()
            }
            self.assertIn("min_saving_percent", columns)
            self.assertEqual(str(columns["min_saving_percent"]["dflt_value"]), "0")
            # the later #778 migration (v29) drops every stored plan, so the
            # pre-#316 row does not survive to the current schema either
            row = migrated.execute("SELECT min_saving_percent FROM plans").fetchone()
            self.assertIsNone(row)
            migrated.close()

    def test_migration_v20_to_v21_remeasures_deeper_than_8_bit_sources(self):
        """Issue #637: the crop cache and the 10-bit plans were measured with
        the 8-bit cropdetect threshold, which finds no bars in 10-bit video.

        The crop rows learn the threshold they were measured at (24, the only
        value the constant ever had), so an 8-bit row stays a hit and a
        10-bit row misses. Every measured plan of a deeper-than-8-bit source
        (analysis format yuv420p10le) is dropped: its stored crop is the
        'no bars' the encode would reuse. 8-bit and gate-skip plans stay.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v20.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (20);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                CREATE TABLE plans (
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
                    vmaf_recipe TEXT NOT NULL DEFAULT '',
                    min_saving_percent INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE crops (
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
                );
                INSERT INTO files (path, mtime, size, name, category) VALUES
                    ('/tmp/ten.mkv', 1.0, 100, 'ten', 'cat'),
                    ('/tmp/eight.mkv', 1.0, 100, 'eight', 'cat'),
                    ('/tmp/hdr.mkv', 1.0, 100, 'hdr', 'cat');
                INSERT INTO plans (file_id, chosen_crf, achieved_vmaf, skipped_reason,
                    input_mtime, input_size, encoder, encoder_preset, target_vmaf,
                    crf_low, crf_high, sample_count, sample_seconds, vmaf_recipe)
                VALUES
                    (1, 36, 96.2, NULL, 1.0, 100, 'svt_av1_10bit', '5', 96.0, 14, 70, 4,
                        10.0, 'vmaf=2;fmt=yuv420p10le;hdr=no'),
                    (2, 22, 96.0, NULL, 1.0, 100, 'svt_av1', '5', 96.0, 14, 70, 4,
                        10.0, 'vmaf=2;fmt=yuv420p;hdr=no'),
                    (3, NULL, NULL, 'hdr not supported', 1.0, 100, 'svt_av1_10bit', '5',
                        96.0, 14, 70, 4, 10.0, '');
                INSERT INTO crops (file_id, bars, frame_width, frame_height, readings,
                    sustained_readings, input_mtime, input_size)
                VALUES (1, NULL, 1920, 1080, 1335, 1335, 1.0, 100);
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            limit = migrated.execute("SELECT detect_limit FROM crops").fetchone()
            self.assertEqual(limit["detect_limit"], 24)
            kept = [
                row["name"]
                for row in migrated.execute(
                    "SELECT f.name FROM plans p JOIN files f ON f.id = p.file_id ORDER BY f.id"
                ).fetchall()
            ]
            # v21 kept the 8-bit and gate-skip rows; the later #778 migration
            # (v29) drops every stored plan, so none survives to the current
            # schema
            self.assertEqual(kept, [])
            migrated.close()

    def test_set_encode_output_clearing_is_the_discard(self):
        """Issue #625: clearing an encode's output path IS the discard - the
        outcome and its reason are written in the SAME statement. The contract
        the replace path relies on: a caller that clears the path can never
        leave the row reading as an applied encode, and a caller that SETS a
        path must not touch the outcome."""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            connection = db.connect(root / "t.db")
            file_id = db.upsert_file(
                connection,
                db.MovieRecord(path=root / "a.mkv", mtime=1.0, size=100, name="a", category="c"),
            )
            encode_id = db.add_encode(
                connection,
                file_id,
                "VMAF>96",
                "svt_av1",
                1000,
                400,
                60.0,
                output_file=str(root / "staged.mkv"),
            )
            connection.commit()

            # clearing the path records the discard with its reason
            db.set_encode_output(connection, encode_id, None, "output lost 2 subtitle track(s)")
            row = connection.execute(
                "SELECT output_file, outcome, outcome_reason FROM encodes WHERE id = ?",
                (encode_id,),
            ).fetchone()
            self.assertIsNone(row["output_file"])
            self.assertEqual(row["outcome"], "discarded")
            self.assertEqual(row["outcome_reason"], "output lost 2 subtitle track(s)")

            # setting a path does NOT resurrect the outcome: the swap's success
            # path records its own outcome, this function only moves the path
            db.set_encode_output(connection, encode_id, str(root / "real.mkv"))
            row = connection.execute(
                "SELECT output_file, outcome FROM encodes WHERE id = ?", (encode_id,)
            ).fetchone()
            self.assertEqual(row["output_file"], str(root / "real.mkv"))
            self.assertEqual(row["outcome"], "discarded")
            connection.close()

    def test_migration_v20_to_v22_outcome(self):
        """Issue #625: the encodes table gains an explicit outcome; existing
        rows are backfilled from what they can still prove - a skip marker
        says so in its preset, a row with a chain source but a nulled
        output_file was a discarded attempt (#232), and a pre-v7 row has no
        chain columns and stays applied."""

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v20.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (20);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                CREATE TABLE crops (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                    crop TEXT
                );
                CREATE TABLE encodes (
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
                    verified_vmaf REAL,
                    verified_at TEXT,
                    verified_subsample INTEGER,
                    crf_source TEXT,
                    plan_created_at TEXT
                );
                INSERT INTO files (path, mtime, size, name, category)
                VALUES ('/tmp/movie.mkv', 1.0, 100, 'movie', 'cat');
                -- an applied encode: its artifact stood in the library
                INSERT INTO encodes (file_id, preset, encoder, input_size,
                    output_size, saved_percent, output_file)
                VALUES (1, 'VMAF>96', 'svt_av1', 100, 40, 60.0, '/tmp/movie.shrinkray-original');
                -- a discarded attempt (#232): the swap was declined, the
                -- output_file was nulled, the sizes stayed. A post-v7 row has
                -- the chain columns, so its NULL output proves the discard.
                INSERT INTO encodes (file_id, preset, encoder, input_size,
                    output_size, saved_percent, source_file, output_file)
                VALUES (1, 'VMAF>96', 'svt_av1', 100, 40, 60.0,
                        '/tmp/movie.mkv', NULL);
                -- a skip marker: zero sizes, the verdict in the preset
                INSERT INTO encodes (file_id, preset, encoder, input_size,
                    output_size, saved_percent)
                VALUES (1, 'skipped (no size gain)', 'none', 0, 0, 0.0);
                -- a pre-v7 applied encode: v7 introduced the chain columns
                -- without a backfill, so neither is written and proves nothing
                INSERT INTO encodes (file_id, preset, encoder, input_size,
                    output_size, saved_percent)
                VALUES (1, 'VMAF>96', 'svt_av1', 100, 40, 60.0);
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            rows = migrated.execute("SELECT preset, outcome FROM encodes ORDER BY id").fetchall()
            self.assertEqual(rows[0]["outcome"], "applied")
            self.assertEqual(rows[1]["outcome"], "discarded")
            self.assertEqual(rows[2]["outcome"], "skipped")
            # the pre-v7 shape stays applied: its missing chain columns prove
            # nothing (the round-3 finding - the old rule misclassified it)
            self.assertEqual(rows[3]["outcome"], "applied")
            migrated.close()

    def test_migration_v22_to_v23_marks_stage_rows(self):
        """Issue #799: the stage discriminator arrives with a backfill from
        the payload's ``pipeline`` marker, so a database that already holds
        stage rows migrates in place and the retention cap and the history
        window can trust the column — pre-migration stage rows do not count
        as real jobs afterwards."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v22.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (22);
                CREATE TABLE jobs (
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
                -- a real job: no pipeline marker in its payload
                INSERT INTO jobs (kind, payload, state)
                VALUES ('scan', '{"paths": ["/m"]}', 'done');
                -- the per-file stage rows (#602): the marker the readers use
                INSERT INTO jobs (kind, payload, state)
                VALUES ('decision', '{"paths": ["/m/a.mkv"], "pipeline": "encode"}', 'done');
                INSERT INTO jobs (kind, payload, state)
                VALUES ('crf-search', '{"paths": ["/m/b.mkv"], "pipeline": "plan"}', 'running');
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(jobs)").fetchall()
            }
            self.assertIn("stage", columns)
            rows = migrated.execute("SELECT id, kind, stage FROM jobs ORDER BY id").fetchall()
            self.assertEqual(rows[0]["stage"], 0)
            self.assertEqual(rows[1]["stage"], 1)
            self.assertEqual(rows[2]["stage"], 1)
            # the job history is no source for the open failures
            self.assertEqual(db.open_failures(migrated, 1), ([], []))
            migrated.close()

    def test_migration_to_v25_keeps_the_open_failures(self):
        """Issue #923: an older failure has no time, kind or sizes to give."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            old = db.connect(db_path)
            db.record_failure(old, Path(tmp) / "a.mkv", "bad", path_empty=True)
            # version 24 did not record that a swap which failed halfway left
            # the place empty; only the text it wrote says so
            halfway = (
                "the swap was declined: could not move the new file into place (x); the "
                "original is at '/m/b.mkv.shrinkray-original' (the encode is discarded)"
            )
            published = "could not publish: the original is at '/out/c.mkv'"
            db.record_failure(old, Path(tmp) / "b.mkv", halfway, encode_failed=True)
            db.record_failure(old, Path(tmp) / "c.mkv", published, encode_failed=True)
            for column in ("failed_at", "kind", "free_bytes", "needed_bytes"):
                old.execute(f"ALTER TABLE failures DROP COLUMN {column}")
            old.execute("UPDATE schema_version SET version = 24")
            old.commit()
            old.close()

            migrated = db.connect(db_path)
            rows = db.open_failures(migrated, 9)[1]
            self.assertEqual(
                [(row["error"], row["path_empty"]) for row in rows],
                [(published, 0), (halfway, 1), ("bad", 1)],
            )
            for row in rows:
                self.assertEqual(
                    [row[k] for k in ("failed_at", "kind", "free_bytes", "needed_bytes")],
                    [None] * 4,
                )
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            migrated.close()

    def test_migration_to_v26_takes_the_target_from_the_label(self):
        """Issue #804: an older record names its quality target in `preset`."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            old = db.connect(db_path)
            old.execute(
                "INSERT INTO files (path, mtime, size, name, category) "
                "VALUES ('/m/a.mkv', 1, 1, 'a', 'C')"
            )
            db.add_encode(old, 1, "VMAF>94.0", "svt_av1", 100, 40, 60.0)
            db.add_encode(old, 1, "VMAF>95.5", "svt_av1", 100, 40, 60.0)
            db.add_encode(old, 1, "Fast 1080p30", "svt_av1", 100, 40, 60.0)
            db.add_skip(old, 1, "no size gain")
            for column in ("crop", "probes", "target_vmaf"):
                old.execute(f"ALTER TABLE encodes DROP COLUMN {column}")
            old.execute("UPDATE schema_version SET version = 25")
            old.commit()
            old.close()

            migrated = db.connect(db_path)
            rows = migrated.execute(
                "SELECT target_vmaf, crop, probes FROM encodes ORDER BY id"
            ).fetchall()
            self.assertEqual([row["target_vmaf"] for row in rows], [94.0, 95.5, None, None])
            self.assertEqual({(row["crop"], row["probes"]) for row in rows}, {(None, None)})
            migrated.close()

    def test_migration_v27_to_v28_adds_tested_size_as_unknown(self):
        """Issue #946: an older plan has no tested size; NULL, never a guess.

        The v27->v28 step is checked on its own (issue #778 renumbered its
        own migration to v29), then the same database opens at the current
        schema where v29 drops the pre-#778 plan and adds the filter columns.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            old = db.connect(db_path)
            old.execute(
                "INSERT INTO files (path, mtime, size, name, category) "
                "VALUES ('/m/a.mkv', 1, 1, 'a', 'C')"
            )
            db.save_plan(
                old,
                file_id=1,
                chosen_crf=24,
                achieved_vmaf=96.4,
                crop=None,
                probes=[],
                skipped_reason="saving below minimum",
                estimated_size=None,
                input_mtime=1.0,
                input_size=1,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=70,
                sample_count=3,
                sample_seconds=4.0,
            )
            old.execute("ALTER TABLE plans DROP COLUMN tested_size")
            old.execute("ALTER TABLE plans DROP COLUMN audio_languages")
            old.execute("ALTER TABLE plans DROP COLUMN subtitle_languages")
            old.execute("UPDATE schema_version SET version = 27")
            old.commit()
            old.close()

            with patch.object(db, "SCHEMA_VERSION", 28):
                at_28 = db.connect(db_path)
                self.assertEqual(
                    at_28.execute("SELECT version FROM schema_version").fetchone()["version"], 28
                )
                columns = {
                    row["name"] for row in at_28.execute("PRAGMA table_info(plans)").fetchall()
                }
                self.assertIn("tested_size", columns)
                existing = at_28.execute("SELECT tested_size FROM plans").fetchone()
                self.assertIsNone(existing["tested_size"])
                at_28.close()

            migrated = db.connect(db_path)
            self.assertEqual(
                migrated.execute("SELECT version FROM schema_version").fetchone()["version"],
                db.SCHEMA_VERSION,
            )
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(plans)").fetchall()
            }
            self.assertIn("tested_size", columns)
            self.assertIn("audio_languages", columns)
            self.assertIn("subtitle_languages", columns)
            # v29 dropped the pre-#778 plan; the file row stays
            self.assertEqual(migrated.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 0)
            self.assertEqual(migrated.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
            migrated.close()

    def test_migration_to_v23_marks_the_watchers_older_jobs(self):
        """Issue #799: without the mark a one-file job from before the upgrade
        would count as a run, for 100 runs."""
        stored = ("/m/a.mkv", "/m/tv.2024/b.mkv", "D:\\c.mkv", "D:\\tv.2024\\d.mkv")
        self.connection.executemany(
            "INSERT INTO files (path, mtime, size, name, category) VALUES (?, 1, 1, 'x', 'C')",
            [(path,) for path in stored],
        )
        # the last two: the library has lost the file since
        files = (*stored, "/m/gone.MKV", "\\\\nas\\tv\\gone.ts")
        folders = (
            "/m",
            "/m/tv.2024",
            "D:\\",
            "D:\\tv.2024",
            "/",
            # not in the table: an empty folder, a share, or a link to the library
            "/link",
            "/mnt/v1.0/link",
            "\\\\nas\\media\\",
            "\\\\nas\\films.4k\\",
        )
        jobs = (
            *(("encode", {"paths": [path], "quality": True}, True) for path in files),
            *(("encode", {"paths": [path], "quality": True}, False) for path in folders),
            ("encode", {"paths": ["/m/a.mkv", "/m2/b.mkv"], "quality": True}, False),
            ("plan", {"paths": ["/m/a.mkv"], "quality": True}, False),
            ("encode", {"paths": ["/m/a.mkv"], "pipeline": "encode"}, False),
            ("encode", {}, False),
        )
        self.connection.executemany(
            "INSERT INTO jobs (kind, payload, state) VALUES (?, ?, 'failed')",
            [(kind, json.dumps(payload)) for kind, payload, _ in jobs],
        )
        self.connection.execute("UPDATE schema_version SET version = 22")
        self.connection.commit()
        with contextlib.closing(db.connect(Path(self.tmp.name) / "test.db")) as migrated:
            rows = migrated.execute("SELECT payload FROM jobs ORDER BY id").fetchall()
        self.assertEqual(
            [json.loads(row["payload"]) for row in rows],
            [{**payload, "watcher": True} if marked else payload for _, payload, marked in jobs],
        )

    def test_migration_to_v23_completes_after_a_kill_behind_the_new_column(self):
        """Issue #799: SQLite commits the ALTER on its own, so a kill can leave
        the stage column without its backfill. The next open finishes it."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "killed.db"
            connection = db.connect(db_path)
            connection.execute(
                "INSERT INTO jobs (kind, payload, state) VALUES"
                """ ('encode', '{"paths": ["/m"]}', 'done'),"""
                """ ('decision', '{"paths": ["/m/a.mkv"], "pipeline": "encode"}', 'done')"""
            )
            connection.execute("UPDATE schema_version SET version = 22")
            connection.commit()
            connection.close()

            reopened = db.connect(db_path)
            rows = reopened.execute("SELECT stage FROM jobs ORDER BY id").fetchall()
            version = reopened.execute("SELECT version FROM schema_version").fetchone()
            reopened.close()
        self.assertEqual([row["stage"] for row in rows], [0, 1])
        self.assertEqual(version["version"], db.SCHEMA_VERSION)

    def test_migration_v28_to_v29_drops_stored_plans(self):
        """Issue #778: every pre-#778 plan predicted the size with the old
        whole-file formula and its gate-8 verdict was decided under that
        optimistic number, so migration 29 (on top of #946's v28 tested-size
        column) drops every stored plan (it re-plans them), clears finished
        plan-job results, and adds the language-filter fingerprint columns
        with a default no newer row can match. File and other job rows stay."""
        path = Path(self.tmp.name) / "test.db"
        movie = Path(self.tmp.name) / "a.mkv"
        movie.write_bytes(b"x")
        os.utime(movie, (1.0, 1.0))
        self.connection.execute(
            "INSERT INTO files (path, mtime, size, name, category) VALUES (?, 1, 1, 'a', 'C')",
            (str(movie),),
        )
        file_id = int(self.connection.execute("SELECT id FROM files").fetchone()[0])
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('plan', '{}', 'done', ?)",
            (
                json.dumps(
                    {"plans": [{"movie": "a.mkv", "state": "encode", "estimated_size": 600}]}
                ),
            ),
        )
        db.save_plan(
            self.connection,
            file_id=file_id,
            chosen_crf=22,
            achieved_vmaf=96.0,
            crop=None,
            probes=[],
            skipped_reason=None,
            estimated_size=600,
            input_mtime=1.0,
            input_size=1,
            encoder="svt_av1",
            encoder_preset="5",
            target_vmaf=96.0,
            crf_low=14,
            crf_high=45,
            sample_count=2,
            sample_seconds=10.0,
            vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
            min_saving_percent=15,
            audio_languages=["eng"],
            subtitle_languages=["deu"],
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('encode', '{}', 'done', ?)",
            (json.dumps({"outcomes": [{"movie": "a.mkv", "state": "encoded"}]}),),
        )
        self.connection.execute("ALTER TABLE plans DROP COLUMN audio_languages")
        self.connection.execute("ALTER TABLE plans DROP COLUMN subtitle_languages")
        self.connection.execute("UPDATE schema_version SET version = 28")
        self.connection.commit()
        with contextlib.closing(db.connect(path)) as migrated:
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            columns = {row["name"] for row in migrated.execute("PRAGMA table_info(plans)")}
            count = migrated.execute("SELECT COUNT(*) FROM plans").fetchone()[0]
            job = migrated.execute("SELECT state, result FROM jobs WHERE kind = 'plan'").fetchone()
            self.assertEqual(job["state"], "done")
            self.assertIsNone(job["result"], "old plan-job predictions must not survive")
            kept_file = migrated.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            self.assertEqual(kept_file, 1, "migration 29 must not delete file rows")
            kept_job = migrated.execute("SELECT result FROM jobs WHERE kind = 'encode'").fetchone()
            self.assertIsNotNone(kept_job["result"], "non-plan job results stay")
            # an older binary writing a pre-#778-shape plan row leaves the
            # new filter columns at their default, which must never match
            migrated.execute(
                """
                INSERT INTO plans (
                    file_id, chosen_crf, achieved_vmaf, crop, probes, skipped_reason,
                    estimated_size, input_mtime, input_size, encoder, encoder_preset,
                    target_vmaf, crf_low, crf_high, sample_count, sample_seconds,
                    crop_sample_count, vmaf_statistic, vmaf_recipe, min_saving_percent
                ) VALUES (?, 22, 96.0, NULL, '[]', NULL, 400, 1.0, 1, 'svt_av1', '5',
                          96.0, 14, 45, 2, 10.0, 3, 'min', 'vmaf=2;fmt=yuv420p;hdr=no', 15)
                """,
                (file_id,),
            )
            old_writer = migrated.execute(
                "SELECT audio_languages, subtitle_languages FROM plans"
            ).fetchone()
            self.assertEqual(
                (old_writer["audio_languages"], old_writer["subtitle_languages"]), ("*", "*")
            )
            self.assertIsNone(
                db.get_valid_plan(
                    migrated,
                    movie,
                    encoder="svt_av1",
                    encoder_preset="5",
                    target_vmaf=96.0,
                    crf_range=(14, 45),
                    sample_count=2,
                    sample_seconds=10.0,
                    crop_sample_count=3,
                    vmaf_statistic="min",
                    vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
                    min_saving_percent=15,
                ),
                "a row without explicit filter keys must miss the unfiltered lookup",
            )
            self.assertIsNone(
                db.get_valid_plan(
                    migrated,
                    movie,
                    encoder="svt_av1",
                    encoder_preset="5",
                    target_vmaf=96.0,
                    crf_range=(14, 45),
                    sample_count=2,
                    sample_seconds=10.0,
                    crop_sample_count=3,
                    vmaf_statistic="min",
                    vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
                    min_saving_percent=15,
                    audio_languages=["*"],
                    subtitle_languages=["*"],
                ),
                "no configured value, not even '*', may match the column default",
            )
        self.assertEqual(version["version"], db.SCHEMA_VERSION)
        self.assertTrue({"audio_languages", "subtitle_languages"} <= columns)
        self.assertEqual(count, 0, "a pre-#778 stored plan must not survive as valid")

    def test_migration_v29_to_v30_adds_kept_originals_and_keeps_rows(self) -> None:
        """Issue #776: a v29 database gains the kept_originals table (a fresh
        table, no rewrites) and keeps its file, plan, retained and job rows."""
        path = Path(self.tmp.name) / "test.db"
        movie = Path(self.tmp.name) / "a.mkv"
        movie.write_bytes(b"x")
        os.utime(movie, (1.0, 1.0))
        self.connection.execute(
            "INSERT INTO files (path, mtime, size, name, category) VALUES (?, 1, 1, 'a', 'C')",
            (str(movie),),
        )
        file_id = int(self.connection.execute("SELECT id FROM files").fetchone()[0])
        db.save_plan(
            self.connection,
            file_id=file_id,
            chosen_crf=24,
            achieved_vmaf=96.4,
            crop=None,
            probes=[],
            skipped_reason="saving below minimum",
            estimated_size=None,
            input_mtime=1.0,
            input_size=1,
            encoder="svt_av1",
            encoder_preset="5",
            target_vmaf=96.0,
            crf_low=14,
            crf_high=70,
            sample_count=3,
            sample_seconds=4.0,
        )
        self.connection.execute(
            "INSERT INTO retained (file_id, source_path, retained_path, size_before, size_after) "
            "VALUES (?, ?, ?, 1, 1)",
            (file_id, str(movie), f"{movie}.shrinkray-original"),
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state) VALUES ('encode', '{}', 'done')"
        )
        self.connection.execute("DROP TABLE kept_originals")
        self.connection.execute("UPDATE schema_version SET version = 29")
        self.connection.commit()
        with (
            patch.object(db, "SCHEMA_VERSION", 30),
            contextlib.closing(db.connect(path)) as migrated,
        ):
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            tables = {
                row["name"]
                for row in migrated.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            columns = {
                row["name"]
                for row in migrated.execute("PRAGMA table_info(kept_originals)").fetchall()
            }
            counts = {
                "files": migrated.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                "plans": migrated.execute("SELECT COUNT(*) FROM plans").fetchone()[0],
                "retained": migrated.execute("SELECT COUNT(*) FROM retained").fetchone()[0],
                "jobs": migrated.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
            }
        self.assertEqual(version["version"], 30)
        self.assertEqual(db.SCHEMA_VERSION, 32)
        self.assertIn("kept_originals", tables)
        self.assertEqual(columns, {"path", "mtime", "size", "created_at"})
        self.assertEqual(counts, {"files": 1, "plans": 1, "retained": 1, "jobs": 1})

    def test_migration_v30_to_v31_adds_the_swap_marker_defaulting_off(self) -> None:
        """Issue #1037: a v30 database gains files.from_swap, off for old rows."""
        path = Path(self.tmp.name) / "test.db"
        self.connection.execute(
            "INSERT INTO files (path, mtime, size, name, category) VALUES ('/m/a.mkv', 1, 1, 'a', 'C')"
        )
        self.connection.execute("ALTER TABLE files DROP COLUMN from_swap")
        self.connection.execute("UPDATE schema_version SET version = 30")
        self.connection.commit()
        with (
            patch.object(db, "SCHEMA_VERSION", 31),
            contextlib.closing(db.connect(path)) as migrated,
        ):
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(files)").fetchall()
            }
            row = migrated.execute("SELECT path, from_swap FROM files").fetchone()
        self.assertEqual(version["version"], 31)
        self.assertEqual(db.SCHEMA_VERSION, 32)
        self.assertIn("from_swap", columns)
        self.assertEqual((row["path"], row["from_swap"]), ("/m/a.mkv", 0))

    def test_migration_v30_to_v31_to_v32_drops_stored_plans(self) -> None:
        """Issues #1037 and #1033: a v30 database migrates through 31 (the
        swap marker) to 32. Running the copied-stream measurement migration
        drops every stored plan, clears old plan-job results (whole result for
        done rows; the per-file plans list of unfinished rows — cancelled,
        interrupted, running and queued — keeping their resume ledger) and
        adds the measurement_version fingerprint column whose default 0 makes
        a row an older binary writes after a downgrade miss the lookup; file,
        retained, kept-original and non-plan job rows stay, and files.from_swap
        defaults to 0 for old rows."""
        path = Path(self.tmp.name) / "test.db"
        movie = Path(self.tmp.name) / "a.mkv"
        movie.write_bytes(b"x")
        os.utime(movie, (1.0, 1.0))
        self.connection.execute(
            "INSERT INTO files (path, mtime, size, name, category) VALUES (?, 1, 1, 'a', 'C')",
            (str(movie),),
        )
        file_id = int(self.connection.execute("SELECT id FROM files").fetchone()[0])
        db.save_plan(
            self.connection,
            file_id=file_id,
            chosen_crf=24,
            achieved_vmaf=96.4,
            crop=None,
            probes=[],
            skipped_reason=None,
            estimated_size=600,
            input_mtime=1.0,
            input_size=1,
            encoder="svt_av1",
            encoder_preset="5",
            target_vmaf=96.0,
            crf_low=14,
            crf_high=70,
            sample_count=3,
            sample_seconds=4.0,
        )
        self.connection.execute(
            "INSERT INTO retained (file_id, source_path, retained_path, size_before, size_after) "
            "VALUES (?, ?, ?, 1, 1)",
            (file_id, str(movie), f"{movie}.shrinkray-original"),
        )
        self.connection.execute(
            "INSERT INTO kept_originals (path, mtime, size) VALUES (?, 1.0, 1000)",
            (str(movie),),
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('plan', '{}', 'done', ?)",
            (
                json.dumps(
                    {"plans": [{"movie": "a.mkv", "state": "encode", "estimated_size": 600}]}
                ),
            ),
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('plan', '{}', 'cancelled', ?)",
            (
                json.dumps(
                    {
                        "plans": [{"movie": "a.mkv", "state": "cancelled", "estimated_size": 600}],
                        "cancelled": True,
                    }
                ),
            ),
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('plan', '{}', 'interrupted', ?)",
            (
                json.dumps(
                    {
                        "plans": [{"movie": "a.mkv", "state": "cancelled", "estimated_size": 600}],
                        "resumed_at": "2027-01-01T00:00:00Z",
                        "resume_count": 2,
                    }
                ),
            ),
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('plan', '{}', 'running', ?)",
            (
                json.dumps(
                    {
                        "plans": [{"movie": "a.mkv", "state": "encode", "estimated_size": 600}],
                        "resumed_at": "2027-01-01T00:00:00Z",
                        "resume_count": 1,
                    }
                ),
            ),
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('plan', '{}', 'queued', ?)",
            (
                json.dumps(
                    {
                        "plans": [{"movie": "a.mkv", "state": "encode", "estimated_size": 600}],
                        "resumed_at": "2027-01-01T00:00:00Z",
                        "resume_count": 2,
                    }
                ),
            ),
        )
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('encode', '{}', 'done', ?)",
            (json.dumps({"outcomes": [{"movie": "a.mkv", "state": "encoded"}]}),),
        )
        self.connection.execute("ALTER TABLE files DROP COLUMN from_swap")
        self.connection.execute("ALTER TABLE plans DROP COLUMN measurement_version")
        self.connection.execute("UPDATE schema_version SET version = 30")
        self.connection.commit()
        with contextlib.closing(db.connect(path)) as migrated:
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            columns = {row["name"] for row in migrated.execute("PRAGMA table_info(plans)")}
            file_columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(files)").fetchall()
            }
            file_row = migrated.execute("SELECT path, from_swap FROM files").fetchone()
            counts = {
                "files": migrated.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                "plans": migrated.execute("SELECT COUNT(*) FROM plans").fetchone()[0],
                "retained": migrated.execute("SELECT COUNT(*) FROM retained").fetchone()[0],
                "jobs": migrated.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "kept_originals": migrated.execute(
                    "SELECT COUNT(*) FROM kept_originals"
                ).fetchone()[0],
            }
            plan_jobs = {
                row["state"]: row["result"]
                for row in migrated.execute(
                    "SELECT state, result FROM jobs WHERE kind = 'plan'"
                ).fetchall()
            }
            encode_job = migrated.execute(
                "SELECT result FROM jobs WHERE kind = 'encode'"
            ).fetchone()
            # a new plan carries the current measurement version and is valid
            db.save_plan(
                migrated,
                file_id=file_id,
                chosen_crf=24,
                achieved_vmaf=96.4,
                crop=None,
                probes=[],
                skipped_reason=None,
                estimated_size=600,
                input_mtime=1.0,
                input_size=1,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=70,
                sample_count=3,
                sample_seconds=4.0,
                vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
            )
            lookup = {
                "encoder": "svt_av1",
                "encoder_preset": "5",
                "target_vmaf": 96.0,
                "crf_range": (14, 70),
                "sample_count": 3,
                "sample_seconds": 4.0,
                "vmaf_recipe": "vmaf=2;fmt=yuv420p;hdr=no",
            }
            new_plan = db.get_valid_plan(migrated, movie, **lookup)
            stored_version = migrated.execute("SELECT measurement_version FROM plans").fetchone()[
                "measurement_version"
            ]
            # an older binary writes the column at its default 0: it must miss
            migrated.execute("UPDATE plans SET measurement_version = 0")
            migrated.commit()
            old_binary_plan = db.get_valid_plan(migrated, movie, **lookup)
        self.assertEqual(version["version"], 32)
        self.assertEqual(db.SCHEMA_VERSION, 32)
        self.assertIn("measurement_version", columns)
        self.assertIn("from_swap", file_columns)
        self.assertEqual((file_row["path"], file_row["from_swap"]), (str(movie), 0))
        self.assertEqual(
            counts,
            {"files": 1, "plans": 0, "retained": 1, "jobs": 6, "kept_originals": 1},
        )
        self.assertIsNone(plan_jobs["done"], "old plan-job predictions must not survive")
        cancelled_result = json.loads(plan_jobs["cancelled"])
        self.assertNotIn("plans", cancelled_result)
        self.assertTrue(cancelled_result.get("cancelled"))
        interrupted_result = json.loads(plan_jobs["interrupted"])
        self.assertNotIn("plans", interrupted_result)
        self.assertEqual(interrupted_result["resumed_at"], "2027-01-01T00:00:00Z")
        self.assertEqual(interrupted_result["resume_count"], 2)
        for state, resume_count in (("running", 1), ("queued", 2)):
            result = json.loads(plan_jobs[state])
            self.assertNotIn("plans", result, f"a {state} plan job's predictions must not survive")
            self.assertEqual(result["resumed_at"], "2027-01-01T00:00:00Z")
            self.assertEqual(result["resume_count"], resume_count)
        self.assertIsNotNone(encode_job["result"], "non-plan job results stay")
        self.assertEqual(stored_version, db.PLAN_MEASUREMENT_VERSION)
        self.assertIsNotNone(new_plan, "a plan written by this code is valid")
        self.assertIsNone(
            old_binary_plan,
            "a row written by an older binary at the column default must miss the lookup",
        )

    def test_migration_from_v0_8_0_schema_23_keeps_files_and_retained(self) -> None:
        """Upgrading a real v0.8.0 database (schema 23) to schema 32 keeps the
        file and retained rows, adds the from_swap and measurement_version
        columns and creates the kept_originals table."""
        schema = (Path(__file__).parent / "fixtures" / "v0_8_0_schema.sql").read_text(
            encoding="utf-8"
        )
        path = Path(self.tmp.name) / "v080.db"
        old = sqlite3.connect(path)
        try:
            old.executescript(schema)
            old.execute("INSERT INTO schema_version (version) VALUES (23)")
            old.execute(
                "INSERT INTO files (path, mtime, size, name, category) "
                "VALUES ('/m/a.mkv', 1, 1, 'a', 'C')"
            )
            file_id = int(old.execute("SELECT id FROM files").fetchone()[0])
            old.execute(
                "INSERT INTO retained (file_id, source_path, retained_path, size_before, size_after) "
                "VALUES (?, '/m/a.mkv', '/m/a.mkv.shrinkray-original', 1000, 800)",
                (file_id,),
            )
            old.commit()
        finally:
            old.close()
        with contextlib.closing(db.connect(path)) as migrated:
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            tables = {
                row["name"]
                for row in migrated.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            file_columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(files)").fetchall()
            }
            plan_columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(plans)").fetchall()
            }
            files = migrated.execute("SELECT path FROM files").fetchall()
            retained = migrated.execute(
                "SELECT source_path, retained_path FROM retained"
            ).fetchall()
            kept = migrated.execute("SELECT COUNT(*) FROM kept_originals").fetchone()[0]
        self.assertEqual(version["version"], db.SCHEMA_VERSION)
        self.assertEqual(db.SCHEMA_VERSION, 32)
        self.assertIn("from_swap", file_columns)
        self.assertIn("measurement_version", plan_columns)
        self.assertIn("kept_originals", tables)
        self.assertEqual([row["path"] for row in files], ["/m/a.mkv"])
        self.assertEqual(
            [(row["source_path"], row["retained_path"]) for row in retained],
            [("/m/a.mkv", "/m/a.mkv.shrinkray-original")],
        )
        self.assertEqual(kept, 0)

    def test_language_filter_key_never_produces_the_default_sentinel(self) -> None:
        """Security 4: keys are prefixed `lang:` so the column default '*'
        (migration 29) is not producible by any configured value."""
        self.assertEqual(db._language_filter_key(None), "")
        self.assertEqual(db._language_filter_key([]), "")
        self.assertEqual(db._language_filter_key(["  "]), "")
        self.assertEqual(db._language_filter_key(["DEU", "eng"]), "lang:deu,eng")
        self.assertEqual(db._language_filter_key(["*"]), "lang:*")
        self.assertNotEqual(db._language_filter_key(["*"]), "*")

    def test_migration_v23_to_v24_keeps_the_recorded_skips(self):
        """Issue #780: a skip from before the upgrade names no encode."""
        path = Path(self.tmp.name) / "test.db"
        self.connection.execute(
            "INSERT INTO files (path, mtime, size, name, category) VALUES ('/m/a.mkv', 1, 1, 'a', 'C')"
        )
        db.add_skip(self.connection, 1, db.OUTPUT_NOT_SMALLER, 30, 96.5)
        self.connection.execute("ALTER TABLE encodes DROP COLUMN encode_fingerprint")
        self.connection.execute("UPDATE schema_version SET version = 23")
        self.connection.commit()
        with contextlib.closing(db.connect(path)) as migrated:
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            row = db.get_latest_encode(migrated, 1)
        self.assertEqual(version["version"], db.SCHEMA_VERSION)
        self.assertEqual(
            (row["outcome_reason"], row["chosen_crf"], row["encode_fingerprint"]),
            (db.OUTPUT_NOT_SMALLER, 30, None),
        )

    def test_migration_v2_to_v3_absolute_paths(self):
        # v2 database with a relative path => migrated to absolute (or dropped)
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v2.db"
            # create a real file so the relative path can resolve to it
            existing = Path(tmp) / "movie.mkv"
            existing.write_bytes(b"x")
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                connection = sqlite3.connect(db_path)
                connection.executescript(
                    """
                    CREATE TABLE schema_version (version INTEGER NOT NULL);
                    INSERT INTO schema_version (version) VALUES (2);
                    CREATE TABLE files (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        path TEXT NOT NULL UNIQUE,
                        mtime REAL NOT NULL,
                        size INTEGER NOT NULL,
                        name TEXT NOT NULL,
                        category TEXT NOT NULL
                    );
                    CREATE TABLE encodes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                        preset TEXT NOT NULL,
                        encoder TEXT NOT NULL,
                        input_size INTEGER NOT NULL,
                        output_size INTEGER NOT NULL,
                        saved_percent REAL NOT NULL
                    );
                    INSERT INTO files (path, mtime, size, name, category) VALUES
                        ('movie.mkv', 1.0, 1, 'movie', 'Cat'),
                        ('deleted.mkv', 1.0, 1, 'gone', 'Cat');
                    """
                )
                connection.commit()
                connection.close()

                migrated = db.connect(db_path)
                version = migrated.execute("SELECT version FROM schema_version").fetchone()
                self.assertEqual(version["version"], db.SCHEMA_VERSION)
                paths = {r["path"] for r in migrated.execute("SELECT path FROM files")}
                # existing file => absolute; deleted file => dropped
                self.assertEqual(len(paths), 1)
                self.assertIn(str(existing), paths)
                migrated.close()
            finally:
                os.chdir(cwd)

    def test_migration_v5_to_v6_missing_columns(self):
        # v5 database: files without the soft-missing columns => added with
        # defaults, existing rows are considered present (not missing)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v5.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (5);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                CREATE TABLE encodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                    preset TEXT NOT NULL,
                    encoder TEXT NOT NULL,
                    input_size INTEGER NOT NULL,
                    output_size INTEGER NOT NULL,
                    saved_percent REAL NOT NULL
                );
                INSERT INTO files (path, mtime, size, name, category) VALUES
                    ('D:/Movies/a.mkv', 1.0, 1, 'movie', 'Cat');
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(files)").fetchall()
            }
            self.assertIn("missing_scans", columns)
            self.assertIn("missing_since", columns)
            row = migrated.execute("SELECT * FROM files").fetchone()
            self.assertEqual(row["missing_scans"], 0)
            self.assertIsNone(row["missing_since"])
            migrated.close()

    def test_migration_v7_generation_columns(self):
        # v6 database: encodes without the drift columns => added with
        # defaults, generation starts at 1

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v6.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (6);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                CREATE TABLE encodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                    preset TEXT NOT NULL,
                    encoder TEXT NOT NULL,
                    input_size INTEGER NOT NULL,
                    output_size INTEGER NOT NULL,
                    saved_percent REAL NOT NULL
                );
                INSERT INTO files (path, mtime, size, name, category) VALUES
                    ('D:/Movies/a.mkv', 1.0, 1, 'movie', 'Cat');
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(encodes)").fetchall()
            }
            self.assertIn("input_bitrate", columns)
            self.assertIn("output_bitrate", columns)
            self.assertIn("source_file", columns)
            self.assertIn("generation", columns)
            migrated.close()

    def test_migration_v16_adds_the_crops_table(self):
        """A v15 database gains the timeline crop cache (issue #181).

        The crops table is new storage, so the migration only creates it: no
        rewrite of existing rows, no data loss. After the migration the table
        accepts the detector's summary and a v15-built database still passes
        its integrity check.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v15.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (15);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                INSERT INTO files (path, mtime, size, name, category) VALUES
                    ('D:/Movies/a.mkv', 1.0, 1, 'movie', 'Cat');
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            columns = {row["name"] for row in migrated.execute("PRAGMA table_info(crops)")}
            self.assertIn("bars", columns)
            self.assertIn("input_mtime", columns)
            self.assertIn("input_size", columns)
            self.assertIn("ratios", columns)
            self.assertEqual(migrated.execute("SELECT COUNT(*) FROM crops").fetchone()[0], 0)
            migrated.close()

    def test_migration_v18_adds_encoded_size(self):
        """A v17 database gains the probe cache's encoded_size column (issue
        #314).

        The column is new storage beside the score: legacy rows keep NULL,
        which the readers treat as a MISS for size purposes, never as zero.
        After the migration a v17-built database answers get_probe_entry with
        (score, None) and its integrity check passes.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v17.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (17);
                CREATE TABLE probe_cache (
                    key TEXT PRIMARY KEY,
                    value REAL NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO probe_cache (key, value) VALUES ('abc', 95.5);
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            columns = {row["name"] for row in migrated.execute("PRAGMA table_info(probe_cache)")}
            self.assertIn("encoded_size", columns)
            # the legacy row survives and reads as (score, None): a size miss
            self.assertEqual(db.get_probe_entry(migrated, "abc"), (95.5, None))
            self.assertIsNone(db.get_probe_entry(migrated, "nope"))
            migrated.close()

    def test_migration_v15_drops_plans_probed_without_bars(self):
        """A pre-v15 plan is discarded, never reused (issue #128).

        Bar removal became part of every re-encode, so a plan stored while the
        flag existed was probed WITHOUT a crop when the flag was off. Reusing it
        would encode the film with its bars kept - the exact thing the rule
        forbids. Dropping the rows makes the next run re-probe, which is correct;
        keeping them would be silently wrong on a real library.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v14.db"
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE schema_version (version INTEGER NOT NULL);
                INSERT INTO schema_version (version) VALUES (14);
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL UNIQUE,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL
                );
                CREATE TABLE encodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                    preset TEXT NOT NULL,
                    encoder TEXT NOT NULL,
                    input_size INTEGER NOT NULL,
                    output_size INTEGER NOT NULL,
                    saved_percent REAL NOT NULL,
                    output_file TEXT,
                    source_file TEXT
                );
                CREATE TABLE plans (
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
                    crop_sample_count INTEGER NOT NULL DEFAULT 3,
                    vmaf_statistic TEXT NOT NULL DEFAULT 'mean',
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                INSERT INTO files (path, mtime, size, name, category) VALUES
                    ('D:/Movies/a.mkv', 1.0, 1, 'movie', 'Cat');
                INSERT INTO plans (
                    file_id, chosen_crf, achieved_vmaf, input_mtime, input_size,
                    encoder, encoder_preset, target_vmaf, crf_low, crf_high,
                    sample_count, sample_seconds, remove_bars
                ) VALUES (1, 21, 95.4, 1.0, 1, 'svt_av1', '5', 95.0, 14, 32, 3, 10.0, 0);
                """
            )
            connection.commit()
            connection.close()

            migrated = db.connect(db_path)
            version = migrated.execute("SELECT version FROM schema_version").fetchone()
            self.assertEqual(version["version"], db.SCHEMA_VERSION)
            # the stale plan is gone, so nothing can be reused uncropped
            self.assertEqual(migrated.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 0)
            columns = {row["name"] for row in migrated.execute("PRAGMA table_info(plans)")}
            self.assertNotIn("remove_bars", columns)
            migrated.close()

    def test_derive_generation_chain(self):
        """Encoding an encode chains generation N+1 via source_file."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            original = root / "movie.mkv"
            original.write_bytes(b"x" * 1000)
            reencode = root / "movie_reencoded.mkv"
            # the artifact the row describes: the identity rule asks for the
            # file's actual size (issue #647)
            reencode.write_bytes(b"x" * 500)

            file_id = db.upsert_file(self.connection, self._record(str(original)))
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                500,
                50.0,
                source_file=str(original),
                output_file=str(reencode),
                generation=1,
            )
            # the re-encode input is the output of generation 1
            self.assertEqual(service.derive_generation(self.connection, reencode), 2)
            # an unrelated file (which exists, with no ancestry) stays 1
            other = root / "other.mkv"
            other.write_bytes(b"x")
            self.assertEqual(service.derive_generation(self.connection, other), 1)

    def test_a_discarded_attempt_is_never_ancestry_or_finished(self):
        """The outcome filter (issue #647, round 4): a discarded attempt can
        carry a path claim (`set_encode_output` sets the path without
        touching the outcome - the contract the decline path pins). The row
        is history: it is neither ancestry for the generation derivation nor
        a finished encode for the resume rule."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "a.mkv"
            movie.write_bytes(b"x" * 400)
            file_id = db.upsert_file(self.connection, self._record(str(movie)))
            encode_id = db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                400,
                60.0,
                output_file=str(movie),
            )
            # the decline discards the outcome; the path claim remains (the
            # contract set_encode_output pins: setting a path never
            # resurrects a discarded row)
            connection = self.connection
            connection.execute(
                "UPDATE encodes SET outcome = 'discarded' WHERE id = ?",
                (encode_id,),
            )
            db.set_encode_output(self.connection, encode_id, str(movie))
            self.connection.commit()
            row = self.connection.execute(
                "SELECT outcome, output_file, output_size FROM encodes WHERE id = ?",
                (encode_id,),
            ).fetchone()
            self.assertEqual(row["outcome"], "discarded")
            # the path claim matches the file's size - and still is not ancestry
            self.assertIsNone(db.latest_ancestry(self.connection, str(movie), 400))
            self.assertEqual(service.derive_generation(self.connection, movie), 1)
            # and the resume rule does not call the file finished
            self.assertFalse(db.has_output_for_latest_encode(self.connection, file_id, movie))

    def test_a_vanished_source_does_not_crash_the_recording(self):
        """The designed "source changed during the encode" outcome (issue
        #647, round 5): the row is recorded BEFORE the swap, so the ancestry
        input is the size the encode read - not a fresh stat. A source that
        vanished during a multi-hour encode reaches the swap's own decline
        (the original is untouched) instead of crashing the job."""

        from shrinkray import service
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 1000)
            db.upsert_file(self.connection, self._record(str(movie)))
            result = service.record_quality_results(
                self.connection,
                movie,
                QualityResult(
                    input=movie,
                    output=root / ".shrinkray-x/movie.mkv",
                    success=True,
                    target_vmaf=96.0,
                    chosen_crf=21,
                    achieved_vmaf=95.5,
                    input_size=1000,
                    output_size=400,
                ),
                config_helper.Conf(),
                final_output=movie,
            )
            self.assertTrue(result.encoded)
            # the swap: the artifact took the source's path
            movie.write_bytes(b"x" * 400)
            # the SECOND encode reads the file (400) - and the source
            # vanishes during it; the result carries the size as read.
            # THE SOURCE IS GONE: recording must not stat it.
            movie.unlink()
            second = service.record_quality_results(
                self.connection,
                movie,
                QualityResult(
                    input=movie,
                    output=root / ".shrinkray-y/movie.mkv",
                    success=True,
                    target_vmaf=96.0,
                    chosen_crf=20,
                    achieved_vmaf=95.8,
                    input_size=400,
                    output_size=300,
                ),
                config_helper.Conf(),
                final_output=movie,
            )
            self.assertTrue(second.encoded)
            row = self.connection.execute(
                "SELECT generation FROM encodes ORDER BY id DESC LIMIT 1"
            ).fetchone()
            # the file (as the encode read it) WAS the first row's output
            self.assertEqual(row["generation"], 2)
            # the size=None stat path: a vanished file has no ancestry and
            # never raises
            self.assertEqual(service.derive_generation(self.connection, movie), 1)

    def test_derive_generation_restored_original_is_generation_1(self):
        """The identity rule on the write side (issue #647, round 3): a path
        claim counts as ancestry only when the row's recorded output is the
        file the path now carries. A restored original (its size no longer
        matches any row's output) is generation 1 again - its re-encode
        starts a fresh chain instead of writing a false generation-2 link."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 1000)  # the restored original's size

            file_id = db.upsert_file(self.connection, self._record(str(movie)))
            # two in-place encodes claim the movie's path (1000->500->400)
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                500,
                50.0,
                output_file=str(movie),
                generation=1,
            )
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>90",
                "svt_av1",
                500,
                400,
                20.0,
                output_file=str(movie),
                generation=2,
            )
            # the encoded state: the file IS the latest row's output
            movie.write_bytes(b"x" * 400)
            self.assertEqual(service.derive_generation(self.connection, movie), 3)
            # the restore: no row's output matches the file any more
            movie.write_bytes(b"x" * 1000)
            self.assertEqual(service.derive_generation(self.connection, movie), 1)

    def test_add_encode_with_drift_fields(self):
        file_id = db.upsert_file(self.connection, self._record("a.mkv"))
        encode_id = db.add_encode(
            self.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            1000,
            300,
            70.0,
            input_bitrate=18.4,
            output_bitrate=14.9,
            source_file="D:/Movies/a.mkv",
            output_file="D:/Out/a.mkv",
            generation=1,
        )
        row = self.connection.execute("SELECT * FROM encodes WHERE id = ?", (encode_id,)).fetchone()
        self.assertEqual(row["input_bitrate"], 18.4)
        self.assertEqual(row["output_bitrate"], 14.9)
        self.assertEqual(row["source_file"], "D:/Movies/a.mkv")
        self.assertEqual(row["output_file"], "D:/Out/a.mkv")
        self.assertEqual(row["generation"], 1)

    def test_add_encode_with_quality_fields(self):
        file_id = db.upsert_file(self.connection, self._record("a.mkv"))
        encode_id = db.add_encode(
            self.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            1000,
            300,
            70.0,
            chosen_crf=22,
            achieved_vmaf=95.4,
        )
        row = self.connection.execute("SELECT * FROM encodes WHERE id = ?", (encode_id,)).fetchone()
        self.assertEqual(row["chosen_crf"], 22)
        self.assertAlmostEqual(row["achieved_vmaf"], 95.4)

    def test_library_api_exposes_benchmark_metrics(self):
        """The /api/library payload carries the schema-v5 encode metrics."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        file_id = db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=Path("D:/x/metrics.mkv"),
                mtime=100.0,
                size=1000,
                name="metrics",
                category="Cat",
            ),
        )
        db.add_encode(
            self.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            1000,
            300,
            70.0,
            chosen_crf=22,
            achieved_vmaf=95.4,
            encoder_preset="6",
            encode_seconds=1234.5,
            probe_count=3,
            probe_seconds=30.0,
            hdr=False,
            tool_versions="hb=1.9 libvmaf=2.3.1",
        )
        self.connection.commit()

        # AppState opens its own connection to the same database file the
        # test connection wrote to (committed rows are visible through WAL)
        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            client = TestClient(fast_app)
            response = client.get("/api/library")
            self.assertEqual(response.status_code, 200)
            movie = next(m for m in response.json() if m["name"] == "metrics")
            encode = movie["encode"]
            self.assertEqual(encode["encoder_preset"], "6")
            self.assertAlmostEqual(encode["encode_seconds"], 1234.5)
            self.assertEqual(encode["probe_count"], 3)
            self.assertAlmostEqual(encode["probe_seconds"], 30.0)
            self.assertEqual(encode["tool_versions"], "hb=1.9 libvmaf=2.3.1")
            # the dashboard compares it with the end of the last plan (issue
            # #799); it reads the snapshot's rows
            (stored,) = self.connection.execute("SELECT encoded_at FROM encodes").fetchone()
            (row,) = client.get("/api/snapshot").json()["library"]
            self.assertEqual((encode["encoded_at"], row["encode"]["encoded_at"]), (stored, stored))
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_library_etag_304(self):
        """An unchanged library answers If-None-Match with 304 (the poll
        becomes nearly free)."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            client = TestClient(fast_app)
            first = client.get("/api/library")
            self.assertEqual(first.status_code, 200)
            etag = first.headers["ETag"]
            # unchanged: 304 without a body
            cached = client.get("/api/library", headers={"If-None-Match": etag})
            self.assertEqual(cached.status_code, 304)
            self.assertEqual(cached.content, b"")
            # a changed library (new encode row) invalidates the fingerprint
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path("D:/x/new.mkv"), mtime=99.0, size=5, name="new", category="Cat"
                ),
            )
            db.add_encode(self.connection, file_id, "VMAF>95", "svt_av1", 5, 3, 40.0)
            self.connection.commit()
            fresh = client.get("/api/library", headers={"If-None-Match": etag})
            self.assertEqual(fresh.status_code, 200)
            self.assertNotEqual(fresh.headers["ETag"], etag)
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_the_library_entry_carries_the_stored_plan(self):
        """Issue #634: the library's entry carries the latest stored plan
        (the snapshot's library rows carry it too; the Films list and film
        page read its skipped reason and staleness); stale = the file's mtime
        moved since the plan was probed; a title with no plan reads null."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            client = TestClient(fast_app)
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path("D:/x/planned.mkv"),
                    mtime=100.0,
                    size=16,
                    name="planned",
                    category="Cat",
                ),
            )
            self.connection.commit()
            body = client.get("/api/library").json()
            entry = next(e for e in body if e["path"] == "D:/x/planned.mkv")
            self.assertIsNone(entry["plan"], "a title without a plan read one")
            db.save_plan(
                self.connection,
                file_id=file_id,
                chosen_crf=22,
                achieved_vmaf=96.1,
                crop=None,
                probes=[],
                skipped_reason=None,
                estimated_size=6,
                input_mtime=100.0,
                input_size=16,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=32,
                sample_count=7,
                sample_seconds=5.0,
            )
            self.connection.commit()
            body = client.get("/api/library").json()
            entry = next(e for e in body if e["path"] == "D:/x/planned.mkv")
            self.assertEqual(entry["plan"]["crf"], 22)
            self.assertEqual(entry["plan"]["estimated_size"], 6)
            self.assertIsNone(entry["plan"]["skipped_reason"])
            self.assertFalse(entry["plan"]["stale"])
            # the file's mtime moved since the plan was probed
            self.connection.execute("UPDATE files SET mtime = mtime + 10 WHERE id = ?", (file_id,))
            self.connection.commit()
            body = client.get("/api/library").json()
            entry = next(e for e in body if e["path"] == "D:/x/planned.mkv")
            self.assertTrue(entry["plan"]["stale"])
            # a sub-second mtime shift (2-second mtime granularity on
            # FAT/exFAT) stays fresh — the same 1.0 s tolerance /api/movie
            # applies to the live file (issue #752 round 1, finding 3)
            self.connection.execute("UPDATE files SET mtime = 100.5 WHERE id = ?", (file_id,))
            self.connection.commit()
            body = client.get("/api/library").json()
            entry = next(e for e in body if e["path"] == "D:/x/planned.mkv")
            self.assertFalse(entry["plan"]["stale"])
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_a_new_plan_busts_the_library_etag(self):
        """Issue #634: a stored plan is library state — a new plan must move
        the fingerprint, or the Status column goes stale behind a 304."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            client = TestClient(fast_app)
            first = client.get("/api/library")
            etag = first.headers["ETag"]
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path("D:/x/planned.mkv"),
                    mtime=100.0,
                    size=16,
                    name="planned",
                    category="Cat",
                ),
            )
            db.save_plan(
                self.connection,
                file_id=file_id,
                chosen_crf=22,
                achieved_vmaf=96.1,
                crop=None,
                probes=[],
                skipped_reason=None,
                estimated_size=6,
                input_mtime=100.0,
                input_size=16,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=32,
                sample_count=7,
                sample_seconds=5.0,
            )
            self.connection.commit()
            fresh = client.get("/api/library", headers={"If-None-Match": etag})
            self.assertEqual(fresh.status_code, 200, "a new plan did not bust the etag")
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_retagging_or_deleting_a_plan_busts_the_library_etag(self):
        """Issue #1047: a skip reason retagged in place and a deleted plan row
        are library state too — both must move the library fingerprint."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        def save(file_id: int, reason: str | None) -> int:
            return db.save_plan(
                self.connection,
                file_id=file_id,
                chosen_crf=None,
                achieved_vmaf=None,
                crop=None,
                probes=[],
                skipped_reason=reason,
                estimated_size=None,
                input_mtime=100.0,
                input_size=16,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=32,
                sample_count=7,
                sample_seconds=5.0,
            )

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            client = TestClient(fast_app)
            first_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path("D:/x/first.mkv"),
                    mtime=100.0,
                    size=16,
                    name="first",
                    category="Cat",
                ),
            )
            second_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path("D:/x/second.mkv"),
                    mtime=100.0,
                    size=16,
                    name="second",
                    category="Cat",
                ),
            )
            first_plan = save(first_id, "kept-original check failed")
            save(second_id, None)
            self.connection.commit()
            etag = client.get("/api/library").headers["ETag"]
            snap = client.get("/api/snapshot").json()["library_etag"]
            self.assertTrue(db.retag_plan_skip(self.connection, first_plan, "too short"))
            self.connection.commit()
            retagged = client.get("/api/library", headers={"If-None-Match": etag})
            self.assertEqual(retagged.status_code, 200, "an in-place retag did not bust the etag")
            self.assertNotEqual(retagged.headers["ETag"], etag)
            retagged_snap = client.get("/api/snapshot", headers={"If-None-Match": snap}).json()
            self.assertNotEqual(retagged_snap["library_etag"], snap)
            self.assertIsNotNone(retagged_snap["library"])
            snap = retagged_snap["library_etag"]
            etag = retagged.headers["ETag"]
            db.delete_plan(self.connection, first_plan)
            self.connection.commit()
            deleted = client.get("/api/library", headers={"If-None-Match": etag})
            self.assertEqual(deleted.status_code, 200, "a deleted plan did not bust the etag")
            self.assertNotEqual(deleted.headers["ETag"], etag)
            deleted_snap = client.get("/api/snapshot", headers={"If-None-Match": snap}).json()
            self.assertNotEqual(deleted_snap["library_etag"], snap)
            self.assertIsNotNone(deleted_snap["library"])
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_movie_detail_av1_stored_skip_keeps_its_own_reason(self):
        """A stored SKIP verdict for an AV1 file keeps its own reason on the
        movie-detail route (issue #650, round 4): an AV1 file can have been
        skipped by an earlier gate (HDR, duration, resolution, size) before
        the codec rule existed, and the route must not overwrite the recorded
        verdict with the codec rule's reason. Only a stored PREDICTION reads
        the codec rule's reason."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            movie_path = str(Path(media_tmp) / "av1-hdr-movie.mkv")
            Path(movie_path).write_bytes(b"x" * 1000)
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path(movie_path),
                    mtime=100.0,
                    size=1000,
                    name="av1-hdr-movie",
                    category="Cat",
                    codec="av1",
                ),
            )
            db.save_plan(
                self.connection,
                file_id,
                chosen_crf=None,
                achieved_vmaf=None,
                crop=None,
                probes=[],
                skipped_reason="hdr not supported",
                estimated_size=None,
                input_mtime=100.0,
                input_size=1000,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=70,
                sample_count=25,
                sample_seconds=4.0,
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                response = client.get("/api/movie", params={"path": movie_path})
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["plan"]["skipped_reason"], "hdr not supported")
                self.assertIsNone(body["plan"]["estimated_size"])
                # a stored skip row falls through to the existing branch, so
                # its staleness and stored settings come back too
                self.assertTrue(body["plan"]["stale"])
                self.assertEqual(body["plan"]["encoder"], "svt_av1")
                self.assertEqual(body["plan"]["target_vmaf"], 96.0)
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_library_hides_an_encode_whose_file_no_longer_matches(self):
        """The identity rule on the library surface (issue #647): an encode
        record is history, not the current state. When the file's size no
        longer matches the recorded output (a restored original), the
        library entry carries no encode block; when the sizes match again,
        the record is presented."""

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            movie_path = str(Path(media_tmp) / "restored.mkv")
            Path(movie_path).write_bytes(b"x" * 1000)
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path(movie_path),
                    mtime=100.0,
                    size=1000,
                    name="restored",
                    category="Cat",
                ),
            )
            # an in-place encode: the row's output_file is the file's own
            # path - that is the claim the identity rule checks
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                500,
                50.0,
                output_file=movie_path,
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                # the scan's record says 1000 bytes; the row claims 500: the
                # record is not the file on disk
                self.connection.execute("UPDATE files SET size = 1000 WHERE id = ?", (file_id,))
                self.connection.commit()
                body = client.get("/api/library").json()
                entry = next(e for e in body if e["name"] == "restored")
                self.assertIsNone(entry["encode"])
                # the encoded state's size back in the record: presented again
                self.connection.execute("UPDATE files SET size = 500 WHERE id = ?", (file_id,))
                self.connection.commit()
                body = client.get("/api/library").json()
                entry = next(e for e in body if e["name"] == "restored")
                self.assertIsNotNone(entry["encode"])
                self.assertEqual(entry["encode"]["saved_percent"], 50.0)
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_the_latest_row_is_the_one_the_identity_rule_judges(self):
        """The visibility rule applies to the LATEST encode row, not to the
        latest row that happens to pass a filter (issue #647, round 2): a
        library with an earlier out-of-place encode (E1, its artifact at its
        own output path) and a later in-place encode (E2) whose file was
        restored must show NO current encode - the latest row is what
        changed, and an older row is not the file's current state."""

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            movie_path = str(Path(media_tmp) / "chained.mkv")
            Path(movie_path).write_bytes(b"x" * 1000)
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path(movie_path), mtime=100.0, size=1000, name="chained", category="Cat"
                ),
            )
            # E1: an out-of-place encode (its artifact at its own path)
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                400,
                60.0,
                output_file=str(Path(media_tmp) / "elsewhere.mkv"),
            )
            # E2: a later in-place encode (its output took the file's path)
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>90",
                "svt_av1",
                1000,
                500,
                50.0,
                output_file=movie_path,
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                # the encoded state: E2 is the current encode
                self.connection.execute("UPDATE files SET size = 500 WHERE id = ?", (file_id,))
                self.connection.commit()
                body = client.get("/api/library").json()
                entry = next(e for e in body if e["name"] == "chained")
                self.assertEqual(entry["encode"]["saved_percent"], 50.0)
                # the restore: E2's identity fails - and E1 must NOT fall
                # back in as the current encode
                self.connection.execute("UPDATE files SET size = 1000 WHERE id = ?", (file_id,))
                self.connection.commit()
                body = client.get("/api/library").json()
                entry = next(e for e in body if e["name"] == "chained")
                self.assertIsNone(entry["encode"])
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_a_restore_busts_the_library_etag(self):
        """The identity signal is part of the ETag fingerprints (issue #647):
        a restore rewrites a file's size WITHOUT touching any encode row, and
        the restored original's mtime is typically not the library maximum -
        so the max-mtime term alone would serve a 304 / library:null and the
        dashboard would keep the stale ENCODED entry (the #625 stale-cache
        class). The fingerprint carries the exact SET of mismatching in-place
        row ids."""

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            # file A carries the library's max mtime and never changes
            a_path = str(Path(media_tmp) / "a.mkv")
            Path(a_path).write_bytes(b"x" * 100)
            # file B is encoded in place, then restored by hand
            b_path = str(Path(media_tmp) / "b.mkv")
            Path(b_path).write_bytes(b"x" * 1000)
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=Path(a_path), mtime=900.0, size=100, name="a", category="Cat"),
            )
            b_id = db.upsert_file(
                self.connection,
                db.MovieRecord(path=Path(b_path), mtime=100.0, size=500, name="b", category="Cat"),
            )
            db.add_encode(
                self.connection,
                b_id,
                "VMAF>95",
                "svt_av1",
                1000,
                500,
                50.0,
                output_file=b_path,
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                first = client.get("/api/library")
                etag = first.headers["ETag"]
                cached = client.get("/api/library", headers={"If-None-Match": etag})
                self.assertEqual(cached.status_code, 304)
                # the restore: the file is back to the ORIGINAL size, its
                # mtime stays BELOW file A's maximum
                self.connection.execute(
                    "UPDATE files SET size = 1000, mtime = 150.0 WHERE id = ?",
                    (b_id,),
                )
                self.connection.commit()
                second = client.get("/api/library", headers={"If-None-Match": etag})
                self.assertEqual(second.status_code, 200)
                entry = next(e for e in second.json() if e["name"] == "b")
                self.assertIsNone(entry["encode"])
                # the SNAPSHOT's fingerprint carries the same term: the
                # restore must move it too, or the dashboard's poll keeps a
                # stale library behind an unchanged fingerprint
                # the snapshot's payload carries the library etag the UI's
                # poll compares (the same fingerprint term)
                fp_before = client.get("/api/snapshot").json()["library_etag"]
                self.connection.execute("UPDATE files SET size = 500 WHERE id = ?", (b_id,))
                self.connection.commit()
                fp_after = client.get("/api/snapshot").json()["library_etag"]
                self.assertNotEqual(fp_before, fp_after)
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_movie_route_generation_follows_the_identity_rule(self):
        """The detail page's GENERATION chip is a current-state surface
        (issue #647, round 3): a restored original's /api/movie says
        generation 0 - the stale in-place row's path claim is history, not
        ancestry."""

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            movie_path = str(Path(media_tmp) / "restored.mkv")
            Path(movie_path).write_bytes(b"x" * 1000)
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path(movie_path), mtime=100.0, size=1000, name="restored", category="Cat"
                ),
            )
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                500,
                50.0,
                output_file=movie_path,
                generation=1,
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                body = client.get("/api/movie", params={"path": movie_path}).json()
                self.assertEqual(body["file"]["generation"], 0)
                # the encoded state: the file IS the row's output - one encode
                self.connection.execute("UPDATE files SET size = 500 WHERE id = ?", (file_id,))
                self.connection.commit()
                Path(movie_path).write_bytes(b"x" * 500)
                body = client.get("/api/movie", params={"path": movie_path}).json()
                self.assertEqual(body["file"]["generation"], 1)
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_the_snapshot_hides_a_restored_original_too(self):
        """The snapshot carries the same rule as the library (issue #647):
        an applied in-place row whose size no longer matches is hidden, and
        an OUT-OF-PLACE latest row (an output-dir run's artifact at its own
        path) stays visible - the deployment the gauge must agree with."""

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            movie_path = str(Path(media_tmp) / "restored.mkv")
            Path(movie_path).write_bytes(b"x" * 1000)
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path(movie_path), mtime=100.0, size=1000, name="restored", category="Cat"
                ),
            )
            # the latest row: out-of-place (its artifact at its own path)
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                400,
                60.0,
                output_file=str(Path(media_tmp) / "elsewhere.mkv"),
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                body = client.get("/api/snapshot").json()
                entry = next(m for m in body["library"] if m["name"] == "restored")
                self.assertIsNotNone(entry["encode"])
                self.assertEqual(entry["encode"]["saved_percent"], 60.0)
                # an in-place latest row with a size mismatch: hidden
                db.add_encode(
                    self.connection,
                    file_id,
                    "VMAF>90",
                    "svt_av1",
                    1000,
                    500,
                    50.0,
                    output_file=movie_path,
                )
                self.connection.commit()
                body = client.get("/api/snapshot").json()
                entry = next(m for m in body["library"] if m["name"] == "restored")
                self.assertIsNone(entry["encode"])
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_a_chain_restore_busts_the_library_etag(self):
        """The ETag signal is the exact SET of mismatching row ids, not a
        count (issue #647, round 3): a chain restore can move the mismatch
        from one applied row to another and leave the count unchanged - the
        fingerprint must still change, or the dashboard keeps the stale
        entry behind a 304."""

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            a_path = str(Path(media_tmp) / "a.mkv")
            Path(a_path).write_bytes(b"x" * 100)
            b_path = str(Path(media_tmp) / "b.mkv")
            Path(b_path).write_bytes(b"x" * 1000)
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=Path(a_path), mtime=900.0, size=100, name="a", category="Cat"),
            )
            b_id = db.upsert_file(
                self.connection,
                db.MovieRecord(path=Path(b_path), mtime=100.0, size=400, name="b", category="Cat"),
            )
            # the chain: two in-place encodes (1000->500, then 500->400)
            db.add_encode(
                self.connection,
                b_id,
                "VMAF>95",
                "svt_av1",
                1000,
                500,
                50.0,
                output_file=b_path,
            )
            db.add_encode(
                self.connection,
                b_id,
                "VMAF>90",
                "svt_av1",
                500,
                400,
                20.0,
                output_file=b_path,
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                # the encoded state (size 400): the latest row matches, the
                # EARLIER row mismatches - the mismatch count is 1
                first = client.get("/api/library")
                etag = first.headers["ETag"]
                # the restore to the intermediate generation's size (500):
                # the latest row mismatches now, the earlier one matches -
                # the COUNT is still 1, but the SET of mismatching ids moved
                self.connection.execute(
                    "UPDATE files SET size = 500, mtime = 150.0 WHERE id = ?",
                    (b_id,),
                )
                self.connection.commit()
                second = client.get("/api/library", headers={"If-None-Match": etag})
                self.assertEqual(second.status_code, 200)
                entry = next(e for e in second.json() if e["name"] == "b")
                self.assertIsNone(entry["encode"])
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_movie_detail_av1_plan_is_never_served_as_a_prediction(self):
        """The output format is never a source (issue #650): the movie-detail
        route must not serve a stored plan row for an AV1 file as a
        prediction - the decision's skip reason and no saving, even when the
        row is fresh (the staleness check alone would still serve it)."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            movie_path = str(Path(media_tmp) / "av1-movie.mkv")
            Path(movie_path).write_bytes(b"x" * 1000)
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path(movie_path),
                    mtime=100.0,
                    size=1000,
                    name="av1-movie",
                    category="Cat",
                    codec="av1",
                ),
            )
            # a fresh, matching plan row: mtime/size match the file, so the
            # old staleness-only logic would serve it as a live prediction
            db.save_plan(
                self.connection,
                file_id,
                chosen_crf=38,
                achieved_vmaf=96.01,
                crop=None,
                probes=[],
                skipped_reason=None,
                estimated_size=500,
                input_mtime=Path(movie_path).stat().st_mtime,
                input_size=1000,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=70,
                sample_count=25,
                sample_seconds=4.0,
            )
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                response = client.get("/api/movie", params={"path": movie_path})
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["plan"]["skipped_reason"], "already AV1 (the output format)")
                self.assertIsNone(body["plan"]["estimated_size"])
                self.assertIsNone(body["plan"]["crf"])
                self.assertIsNone(body["plan"]["achieved_vmaf"])
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_recent_encodes_are_the_newest_five_by_recency(self):
        """Issue #631: `recent_encodes` is the last real encodes by
        `encoded_at`, not the last five titles alphabetically. A discarded
        attempt reclaimed nothing and is not a pace sample."""
        from shrinkray.server.app import _recent_encodes

        file_id = db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=Path(self.tmp.name) / "pace.mkv",
                mtime=100.0,
                size=1024**3,
                name="pace",
                category="Cat",
            ),
        )
        # the oldest encode is the slow one; the newest five are 60 s
        for day, seconds in enumerate([9999, 60, 60, 60, 60, 60, 60], start=1):
            encode_id = db.add_encode(
                self.connection,
                file_id,
                "VMAF>96",
                "svt_av1",
                1024**3,
                512 * 1024**2,
                50.0,
                encode_seconds=seconds,
            )
            self.connection.execute(
                "UPDATE encodes SET encoded_at = ? WHERE id = ?",
                (f"2026-11-{day:02d} 12:00:00", encode_id),
            )
        # a discarded attempt is not a real encode
        discarded = db.add_encode(
            self.connection,
            file_id,
            "VMAF>96",
            "svt_av1",
            1024**3,
            512 * 1024**2,
            50.0,
            encode_seconds=9999,
            outcome="discarded",
        )
        self.connection.execute(
            "UPDATE encodes SET encoded_at = '2026-11-08 12:00:00' WHERE id = ?",
            (discarded,),
        )
        self.connection.commit()
        recent = _recent_encodes(self.connection)
        self.assertEqual([row["encode_seconds"] for row in recent], [60, 60, 60, 60, 60])

    def test_probe_measured_at_is_readable(self):
        """The cache row keeps its original measurement time for provenance
        (maintainer 2026-11-14, issue #631); the two-tuple entry stays."""
        db.save_probe_score(self.connection, "measured-key", 95.5, 123)
        self.connection.commit()
        self.assertEqual(db.get_probe_entry(self.connection, "measured-key"), (95.5, 123))
        measured_at = db.get_probe_measured_at(self.connection, "measured-key")
        self.assertIsNotNone(measured_at)
        self.assertIsNone(db.get_probe_measured_at(self.connection, "missing-key"))

    def test_movie_detail_endpoint(self):
        """GET /api/movie returns the file facts plus the COMPLETE encode
        history (the library list carries only the latest encode), including
        the schema-v7 chain: a re-encoded file's page must show the parent
        row whose output produced it (the round-5 finding — the old query
        filtered on file_id alone and the parent row vanished)."""
        # real temp dir: the endpoint allowlist-checks the path, so the
        # movie file must live under an allowed root (a fictional D:/x
        # would be rejected before the database is ever consulted)

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            movie_path = str(Path(media_tmp) / "detail-movie.mkv")
            Path(movie_path).write_bytes(b"x" * 1000)  # staleness stats it
            file_id = db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=Path(movie_path),
                    mtime=100.0,
                    size=1000,
                    name="detail-movie",
                    category="Cat",
                ),
            )
            db.add_encode(self.connection, file_id, "VMAF>95", "svt_av1", 1000, 300, 70.0)
            db.add_encode(self.connection, file_id, "VMAF>90", "svt_av1", 1000, 250, 75.0)
            self.connection.commit()

            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                response = client.get("/api/movie", params={"path": movie_path})
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["file"]["name"], "detail-movie")
                self.assertEqual(body["file"]["generation"], 0)  # no ancestry
                self.assertEqual(len(body["history"]), 2)  # both encodes, oldest first
                # the timeline's Scanned entry reads the last scan (issue #635):
                # scanned_at rides the file payload — missing_since was already there
                self.assertIn("scanned_at", body["file"])
                self.assertIsNotNone(body["file"]["scanned_at"])
                self.assertIn("missing_since", body["file"])
                self.assertEqual(body["history"][0]["preset"], "VMAF>95")
                self.assertEqual(body["history"][1]["preset"], "VMAF>90")
                # schema v7 provenance fields ride along (None for plain rows)
                self.assertIn("input_bitrate", body["history"][0])
                self.assertIn("generation", body["history"][0])
                self.assertIn("source_file", body["history"][0])
                self.assertIn("id", body["history"][0])  # each-key, unique per row
                # unknown path inside the allowlist: 404
                missing = client.get(
                    "/api/movie", params={"path": str(Path(self.tmp.name) / "unknown.mkv")}
                )
                self.assertEqual(missing.status_code, 404)

                # ── chain: a gen-2 file must see its parent row ──
                output_path = str(Path(media_tmp) / "detail-movie_t01.mkv")
                db.add_encode(
                    self.connection,
                    file_id,
                    "VMAF>95",
                    "svt_av1",
                    300,
                    150,
                    50.0,
                    source_file=movie_path,
                    output_file=output_path,
                    generation=1,
                )
                child_id = db.upsert_file(
                    self.connection,
                    db.MovieRecord(
                        path=Path(output_path),
                        mtime=200.0,
                        size=150,
                        name="detail-movie_t01",
                        category="Cat",
                    ),
                )
                db.add_encode(
                    self.connection,
                    child_id,
                    "VMAF>95",
                    "svt_av1",
                    150,
                    80,
                    46.7,
                    source_file=output_path,
                    output_file=str(Path(media_tmp) / "detail-movie_t02.mkv"),
                    generation=2,
                )
                self.connection.commit()
                child = client.get("/api/movie", params={"path": output_path})
                self.assertEqual(child.status_code, 200)
                child_body = child.json()
                self.assertEqual(child_body["file"]["generation"], 1)
                # the parent's gen-1 row rides in via output_file linkage
                self.assertEqual(len(child_body["history"]), 2)
                self.assertEqual(child_body["history"][0]["file_path"], movie_path)
                self.assertEqual(child_body["history"][0]["generation"], 1)
                self.assertEqual(child_body["history"][1]["generation"], 2)

                # ── plan: the prediction display's data ──
                # no plan recorded => the key exists, is None
                self.assertIsNone(child_body["plan"])
                from shrinkray.engine.search import SampleProbe

                db.save_plan(
                    self.connection,
                    file_id,
                    chosen_crf=21,
                    achieved_vmaf=95.47,
                    crop=None,
                    probes=[
                        SampleProbe(
                            crf=30,
                            vmaf=94.8,
                            cached=True,
                            measured_at="2026-11-14 08:12:00",
                        ),
                        SampleProbe(crf=24, vmaf=96.6),
                        SampleProbe(crf=21, vmaf=95.47),
                    ],
                    skipped_reason=None,
                    estimated_size=450,
                    input_mtime=Path(movie_path).stat().st_mtime,
                    input_size=Path(movie_path).stat().st_size,
                    encoder="svt_av1",
                    encoder_preset="5",
                    target_vmaf=95.0,
                    crf_low=14,
                    crf_high=32,
                    sample_count=3,
                    sample_seconds=10.0,
                )
                self.connection.commit()
                planned = client.get("/api/movie", params={"path": movie_path})
                self.assertEqual(planned.status_code, 200)
                plan_body = planned.json()["plan"]
                self.assertEqual(plan_body["crf"], 21)
                self.assertEqual(plan_body["estimated_size"], 450)
                self.assertIsNone(plan_body["skipped_reason"])
                self.assertFalse(plan_body["stale"])
                self.assertEqual(plan_body["target_vmaf"], 95.0)
                # the persisted probe trail rides along (issue #631): one
                # object per probe, in the order the search measured them
                self.assertEqual(
                    plan_body["probes"],
                    [
                        {
                            "crf": 30,
                            "vmaf": 94.8,
                            "measured_at": "2026-11-14 08:12:00",
                            "cached": True,
                        },
                        {"crf": 24, "vmaf": 96.6, "measured_at": None, "cached": False},
                        {"crf": 21, "vmaf": 95.47, "measured_at": None, "cached": False},
                    ],
                )
                # a changed file flips the staleness flag (mtime+size guard);
                # the file only exists physically from this write on
                Path(movie_path).write_bytes(b"x" * (1000 + 8))
                stale = client.get("/api/movie", params={"path": movie_path})
                self.assertTrue(stale.json()["plan"]["stale"])
                # a skip verdict rides the same shape
                db.save_plan(
                    self.connection,
                    file_id,
                    chosen_crf=14,
                    achieved_vmaf=92.8,
                    crop=None,
                    probes=[],
                    skipped_reason="target unreachable",
                    estimated_size=None,
                    input_mtime=Path(movie_path).stat().st_mtime,
                    input_size=Path(movie_path).stat().st_size,
                    encoder="svt_av1",
                    encoder_preset="5",
                    target_vmaf=95.0,
                    crf_low=14,
                    crf_high=32,
                    sample_count=3,
                    sample_seconds=10.0,
                )
                self.connection.commit()
                skipped = client.get("/api/movie", params={"path": movie_path})
                skip_body = skipped.json()["plan"]
                self.assertEqual(skip_body["skipped_reason"], "target unreachable")
                self.assertIsNone(skip_body["estimated_size"])
            finally:
                app_module.state.shutdown()
                app_module.state = None
                app_module._allowed_roots = []

    def test_movie_detail_estimate_note(self):
        """The HDR estimate bias note (issue #98): /api/movie derives
        estimate_note for an HDR title with a live estimate, and omits it
        for SDR titles and skip verdicts — the estimate's provenance is
        visible wherever the estimate is shown."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.engine.encoders import HDR_ESTIMATE_NOTE
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as media_tmp:
            app_module.state = AppState(Path(self.tmp.name) / "test.db")
            app_module.allow_roots([Path(media_tmp), Path(self.tmp.name)])
            try:
                client = TestClient(fast_app)
                for hdr_flag, label in ((1, "hdr-title"), (0, "sdr-title")):
                    movie_path = str(Path(media_tmp) / f"{label}.mkv")
                    Path(movie_path).write_bytes(b"x" * 1000)
                    file_id = db.upsert_file(
                        self.connection,
                        db.MovieRecord(
                            path=Path(movie_path),
                            mtime=100.0,
                            size=1000,
                            name=label,
                            category="Cat",
                            hdr=hdr_flag,
                        ),
                    )
                    db.save_plan(
                        self.connection,
                        file_id,
                        chosen_crf=21,
                        achieved_vmaf=95.0,
                        crop=None,
                        probes=[],
                        skipped_reason=None,
                        estimated_size=450,
                        input_mtime=Path(movie_path).stat().st_mtime,
                        input_size=Path(movie_path).stat().st_size,
                        encoder="svt_av1",
                        encoder_preset="5",
                        target_vmaf=95.0,
                        crf_low=14,
                        crf_high=32,
                        sample_count=3,
                        sample_seconds=10.0,
                    )
                    self.connection.commit()
                    body = client.get("/api/movie", params={"path": movie_path}).json()
                    note = body["plan"]["estimate_note"]
                    if hdr_flag:
                        self.assertEqual(note, HDR_ESTIMATE_NOTE)
                        # the note carries the measured evidence, not a guess
                        self.assertIn("19.1%", note)
                        self.assertIn("78%", note)
                    else:
                        self.assertIsNone(note)
            finally:
                app_module.state.shutdown()
                app_module.state = None
                app_module._allowed_roots = []

    def test_explicit_config_wins_over_db_dir(self):
        """Issue #58's resolution order: an explicit --config file beats the
        db-directory default, and $SHRINKRAY_CONFIG beats the db dir too
        (the container mount point)."""
        import os

        from shrinkray.config import resolve_config_path

        explicit = Path(self.tmp.name) / "explicit.json"
        db_dir = Path(self.tmp.name) / "data"
        db_dir.mkdir()
        self.assertEqual(resolve_config_path(config_file=explicit, db_dir=db_dir), explicit)
        old = os.environ.get("SHRINKRAY_CONFIG")
        os.environ["SHRINKRAY_CONFIG"] = str(Path(self.tmp.name) / "env.json")
        try:
            self.assertEqual(
                resolve_config_path(db_dir=db_dir),
                Path(self.tmp.name) / "env.json",
            )
        finally:
            if old is None:
                os.environ.pop("SHRINKRAY_CONFIG", None)
            else:
                os.environ["SHRINKRAY_CONFIG"] = old
        # and with nothing set, the db dir is the operator's chosen location
        self.assertEqual(resolve_config_path(db_dir=db_dir), db_dir / "config.json")

    def test_no_package_relative_config_lookup(self):
        """Issue #58: config resolution must not depend on the package's
        install location (in a wheel, the dir above site-packages is not a
        user-writable location)."""
        source = (
            Path(__file__).resolve().parents[1] / "src" / "shrinkray" / "config.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("__file__", source)

    def test_snapshot_endpoint(self):
        """One request returns status + jobs + library (ETag-aware), and an
        unchanged library comes back as null while the rest stays fresh."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        file_id = db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=Path("D:/x/snap.mkv"), mtime=100.0, size=1000, name="snap", category="Cat"
            ),
        )
        db.add_encode(
            self.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            1000,
            300,
            70.0,
            chosen_crf=22,
            achieved_vmaf=95.4,
        )
        self.connection.commit()

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            client = TestClient(fast_app)
            first = client.get("/api/snapshot")
            self.assertEqual(first.status_code, 200)
            body = first.json()
            # status shape (same contract as /api/status)
            self.assertIn("watcher", body["status"])
            self.assertIn("run", body["status"])
            self.assertIn("database", body["status"])
            # self-monitoring: the app reports its own memory
            self.assertIn("rss_mib", body["status"])
            # issue #323: the snapshot IS the UI's one state channel
            # (data.svelte.ts reads snap.status alone), so its status must
            # carry EVERY key /api/status does - the config-error block
            # (#247) and the state sentence's pause and space reasons
            # (#250, #921) were unreachable when these were missing
            status_only = client.get("/api/status").json()
            for key in status_only:
                self.assertIn(key, body["status"], f"snapshot.status lost /api/status key {key!r}")
            # the recent-encodes list rides both status surfaces
            # (issue #631): the library list is category/name-ordered
            self.assertIn("recent_encodes", status_only)
            self.assertEqual(status_only["recent_encodes"], body["status"]["recent_encodes"])
            # value parity for the three DERIVED fields (review finding 2,
            # PR #347): both handlers compute them from the same inputs, so
            # equality holds here and pins the handlers against drift.
            # rss_mib is excluded on purpose: it is a live measurement taken
            # milliseconds apart and will legitimately differ.
            for key in ("config_error", "paused", "reveal_available"):
                self.assertEqual(
                    status_only[key],
                    body["status"][key],
                    f"snapshot.status[{key!r}] disagrees with /api/status",
                )
            # the library is fully present on the first call
            self.assertIsInstance(body["library"], list)
            movie = next(m for m in body["library"] if m["name"] == "snap")
            # the encode sub-object carries the schema-v7 drift fields (NULL
            # for legacy rows, present as keys either way - non-breaking for
            # existing UI code that ignores them)
            self.assertIn("generation", movie["encode"])
            self.assertIn("input_bitrate", movie["encode"])
            self.assertIn("output_bitrate", movie["encode"])
            self.assertEqual(movie["encode"]["crf"], 22)
            # job history included
            self.assertIsInstance(body["jobs"], list)

            # second call with both ETags: library AND jobs null, status fresh
            second = client.get(
                "/api/snapshot",
                headers={"If-None-Match": f"{body['library_etag']}, {body['jobs_etag']}"},
            )
            self.assertEqual(second.status_code, 200)
            body2 = second.json()
            self.assertIsNone(body2["library"])
            self.assertIsNone(body2["jobs"])
            self.assertEqual(body2["library_etag"], body["library_etag"])
            self.assertEqual(body2["jobs_etag"], body["jobs_etag"])
            self.assertIn("status", body2)
            # only the status rides every tick
            self.assertIn("watcher", body2["status"])

            # a state transition invalidates the jobs tag (a FINISHED job
            # row never mutates — (id, state) is the change signal).
            # Enqueue through the app's own queue object: direct SQL would
            # bypass its invariants.
            from shrinkray.server.jobs import Job, JobKind

            app_module.state.queue.enqueue(Job(kind=JobKind.SCAN, payload={"paths": ["D:/x"]}))
            fourth = client.get(
                "/api/snapshot",
                headers={"If-None-Match": f"{body['library_etag']}, {body['jobs_etag']}"},
            )
            body4 = fourth.json()
            self.assertIsNone(body4["library"])
            self.assertIsInstance(body4["jobs"], list)
            self.assertNotEqual(body4["jobs_etag"], body["jobs_etag"])

            # a RUNNING job's progress must NOT touch the tag anymore:
            # progress is flow on /api/events (SSE), never persisted — the
            # row keeps result = NULL and (id, state) stays a sound signal.
            # Regression for the DB-as-bus era, when every progress write
            # re-sent the whole jobs array mid-encode. (The queued->running
            # transition itself DOES invalidate — a real state change.)
            job = app_module.state.queue.take_next()
            self.assertIsNotNone(job)
            sixth = client.get(
                "/api/snapshot",
                headers={"If-None-Match": f"{body4['library_etag']}, {body4['jobs_etag']}"},
            )
            body6 = sixth.json()
            self.assertIsInstance(body6["jobs"], list)  # transition counted

            # now the pure-progress case: same (id, state), result written
            app_module.state.queue.report_progress(job, {"stage": "scan", "percent": 42})
            fifth = client.get(
                "/api/snapshot",
                headers={"If-None-Match": f"{body6['library_etag']}, {body6['jobs_etag']}"},
            )
            body5 = fifth.json()
            self.assertIsNone(body5["library"])
            self.assertIsNone(body5["jobs"])  # unchanged: progress did not count
            self.assertEqual(body5["jobs_etag"], body6["jobs_etag"])
            # the running row itself carries no live state on the wire
            (row,) = (j for j in body6["jobs"] if j["state"] == "running")
            self.assertIsNone(row["result"])
            # ...but the progress IS live on the bus (seed for SSE subs)
            self.assertEqual(
                app_module.state.bus.latest().get(job.id), {"stage": "scan", "percent": 42}
            )

            # a change re-validates the library in the next snapshot
            db.add_encode(self.connection, file_id, "Fast 1080p30", "svt_av1", 1, 1, 0.0)
            self.connection.commit()
            third = client.get("/api/snapshot", headers={"If-None-Match": body["library_etag"]})
            body3 = third.json()
            self.assertIsInstance(body3["library"], list)
            self.assertNotEqual(body3["library_etag"], body["library_etag"])
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_snapshot_and_status_report_running_work_beyond_stage_rows(self):
        """Issue #799: 300 terminated stage rows crowd every history window,
        but the running folder job at a low id must still be listed: the jobs
        window of /api/snapshot and /api/jobs carries the live rows alongside
        the history."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            queue = app_module.state.queue
            folder = queue.enqueue(
                jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": ["/media"]})
            )
            running = queue.take_next()
            self.assertEqual(running.id, folder.id)
            for i in range(300):
                row = queue.stage(
                    jobs.JobKind.CRF_SEARCH,
                    {"paths": [f"/m/file-{i}.mkv"], "pipeline": "encode"},
                )
                queue.finish_stage(row, {"n": i})

            client = TestClient(fast_app)
            body = client.get("/api/snapshot").json()
            self.assertIn(folder.id, [j["id"] for j in body["jobs"]])
            listed = client.get("/api/jobs").json()
            self.assertIn(folder.id, [j["id"] for j in listed])
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_a_poll_without_a_change_does_not_send_the_queued_jobs_again(self):
        """Issue #870: the watcher queues one job per file, so a first start on
        a large library keeps thousands queued. The job list carries them and
        is left out while unchanged; nothing else in a poll may repeat them."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            queued = [
                app_module.state.queue.enqueue(
                    jobs.Job(jobs.JobKind.ENCODE, {"paths": [f"/media/waiting-{i}.mkv"]})
                ).id
                for i in range(200)
            ]
            client = TestClient(fast_app)
            body = client.get("/api/snapshot").json()
            # the first poll names every waiting file, once
            self.assertEqual(sorted(j["id"] for j in body["jobs"]), queued)
            self.assertNotIn("waiting-", json.dumps(body["status"]))

            again = client.get(
                "/api/snapshot",
                headers={"If-None-Match": f"{body['library_etag']}, {body['jobs_etag']}"},
            )
            self.assertIsNone(again.json()["jobs"])
            self.assertNotIn("waiting-", again.text)
            # /api/status has no ETag, and the healthcheck asks it every 30 s
            self.assertNotIn("waiting-", client.get("/api/status").text)
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_a_poll_without_a_change_does_not_read_the_job_results(self):
        """Issue #799: the kept runs of a large library store many megabytes
        of results, and the dashboard polls every second while work runs."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            queue = app_module.state.queue
            queue.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": ["/m"]}))
            queue.finish(queue.take_next(), {"outcomes": []})
            client = TestClient(fast_app)
            first = client.get("/api/snapshot").json()
            self.assertEqual([j["result"] for j in first["jobs"]], [{"outcomes": []}])
            known = {"If-None-Match": first["jobs_etag"]}
            with patch.object(queue, "all_jobs", side_effect=AssertionError("results read")):
                again = client.get("/api/snapshot", headers=known).json()
            self.assertIsNone(again["jobs"])
            self.assertEqual(again["jobs_etag"], first["jobs_etag"])
            # a finished job changes the tag, and the list comes again
            queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"paths": ["/m"]}))
            queue.finish(queue.take_next(), {})
            changed = client.get("/api/snapshot", headers=known).json()
            self.assertEqual(len(changed["jobs"]), 2)
            # a shorter list is another list
            known = {"If-None-Match": changed["jobs_etag"]}
            newest = client.get("/api/snapshot?jobs_limit=1", headers=known).json()
            self.assertEqual([j["kind"] for j in newest["jobs"]], ["scan"])
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_events_stream_frames_and_unsubscribe(self):
        """The SSE frame generator seeds a hello on connect, streams
        published progress as data frames, pings when idle, and
        unregisters the subscriber when the stream ends (no leak)."""
        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState, _sse_stream

        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            # seed: publish BEFORE any subscriber connects
            app_module.state.queue.enqueue(
                __import__("shrinkray.server.jobs", fromlist=["Job"]).Job(
                    kind=__import__("shrinkray.server.jobs", fromlist=["JobKind"]).JobKind.SCAN,
                    payload={"paths": ["D:/x"]},
                )
            )
            job = app_module.state.queue.take_next()
            app_module.state.queue.report_progress(job, {"stage": "scan", "percent": 7})

            sid, box, seed = app_module.state.bus.subscribe()
            gen = _sse_stream(app_module.state.bus, sid, box, seed, ping_after=0.05)
            frames = [next(gen), next(gen), next(gen)]
            self.assertEqual(frames[0], "retry: 3000\n\n")
            self.assertEqual(frames[1], "event: hello\n")
            self.assertIn('"percent": 7', frames[2])
            # next frame: the ping (empty mailbox, 0.05s wait)
            self.assertEqual(next(gen), ": ping\n\n")
            # publish -> the event flows to THIS subscriber
            app_module.state.queue.report_progress(job, {"stage": "scan", "percent": 42})
            data_frame = next(gen)
            self.assertIn('"percent": 42', data_frame)
            self.assertIn(f'"job_id": {job.id}', data_frame)
            # closing the generator unregisters the subscriber (no leak)
            gen.close()
            self.assertEqual(len(app_module.state.bus._subs), 0)
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_events_stream_ends_when_shutdown_is_requested(self):
        """Issue #431 (review round 6, finding 3): the shutdown branch of the
        SSE generator was unexercised - the default `lambda: False` was the
        only path under test. With the flag set, the next mailbox wait must
        return the flag, not a ping frame, and the subscriber must still be
        unregistered (no leak)."""
        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState, _sse_stream

        app_module.state = AppState(Path(self.tmp.name) / "sse-shutdown.db")
        try:
            sid, box, seed = app_module.state.bus.subscribe()
            gen = _sse_stream(
                app_module.state.bus,
                sid,
                box,
                seed,
                ping_after=0.05,
                shutdown_requested=app_module.state.app_shutdown.is_set,
            )
            self.assertEqual(next(gen), "retry: 3000\n\n")
            self.assertEqual(next(gen), "event: hello\n")
            # iteration 1's loop-top check already ran: consume its frame
            self.assertIn('"jobs"', next(gen))
            # arm the flag: the next loop-top check ends the stream (a wait
            # already parked in the mailbox drains up to ping_after first -
            # bounded by uvicorn's timeout_graceful_shutdown, not zero)
            app_module.state.app_shutdown.set()
            with self.assertRaises(StopIteration):
                next(gen)
            self.assertEqual(len(app_module.state.bus._subs), 0)
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_reveal_rejects_outside_root(self):
        """The reveal endpoint uses the same path allowlist as everything
        else (a file manager window must never open outside the roots)."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        # an explicit real root: the reveal test must not depend on the
        # allowlist a previous test happened to leave behind
        root = Path(self.tmp.name).resolve()
        app_module.allow_roots([root])
        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        try:
            client = TestClient(fast_app)
            # a real path outside the allowed root (not a drive-letter
            # literal: on posix that is relative and would reject for the
            # wrong reason - relativity, not containment)
            response = client.post("/api/reveal", json={"path": str(root.parent)})
            self.assertEqual(response.status_code, 403)
        finally:
            app_module.state.shutdown()
            app_module.state = None

    def test_add_skip_and_recognition(self):
        file_id = db.upsert_file(self.connection, self._record("b.mkv"))
        db.add_skip(self.connection, file_id, "no size gain")
        rows = db.get_encodes_for_file(self.connection, file_id)
        self.assertEqual(len(rows), 1)
        self.assertIn("skipped", rows[0]["preset"])
        self.assertIn("no size gain", rows[0]["preset"])
        self.assertEqual(rows[0]["input_size"], 0)

    def test_upsert_and_cache(self):

        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "test.mkv"
            file.write_bytes(b"x")
            stat = file.stat()
            record = db.MovieRecord(
                path=file, mtime=stat.st_mtime, size=stat.st_size, name="test", category="Cat"
            )
            db.upsert_file(self.connection, record)

            row = db.get_file_by_path(self.connection, file)
            self.assertIsNotNone(row)
            self.assertEqual(row["name"], "test")
            # a metadata-less row (this record carries no codec) is never a
            # valid cache entry (issue #738): the stat-only row an unsettled
            # file gets has no codec and must be re-probed, or its nulls would
            # freeze behind the mtime+size match (issue #897)
            self.assertFalse(db.is_unchanged(row, file))
            # changed size => invalid
            file.write_bytes(b"more bytes than before")
            self.assertFalse(db.is_unchanged(row, file))

    def test_a_fully_probed_row_is_a_valid_cache_entry(self):
        """The #738 metadata rule must not turn every row invalid: a row WITH
        probe metadata that matches mtime+size is still unchanged."""
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "test.mkv"
            file.write_bytes(b"x")
            stat = file.stat()
            record = db.MovieRecord(
                path=file,
                mtime=stat.st_mtime,
                size=stat.st_size,
                name="test",
                category="Cat",
                codec="h264",
                duration="00:00:10",
                duration_raw=10.0,
            )
            db.upsert_file(self.connection, record)
            row = db.get_file_by_path(self.connection, file)
            self.assertTrue(db.is_unchanged(row, file))

    def test_a_probed_matroska_row_is_a_valid_cache_entry(self):
        """Issue #897: a real probed Matroska file carries the duration tag
        and no frame-count tags, so `get_raw_duration` returns None and the
        row has `duration_raw` NULL although it was probed. The probe's
        `codec` is the marker: a successful probe writes one, while the
        stat-only row an unsettled file gets (#738) has none; with it set,
        the unchanged row is taken from the scan cache."""
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "real.mkv"
            file.write_bytes(b"x")
            stat = file.stat()
            record = db.MovieRecord(
                path=file,
                mtime=stat.st_mtime,
                size=stat.st_size,
                name="real",
                category="Cat",
                codec="h264",
                duration="00:01:10",
                duration_raw=None,
            )
            db.upsert_file(self.connection, record)
            row = db.get_file_by_path(self.connection, file)
            self.assertTrue(db.is_unchanged(row, file))

    def test_a_probed_row_without_duration_is_a_valid_cache_entry(self):
        """Issue #897: a successful probe that finds no duration at all (for
        example a raw stream, issue #877) still writes a codec; it was
        probed, so the unchanged row is taken from the scan cache."""
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "raw.mkv"
            file.write_bytes(b"x")
            stat = file.stat()
            record = db.MovieRecord(
                path=file,
                mtime=stat.st_mtime,
                size=stat.st_size,
                name="raw",
                category="Cat",
                codec="h264",
                duration=None,
                duration_raw=None,
            )
            db.upsert_file(self.connection, record)
            row = db.get_file_by_path(self.connection, file)
            self.assertTrue(db.is_unchanged(row, file))

    def test_upsert_updates_existing(self):
        record = self._record("D:/Movies/test.mkv")
        file_id = db.upsert_file(self.connection, record)
        record.name = "updated"
        file_id2 = db.upsert_file(self.connection, record)
        self.assertEqual(file_id, file_id2)
        row = db.get_file_by_path(self.connection, Path("D:/Movies/test.mkv"))
        self.assertEqual(row["name"], "updated")

    def test_upsert_keeps_the_swap_mark_only_for_the_same_identity(self) -> None:
        """Issue #1037: a write describing the same mtime and size as the swap
        row keeps its mark (a scan of the unchanged output); other bytes clear
        it even at the same size, so the changed film is not adopted."""
        record = self._record("swap-out.mkv")
        record.size = 400
        db.upsert_file(self.connection, record, from_swap=True)
        row = db.get_file_by_path(self.connection, Path("swap-out.mkv"))
        self.assertEqual(row["from_swap"], 1)

        # an unchanged write (a scan cache hit) keeps the mark
        db.upsert_file(self.connection, record)
        row = db.get_file_by_path(self.connection, Path("swap-out.mkv"))
        self.assertEqual(row["from_swap"], 1)

        # the same size with a new mtime describes other bytes: cleared
        record.mtime = 200.0
        db.upsert_file(self.connection, record)
        row = db.get_file_by_path(self.connection, Path("swap-out.mkv"))
        self.assertEqual(row["from_swap"], 0)

        # a swap rewrite marks the row again
        db.upsert_file(self.connection, record, from_swap=True)
        row = db.get_file_by_path(self.connection, Path("swap-out.mkv"))
        self.assertEqual(row["from_swap"], 1)

    def test_upsert_returns_own_id_after_another_tables_insert(self):
        """Issue #883: on a known path the upsert updates without inserting, so
        sqlite's lastrowid is whatever row another table inserted last - here an
        encode."""
        record = self._record("D:/Movies/test.mkv")
        file_id = db.upsert_file(self.connection, record)
        for _ in range(3):
            encode_id = db.add_encode(
                self.connection, file_id, "VMAF>96", "svt_av1", 1000, 400, 60.0
            )
        self.assertNotEqual(encode_id, file_id)
        self.assertEqual(db.upsert_file(self.connection, record), file_id)
        other = self._record("D:/Movies/other.mkv")
        other_id = db.upsert_file(self.connection, other)
        self.assertEqual(other_id, db.get_file_by_path(self.connection, other.path)["id"])

    def test_compute_hash(self):

        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "a.mkv"
            file.write_bytes(b"A" * (2 * 1024 * 1024))
            hash1 = db.compute_hash(file)
            self.assertEqual(hash1, db.compute_hash(file))
            # different content => different hash
            file.write_bytes(b"B" * (2 * 1024 * 1024))
            self.assertNotEqual(hash1, db.compute_hash(file))

    def test_compute_hash_ignores_interior_bytes(self):
        # pins the documented limit (issue #438): only the first and last MB
        # are hashed and the size is not mixed in, so neither an interior
        # change nor a longer interior is visible
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "a.mkv"
            mib = 1024 * 1024
            file.write_bytes(b"A" * mib + b"X" * mib + b"A" * mib)
            before = db.compute_hash(file)
            file.write_bytes(b"A" * mib + b"Y" * mib + b"A" * mib)
            self.assertEqual(before, db.compute_hash(file))
            file.write_bytes(b"A" * mib + b"Y" * (2 * mib) + b"A" * mib)
            self.assertEqual(before, db.compute_hash(file))

    def test_encode_history(self):
        record = self._record("D:/Movies/test.mkv")
        file_id = db.upsert_file(self.connection, record)
        db.add_encode(self.connection, file_id, "Fast 1080p30", "svt_av1", 1000, 400, 60.0)

        encodes = db.get_encodes_for_file(self.connection, file_id)
        self.assertEqual(len(encodes), 1)
        self.assertEqual(encodes[0]["preset"], "Fast 1080p30")
        self.assertEqual(encodes[0]["saved_percent"], 60.0)

    @long_missing
    def test_prune_missing(self):
        # real paths: fictional ones like 'D:/Movies/a.mkv' are absolute on
        # windows but RELATIVE on linux (CI) => scope containment diverges

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            record1 = self._record(str(root / "a.mkv"))
            record2 = self._record(str(root / "b.mkv"))
            id1 = db.upsert_file(self.connection, record1)
            db.upsert_file(self.connection, record2)
            db.add_encode(self.connection, id1, "p", "svt_av1", 1, 1, 0.0)

            # prune with the stored path strings (Path normalizes separators)
            existing = {str(root / "a.mkv")}
            # first scan: b.mkv is flagged, not deleted (grace period)
            result = db.prune_missing(self.connection, existing, scope=str(root))
            self.assertEqual(result.flagged, 1)
            self.assertEqual(result.pruned, 0)
            self.assertEqual(result.missing_now, 1)
            self.assertIsNotNone(db.get_file_by_path(self.connection, root / "b.mkv"))
            self.assertEqual(len(db.get_encodes_for_file(self.connection, id1)), 1)
            row = db.get_file_by_path(self.connection, root / "b.mkv")
            self.assertEqual(row["missing_scans"], 1)
            self.assertIsNotNone(row["missing_since"])

            # grace exhausted: the row (and its encodes) is hard-deleted
            for _ in range(db.MISSING_GRACE - 1):
                result = db.prune_missing(self.connection, existing, scope=str(root))
            self.assertEqual(result.pruned, 1)
            self.assertIsNone(db.get_file_by_path(self.connection, root / "b.mkv"))
            # a.mkv was never missing => its encode history survives
            self.assertEqual(len(db.get_encodes_for_file(self.connection, id1)), 1)

    def _set_clock(self, step: str) -> None:
        """Gives the connection a clock of its own that moves by `step` per reading."""
        reference = sqlite3.connect(":memory:")
        self.addCleanup(reference.close)
        now = "2026-01-01 00:00:00"

        def read(_now: str, *modifiers: str) -> str:
            nonlocal now
            query = f"SELECT datetime(?, ?), datetime(?{', ?' * len(modifiers)})"
            now, answer = reference.execute(query, (now, step, now, *modifiers)).fetchone()
            return answer

        self.connection.create_function("datetime", -1, read)

    @long_missing
    def test_long_missing_does_not_depend_on_the_clock(self):
        # issue #885: the system clock can step back between two scans
        self._set_clock("-1 hour")
        db.upsert_file(self.connection, self._record("/lib/a.mkv"))
        pruned = [db.prune_missing(self.connection, set()).pruned for _ in range(db.MISSING_GRACE)]
        self.assertEqual(pruned, [0] * (db.MISSING_GRACE - 1) + [1])

    def test_prune_missing_waits_for_the_scans_and_for_the_days(self):
        # issue #874: three scans can all fall within one start of the server
        self._set_clock("+0 seconds")  # the last two cases are exactly at the limit
        # the decided numbers and not the constants, which would move the test along
        for scans, since, gone in (
            (8, ("+0 days", "+0 days"), False),
            (8, ("-7 days", "+1 second"), False),
            (2, ("-7 days", "+0 days"), False),
            (3, ("-7 days", "+0 days"), True),
        ):
            with self.subTest(scans=scans, since=since):
                file_id = db.upsert_file(self.connection, self._record("/lib/a.mkv"))
                db.add_encode(self.connection, file_id, "p", "svt_av1", 2, 1, 50.0)
                for scan in range(scans):
                    db.prune_missing(self.connection, set())
                    if scan == 0:
                        self.connection.execute(
                            "UPDATE files SET missing_since = datetime('now', ?, ?)", since
                        )
                self.assertEqual(
                    db.get_file_by_path(self.connection, Path("/lib/a.mkv")) is None, gone
                )
                self.assertEqual(db.get_encodes_for_file(self.connection, file_id) == [], gone)
                self.connection.execute("DELETE FROM files")  # and its encodes

    def test_prune_missing_recovers_reappeared_files(self):

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db.upsert_file(self.connection, self._record(str(root / "a.mkv")))
            # the file disappears => flagged
            result = db.prune_missing(self.connection, set(), scope=str(root))
            self.assertEqual(result.flagged, 1)
            # the file reappears (e.g. folder was moved back) => un-flagged
            result = db.prune_missing(self.connection, {str(root / "a.mkv")}, scope=str(root))
            self.assertEqual(result.recovered, 1)
            self.assertEqual(result.missing_now, 0)
            row = db.get_file_by_path(self.connection, root / "a.mkv")
            self.assertEqual(row["missing_scans"], 0)
            self.assertIsNone(row["missing_since"])

    def test_prune_missing_mass_flagging(self):
        # more than 20% of the scope flagged at once => the accident warning

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("a", "b", "c", "d", "e", "f"):
                db.upsert_file(self.connection, self._record(str(root / f"{name}.mkv")))
            result = db.prune_missing(self.connection, set(), scope=str(root))
            self.assertEqual(result.flagged, 6)
            self.assertTrue(result.mass)

    def test_upsert_resets_missing_state(self):
        # a file flagged as missing is re-scanned (changed or rescan) =>
        # the upsert clears the missing state

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = str(root / "a.mkv")
            db.upsert_file(self.connection, self._record(path))
            db.prune_missing(self.connection, set(), scope=str(root))
            row = db.get_file_by_path(self.connection, root / "a.mkv")
            self.assertEqual(row["missing_scans"], 1)
            db.upsert_file(self.connection, self._record(path))
            row = db.get_file_by_path(self.connection, root / "a.mkv")
            self.assertEqual(row["missing_scans"], 0)
            self.assertIsNone(row["missing_since"])

    def test_has_output_for_latest_encode(self):

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            file_id = db.upsert_file(self.connection, self._record("c.mkv"))
            # no record at all => not finished
            self.assertFalse(
                db.has_output_for_latest_encode(self.connection, file_id, out / "c.mkv")
            )
            # skip marker (zero output size) => not finished
            db.add_skip(self.connection, file_id, "no size gain")
            self.assertFalse(
                db.has_output_for_latest_encode(self.connection, file_id, out / "c.mkv")
            )
            # real encode recorded but output missing => not finished (must re-encode)
            db.add_encode(self.connection, file_id, "VMAF>95", "svt_av1", 100, 50, 50.0)
            self.assertFalse(
                db.has_output_for_latest_encode(self.connection, file_id, out / "c.mkv")
            )
            # output exists with the RECORDED size => finished
            (out / "c.mkv").write_bytes(b"x" * 50)
            self.assertTrue(
                db.has_output_for_latest_encode(self.connection, file_id, out / "c.mkv")
            )
            # empty output file => not finished
            (out / "c.mkv").write_bytes(b"")
            self.assertFalse(
                db.has_output_for_latest_encode(self.connection, file_id, out / "c.mkv")
            )
            # a different-size file at the path (a restored original, issue
            # #647) => not finished: the record is history, not the state
            (out / "c.mkv").write_bytes(b"y" * 123)
            self.assertFalse(
                db.has_output_for_latest_encode(self.connection, file_id, out / "c.mkv")
            )

    def test_finished_movies_excludes_a_same_size_foreign_file(self):
        """The quality-mode resume set excludes debris the identity rule
        cannot see (issue #647): the file carries the RECORDED size but the
        duration does not verify - a same-size replaced or corrupt file (a
        truncated one is smaller and fails the identity check first; a crash
        mid-write leaves no row at all) - so the duration check stays the
        second line of defence => re-encode instead of skip-forever."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            out_dir = root / "enc"
            out_dir.mkdir()
            (out_dir / "movie.mkv").write_bytes(b"x" * 500)
            file_id = db.upsert_file(self.connection, self._record(str(movie)))
            db.add_encode(self.connection, file_id, "VMAF>95", "svt_av1", 1000, 500, 50.0)
            with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=False):
                finished = service.finished_movies(self.connection, [movie], out_dir)
            self.assertEqual(finished, set())
            with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True):
                finished = service.finished_movies(self.connection, [movie], out_dir)
            self.assertEqual(finished, {str(movie)})

    def test_finished_movies_restored_original_is_not_finished(self):
        """The identity rule (issue #647): a recorded in-place encode does not
        make the PATH finished forever - the file at the path must BE the
        recorded output. Replacing it with a different-size file (the
        documented restore: delete the AV1 output, rename the retained
        original back) must drop the movie from the resume set, so the
        watcher re-decides and re-encodes it instead of skipping it as
        already_encoded."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 1000)  # the restored original's size
            out_dir = root / "enc"
            out_dir.mkdir()
            file_id = db.upsert_file(self.connection, self._record(str(movie)))
            # an in-place encode: the output took the source's path
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                500,
                50.0,
                output_file=str(movie),
            )
            # the duration verifies (the identity check is what must exclude
            # the file, not a truncation verdict)
            with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True):
                finished = service.finished_movies(self.connection, [movie], out_dir)
            self.assertEqual(finished, set())

    def test_records_effective_target_vmaf(self):
        """The preset column carries the engine's EFFECTIVE target (what the
        encode was actually decided against), never the caller's — regression:
        both callers persisted the caller's value, so a result decided against
        94.5 was recorded as VMAF>95.0. The HDR override this test once
        exercised is gone (issue #518); the recording rule is unchanged."""

        from shrinkray import service
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            hdr_result = QualityResult(
                input=movie,
                output=root / "enc" / "movie.mkv",
                success=True,
                target_vmaf=94.5,  # the engine's effective target, not the caller's 95.0
                chosen_crf=22,
                achieved_vmaf=94.6,
                input_size=1000,
                output_size=400,
                hdr=True,  # recorded to encodes.hdr for historical rows; new rows are always 0
                encoder="svt_av1_10bit",
            )
            outcome = service.record_quality_results(
                self.connection, movie, hdr_result, config_helper.Conf()
            )
            self.assertTrue(outcome.encoded)
            row = self.connection.execute("SELECT preset, encoder FROM encodes").fetchone()
            self.assertEqual(row["preset"], "VMAF>94.5")
            self.assertEqual(row["encoder"], "svt_av1_10bit")

    def test_records_config_encoder_for_non_hdr(self):
        """A result whose effective encoder equals the config's records the
        config encoder (the effective-encoder field names what the decision
        was made against, whatever decided it)."""

        from shrinkray import service
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            result = QualityResult(
                input=movie,
                output=root / "enc" / "movie.mkv",
                success=True,
                target_vmaf=95.0,
                chosen_crf=22,
                achieved_vmaf=95.4,
                input_size=1000,
                output_size=400,
                hdr=False,
            )
            outcome = service.record_quality_results(
                self.connection, movie, result, config_helper.Conf()
            )
            self.assertTrue(outcome.encoded)
            row = self.connection.execute("SELECT encoder FROM encodes").fetchone()
            self.assertEqual(row["encoder"], "svt_av1")  # config_helper.Conf() default

    def test_doctor_healthy_library(self):
        """A library whose rows all exist on disk and whose outputs are
        present produces no findings."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            output = root / "enc" / "movie.mkv"
            output.parent.mkdir()
            output.write_bytes(b"out")
            file_id = db.upsert_file(self.connection, self._record(str(movie)))
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                400,
                60.0,
                output_file=str(output),
            )
            findings = service.doctor(self.connection)
            self.assertEqual(findings, [])

    def test_doctor_reports_dead_paths(self):
        """A db row whose file is gone on disk is a finding (with the
        soft-missing counter as detail)."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "gone.mkv"  # never created
            db.upsert_file(self.connection, self._record(str(movie)))
            self.connection.execute(
                "UPDATE files SET missing_scans = 3 WHERE path = ?", (str(movie),)
            )
            self.connection.commit()
            findings = service.doctor(self.connection)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].issue, "dead path")
            self.assertIn("missing_scans=3", findings[0].detail or "")

    def _swapped(self, movie: Path, catalog_size: int) -> None:
        """Catalogues `movie` at a size and records its swap (1000 -> 400 bytes)."""
        from shrinkray import replace

        db.upsert_file(
            self.connection,
            db.MovieRecord(path=movie, mtime=1.0, size=catalog_size, name="m", category="M"),
        )
        db.add_retained(
            self.connection,
            movie,
            replace.retained_path_for(movie),
            encode_id=None,
            size_before=1000,
            size_after=400,
        )

    def test_doctor_reports_a_restored_original_until_the_catalog_is_corrected(self):
        """Issue #790: the original is back at the path while the catalog row
        still holds the encode's size. Once a scan has corrected the row, the
        swap is history and doctor is silent (issue #706)."""
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 1000)
            self._swapped(movie, catalog_size=400)
            findings = service.doctor(self.connection)
            self.assertEqual([f.movie for f in findings], [str(movie)])
            self.assertIn("original restored", findings[0].issue)
            self.assertIn("next scan", findings[0].detail or "")
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=movie, mtime=2.0, size=1000, name="m", category="M"),
            )
            self.assertEqual(service.doctor(self.connection), [])

    def test_doctor_does_not_call_another_file_a_restored_original(self):
        """A new release at the path is not the original: the finding says the
        file changed, and ends with the scan like the restored one."""
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"n" * 777)
            self._swapped(movie, catalog_size=400)
            findings = service.doctor(self.connection)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].issue, "file changed since its encode was cataloged")

    def test_doctor_stays_silent_on_a_reclaimed_original(self):
        """The documented reclaim: the operator deletes the retained file, the
        encode stays in place and the catalog describes it."""
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 400)
            self._swapped(movie, catalog_size=400)
            self.assertEqual(service.doctor(self.connection), [])

    def test_doctor_reports_a_restore_after_the_encode_was_edited(self):
        """A tag edit changes the encode by a few bytes and a scan records it:
        the catalog no longer holds the swap's size, but the original put back
        is still not what the catalog describes."""
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 405)
            self._swapped(movie, catalog_size=405)
            self.assertEqual(service.doctor(self.connection), [])
            movie.write_bytes(b"x" * 1000)
            findings = service.doctor(self.connection)
        self.assertEqual(len(findings), 1)
        self.assertIn("original restored", findings[0].issue)
        self.assertIn("catalog: 405 B, on disk: 1000 B", findings[0].detail or "")

    def test_doctor_prints_sizes_that_tell_an_edited_encode_apart(self):
        """A tag edit changes a few bytes: rounded, both sizes read the same."""
        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 4101)
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=movie, mtime=1.0, size=4096, name="m", category="M"),
            )
            db.add_retained(
                self.connection,
                movie,
                replace.retained_path_for(movie),
                encode_id=None,
                size_before=9000,
                size_after=4096,
            )
            findings = service.doctor(self.connection)
        self.assertEqual(
            [finding.issue for finding in findings], ["file changed since its encode was cataloged"]
        )
        self.assertIn("catalog: 4096 bytes, on disk: 4101 bytes", findings[0].detail or "")

    def test_doctor_reports_only_the_original_once_the_catalog_left_the_encode(self):
        """With a new release cataloged, its own later edits are the next
        scan's business; the original put back is still named."""
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 780)
            self._swapped(movie, catalog_size=777)
            self.assertEqual(service.doctor(self.connection), [])
            movie.write_bytes(b"x" * 1000)
            findings = service.doctor(self.connection)
        self.assertEqual(
            [finding.issue for finding in findings], ["original restored, catalog not updated yet"]
        )

    def test_doctor_leaves_a_swap_without_a_catalog_row_alone(self):
        """The ledger keeps its row when the catalog has dropped the file."""
        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 1000)
            db.add_retained(
                self.connection,
                movie,
                replace.retained_path_for(movie),
                encode_id=None,
                size_before=1000,
                size_after=400,
            )
            self.assertEqual(service.doctor(self.connection), [])

    def test_an_original_whose_folder_became_a_file_is_gone(self):
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "film"
            self._swapped(folder / "movie.mkv", catalog_size=400)
            folder.write_bytes(b"a file")
            states = service.retained_states(db.list_retained(self.connection))
        self.assertEqual([state.status for state in states], ["gone"])

    def test_doctor_reports_a_missing_swapped_source_once(self):
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            self._swapped(Path(tmp).resolve() / "gone.mkv", catalog_size=400)
            findings = service.doctor(self.connection)
        self.assertEqual([finding.issue for finding in findings], ["dead path"])

    def test_doctor_judges_a_twice_encoded_file_by_its_newest_swap(self):
        """A re-encode leaves an older ledger row behind: the newest one says
        whether the file holds its encode or was restored, exactly once."""
        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 400)
            self._swapped(movie, catalog_size=400)
            db.add_retained(
                self.connection,
                movie,
                replace.retained_path_for(movie),
                encode_id=None,
                size_before=900,
                size_after=400,
            )
            self.assertEqual(service.doctor(self.connection), [])
            movie.write_bytes(b"x" * 900)  # the second original, put back
            findings = service.doctor(self.connection)
            self.assertEqual(
                [finding.issue for finding in findings],
                ["original restored, catalog not updated yet"],
            )

    def test_doctor_points_at_the_recover_command_for_an_interrupted_swap(self):
        """Issue #774: a source missing between the swap's two renames has
        its original retained beside it and the staging copy on disk -
        doctor names the exact command that restores it instead of a generic
        dead path, with the path quoted (folders hold spaces and parens)."""

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "gone.mkv"  # never created
            replace.retained_path_for(movie).write_bytes(b"ORIGINAL")
            replace.staging_path_for(movie).write_bytes(b"NEW")
            db.upsert_file(self.connection, self._record(str(movie)))
            findings = service.doctor(self.connection)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].movie, str(movie))
            self.assertEqual(findings[0].issue, "source missing, original retained")
            self.assertIn(
                service.retained_recover_command(movie.parent),
                findings[0].detail or "",
            )
            self.assertEqual(findings[0].command, service.retained_recover_command(movie.parent))

    def test_the_printed_recover_command_survives_shell_metacharacters(self):
        """Issue #774 round 10, finding 2: a folder name may hold `$`, a
        backtick, `"`, a backslash, a space and `'`; inside plain double quotes a POSIX
        shell expands the first two. The printed command's argument, split as
        a shell would, is the exact folder."""
        import shlex

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'a $HOME `id` "x" it\'s back\\slash'
            folder.mkdir()
            movie = folder / "gone.mkv"  # never created
            replace.retained_path_for(movie).write_bytes(b"ORIGINAL")
            replace.staging_path_for(movie).write_bytes(b"NEW")
            db.upsert_file(self.connection, self._record(str(movie)))
            detail = service.doctor(self.connection)[0].detail or ""
            command = detail.split("restore it with: ", 1)[1]
            argv = shlex.split(command)
            self.assertEqual(argv[:4], ["shrinkray", "retained", "recover", "--dir"])
            self.assertEqual(argv[4:], [str(folder)])

    def test_the_recover_command_quotes_for_powershell_on_windows(self):
        """PowerShell expands `$` and backticks inside double quotes too; a
        single-quoted string is literal, with an embedded `'` doubled."""
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "a $HOME `id` it's"
            self.assertEqual(
                service.retained_recover_command(folder, windows=True),
                "shrinkray retained recover --dir '" + str(folder).replace("'", "''") + "'",
            )
            self.assertIn("it''s'", service.retained_recover_command(folder, windows=True))

    def test_the_powershell_command_doubles_every_single_quote_character(self):
        """Issue #774 round 17: PowerShell's single-quoted string also ends at
        the typographic quotes U+2018, U+2019, U+201A and U+201B (its
        tokenizer's single-quote set), so each one is doubled like `'`. One
        left alone made the command fail to parse; two named another folder.
        This checks the text against that documented set; PowerShell itself
        is not run here."""
        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Name\u2019s \u2018a\u2019 \u201ab\u201b it's"
            doubled = "Name\u2019\u2019s \u2018\u2018a\u2019\u2019 \u201a\u201ab\u201b\u201b it''s"
            self.assertEqual(
                service.retained_recover_command(folder, windows=True),
                f"shrinkray retained recover --dir '{tmp}{os.sep}{doubled}'",
            )

    def test_doctor_tells_the_truth_about_a_retained_original_without_staging(self):
        """Issue #774 review, finding 2: a retained original with NO staging
        copy is a completed swap whose new file is gone - the recover command
        would discover nothing, so the finding says what is on disk instead
        of promising a restore."""

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "gone.mkv"  # never created
            retained = replace.retained_path_for(movie)
            retained.write_bytes(b"ORIGINAL")
            db.upsert_file(self.connection, self._record(str(movie)))
            findings = service.doctor(self.connection)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].issue, "source missing, original retained")
            self.assertIn(str(retained), findings[0].detail or "")
            self.assertNotIn("retained recover", findings[0].detail or "")
            self.assertIsNone(findings[0].command)

    def test_doctor_never_offers_to_clean_up_a_staging_only_source(self):
        """Issue #774 round 7, finding 2: a missing source with ONLY its
        staging copy left is never produced by ShrinkRay's own swap - the
        retained original was removed from outside, and the staging copy may
        be the file's only content. Doctor names the manual step, with no
        command and no "orphaned" wording."""

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "gone.mkv"  # never created
            staged = replace.staging_path_for(movie)
            staged.write_bytes(b"NEW")
            db.upsert_file(self.connection, self._record(str(movie)))
            findings = service.doctor(self.connection)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].movie, str(movie))
            self.assertEqual(findings[0].issue, "source missing, only a staging copy remains")
            detail = findings[0].detail or ""
            self.assertIn("may be the file's only content", detail)
            self.assertIn(str(staged), detail)
            self.assertIn(f"rename it to '{movie}'", detail)
            self.assertNotIn("retained recover", detail)
            self.assertIsNone(findings[0].command)
            self.assertNotIn("orphaned", findings[0].issue + detail)
            self.assertTrue(staged.exists())

    def test_doctor_reports_a_dead_staging_copy_beside_a_present_source(self):
        """Issue #774 round 3, finding 3: a crash during the stage's long
        copy leaves a partial staging file beside an untouched source - the
        most common orphan. Past the scratch floor (one hour of silence; a
        live copy writes continuously) doctor names it and the command."""

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "present.mkv"
            movie.write_bytes(b"ORIGINAL")
            staged = replace.staging_path_for(movie)
            staged.write_bytes(b"PARTIAL")
            long_ago = time.time() - service.SCRATCH_STALE_SECONDS - 60
            os.utime(staged, (long_ago, long_ago))
            db.upsert_file(self.connection, self._record(str(movie)))
            findings = service.doctor(self.connection)
            self.assertEqual([f.issue for f in findings], ["orphaned staging copy"])
            self.assertEqual(findings[0].movie, str(movie))
            self.assertIn(str(staged), findings[0].detail or "")
            self.assertIn(
                service.retained_recover_command(movie.parent),
                findings[0].detail or "",
            )
            self.assertEqual(findings[0].command, service.retained_recover_command(movie.parent))

    def test_doctor_stays_silent_on_a_fresh_staging_copy(self):
        """A staging copy younger than the floor may be a running encode's
        stage: reporting it would exit doctor 1 on a healthy host."""

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "present.mkv"
            movie.write_bytes(b"ORIGINAL")
            replace.staging_path_for(movie).write_bytes(b"COPYING")
            db.upsert_file(self.connection, self._record(str(movie)))
            self.assertEqual(service.doctor(self.connection), [])

    def test_doctor_reports_stale_scratch_workdirs(self):
        """Issue #440: crash debris in the configured scratch (stale probe
        workdirs) is a finding with its byte weight and age - and NOTHING
        is deleted (report-only, invariant 3).
        """

        from shrinkray import service
        from shrinkray.engine.identity import probe_scratch_prefix

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            # a healthy library (no db-backed findings)
            output = root / "enc" / "movie.mkv"
            output.parent.mkdir()
            output.write_bytes(b"out")
            file_id = db.upsert_file(self.connection, self._record(str(movie)))
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                400,
                60.0,
                output_file=str(output),
            )
            # the crash debris: killed runs' workdirs on the configured
            # scratch, with content. The names derive from the GRAMMAR OWNER
            # (identity.probe_scratch_prefix) - no literal re-spelled here -
            # plus the two older grammars: the anonymous pre-#435 name and
            # the verification workdir's own prefix.
            scratch = root / "scratch"
            scratch.mkdir()
            workdir = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            workdir.mkdir()
            (workdir / "sample_0.mkv").write_bytes(b"m" * 128)
            old_debris = scratch / "metadata_quality_deadbeef"
            old_debris.mkdir()
            (old_debris / "vmaf.json").write_bytes(b"{}")
            verify_debris = scratch / (probe_scratch_prefix(movie, kind="verify") + "x7y8z9a1")
            verify_debris.mkdir()
            (verify_debris / "vmaf.json").write_bytes(b"{}")
            # the debris must be STALE: age every workdir past the floor
            # (a fresh workdir is a LIVE probe's, never reported)
            # probe debris: past the 1 h probe floor. verify debris: past
            # its own 6 h floor (its floor differs - the measurement is
            # silent for its whole run)
            probe_old = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            verify_old = time.time() - 2 * service.SCRATCH_VERIFY_STALE_SECONDS
            for debris, old in (
                (workdir, probe_old),
                (old_debris, probe_old),
                (verify_debris, verify_old),
            ):
                os.utime(debris, (old, old))
                for child in debris.iterdir():
                    os.utime(child, (old, old))
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                issues = [f.issue for f in findings]
                self.assertEqual(issues.count("stale probe scratch (crash debris?)"), 3)
                for finding in findings:
                    if finding.issue == "stale probe scratch (crash debris?)":
                        self.assertRegex(finding.detail or "", r"[0-9]+ bytes")
                        self.assertRegex(finding.detail or "", r"[0-9.]+ h ago")
                        self.assertGreaterEqual(
                            float((finding.detail or "0 h").split(" h")[0].split(", mtime ")[-1]),
                            1.0,
                        )
                # report-only: the debris and its content still exist after
                # the run (inside the fixture - the tempdir cleanup would
                # otherwise be the thing deleting them)
                self.assertTrue(workdir.is_dir())
                self.assertTrue((workdir / "sample_0.mkv").exists())
                self.assertTrue(old_debris.is_dir())
                self.assertTrue(verify_debris.is_dir())

    def test_doctor_ignores_a_live_probes_workdir(self):
        """A workdir younger than the staleness floor is a running probe's,
        not debris: it is never reported (reporting it would exit 1 on a
        healthy host mid-encode, issue #440's review finding 2)."""

        from shrinkray import service
        from shrinkray.engine.identity import probe_scratch_prefix

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            live = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            live.mkdir()
            (live / "sample_0.mkv").write_bytes(b"m" * 128)
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                self.assertEqual(
                    [f for f in findings if f.issue == "stale probe scratch (crash debris?)"],
                    [],
                )
                # report-only (inside the fixture: the tempdir cleanup is the
                # only thing that may remove it)
                self.assertTrue(live.is_dir(), "a live workdir is untouched")

    def test_doctor_ages_on_the_newest_member_not_the_directory(self):
        """A verification workdir writes its one child up front and nothing
        during a long measurement: a workdir whose own mtime has aged but
        whose newest member is fresh is a LIVE run, never debris (issue
        #440's review round 2)."""

        from shrinkray import service
        from shrinkray.engine.identity import probe_scratch_prefix

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            live = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            live.mkdir()
            fresh_child = live / "vmaf.json"
            fresh_child.write_bytes(b"{}")
            aged = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            os.utime(live, (aged, aged))  # the DIRECTORY aged; the child did not
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                self.assertEqual(
                    [f for f in findings if f.issue == "stale probe scratch (crash debris?)"],
                    [],
                )
                self.assertTrue(fresh_child.exists())

    def test_doctor_never_walks_out_of_the_workdir_through_a_symlink(self):
        """A symlinked member inside a stale workdir contributes neither a
        walk outside the workdir nor its target's contents to the report:
        the guard keeps the contain-me guarantee explicit for this
        report-only check (rglob itself yields the link without descending
        on every Python this project supports - measured 3.10-3.15)."""

        from shrinkray import service
        from shrinkray.engine.identity import probe_scratch_prefix

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_bytes(b"do not read" * 10)
            debris = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            debris.mkdir()
            (debris / "sample_0.mkv").write_bytes(b"m" * 16)
            os.symlink(outside, debris / "linked")
            old = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            os.utime(debris, (old, old))
            os.utime(debris / "sample_0.mkv", (old, old))
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                debris_findings = [
                    f for f in findings if f.issue == "stale probe scratch (crash debris?)"
                ]
                # exactly one finding, and its byte weight counts ONLY the
                # workdir's real member (16 bytes) - the link's target
                # (110 bytes outside) is not in it
                self.assertEqual(len(debris_findings), 1)
                self.assertIn("16 bytes", debris_findings[0].detail or "")
                self.assertTrue((outside / "secret.txt").exists())

    def test_a_running_verification_is_not_debris_despite_its_silence(self):
        """A verification workdir writes nothing during the measurement (the
        model goes in up front, vmaf.json at the end), so its floor is 6 h:
        a workdir older than the probe floor but younger than the verify
        floor is a RUNNING verification, never debris (round-3 finding 1).
        """

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            from shrinkray.engine.identity import probe_scratch_prefix

            live_verify = scratch / (probe_scratch_prefix(movie, kind="verify") + "x7y8z9a1")
            live_verify.mkdir()
            (live_verify / "vmaf_model.json").write_bytes(b"{}")
            # older than the probe floor, younger than the verify floor
            aged = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            os.utime(live_verify, (aged, aged))
            os.utime(live_verify / "vmaf_model.json", (aged, aged))
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                self.assertEqual(
                    [f for f in findings if f.issue == "stale probe scratch (crash debris?)"],
                    [],
                )
                self.assertTrue(live_verify.is_dir())

    def test_the_historical_verify_grammar_keeps_its_floor(self):
        """The short-lived shrinkray_verify_ name (#435's first shape) still
        carries the verification floor: existing debris from an upgraded
        install stays floored like the current grammar's."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            historical = scratch / "shrinkray_verify_0b130ea"
            historical.mkdir()
            (historical / "vmaf.json").write_bytes(b"{}")
            aged = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            os.utime(historical, (aged, aged))
            os.utime(historical / "vmaf.json", (aged, aged))
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                self.assertEqual(
                    [f for f in findings if f.issue == "stale probe scratch (crash debris?)"],
                    [],
                )

    def test_the_verify_slot_is_anchored_at_the_grammar_tail(self):
        """The marker is the grammar's LAST slot before mkdtemp's suffix: a
        name whose stem ends '-<8hex>-verify-<something>' (an adversarial
        movie name, or a probe's name carrying a verify-shaped segment) must
        NOT read as a verify workdir - the tail anchor is what closes the
        slot (round-7 finding 1, measured)."""

        from shrinkray import service
        from shrinkray.engine.identity import probe_scratch_prefix

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # the adversarial movie: its stem ends like a verify name
            movie = root / "film-1a2b3c4d-verify-cut.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            debris = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            debris.mkdir()
            (debris / "sample_0.mkv").write_bytes(b"m" * 16)
            aged = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            os.utime(debris, (aged, aged))
            os.utime(debris / "sample_0.mkv", (aged, aged))
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                debris_findings = [
                    f for f in findings if f.issue == "stale probe scratch (crash debris?)"
                ]
                self.assertEqual(len(debris_findings), 1, "probe debris reports at 1 h")
        # and the anchored regex rejects the truncated adversarial shape
        # directly (no mkdtemp suffix after the marker)
        self.assertIsNone(
            service._VERIFY_NAME_RE.match("shrinkray-probe-a-1a2b3c4d-verify-9f8e7d6c-extra")
        )
        self.assertIsNone(
            service._VERIFY_NAME_RE.match(
                "shrinkray-probe-film-1a2b3c4d-verify-cut-0f0e0d0c-x7y8z9a1"
            )
        )
        self.assertIsNotNone(
            service._VERIFY_NAME_RE.match("shrinkray-probe-movie-1a2b3c4d-verify-x7y8z9a1")
        )

    def test_a_stem_containing_verify_keeps_the_probe_floor(self):
        """The marker is the KIND slot of the grammar, anchored: a movie
        whose STEM contains '-verify-' is a probe workdir and gets the
        probe floor - its debris reports after 1 h, not 6 h (round-5
        finding 3, measured defect)."""

        from shrinkray import service
        from shrinkray.engine.identity import probe_scratch_prefix

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "my-verify-movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            debris = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            debris.mkdir()
            (debris / "sample_0.mkv").write_bytes(b"m" * 16)
            aged = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            os.utime(debris, (aged, aged))
            os.utime(debris / "sample_0.mkv", (aged, aged))
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                debris_findings = [
                    f for f in findings if f.issue == "stale probe scratch (crash debris?)"
                ]
                self.assertEqual(len(debris_findings), 1, "probe debris reports at 1 h")
                self.assertRegex(debris_findings[0].detail or "", r"[0-9.]+ h ago")

    def test_a_set_but_missing_scratch_variable_falls_through(self):
        """A SET tempfile variable naming a missing dir falls through to the
        next variable (tempfile's own shape); none usable means the check is
        skipped - never a silent nothing-report on a real scratch elsewhere
        (round-8 finding 5)."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            real_scratch = root / "real-scratch"
            real_scratch.mkdir()
            debris = real_scratch / "shrinkray-probe-movie-1a2b3c4d-x7y8z9a1"
            debris.mkdir()
            (debris / "sample_0.mkv").write_bytes(b"m" * 16)
            aged = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            os.utime(debris, (aged, aged))
            os.utime(debris / "sample_0.mkv", (aged, aged))
            env = {k: v for k, v in os.environ.items() if k not in ("TMPDIR", "TEMP", "TMP")}
            env["TMPDIR"] = str(root / "does-not-exist")  # set, unusable
            env["TEMP"] = str(real_scratch)  # usable - must win
            with patch.dict(os.environ, env, clear=True):
                findings = service.doctor(self.connection)
                debris_findings = [
                    f for f in findings if f.issue == "stale probe scratch (crash debris?)"
                ]
                self.assertEqual(len(debris_findings), 1, "the usable variable's scratch is read")

    def test_a_workdir_vanishing_mid_report_is_not_a_finding(self):
        """A workdir removed between the root listing and its walk yields no
        members and no stats: gone is healthy - the phantom finding (age
        ~487,000 h from newest=0.0, exit 1 on a healthy host) is closed
        (round-10 finding 1, measured repro; this test pins the guard the
        round-11 review demanded - it fails without the newest-is-None
        skip)."""

        from shrinkray import service
        from shrinkray.engine.identity import probe_scratch_prefix

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            ghost = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            ghost.mkdir()
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                # the workdir vanishes BETWEEN the root listing (iterdir ran
                # and returned the ghost) and the walk (rglob): remove it
                # inside the first rglob call, the reviewer's exact window
                real_rglob = Path.rglob

                def vanishing_rglob(self, pattern):
                    ghost.rmdir()
                    return real_rglob(self, pattern)

                with patch.object(Path, "rglob", vanishing_rglob):
                    findings = service.doctor(self.connection)
                self.assertEqual(
                    [f for f in findings if f.issue == "stale probe scratch (crash debris?)"],
                    [],
                )

    def test_doctor_scratch_check_skips_without_a_configured_root(self):
        """A stateless CLI run has no configured scratch (no TMPDIR): the
        check is skipped, never a walk of the OS temp (issue #440)."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            env = {k: v for k, v in os.environ.items() if k not in ("TMPDIR", "TEMP", "TMP")}
            with patch.dict(os.environ, env, clear=True):
                findings = service.doctor(self.connection)
        self.assertEqual(findings, [])

    def test_doctor_scratch_check_ignores_unrelated_entries(self):
        """Only scratch-workdir grammars are findings; other scratch
        content (a user's own files) is never listed."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(self.connection, self._record(str(movie)))
            scratch = root / "scratch"
            scratch.mkdir()
            (scratch / "my-own-notes").mkdir()
            from shrinkray.engine.identity import probe_scratch_prefix

            probe_debris = scratch / "shrinkray-probe-x-abcdef12-x7y8z9a1"
            probe_debris.mkdir()
            verify_debris = scratch / (probe_scratch_prefix(movie, kind="verify") + "x7y8z9a1")
            verify_debris.mkdir()
            (scratch / "metadata_quality_1").mkdir()
            (scratch / "not_a_dir_shrinkray-probe-y").write_bytes(b"f")
            # age the workdirs past THEIR floors (a fresh one is a LIVE
            # run's workdir, correctly not reported; the verify floor is 6 h)
            probe_old = time.time() - 2 * service.SCRATCH_STALE_SECONDS
            verify_old = time.time() - 2 * service.SCRATCH_VERIFY_STALE_SECONDS
            for debris_dir, old in (
                (probe_debris, probe_old),
                (verify_debris, verify_old),
                (scratch / "metadata_quality_1", probe_old),
            ):
                os.utime(debris_dir, (old, old))
                for child in debris_dir.iterdir():
                    os.utime(child, (old, old))
            with patch.dict(os.environ, {"TMPDIR": str(scratch)}):
                findings = service.doctor(self.connection)
                debris = [f for f in findings if f.issue == "stale probe scratch (crash debris?)"]
                self.assertEqual(len(debris), 3)
                self.assertTrue(all("my-own-notes" not in f.movie for f in debris))
                self.assertTrue(all("not_a_dir" not in f.movie for f in debris))
                # the non-directory prefix match is not listed...
                self.assertFalse(
                    any(f.movie.endswith("not_a_dir_shrinkray-probe-y") for f in debris)
                )
                # ...and still exists (nothing was touched)
                self.assertTrue((scratch / "not_a_dir_shrinkray-probe-y").exists())

    def test_doctor_reports_vanished_outputs(self):
        """An encode row whose output_file no longer exists is a finding."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            file_id = db.upsert_file(self.connection, self._record(str(movie)))
            db.add_encode(
                self.connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                1000,
                400,
                60.0,
                output_file=str(root / "enc" / "deleted.mkv"),
            )
            findings = service.doctor(self.connection)
            issues = [f.issue for f in findings]
            self.assertIn("encode output vanished", issues)

    def test_doctor_silence_on_a_restored_original(self):
        """A restored original is history, not a vanished output (issue
        #706): an applied own-path row whose file's size no longer matches
        the row's output_size gets no finding from doctor."""

        from shrinkray import service
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 8)
            db.upsert_file(self.connection, self._record(str(movie)))
            service.record_quality_results(
                self.connection,
                movie,
                QualityResult(
                    input=movie,
                    output=root / ".shrinkray-x" / "movie.mkv",
                    success=True,
                    target_vmaf=96.0,
                    chosen_crf=21,
                    achieved_vmaf=95.5,
                    input_size=8,
                    output_size=400,
                ),
                config_helper.Conf(),
                final_output=movie,
            )
            row = self.connection.execute(
                "SELECT output_file, output_size, outcome FROM encodes ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(row["output_file"], str(movie))
            self.assertEqual(row["outcome"], "applied")
            # the restore: the original's bytes are back at the path - a
            # different size than the row's output_size
            movie.write_bytes(b"restored original")
            findings = service.doctor(self.connection)
            self.assertEqual([f for f in findings if f.movie == str(movie)], [])

    def test_output_claim_is_current_classifies_the_restored_original(self):
        """The predicate behind doctor's silence (issue #706): an applied
        own-path row is current only when the actual size matches the
        recorded output_size - a mismatch is a restored original."""

        self.assertTrue(
            db.output_claim_is_current("applied", "/lib/movie.mkv", "/lib/movie.mkv", 400, 400)
        )
        # the restored original: own path, applied, but the bytes differ
        self.assertFalse(
            db.output_claim_is_current("applied", "/lib/movie.mkv", "/lib/movie.mkv", 400, 17)
        )
        # nothing at the path is not a current claim either
        self.assertFalse(
            db.output_claim_is_current("applied", "/lib/movie.mkv", "/lib/movie.mkv", 400, None)
        )
        # a discarded attempt's claim is never current, even at the same size
        self.assertFalse(
            db.output_claim_is_current("discarded", "/lib/movie.mkv", "/lib/movie.mkv", 400, 400)
        )
        # an out-of-place claim cannot be identity-checked against its file row
        self.assertFalse(
            db.output_claim_is_current("applied", "/lib/enc/movie.mkv", "/lib/movie.mkv", 400, 400)
        )

    def test_doctor_probe_all_detects_corruption(self):
        """--probe-all ffprobes every row: a file that exists but does not
        probe is reported as unprobeable; a probeable one is silent."""

        from shrinkray import service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            junk = root / "junk.mkv"
            junk.write_bytes(b"not a movie")
            db.upsert_file(self.connection, self._record(str(junk)))
            with mock.patch("shrinkray.service.probe_duration", return_value=None):
                findings = service.doctor(self.connection, probe_all=True)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].issue, "unprobeable (corrupt/truncated?)")

    @long_missing
    def test_prune_missing_scoped(self):
        # a scan of one root must not wipe the history of files outside it
        # (real tmp paths: fictional drives are relative paths on linux/CI)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "library"
            other = Path(tmp).resolve() / "elsewhere"
            root.mkdir()
            other.mkdir()
            id_inside = db.upsert_file(self.connection, self._record(str(root / "a.mkv")))
            db.add_encode(self.connection, id_inside, "p", "svt_av1", 1, 1, 0.0)
            id_outside = db.upsert_file(self.connection, self._record(str(other / "b.mkv")))
            db.add_encode(self.connection, id_outside, "p", "svt_av1", 2, 1, 50.0)

            # scan of root finds only a.mkv, scope limits pruning to that root
            existing = {str(root / "a.mkv")}
            result = db.prune_missing(self.connection, existing, scope=str(root))
            self.assertEqual(result.pruned, 0)  # b.mkv is outside the scope => kept
            self.assertEqual(result.flagged, 0)  # ...and outside => not even flagged
            self.assertIsNotNone(db.get_file_by_path(self.connection, other / "b.mkv"))
            self.assertEqual(len(db.get_encodes_for_file(self.connection, id_outside)), 1)

            # a.mkv is inside the scope and on disk => kept as well
            self.assertIsNotNone(db.get_file_by_path(self.connection, root / "a.mkv"))

            # a file inside the scope that vanished is flagged first, then pruned
            db.upsert_file(self.connection, self._record(str(root / "gone.mkv")))
            result = db.prune_missing(self.connection, existing, scope=str(root))
            self.assertEqual(result.flagged, 1)
            for _ in range(db.MISSING_GRACE - 1):
                result = db.prune_missing(self.connection, existing, scope=str(root))
            self.assertEqual(result.pruned, 1)
            self.assertIsNone(db.get_file_by_path(self.connection, root / "gone.mkv"))

    @long_missing
    def test_prune_missing_spares_a_neighbour_whose_name_starts_the_same(self):
        # "TV" is a text prefix of "TV Shows", not its parent (issue #875)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "TV"
            neighbour = Path(tmp).resolve() / "TV Shows"
            ids = {}
            for movie in (root / "a.mkv", root / "gone.mkv", neighbour / "b.mkv"):
                ids[movie.name] = db.upsert_file(self.connection, self._record(str(movie)))
                db.add_encode(self.connection, ids[movie.name], "p", "svt_av1", 2, 1, 50.0)

            for _ in range(db.MISSING_GRACE):
                result = db.prune_missing(self.connection, {str(root / "a.mkv")}, scope=str(root))
                kept = db.get_file_by_path(self.connection, neighbour / "b.mkv")
                self.assertIsNotNone(kept)
                self.assertEqual(kept["missing_scans"], 0)

            self.assertEqual(result.pruned, 1)  # gone.mkv, the only one below the scope
            self.assertIsNone(db.get_file_by_path(self.connection, root / "gone.mkv"))
            self.assertEqual(len(db.get_encodes_for_file(self.connection, ids["b.mkv"])), 1)


class TestInPlaceAuditTrail(unittest.TestCase):
    """An in-place encode row must describe the artifact's real location
    (issue #232): the row was written with the per-run staging path, which
    the run deletes on exit - so `doctor` reported every in-place encode as
    vanished, the generation chain never linked, and a batch never resumed.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"x" * 8)
        self.connection = db.connect(self.root / "meta.db")

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def _result(self, output: Path) -> "object":
        from shrinkray.engine.plan import QualityResult

        return QualityResult(
            input=self.movie,
            output=output,
            success=True,
            target_vmaf=96.0,
            chosen_crf=21,
            achieved_vmaf=95.5,
            input_size=800,
            output_size=400,
        )

    def test_the_row_records_the_artifacts_real_location(self) -> None:
        """In place, the row's output_file is the source's own path."""
        from shrinkray import service

        service.record_quality_results(
            self.connection,
            self.movie,
            self._result(self.root / ".shrinkray-x/movie.mkv"),
            config_helper.Conf(),
            final_output=self.movie,
        )
        row = self.connection.execute(
            "SELECT output_file FROM encodes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["output_file"], str(self.movie))

    def test_the_generation_chain_links_an_in_place_reencode(self) -> None:
        """A second in-place encode of the same path is generation 2: the
        swap made the file BE the first encode's output, so the ancestry
        identity (issue #647) holds - the file's size matches the row's
        recorded output."""
        from shrinkray import service

        service.record_quality_results(
            self.connection,
            self.movie,
            self._result(self.root / ".shrinkray-x/movie.mkv"),
            config_helper.Conf(),
            final_output=self.movie,
        )
        # the swap: the artifact took the source's path (the mocked encode
        # skips it; the real flow's file IS the recorded output now)
        self.movie.write_bytes(b"x" * 400)
        # the second encode reads the file at its post-swap size
        from shrinkray.engine.plan import QualityResult

        second = service.record_quality_results(
            self.connection,
            self.movie,
            QualityResult(
                input=self.movie,
                output=self.root / ".shrinkray-y/movie.mkv",
                success=True,
                target_vmaf=96.0,
                chosen_crf=20,
                achieved_vmaf=95.8,
                input_size=400,
                output_size=300,
            ),
            config_helper.Conf(),
            final_output=self.movie,
        )
        row = self.connection.execute(
            "SELECT generation FROM encodes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["generation"], 2)
        self.assertTrue(second.encoded)

    def test_a_declined_swap_clears_the_row(self) -> None:
        """A swap that is refused leaves the row recording 'discarded'.

        The encode lives in a staging directory the run deletes on exit; a
        row pointing at it is the false 'encode output vanished' finding.
        """
        from shrinkray import service

        encode_id = service.save_encode(
            self.connection,
            self.movie,
            "VMAF>96",
            "svt_av1",
            800,
            400,
            output_file=str(self.movie),
        )
        db.set_encode_output(self.connection, encode_id, None)
        row = self.connection.execute(
            "SELECT output_file FROM encodes WHERE id = ?", (encode_id,)
        ).fetchone()
        self.assertIsNone(row["output_file"])


class TestAFolderThatIsAwayForOneStart(unittest.TestCase):
    """Issue #874: a start with the backlog on scans the library three times, so
    a folder that is not mounted yet used up the whole grace within one start."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "library"
        self.db_file = Path(self.tmp.name) / "metadata.db"
        self.movie = self.root / "B" / "B.mkv"
        connection = db.connect(self.db_file)
        self.addCleanup(connection.close)
        self.connection = connection
        for movie in (self.root / "A" / "A.mkv", self.movie):
            movie.parent.mkdir(parents=True)
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the witness (#586)
            # as a scan leaves it, so that no scan here probes it
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie, mtime=0, size=16, name=movie.stem, category="C", duration_raw=60.0
                ),
            )
            file_id = db.get_file_by_path(connection, movie)["id"]
            db.add_encode(connection, file_id, "p", "svt_av1", 32, 16, 50.0)

    def _start(self) -> None:
        """One start of the server: its three jobs run in the real worker."""
        from shrinkray.server import app as app_module

        state = app_module.AppState(self.db_file)
        try:
            kinds = app_module.auto_backlog(state, [self.root], enabled=True)
            self.assertEqual(kinds, ["scan", "plan", "encode"])
            # what the jobs do with a file that is there is not the subject
            with (
                patch("shrinkray.engine.plan.decide_quality", side_effect=OSError("not here")),
                patch("shrinkray.server.jobs.encode_window_open", return_value=True),
            ):
                for _ in kinds:
                    state.worker._run_one()
            self.assertEqual(state.queue.queued_jobs(), [])
        finally:
            state.shutdown()

    def _known(self) -> tuple[int | None, int]:
        """The misses on record for the file (None: no row), and its encodes."""
        row = db.get_file_by_path(self.connection, self.movie)
        encodes = self.connection.execute(
            "SELECT COUNT(*) FROM encodes WHERE output_size = 16"
        ).fetchone()[0]
        return (None if row is None else row["missing_scans"], encodes)

    def test_the_history_of_its_files_survives(self) -> None:
        folder, aside = self.movie.parent, self.root.parent / "aside"
        for shape in ("missing", "empty", "unreadable"):
            with self.subTest(shape):
                if shape == "unreadable":
                    if not hasattr(os, "geteuid") or os.geteuid() == 0:
                        self.skipTest("permission bits do not keep this user out")
                    folder.chmod(0)
                else:
                    folder.rename(aside)
                    if shape == "empty":
                        folder.mkdir()
                try:
                    self._start()
                    # all three jobs missed the file
                    self.assertEqual(self._known(), (db.MISSING_GRACE, 2))
                finally:
                    if shape == "unreadable":
                        folder.chmod(0o755)
                    else:
                        if shape == "empty":
                            folder.rmdir()
                        aside.rename(folder)
                self._start()
                self.assertEqual(self._known(), (0, 2))

    def _watcher_pass(self, root: Path, extensions: list[str] | None = None) -> None:
        """One pass of the watcher; paused, so that it encodes nothing."""
        with (
            patch.object(watch, "WATCH_LOCK_FILE", Path(self.tmp.name) / "watch.lock"),
            patch.object(watch, "pause_reason", return_value="a manual encode"),
        ):
            watch.watch([root], None, once=True, db_file=self.db_file, extensions=extensions)

    def test_a_file_that_is_gone_for_good_leaves_the_library(self) -> None:
        self.movie.unlink()
        self._start()
        grace_days_pass(self.connection)
        self._watcher_pass(self.root)
        self._start()
        self.assertEqual(self._known(), (None, 1))

    def test_a_later_start_without_the_folder_has_the_whole_grace_again(self) -> None:
        """No scan ran while the folder was back, but the watcher saw it."""
        folder, aside = self.movie.parent, self.root.parent / "aside"
        folder.rename(aside)
        self._start()
        aside.rename(folder)
        self._watcher_pass(self.root)
        self.assertEqual(self._known(), (0, 2))
        grace_days_pass(self.connection)
        folder.rename(aside)
        self._start()
        self.assertEqual(self._known(), (db.MISSING_GRACE, 2))

    def test_the_watcher_finds_only_what_a_scan_would_find(self) -> None:
        """Otherwise a file that the library leaves out would never leave it."""
        folder, aside = self.movie.parent, self.root.parent / "aside"
        folder.rename(aside)
        self._start()
        aside.rename(folder)
        for root, extensions in ((self.root, [".mp4"]), (self.root / "A", [".mkv"])):
            with self.subTest(root=root.name, extensions=extensions):
                self._watcher_pass(root, extensions)
                self.assertEqual(self._known(), (db.MISSING_GRACE, 2))

    def test_a_locked_database_does_not_end_the_watcher(self) -> None:
        with (
            patch.object(db, "missing_paths", side_effect=sqlite3.OperationalError("locked")),
            patch.object(watch, "log_error") as logged,
        ):
            self._watcher_pass(self.root)
        logged.assert_called_once()


class TestInterruptedJobResume(unittest.TestCase):
    """Issue #622: a shutdown or crash interruption is its own state and the
    next boot resumes the same row without app.auto_backlog. An operator cancel
    is never resumed; a stage row is history; a resume cap stops a crash loop."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_file = Path(self.tmp.name) / "metadata.db"

    def _seed(
        self,
        kind: jobs.JobKind,
        payload: dict,
        *,
        state: str,
        result: dict | None = None,
        started_at: str | None = None,
    ) -> int:
        connection = db.connect(self.db_file)
        try:
            queue = JobQueue(connection)
            job = queue.enqueue(jobs.Job(kind=kind, payload=payload))
            connection.execute(
                "UPDATE jobs SET state = ?, started_at = ?, result = ? WHERE id = ?",
                (
                    state,
                    started_at,
                    json.dumps(result) if result is not None else None,
                    job.id,
                ),
            )
            connection.commit()
        finally:
            connection.close()
        return job.id

    def _boot(self):
        from shrinkray.server import app as app_module

        state = app_module.AppState(self.db_file)
        self.addCleanup(state.shutdown)
        return state

    def test_a_shutdown_row_is_re_queued_with_its_id_and_clean_bookkeeping(self) -> None:
        """The same row is re-queued: its id is kept, the terminal
        bookkeeping is cleared, and a finished attempt leaves error NULL."""
        job_id = self._seed(
            jobs.JobKind.SCAN,
            {"path": str(Path(self.tmp.name) / "movies")},
            state="running",
            started_at="2026-01-01 00:00:00",
        )
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [job_id])
        queued = state.queue.get(job_id)
        self.assertEqual(queued.id, job_id)
        self.assertEqual(queued.state, jobs.JobState.QUEUED)
        self.assertIsNone(queued.error)
        self.assertIsNone(queued.finished_at)
        self.assertIsNone(queued.started_at)
        taken = state.queue.take_next()
        self.assertEqual(taken.id, job_id)
        with mock.patch(
            "shrinkray.server.jobs.execute_scan",
            return_value={"movies": 0, "categories": 0, "errors": []},
        ):
            state.worker._execute(taken)
        finished = state.queue.get(job_id)
        self.assertEqual(finished.state, jobs.JobState.DONE)
        self.assertIsNone(finished.error)

    def test_an_operator_cancelled_row_does_not_resume(self) -> None:
        connection = db.connect(self.db_file)
        try:
            queue = JobQueue(connection)
            job = queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
            self.assertTrue(queue.cancel(job.id))
        finally:
            connection.close()
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [])
        reloaded = state.queue.get(job.id)
        self.assertEqual(reloaded.state, jobs.JobState.CANCELLED)

    def test_the_resumed_row_is_taken_before_a_newer_queued_row(self) -> None:
        job_id = self._seed(
            jobs.JobKind.SCAN,
            {"path": "/library"},
            state="running",
            started_at="2026-01-01 00:00:00",
        )
        connection = db.connect(self.db_file)
        try:
            newer = JobQueue(connection).enqueue(
                jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": ["/newer"]})
            )
        finally:
            connection.close()
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [job_id])
        first = state.queue.take_next()
        second = state.queue.take_next()
        self.assertEqual(first.id, job_id)
        self.assertEqual(second.id, newer.id)

    def test_a_resumed_row_dedupes_against_the_boot_backlog(self) -> None:
        """Issue #626: the resumed scan has the backlog's kind and payload,
        so the backlog keeps it instead of enqueueing a second one."""
        from shrinkray.server import app as app_module

        root = Path(self.tmp.name) / "library"
        root.mkdir()
        job_id = self._seed(
            jobs.JobKind.SCAN,
            {"paths": [str(root)]},
            state="running",
            started_at="2026-01-01 00:00:00",
        )
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [job_id])
        self.assertEqual(app_module.auto_backlog(state, [root], enabled=True), ["plan", "encode"])
        scans = [job for job in state.queue.queued_jobs() if job.kind is jobs.JobKind.SCAN]
        self.assertEqual([job.id for job in scans], [job_id])

    def test_an_interrupted_stage_row_is_not_re_queued(self) -> None:
        job_id = self._seed(
            jobs.JobKind.CRF_SEARCH,
            {"paths": ["/m/a.mkv"], "pipeline": "plan"},
            state="running",
            started_at="2026-01-01 00:00:00",
        )
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [])
        reloaded = state.queue.get(job_id)
        self.assertEqual(reloaded.state, jobs.JobState.INTERRUPTED)
        self.assertIsNone(state.queue.take_next())

    def test_a_crash_loop_accumulates_the_resume_count_and_then_stops(self) -> None:
        """Three hard-killed attempts prove the recovery merge preserves the
        ledger; the fourth boot hits the cap and leaves the row interrupted."""
        job_id = self._seed(
            jobs.JobKind.SCAN,
            {"path": "/library"},
            state="running",
            started_at="2026-01-01 00:00:00",
        )
        for expected in (1, 2, 3):
            state = self._boot()
            self.assertEqual(state.resume_interrupted_jobs(), [job_id])
            queued = state.queue.get(job_id)
            self.assertEqual(queued.result["resume_count"], expected)
            # the attempt is taken and the process dies before a terminal
            # write: the running row is the hard kill's leftover
            self.assertEqual(state.queue.take_next().id, job_id)
            state.shutdown()
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [])
        capped = state.queue.get(job_id)
        self.assertEqual(capped.state, jobs.JobState.INTERRUPTED)
        self.assertEqual(capped.result["resume_count"], 3)
        self.assertTrue(capped.result["resume_cap_reached"])

    def test_a_graceful_stop_preserves_the_resume_ledger(self) -> None:
        """The interrupted write itself must merge, not replace, the result:
        three docker-stop cycles accumulate the ledger and the cap fires."""
        from shrinkray.tools.process import Cancelled

        job_id = self._seed(
            jobs.JobKind.SCAN,
            {"path": "/library"},
            state="running",
            started_at="2026-01-01 00:00:00",
        )
        for expected in (1, 2, 3):
            state = self._boot()
            self.assertEqual(state.resume_interrupted_jobs(), [job_id])
            taken = state.queue.take_next()
            self.assertEqual(taken.id, job_id)
            state.worker._stop.set()
            with mock.patch(
                "shrinkray.server.jobs.execute_scan",
                side_effect=Cancelled("docker stop"),
            ):
                state.worker._execute(taken)
            interrupted = state.queue.get(job_id)
            self.assertEqual(interrupted.state, jobs.JobState.INTERRUPTED)
            self.assertEqual(interrupted.result["resume_count"], expected)
            state.shutdown()
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [])
        capped = state.queue.get(job_id)
        self.assertEqual(capped.state, jobs.JobState.INTERRUPTED)
        self.assertEqual(capped.result["resume_count"], 3)
        self.assertTrue(capped.result["resume_cap_reached"])

    def test_a_row_at_the_resume_cap_stays_interrupted(self) -> None:
        job_id = self._seed(
            jobs.JobKind.PLAN,
            {"paths": ["/library"]},
            state="interrupted",
            started_at="2026-01-01 00:00:00",
            result={"resumed_at": "2026-01-01 00:00:00", "resume_count": 3},
        )
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [])
        capped = state.queue.get(job_id)
        self.assertEqual(capped.state, jobs.JobState.INTERRUPTED)
        self.assertTrue(capped.result["resume_cap_reached"])
        self.assertIsNone(state.queue.take_next())

    def test_a_pending_cancel_request_wins_over_the_resume(self) -> None:
        from shrinkray.engine import pause

        job_id = self._seed(
            jobs.JobKind.PLAN,
            {"paths": ["/library"]},
            state="interrupted",
            started_at="2026-01-01 00:00:00",
            result={"resumed_at": "2026-01-01 00:00:00", "resume_count": 1},
        )
        request = pause.write_cancel_request(Path(self.tmp.name), job_id)
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [])
        cancelled = state.queue.get(job_id)
        self.assertEqual(cancelled.state, jobs.JobState.CANCELLED)
        self.assertFalse(request.exists())

    def test_a_hard_killed_running_row_is_recovered_and_resumed(self) -> None:
        """A process killed before its terminal write leaves the row running;
        the next boot marks it interrupted and re-queues it. The stale encode
        lock the killed process left is the expected busy-skip (guard_encodes
        raises at once, never waits), so the resumed attempt is expected to
        record a skipped outcome rather than a second writer; this test pins the
        recovery and resume, not the lock's own timing."""
        job_id = self._seed(
            jobs.JobKind.ENCODE,
            {"paths": ["/library/a.mkv"], "quality": True},
            state="running",
            started_at="2026-01-01 00:00:00",
        )
        state = self._boot()
        self.assertEqual(state.resume_interrupted_jobs(), [job_id])
        resumed = state.queue.get(job_id)
        self.assertEqual(resumed.state, jobs.JobState.QUEUED)
        self.assertEqual(resumed.result["resume_count"], 1)
        self.assertEqual(state.queue.take_next().id, job_id)


if __name__ == "__main__":
    unittest.main()


class TestStaleJobRecoveryAnnouncement(unittest.TestCase):
    """Issue #471: the boot announces every recovered row, one line each,
    naming the job id, its kind and its stored start time."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_recovered_row_is_announced(self) -> None:
        from shrinkray.logger import logger
        from shrinkray.server.app import AppState

        db_file = Path(self.tmp.name) / "recover.db"
        connection = db.connect(db_file)
        queue = JobQueue(connection)
        job = queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": ["D:/Movies"]}))
        connection.execute(
            "UPDATE jobs SET state = 'running', started_at = '2026-01-01 00:00:00', "
            "result = ? WHERE id = ?",
            (json.dumps({"resumed_at": "2026-01-01 00:00:00", "resume_count": 2}), job.id),
        )
        connection.commit()
        connection.close()
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            state = AppState(db_file)
            recovered = state.queue.get(job.id)
        finally:
            logger.remove(sink_id)
        state.shutdown()
        text = "".join(captured)
        self.assertIn(f"Recovering job #{job.id} (plan)", text, text)
        self.assertIn("interrupted by app restart", text)
        # issue #622: the row is interrupted, not failed, and the resume
        # ledger it already carried survives the recovery write
        self.assertEqual(recovered.state, jobs.JobState.INTERRUPTED)
        self.assertEqual(recovered.result["resume_count"], 2)
        self.assertEqual(recovered.result["interrupted_reason"], "interrupted by app restart")
