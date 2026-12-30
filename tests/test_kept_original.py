"""Issue #776: restoring an original is noticed and the operator can keep it.

A restored original used to be invisible to the running watcher (its old
identity stayed in the in-memory known set) and was re-encoded after a
restart. The operator's restore now records the kept version's bytes, the
watcher re-scans it within one poll, and neither plan nor encode touches it
until its bytes change.
"""

import io
import os
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from shrinkray import db
from shrinkray.engine import plan as engine_plan
from shrinkray.engine import watch as watch_mod
from shrinkray.replace import (
    RESTORE_ASIDE_SUFFIX,
    RestoreError,
    is_staging_path,
    restore_aside_path_for,
    retained_path_for,
)


def _watch_scan_data(movie: Path, root: Path) -> dict:
    from shrinkray.engine.scan import get_category

    return {
        "name": movie.stem,
        "category": get_category(movie, root),
        "duration": 600.0,
        "duration_raw": 600.0,
        "fps": 25.0,
        "codec": "h264",
        "bitrate": 1000,
        "aspect_ratio": "16:9",
        "dimensions": {"width": 1920, "height": 1080},
        "crop": None,
        "hdr": False,
        "other_codecs": "",
        "audio_languages": "",
        "hash": None,
    }


def _isolated_lock(stack: ExitStack, tmp: str) -> None:
    stack.enter_context(
        mock.patch.object(watch_mod, "WATCH_LOCK_FILE", Path(tmp) / "shrinkray_watch.lock")
    )
    stack.enter_context(mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40))
    stack.enter_context(mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0))


class TestKeptOriginalRecord(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.connection = db.connect(self.db_file)
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"O" * 1000)
        old = time.time() - 7200
        os.utime(self.movie, (old, old))

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_the_schema_has_the_version_keyed_record(self) -> None:
        self.assertGreaterEqual(db.SCHEMA_VERSION, 28)
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(kept_originals)").fetchall()
        }
        self.assertEqual(columns, {"path", "mtime", "size", "created_at"})

    def test_a_record_matches_the_bytes_it_was_made_for_and_clears_on_change(self) -> None:
        stat = self.movie.stat()
        db.record_kept_original(self.connection, self.movie, stat.st_mtime, stat.st_size)
        active = db.kept_original_active(self.connection, self.movie)
        self.assertIsNotNone(active)
        self.assertEqual(int(active["size"]), 1000)

        # same path, different bytes (and mtime): stale and cleared
        self.movie.write_bytes(b"N" * 800)
        new_old = time.time() - 3600
        os.utime(self.movie, (new_old, new_old))
        self.assertIsNone(db.kept_original_active(self.connection, self.movie))
        rows = self.connection.execute("SELECT * FROM kept_originals").fetchall()
        self.assertEqual(rows, [])

    def test_a_scan_of_changed_bytes_clears_the_record_but_a_matching_scan_keeps_it(self) -> None:
        stat = self.movie.stat()
        db.record_kept_original(self.connection, self.movie, stat.st_mtime, stat.st_size)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie, mtime=stat.st_mtime, size=stat.st_size, name="movie", category="C"
            ),
        )
        self.assertIsNotNone(db.kept_original_for(self.connection, self.movie))
        self.movie.write_bytes(b"N" * 800)
        new_stat = self.movie.stat()
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie,
                mtime=new_stat.st_mtime,
                size=new_stat.st_size,
                name="movie",
                category="C",
            ),
        )
        self.assertIsNone(db.kept_original_for(self.connection, self.movie))


class TestRestoreCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"S" * 400)  # the smaller version in place
        old = time.time() - 7200
        os.utime(self.movie, (old, old))
        self.retained = retained_path_for(self.movie)
        self.retained.write_bytes(b"O" * 1000)  # the original
        os.utime(self.retained, (old - 10, old - 10))
        connection = db.connect(self.db_file)
        try:
            db.add_retained(
                connection,
                self.movie,
                self.retained,
                encode_id=None,
                size_before=1000,
                size_after=400,
            )
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _invoke(self, *argv: str) -> tuple[object, str]:
        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)):
            result = CliRunner().invoke(app, list(argv))
        return result, out.getvalue()

    def test_restore_puts_the_original_back_and_keeps_the_smaller_version_aside(self) -> None:
        result, text = self._invoke(
            "retained", "restore", str(self.movie), "--db", str(self.db_file)
        )
        self.assertEqual(result.exit_code, 0, text)
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        self.assertFalse(self.retained.exists())
        aside = restore_aside_path_for(self.movie)
        self.assertTrue(aside.exists())
        self.assertEqual(aside.read_bytes(), b"S" * 400)
        self.assertIn(RESTORE_ASIDE_SUFFIX, aside.name)
        self.assertTrue(is_staging_path(aside, self.root))
        self.assertIn("operator kept original", text)
        from shrinkray import replace

        # a completed restore keeps the aside file beside a present source and
        # is not work for the recovery walk
        self.assertEqual(replace.recover_folder(self.root).resolved, {})

        connection = db.connect(self.db_file)
        try:
            row = db.kept_original_active(connection, self.movie)
            self.assertIsNotNone(row)
            self.assertEqual(int(row["size"]), 1000)
            self.assertEqual(float(row["mtime"]), self.movie.stat().st_mtime)
        finally:
            connection.close()

    def test_restore_accepts_the_retained_path_too(self) -> None:
        result, text = self._invoke(
            "retained", "restore", str(self.retained), "--db", str(self.db_file)
        )
        self.assertEqual(result.exit_code, 0, text)
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)

    def test_restore_without_an_original_names_what_is_missing(self) -> None:
        from loguru import logger

        self.retained.unlink()
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
        try:
            result, _text = self._invoke(
                "retained", "restore", str(self.movie), "--db", str(self.db_file)
            )
        finally:
            logger.remove(sink_id)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("no retained original", "".join(captured))
        self.assertEqual(self.movie.read_bytes(), b"S" * 400)

    def test_restore_resumes_after_a_crash_between_its_two_renames(self) -> None:
        from shrinkray import replace

        aside = restore_aside_path_for(self.movie)
        self.movie.rename(aside)  # crash after moving the smaller version aside
        report = replace.recover_folder(self.root)
        self.assertEqual(report.resolved.get(str(self.movie)), "restored the original")
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        self.assertEqual(aside.read_bytes(), b"S" * 400)
        self.assertFalse(self.retained.exists())

    def test_restore_leaves_the_file_alone_while_an_encoder_holds_the_folder(self) -> None:
        from shrinkray import service
        from shrinkray.engine.lock import guard_encodes, try_encode_slot

        connection = db.connect(self.db_file)
        try:
            with (
                guard_encodes(self.root, holder="rival"),
                self.assertRaises(RestoreError),
            ):
                service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertEqual(self.movie.read_bytes(), b"S" * 400)
            self.assertEqual(self.retained.read_bytes(), b"O" * 1000)
            self.assertIsNone(db.kept_original_for(connection, self.movie))
        finally:
            connection.close()


class TestEngineRespectsKeptOriginal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"O" * 1000)
        old = time.time() - 7200
        os.utime(self.movie, (old, old))
        connection = db.connect(self.db_file)
        try:
            stat = self.movie.stat()
            db.record_kept_original(connection, self.movie, stat.st_mtime, stat.st_size)
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_plan_skips_a_kept_original_without_probing_it(self) -> None:
        result = engine_plan.plan_quality(self.movie, db_file=self.db_file)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, engine_plan.KEPT_ORIGINAL_REASON)

    def test_encode_skips_a_kept_original_without_probing_it(self) -> None:
        from shrinkray.engine.pipeline import encode_with_quality

        result = encode_with_quality(self.movie, self.root / "out.mkv", db_file=self.db_file)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, engine_plan.KEPT_ORIGINAL_REASON)

    def test_changed_bytes_are_decided_again(self) -> None:
        self.movie.write_bytes(b"N" * 800)
        with (
            patch.object(engine_plan, "is_hdr_file", return_value=False),
            patch.object(engine_plan, "source_bit_depth", return_value=None),
            patch.object(engine_plan, "probe_duration_seconds", return_value=10.0),
        ):
            decision = engine_plan.decide_quality(self.movie, db_file=self.db_file)
        self.assertFalse(decision.eligible)
        self.assertEqual(decision.skipped_reason, "too short")


class TestWatcherNoticesRestoredOriginal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "library"
        self.root.mkdir()
        self.db_file = Path(self.tmp.name).resolve() / "meta.db"
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"O" * 1000)
        self.old = time.time() - 7200
        os.utime(self.movie, (self.old, self.old))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_restore_under_the_running_watch_loop_is_rescanned_and_not_re_encoded(self) -> None:
        from shrinkray import service
        from shrinkray.config import load_config
        from shrinkray.engine.lock import try_encode_slot

        queued: list[Path] = []
        scans: list[Path] = []
        records: list[object] = []

        def fake_scan(movie, root, config, db_file=None):
            scans.append(Path(movie))
            return _watch_scan_data(movie, root), None

        def fake_submit(movie: Path) -> bool:
            queued.append(Path(movie))
            # what an in-place encode job does: smaller output in place,
            # original retained, the catalog row rewritten for the output
            retained = retained_path_for(movie)
            movie.rename(retained)
            movie.write_bytes(b"S" * 400)
            out_stat = movie.stat()
            connection = db.connect(self.db_file)
            try:
                db.add_retained(connection, movie, retained, None, 1000, 400)
                db.upsert_file(
                    connection,
                    db.MovieRecord(
                        path=movie,
                        mtime=out_stat.st_mtime,
                        size=out_stat.st_size,
                        name="movie",
                        category="C",
                    ),
                )
            finally:
                connection.close()
            return True

        def record_outcome(movie, result, final_output):
            records.append(result)
            connection = db.connect(self.db_file)
            try:
                service.record_quality_results(
                    connection, movie, result, load_config(), final_output=final_output
                )
            finally:
                connection.close()
            return None

        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                # the operator restores the original while the watcher runs
                connection = db.connect(self.db_file)
                try:
                    service.restore_retained(
                        connection,
                        self.movie,
                        claim_folder=lambda folder: try_encode_slot(folder, "test-restore"),
                    )
                finally:
                    connection.close()
            elif sleeps >= 2 and stop_event is not None:
                stop_event.set()

        stack = ExitStack()
        with (
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
            mock.patch("shrinkray.engine.watch.probe_duration_seconds", return_value=600.0),
            mock.patch("shrinkray.engine.watch.find_handbrake", return_value="hb"),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=fake_sleep),
        ):
            _isolated_lock(stack, self.tmp.name)
            with stack:
                watch_mod.watch(
                    [self.root],
                    None,
                    once=False,
                    poll_interval=0.01,
                    stop_event=stop,
                    db_file=self.db_file,
                    submit=fake_submit,
                    record=record_outcome,
                    load_config=load_config,
                )

        # both passes ran; the restored original was re-scanned within the loop
        self.assertEqual(scans, [self.movie, self.movie])
        connection = db.connect(self.db_file)
        try:
            row = connection.execute(
                "SELECT size, mtime, codec FROM files WHERE path = ?", (str(self.movie),)
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(int(row["size"]), 1000)
            self.assertEqual(float(row["mtime"]), self.old)
            encode_row = connection.execute(
                "SELECT outcome, outcome_reason FROM encodes ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(encode_row)
            self.assertEqual(encode_row["outcome"], "skipped")
            self.assertEqual(encode_row["outcome_reason"], engine_plan.KEPT_ORIGINAL_REASON)
        finally:
            connection.close()
        # only the first pass queued an encode; the restored original did not
        self.assertEqual(queued, [self.movie])
        self.assertEqual([r.skipped_reason for r in records], [engine_plan.KEPT_ORIGINAL_REASON])
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        aside = restore_aside_path_for(self.movie)
        self.assertTrue(aside.exists())
        self.assertEqual(aside.read_bytes(), b"S" * 400)


class TestDoctorSurfacesKeptOriginal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"O" * 1000)
        old = time.time() - 7200
        os.utime(self.movie, (old, old))
        connection = db.connect(self.db_file)
        try:
            stat = self.movie.stat()
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie,
                    mtime=stat.st_mtime,
                    size=stat.st_size,
                    name="movie",
                    category="C",
                ),
            )
            db.record_kept_original(connection, self.movie, stat.st_mtime, stat.st_size)
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_doctor_names_it_without_calling_the_library_unhealthy(self) -> None:
        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray import service
        from shrinkray.__main__ import app

        out = io.StringIO()
        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)),
        ):
            result = CliRunner().invoke(app, ["doctor", "--db", str(self.db_file)])
        text = out.getvalue()
        self.assertEqual(result.exit_code, 0, text)
        self.assertIn("operator kept original", text)
        self.assertIn(str(self.movie), text)
        connection = db.connect(self.db_file)
        try:
            self.assertEqual(service.doctor(connection), [])
            self.assertEqual(
                [k.path for k in service.kept_originals(connection)], [str(self.movie)]
            )
            # the stat no longer matches: the record is gone from the report
            self.movie.write_bytes(b"N" * 800)
            self.assertEqual(service.kept_originals(connection), [])
            self.assertIsNone(db.kept_original_for(connection, self.movie))
        finally:
            connection.close()
