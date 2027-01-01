"""Issue #776: restoring an original is noticed and the operator can keep it.

A restored original used to be invisible to the running watcher (its old
identity stayed in the in-memory known set) and was re-encoded after a
restart. The operator's restore now records the kept version's bytes, the
watcher re-scans it within one poll, and neither plan nor encode touches it
until its bytes change.
"""

import errno
import io
import os
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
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
    restore_marker_path_for,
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


class _RestoreCrash(BaseException):
    """Stands for the process dying between a restore's two renames."""


@contextmanager
def _crash_on_second_rename() -> Iterator[None]:
    """Lets `restore_original` do its first rename, then stops it like a kill."""
    from shrinkray import replace

    real_rename = os.rename
    renames = 0

    def rename(source: object, destination: object) -> None:
        nonlocal renames
        renames += 1
        if renames == 2:
            raise _RestoreCrash
        real_rename(source, destination)

    with patch.object(replace.os, "rename", side_effect=rename):
        yield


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
        self.assertGreaterEqual(db.SCHEMA_VERSION, 30)
        columns = {
            row["name"]
            for row in self.connection.execute("PRAGMA table_info(kept_originals)").fetchall()
        }
        self.assertEqual(columns, {"path", "mtime", "size", "created_at"})

    def test_a_record_matches_the_bytes_it_was_made_for_and_is_inactive_on_change(self) -> None:
        stat = self.movie.stat()
        db.record_kept_original(self.connection, self.movie, stat.st_mtime, stat.st_size)
        active = db.kept_original_active(self.connection, self.movie)
        self.assertIsNotNone(active)
        self.assertEqual(int(active["size"]), 1000)

        # same path, different bytes (and mtime): stale, so the record is
        # inactive; the read-only lookup does not delete it, the next scan of
        # the changed bytes clears it (`upsert_file`)
        self.movie.write_bytes(b"N" * 800)
        new_old = time.time() - 3600
        os.utime(self.movie, (new_old, new_old))
        self.assertIsNone(db.kept_original_active(self.connection, self.movie))
        rows = self.connection.execute("SELECT * FROM kept_originals").fetchall()
        self.assertEqual(len(rows), 1)

    def test_the_readonly_lookup_reads_an_existing_database_without_migrating(self) -> None:
        import sqlite3

        stat = self.movie.stat()
        db.record_kept_original(self.connection, self.movie, stat.st_mtime, stat.st_size)
        self.connection.close()
        self.assertTrue(db.kept_original_active_in(self.db_file, self.movie))
        corrupt = self.root / "corrupt.db"
        corrupt.write_bytes(b"not a sqlite database")
        with self.assertRaises(sqlite3.Error):
            db.kept_original_active_in(corrupt, self.movie)
        # a database that predates the table has no record, no error
        old = self.root / "old.db"
        raw = sqlite3.connect(old)
        try:
            raw.execute("CREATE TABLE schema_version (version INTEGER)")
            raw.commit()
        finally:
            raw.close()
        self.assertFalse(db.kept_original_active_in(old, self.movie))
        self.connection = db.connect(self.db_file)

    def test_a_cleanly_closed_wal_database_opens_readonly_without_write_access(self) -> None:
        self.connection.close()
        stat = self.movie.stat()
        seed = db.connect(self.db_file)
        try:
            db.record_kept_original(seed, self.movie, stat.st_mtime, stat.st_size)
        finally:
            seed.close()
        try:
            wal = Path(f"{self.db_file}-wal")
            shm = Path(f"{self.db_file}-shm")
            self.assertFalse(wal.exists())
            self.assertFalse(shm.exists())
            self.assertTrue(db.kept_original_active_in(self.db_file, self.movie))
            self.assertFalse(wal.exists())
            self.assertFalse(shm.exists())
            if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0:
                self.root.chmod(0o555)
                try:
                    self.assertTrue(db.kept_original_active_in(self.db_file, self.movie))
                finally:
                    self.root.chmod(0o755)
        finally:
            self.connection = db.connect(self.db_file)

    def test_a_leftover_shm_without_a_wal_opens_readonly_without_write_access(self) -> None:
        self.connection.close()
        stat = self.movie.stat()
        seed = db.connect(self.db_file)
        try:
            db.record_kept_original(seed, self.movie, stat.st_mtime, stat.st_size)
        finally:
            seed.close()
        shm = Path(f"{self.db_file}-shm")
        shm.write_bytes(b"")
        try:
            wal = Path(f"{self.db_file}-wal")
            self.assertFalse(wal.exists())
            if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0:
                self.root.chmod(0o555)
                try:
                    self.assertTrue(db.kept_original_active_in(self.db_file, self.movie))
                finally:
                    self.root.chmod(0o755)
            else:
                self.assertTrue(db.kept_original_active_in(self.db_file, self.movie))
            self.assertFalse(wal.exists())
        finally:
            shm.unlink(missing_ok=True)
            self.connection = db.connect(self.db_file)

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

    def test_a_stale_scan_after_the_restored_row_does_not_drop_the_kept_record(self) -> None:
        small = time.time() - 7200
        self.movie.write_bytes(b"S" * 400)
        os.utime(self.movie, (small, small))
        small_stat = self.movie.stat()
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie,
                mtime=small_stat.st_mtime,
                size=small_stat.st_size,
                name="movie",
                category="C",
            ),
        )
        self.movie.write_bytes(b"O" * 1000)
        restored = time.time() - 3600
        os.utime(self.movie, (restored, restored))
        restored_stat = self.movie.stat()
        db.record_kept_original(
            self.connection, self.movie, restored_stat.st_mtime, restored_stat.st_size
        )
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie,
                mtime=restored_stat.st_mtime,
                size=restored_stat.st_size,
                name="movie",
                category="C",
            ),
        )
        self.assertIsNotNone(db.kept_original_active(self.connection, self.movie))
        # a late scan that read the pre-restore smaller file writes after the
        # restored row: the kept row survives while the disk still holds 1000 B
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie,
                mtime=small_stat.st_mtime,
                size=small_stat.st_size,
                name="movie",
                category="C",
            ),
        )
        self.assertIsNotNone(db.kept_original_active(self.connection, self.movie))
        # the next scan of the restored bytes puts the catalog back on them,
        # and a scan of changed bytes then clears the row
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie,
                mtime=restored_stat.st_mtime,
                size=restored_stat.st_size,
                name="movie",
                category="C",
            ),
        )
        self.assertIsNotNone(db.kept_original_active(self.connection, self.movie))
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

    def test_a_refused_restore_creates_no_missing_parent_folder(self) -> None:
        from shrinkray import service

        missing = self.root / "no-such-dir" / "film.mkv"
        connection = db.connect(self.db_file)
        try:
            with self.assertRaises(RestoreError):
                service.restore_retained(
                    connection,
                    missing,
                    claim_folder=lambda folder: (_ for _ in ()).throw(
                        AssertionError("the folder must not be claimed")
                    ),
                )
        finally:
            connection.close()
        self.assertFalse((self.root / "no-such-dir").exists())

    def test_a_restore_that_cannot_write_its_marker_leaves_the_source_alone(self) -> None:
        from shrinkray import replace

        restore_marker_path_for(self.movie).mkdir()
        with self.assertRaisesRegex(RestoreError, "is in the way .*move it away"):
            replace.restore_original(self.movie)
        self.assertEqual(self.movie.read_bytes(), b"S" * 400)
        self.assertEqual(self.retained.read_bytes(), b"O" * 1000)

    def test_a_restore_marker_on_a_full_disk_names_the_cause_and_the_step(self) -> None:
        from shrinkray import replace

        with (
            patch.object(
                replace.os,
                "open",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
            self.assertRaisesRegex(RestoreError, "free some space"),
        ):
            replace.restore_original(self.movie)
        self.assertEqual(self.movie.read_bytes(), b"S" * 400)
        self.assertEqual(self.retained.read_bytes(), b"O" * 1000)

    def test_a_restore_reports_a_marker_it_could_not_remove(self) -> None:
        from shrinkray import replace

        aside = restore_aside_path_for(self.movie)
        marker = restore_marker_path_for(self.movie)
        with (
            patch.object(replace, "_discard_restore_marker", return_value=False),
            self.assertRaisesRegex(
                RestoreError, "the original was restored, but the restore marker"
            ),
        ):
            replace.restore_original(self.movie)
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        self.assertEqual(aside.read_bytes(), b"S" * 400)
        self.assertTrue(marker.exists())

    def test_a_stale_scan_between_record_and_rename_does_not_drop_the_record(self) -> None:
        from shrinkray import replace, service
        from shrinkray.engine.lock import try_encode_slot

        small = self.movie.stat()
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie,
                    mtime=small.st_mtime,
                    size=small.st_size,
                    name="movie",
                    category="C",
                ),
            )
        finally:
            connection.close()
        real = replace.restore_original

        def restore_after_stale_scan(source: Path, **kwargs: object) -> Path | None:
            other = db.connect(self.db_file)
            try:
                db.upsert_file(
                    other,
                    db.MovieRecord(
                        path=source,
                        mtime=small.st_mtime,
                        size=small.st_size,
                        name="movie",
                        category="C",
                    ),
                )
            finally:
                other.close()
            return real(source)

        connection = db.connect(self.db_file)
        try:
            with patch("shrinkray.service.restore_in_place", side_effect=restore_after_stale_scan):
                outcome = service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertEqual(outcome.source_path, self.movie)
            self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
            active = db.kept_original_active(connection, self.movie)
            self.assertIsNotNone(active)
            self.assertEqual(int(active["size"]), 1000)
        finally:
            connection.close()

    def test_restore_resumes_after_a_crash_between_its_two_renames(self) -> None:
        from shrinkray import replace

        aside = restore_aside_path_for(self.movie)
        with self.assertRaises(_RestoreCrash), _crash_on_second_rename():
            replace.restore_original(self.movie)
        self.assertFalse(self.movie.exists())
        self.assertTrue(restore_marker_path_for(self.movie).exists())
        report = replace.recover_folder(self.root)
        self.assertEqual(report.resolved.get(str(self.movie)), "restored the original")
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        self.assertEqual(aside.read_bytes(), b"S" * 400)
        self.assertFalse(self.retained.exists())
        self.assertFalse(restore_marker_path_for(self.movie).exists())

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

    def test_a_lookup_between_record_and_rename_does_not_drop_the_record(self) -> None:
        """The record is written inside the slot before the renames; a
        concurrent lookup in that window is read-only and must not delete it."""
        from shrinkray import replace, service
        from shrinkray.engine.lock import try_encode_slot

        real = replace.restore_original
        lookups: list[object] = []

        def restore_with_lookup(source: Path, **kwargs: object) -> Path | None:
            connection = db.connect(self.db_file)
            try:
                lookups.append(db.kept_original_active(connection, source))
            finally:
                connection.close()
            return real(source)

        connection = db.connect(self.db_file)
        try:
            with patch("shrinkray.service.restore_in_place", side_effect=restore_with_lookup):
                outcome = service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertEqual(outcome.source_path, self.movie)
            self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
            # during the window the record was not active (the source still
            # held the smaller version) and the lookup left it in place
            self.assertEqual(lookups, [None])
            active = db.kept_original_active(connection, self.movie)
            self.assertIsNotNone(active)
            self.assertEqual(int(active["size"]), 1000)
        finally:
            connection.close()

    def test_a_refused_restore_leaves_an_existing_active_record_intact(self) -> None:
        from shrinkray import service
        from shrinkray.engine.lock import try_encode_slot

        connection = db.connect(self.db_file)
        try:
            old = time.time() - 7200
            self.movie.write_bytes(b"O" * 1000)
            os.utime(self.movie, (old, old))
            stat = self.movie.stat()
            db.record_kept_original(connection, self.movie, stat.st_mtime, stat.st_size)
            before = db.kept_original_for(connection, self.movie)
            assert before is not None
            restore_aside_path_for(self.movie).write_bytes(b"S" * 400)
            with self.assertRaises(RestoreError):
                service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            after = db.kept_original_for(connection, self.movie)
            assert after is not None
            self.assertEqual(
                (float(after["mtime"]), int(after["size"]), str(after["created_at"])),
                (float(before["mtime"]), int(before["size"]), str(before["created_at"])),
            )
            self.assertIsNotNone(db.kept_original_active(connection, self.movie))
            self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        finally:
            connection.close()

    def test_an_aside_created_before_the_renames_is_refused_and_the_record_restored(self) -> None:
        from shrinkray import service
        from shrinkray.engine.lock import try_encode_slot

        aside = restore_aside_path_for(self.movie)
        real_record = db.record_kept_original

        def record_then_aside(connection, path, mtime, size, **kwargs):
            real_record(connection, path, mtime, size, **kwargs)
            aside.write_bytes(b"X" * 80)

        connection = db.connect(self.db_file)
        try:
            stat = self.movie.stat()
            db.record_kept_original(connection, self.movie, stat.st_mtime, stat.st_size)
            before = db.kept_original_for(connection, self.movie)
            assert before is not None
            with (
                patch("shrinkray.service.db.record_kept_original", side_effect=record_then_aside),
                self.assertRaisesRegex(RestoreError, "already exists"),
            ):
                service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertEqual(self.movie.read_bytes(), b"S" * 400)
            self.assertTrue(self.retained.exists())
            self.assertEqual(self.retained.read_bytes(), b"O" * 1000)
            self.assertEqual(aside.read_bytes(), b"X" * 80)
            after = db.kept_original_for(connection, self.movie)
            assert after is not None
            self.assertEqual(
                (float(after["mtime"]), int(after["size"]), str(after["created_at"])),
                (float(before["mtime"]), int(before["size"]), str(before["created_at"])),
            )
        finally:
            connection.close()

    def test_a_retained_original_replaced_after_the_record_is_refused_and_the_record_restored(
        self,
    ) -> None:
        from shrinkray import service
        from shrinkray.engine.lock import try_encode_slot

        real_record = db.record_kept_original

        def record_then_replace(connection, path, mtime, size, **kwargs):
            real_record(connection, path, mtime, size, **kwargs)
            self.retained.write_bytes(b"X" * 1100)
            replacement = time.time() - 3600
            os.utime(self.retained, (replacement, replacement))

        connection = db.connect(self.db_file)
        try:
            stat = self.movie.stat()
            db.record_kept_original(connection, self.movie, stat.st_mtime, stat.st_size)
            before = db.kept_original_for(connection, self.movie)
            assert before is not None
            with (
                patch("shrinkray.service.db.record_kept_original", side_effect=record_then_replace),
                self.assertRaisesRegex(RestoreError, "changed while the restore was starting"),
            ):
                service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertEqual(self.movie.read_bytes(), b"S" * 400)
            self.assertEqual(self.retained.read_bytes(), b"X" * 1100)
            after = db.kept_original_for(connection, self.movie)
            assert after is not None
            self.assertEqual(
                (float(after["mtime"]), int(after["size"]), str(after["created_at"])),
                (float(before["mtime"]), int(before["size"]), str(before["created_at"])),
            )
            self.assertIsNotNone(db.kept_original_active(connection, self.movie))
        finally:
            connection.close()

    def test_a_retained_original_with_the_same_size_but_a_new_mtime_is_refused(self) -> None:
        from shrinkray import service
        from shrinkray.engine.lock import try_encode_slot

        real_record = db.record_kept_original

        def record_then_touch(connection, path, mtime, size, **kwargs):
            real_record(connection, path, mtime, size, **kwargs)
            replacement = time.time() - 3600
            os.utime(self.retained, (replacement, replacement))

        connection = db.connect(self.db_file)
        try:
            with (
                patch("shrinkray.service.db.record_kept_original", side_effect=record_then_touch),
                self.assertRaisesRegex(RestoreError, "changed while the restore was starting"),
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

    def test_the_refusal_quotes_the_retry_command_for_the_film_path(self) -> None:
        import shlex

        from shrinkray import service
        from shrinkray.engine.lock import try_encode_slot

        movie = self.root / "Night's Train (2009) - 1080p.mkv"
        movie.write_bytes(b"S" * 400)
        retained = retained_path_for(movie)
        retained.write_bytes(b"O" * 1000)
        old = time.time() - 7200
        os.utime(movie, (old, old))
        os.utime(retained, (old - 10, old - 10))
        real_record = db.record_kept_original

        def record_then_replace(connection, path, mtime, size, **kwargs):
            real_record(connection, path, mtime, size, **kwargs)
            retained.write_bytes(b"X" * 1100)
            replacement = time.time() - 3600
            os.utime(retained, (replacement, replacement))

        connection = db.connect(self.db_file)
        try:
            with (
                patch("shrinkray.service.db.record_kept_original", side_effect=record_then_replace),
                self.assertRaises(RestoreError) as raised,
            ):
                service.restore_retained(
                    connection,
                    movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
        finally:
            connection.close()
        message = str(raised.exception)
        self.assertIn(
            f"then run shrinkray retained restore {shlex.quote(str(movie))} again to restore",
            message,
        )
        command = message.split("then run ", 1)[1].split(" again to restore", 1)[0]
        self.assertEqual(shlex.split(command), ["shrinkray", "retained", "restore", str(movie)])
        self.assertNotIn(str(retained), command)

    def test_an_overlapping_restore_refused_by_the_slot_keeps_the_record(self) -> None:
        from shrinkray import replace, service
        from shrinkray.engine.lock import try_encode_slot

        real = replace.restore_original

        def restore_while_second_attempt(source: Path, **kwargs: object) -> Path | None:
            connection = db.connect(self.db_file)
            try:
                with self.assertRaises(RestoreError):
                    service.restore_retained(
                        connection,
                        self.movie,
                        claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                    )
            finally:
                connection.close()
            return real(source)

        connection = db.connect(self.db_file)
        try:
            with patch(
                "shrinkray.service.restore_in_place", side_effect=restore_while_second_attempt
            ):
                outcome = service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertEqual(outcome.source_path, self.movie)
            self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
            self.assertIsNotNone(db.kept_original_active(connection, self.movie))
        finally:
            connection.close()

    def test_a_half_restored_state_keeps_the_new_record_for_recovery(self) -> None:
        from shrinkray import replace, service
        from shrinkray.engine.lock import try_encode_slot

        connection = db.connect(self.db_file)
        try:
            with self.assertRaises(_RestoreCrash), _crash_on_second_rename():
                service.restore_retained(
                    connection,
                    self.movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertFalse(self.movie.exists())
            self.assertTrue(restore_marker_path_for(self.movie).exists())
            row = db.kept_original_for(connection, self.movie)
            assert row is not None
            self.assertEqual(int(row["size"]), 1000)
            report = replace.recover_folder(self.root)
            self.assertEqual(report.resolved.get(str(self.movie)), "restored the original")
            self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
            self.assertFalse(restore_marker_path_for(self.movie).exists())
            self.assertIsNotNone(db.kept_original_active(connection, self.movie))
        finally:
            connection.close()

    def test_restore_refuses_a_directory_or_non_regular_original(self) -> None:
        from shrinkray import replace, service
        from shrinkray.engine.lock import try_encode_slot

        folder = self.root / "director"
        folder.mkdir()
        (folder / "keep.txt").write_bytes(b"x")
        replace.retained_path_for(folder).write_bytes(b"O" * 1000)
        connection = db.connect(self.db_file)
        try:
            with self.assertRaises(RestoreError):
                service.restore_retained(
                    connection,
                    folder,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertTrue(folder.is_dir())
            self.assertTrue((folder / "keep.txt").exists())
            self.assertTrue(replace.retained_path_for(folder).exists())

            other = self.root / "other.mkv"
            other.write_bytes(b"S" * 400)
            replace.retained_path_for(other).mkdir()
            with self.assertRaises(RestoreError):
                service.restore_retained(
                    connection,
                    other,
                    claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
                )
            self.assertEqual(other.read_bytes(), b"S" * 400)
            self.assertTrue(replace.retained_path_for(other).is_dir())
            self.assertIsNone(db.kept_original_for(connection, other))
        finally:
            connection.close()

    def test_restore_follows_a_symbolic_link_to_its_target(self) -> None:
        from shrinkray import replace

        library = self.root / "library"
        target_dir = self.root / "target"
        library.mkdir()
        target_dir.mkdir()
        target = target_dir / "film.mkv"
        target.write_bytes(b"S" * 400)
        old = time.time() - 7200
        os.utime(target, (old, old))
        target_retained = retained_path_for(target)
        target_retained.write_bytes(b"O" * 1000)
        os.utime(target_retained, (old - 10, old - 10))
        link = library / "film.mkv"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are not available")
        connection = db.connect(self.db_file)
        try:
            db.add_retained(
                connection,
                target,
                target_retained,
                encode_id=None,
                size_before=1000,
                size_after=400,
            )
        finally:
            connection.close()
        self.assertEqual(replace.resolve_restore_paths(link), (target, target_retained))
        self.assertEqual(
            replace.resolve_restore_paths(library / "film.mkv.shrinkray-original"),
            (target, target_retained),
        )
        result, text = self._invoke("retained", "restore", str(link), "--db", str(self.db_file))
        self.assertEqual(result.exit_code, 0, text)
        self.assertEqual(target.read_bytes(), b"O" * 1000)
        self.assertTrue(link.is_symlink())
        self.assertFalse(target_retained.exists())
        self.assertEqual(restore_aside_path_for(target).read_bytes(), b"S" * 400)
        connection = db.connect(self.db_file)
        try:
            self.assertIsNotNone(db.kept_original_active(connection, target))
            self.assertIsNotNone(db.kept_original_active(connection, link))
        finally:
            connection.close()

    def test_restore_without_a_database_names_the_manual_fallback(self) -> None:
        from loguru import logger

        missing = self.root / "none.db"
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
        try:
            result, _text = self._invoke(
                "retained", "restore", str(self.movie), "--db", str(missing)
            )
        finally:
            logger.remove(sink_id)
        self.assertEqual(result.exit_code, 1)
        message = "".join(captured)
        self.assertIn("not found", message)
        self.assertIn("by hand", message)
        self.assertIn(".shrinkray-original", message)
        self.assertFalse(missing.exists())

    def test_restore_reports_a_failed_kept_record_write(self) -> None:
        import sqlite3

        from loguru import logger

        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
        try:
            with patch(
                "shrinkray.service.db.record_kept_original",
                side_effect=sqlite3.OperationalError("database or disk is full"),
            ):
                result, _text = self._invoke(
                    "retained", "restore", str(self.movie), "--db", str(self.db_file)
                )
        finally:
            logger.remove(sink_id)
        self.assertEqual(result.exit_code, 1)
        message = "".join(captured)
        self.assertIn("could not be written", message)
        self.assertIn("database or disk is full", message)
        self.assertEqual(self.movie.read_bytes(), b"S" * 400)
        self.assertTrue(self.retained.exists())
        connection = db.connect(self.db_file)
        try:
            self.assertIsNone(db.kept_original_for(connection, self.movie))
        finally:
            connection.close()


class TestStaleRestoreAsideDoesNotResurrect(unittest.TestCase):
    """Issue #1034: an old `.shrinkray-previous` beside a later re-encode's
    `.shrinkray-original` is not an interrupted restore."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.movie = self.root / "movie.mkv"
        self.retained = retained_path_for(self.movie)
        # production chronology: the original film exists before any encode's
        # output (the smaller version later put aside) is created
        self.retained.write_bytes(b"O" * 1000)
        self.movie.write_bytes(b"S" * 400)
        small = self.movie.stat()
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
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie,
                    mtime=small.st_mtime,
                    size=small.st_size,
                    name="movie",
                    category="C",
                ),
            )
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _restore_then_reencode_then_delete(self) -> Path:
        from shrinkray import replace, service
        from shrinkray.engine.lock import try_encode_slot

        connection = db.connect(self.db_file)
        try:
            service.restore_retained(
                connection,
                self.movie,
                claim_folder=lambda folder: try_encode_slot(folder, "test-restore"),
            )
        finally:
            connection.close()
        marker = restore_marker_path_for(self.movie)
        self.assertFalse(marker.exists())
        aside = restore_aside_path_for(self.movie)
        staged = self.root / "encoded.mkv"
        staged.write_bytes(b"N" * 300)
        replace.swap(self.movie, staged)
        self.assertFalse(marker.exists())
        self.movie.unlink()
        return aside

    def test_an_old_aside_and_a_later_retained_original_do_not_resurrect_a_deleted_film(
        self,
    ) -> None:
        from shrinkray import replace, service
        from shrinkray.engine.lock import try_encode_slot

        aside = self._restore_then_reencode_then_delete()
        self.assertFalse(replace.restore_interrupted(self.movie))
        self.assertEqual(replace.recover(self.movie), "source missing with its original retained")
        self.assertFalse(self.movie.exists())
        self.assertEqual(self.retained.read_bytes(), b"O" * 1000)
        self.assertEqual(aside.read_bytes(), b"S" * 400)
        self.assertEqual(replace.recover_folder(self.root).resolved, {})
        report = replace.recover_directory(
            self.root, claim_folder=lambda folder: try_encode_slot(folder, "swap-recovery")
        )
        self.assertEqual(report.resolved, {})
        self.assertFalse(self.movie.exists())
        self.assertEqual(self.retained.read_bytes(), b"O" * 1000)
        connection = db.connect(self.db_file)
        try:
            with patch("shrinkray.service.stale_scratch_findings", return_value=[]):
                findings = service.doctor(connection)
        finally:
            connection.close()
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertEqual(finding.issue, "source missing, original retained")
        self.assertIsNone(finding.command)
        detail = finding.detail or ""
        self.assertNotIn("restore stopped between its two renames", detail)
        self.assertNotIn("finish an interrupted restore", detail)
        self.assertFalse(self.movie.exists())

    def test_a_genuine_interrupted_restore_with_its_aside_still_recovers(self) -> None:
        from shrinkray import replace

        aside = restore_aside_path_for(self.movie)
        with self.assertRaises(_RestoreCrash), _crash_on_second_rename():
            replace.restore_original(self.movie)
        marker = restore_marker_path_for(self.movie)
        self.assertTrue(replace.is_staging_path(marker, self.root))
        self.assertTrue(replace.restore_interrupted(self.movie))
        self.assertEqual(
            replace.recover_folder(self.root).resolved.get(str(self.movie)),
            "restored the original",
        )
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        self.assertEqual(aside.read_bytes(), b"S" * 400)
        self.assertFalse(self.retained.exists())
        self.assertFalse(marker.exists())

    def test_a_marker_left_by_a_finished_restore_does_not_mark_a_later_swap(self) -> None:
        from shrinkray import replace

        aside = restore_aside_path_for(self.movie)
        with (
            patch.object(replace, "_discard_restore_marker", side_effect=_RestoreCrash),
            self.assertRaises(_RestoreCrash),
        ):
            replace.restore_original(self.movie)  # crash before clearing the marker
        marker = restore_marker_path_for(self.movie)
        self.assertTrue(marker.exists())
        self.assertEqual(self.movie.read_bytes(), b"O" * 1000)
        staged = self.root / "encoded.mkv"
        staged.write_bytes(b"N" * 300)
        replace.swap(self.movie, staged)
        self.assertFalse(marker.exists())
        self.movie.unlink()
        self.assertFalse(replace.restore_interrupted(self.movie))
        self.assertEqual(replace.recover(self.movie), "source missing with its original retained")
        self.assertEqual(self.retained.read_bytes(), b"O" * 1000)
        self.assertEqual(aside.read_bytes(), b"S" * 400)


class TestEngineRespectsKeptOriginal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        # named as the instance database the stateless CLI resolves beside
        # $SHRINKRAY_CONFIG (else ./metadata.db)
        self.db_file = self.root / "metadata.db"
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

    def test_plan_and_encode_without_db_check_the_existing_instance_database(self) -> None:
        from shrinkray.engine.pipeline import encode_with_quality

        with patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(self.root / "config.json")}):
            plan = engine_plan.plan_quality(self.movie)
            self.assertFalse(plan.success)
            self.assertEqual(plan.skipped_reason, engine_plan.KEPT_ORIGINAL_REASON)
            encoded = encode_with_quality(self.movie, self.root / "out.mkv")
            self.assertFalse(encoded.success)
            self.assertEqual(encoded.skipped_reason, engine_plan.KEPT_ORIGINAL_REASON)
        self.assertFalse((self.root / "out.mkv").exists())

    def test_the_cli_plan_without_db_leaves_a_kept_original_alone(self) -> None:
        import io

        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        out = io.StringIO()
        with (
            patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(self.root / "config.json")}),
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.__main__.scan_movies", return_value=({}, [self.movie], [])),
            patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)),
        ):
            result = CliRunner().invoke(app, ["plan", str(self.movie)])
        self.assertEqual(result.exit_code, 0, out.getvalue())
        self.assertIn(engine_plan.KEPT_ORIGINAL_REASON, out.getvalue())

    def test_an_unreadable_database_leaves_the_file_alone(self) -> None:
        from shrinkray.engine.pipeline import encode_with_quality

        corrupt = self.root / "corrupt.db"
        corrupt.write_bytes(b"not a sqlite database")
        self.assertEqual(
            engine_plan.kept_original_skip(self.movie, corrupt),
            engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
        )
        with patch.object(engine_plan, "is_hdr_file", side_effect=AssertionError("probed")):
            plan = engine_plan.plan_quality(self.movie, db_file=corrupt)
        self.assertFalse(plan.success)
        self.assertEqual(plan.skipped_reason, engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        self.assertIn("could not be read", plan.error)
        encoded = encode_with_quality(self.movie, self.root / "out.mkv", db_file=corrupt)
        self.assertFalse(encoded.success)
        self.assertEqual(encoded.skipped_reason, engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        with patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(self.root / "config.json")}):
            # the same fail-closed rule for the stateless fallback database
            (self.root / "metadata.db").write_bytes(b"not a sqlite database")
            self.assertEqual(
                engine_plan.kept_original_skip(self.movie, None),
                engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
            )

    def test_an_unreadable_database_directory_fails_closed(self) -> None:
        """Issue #1036: a stat that fails for a reason other than absence must
        report the lookup as failed, not treat the database as absent."""
        state = self.root / "state"
        state.mkdir()
        db_file = state / "metadata.db"
        connection = db.connect(db_file)
        try:
            stat = self.movie.stat()
            db.record_kept_original(connection, self.movie, stat.st_mtime, stat.st_size)
        finally:
            connection.close()
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("POSIX permission bits, and root ignores them")
        state.chmod(0o000)
        try:
            self.assertEqual(
                engine_plan.kept_original_skip(self.movie, db_file),
                engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
            )
            with patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(state / "config.json")}):
                self.assertEqual(
                    engine_plan.kept_original_skip(self.movie, None),
                    engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
                )
        finally:
            state.chmod(0o755)

    def test_a_stat_error_other_than_absence_is_not_a_missing_database(self) -> None:
        real_stat = Path.stat

        def denied_stat(path, *args, **kwargs):
            if path == self.db_file:
                raise PermissionError(13, "Permission denied", str(path))
            return real_stat(path, *args, **kwargs)

        # patch Path.stat, not os.stat: on Python 3.10 pathlib binds os.stat
        # through _NormalAccessor at import time, so patching os.stat never
        # reaches Path.stat() there
        with patch.object(Path, "stat", denied_stat):
            self.assertEqual(
                engine_plan.kept_original_skip(self.movie, self.db_file),
                engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
            )
            with patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(self.root / "config.json")}):
                self.assertEqual(
                    engine_plan.kept_original_skip(self.movie, None),
                    engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
                )

    def test_a_database_path_that_cannot_be_statted_fails_closed(self) -> None:
        # pathlib's is_file() returned False for a ValueError (embedded NUL);
        # the stat-based lookup must fail closed instead of raising
        self.assertEqual(
            engine_plan.kept_original_skip(self.movie, Path("a\x00b")),
            engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
        )

    def test_a_non_regular_path_is_no_record(self) -> None:
        directory = self.root / "not-a-database"
        directory.mkdir()
        self.assertIsNone(engine_plan.kept_original_skip(self.movie, directory))

    def test_a_missing_database_is_still_no_record(self) -> None:
        missing = self.root / "missing"
        self.assertIsNone(engine_plan.kept_original_skip(self.movie, missing / "metadata.db"))
        # ENOTDIR: a path component is not a directory, so nothing is there
        self.assertIsNone(engine_plan.kept_original_skip(self.movie, self.movie / "metadata.db"))
        with patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(missing / "config.json")}):
            self.assertIsNone(engine_plan.kept_original_skip(self.movie, None))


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
                    from_swap=True,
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

    def test_a_changed_too_short_file_is_decided_once_across_passes(self) -> None:
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie, mtime=self.old, size=1000, name="movie", category="C"
                ),
            )
        finally:
            connection.close()
        # the file is replaced by a clip below the minimum: a changed identity
        self.movie.write_bytes(b"S" * 400)
        changed = self.old - 100.0
        os.utime(self.movie, (changed, changed))
        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 3 and stop_event is not None:
                stop_event.set()

        submitted: list[Path] = []
        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=10.0) as probe,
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
                    submit=submitted.append,
                )
        self.assertEqual(probe.call_count, 1, "the too-short decision ran once, not every pass")
        self.assertEqual(submitted, [])

    def test_a_changed_film_scanned_by_another_process_is_queued(self) -> None:
        """A catalog row written by a scan or plan is not a decision (#776 review).

        Replacing a film and running `shrinkray plan --db` before the watcher's
        next pass updates the film's catalog row. The watcher must still see
        the changed bytes as a new question and queue the film (invariant 9).
        """
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie, mtime=self.old, size=1000, name="movie", category="C"
                ),
            )
        finally:
            connection.close()
        submitted: list[Path] = []
        stop = threading.Event()
        sleeps = 0

        def fake_scan(movie, root, config, db_file=None):
            return _watch_scan_data(movie, root), None

        def replace_and_scan() -> None:
            self.movie.write_bytes(b"N" * 500)
            new = self.old - 100.0
            os.utime(self.movie, (new, new))
            connection = db.connect(self.db_file)
            try:
                db.upsert_file(
                    connection,
                    db.MovieRecord(
                        path=self.movie, mtime=new, size=500, name="movie", category="C"
                    ),
                )
            finally:
                connection.close()

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 1:
                # the operator replaces the film and a plan run scans it into
                # the catalog before the watcher's next open pass
                replace_and_scan()
            elif sleeps >= 2 and stop_event is not None:
                stop_event.set()

        stack = ExitStack()
        with (
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=600.0),
            mock.patch.object(watch_mod, "find_handbrake", return_value="hb"),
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
                    submit=submitted.append,
                )
        self.assertEqual(submitted, [self.movie])

    def test_sync_adopts_only_a_catalog_row_that_a_swap_wrote(self) -> None:
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=1.0, size=1000, name="movie", category="C"),
            )
        finally:
            connection.close()
        path = str(self.movie.resolve())
        old_catalog = f"{path}:1.0:1000"
        changed = f"{path}:2.0:500"
        known = {changed}
        reconciled = {path: old_catalog}
        # the catalog row is unchanged: the watcher's own identity for the
        # skipped changed file is not reset
        watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, {changed})
        self.assertEqual(reconciled, {path: old_catalog})

        # a swap rewrites the row to the file it put in place: its output
        # identity is adopted so the swapped-in file is not reconsidered
        self.movie.write_bytes(b"S" * 400)
        os.utime(self.movie, (3.0, 3.0))
        connection = db.connect(self.db_file)
        try:
            db.add_retained(
                connection,
                self.movie,
                retained_path_for(self.movie),
                None,
                1000,
                400,
            )
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=3.0, size=400, name="movie", category="C"),
                from_swap=True,
            )
        finally:
            connection.close()
        watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, {f"{path}:3.0:400"})

        # a scan or plan row for changed bytes (no swap wrote it) is not
        # adopted: the old identity stays and the changed file is queued
        self.movie.write_bytes(b"N" * 300)
        os.utime(self.movie, (4.0, 4.0))
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=4.0, size=300, name="movie", category="C"),
            )
        finally:
            connection.close()
        watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, {f"{path}:3.0:400"})

        # a scan row with different bytes of the SAME size as the swap output
        # is not the swap's output either (issue #1037)
        self.movie.write_bytes(b"D" * 400)
        os.utime(self.movie, (5.0, 5.0))
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=5.0, size=400, name="movie", category="C"),
            )
        finally:
            connection.close()
        watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, {f"{path}:3.0:400"})

    def test_sync_adopts_the_swap_output_after_an_unchanged_scan_rewrote_its_row(self) -> None:
        """Issue #1037: a scan row of the unchanged swap output keeps the mark,
        so the watcher still adopts its own output instead of requeueing it."""
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie, mtime=self.old, size=1000, name="movie", category="C"
                ),
            )
            self.movie.write_bytes(b"S" * 400)
            os.utime(self.movie, (3.0, 3.0))
            db.add_retained(
                connection,
                self.movie,
                retained_path_for(self.movie),
                None,
                1000,
                400,
            )
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=3.0, size=400, name="movie", category="C"),
                from_swap=True,
            )
            # a scan of the unchanged output rewrites the row without the flag
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=3.0, size=400, name="movie", category="C"),
            )
            self.assertTrue(db.is_swapped_in(connection, self.movie))
        finally:
            connection.close()
        path = str(self.movie.resolve())
        original = f"{path}:{self.old}:1000"
        output = f"{path}:3.0:400"
        known = {original}
        reconciled = {path: original}
        watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, {output})
        self.assertEqual(reconciled, {path: output})

    def test_sync_records_an_untracked_catalog_row_without_a_disk_read(self) -> None:
        """Issue #1037: a row for a path the watcher tracks nothing for is
        recorded as reconciled without stat'ing the disk, so it is not looked
        up again every pass."""
        other = self.root / "other.mkv"
        other.write_bytes(b"X" * 50)
        os.utime(other, (2.0, 2.0))
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(path=other, mtime=2.0, size=50, name="other", category="C"),
            )
        finally:
            connection.close()
        path = str(other.resolve())
        known: set[str] = set()
        reconciled: dict[str, str] = {}
        with mock.patch.object(watch_mod, "_identity", side_effect=OSError("read")):
            watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, set())
        self.assertEqual(reconciled, {path: f"{path}:2.0:50"})

    def test_sync_retries_a_catalog_change_after_a_transient_identity_read_error(self) -> None:
        """Issue #1037: an unreadable disk must not reconcile the changed row."""
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie, mtime=self.old, size=1000, name="movie", category="C"
                ),
            )
        finally:
            connection.close()
        path = str(self.movie.resolve())
        original = f"{path}:{self.old}:1000"
        output = f"{path}:{self.old - 100.0}:400"
        known = {original}
        reconciled = {path: original}
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie,
                    mtime=self.old - 100.0,
                    size=400,
                    name="movie",
                    category="C",
                ),
            )
        finally:
            connection.close()
        with mock.patch.object(watch_mod, "_identity", side_effect=OSError("share unavailable")):
            watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, {original})
        self.assertEqual(
            reconciled, {path: original}, "a failed identity read is retried next pass"
        )
        # the share is readable again with the old/original bytes on disk
        watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, set())
        self.assertEqual(reconciled, {path: output})
        self.assertEqual(watch_mod.find_new_movies(self.root, [".mkv"], known), [self.movie])

    def test_sync_forgets_a_stale_identity_so_a_restored_original_is_seen(self) -> None:
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=3.0, size=400, name="movie", category="C"),
            )
        finally:
            connection.close()
        path = str(self.movie.resolve())
        original = f"{path}:{self.old}:1000"
        known = {original}
        # the catalog row still names the encode's output row while the
        # restored original is back on disk: the old identity must not filter
        # the restored bytes out of the next pass
        reconciled = {path: original}
        watch_mod._sync_known_from_db(known, self.db_file, reconciled)
        self.assertEqual(known, set())

    def _seed_stale_kept(self) -> None:
        """A restored original whose catalog row still holds the encode."""
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(path=self.movie, mtime=1.0, size=400, name="movie", category="C"),
            )
            db.record_kept_original(connection, self.movie, self.old, 1000)
        finally:
            connection.close()

    def _record_callback(self, records: list[object]) -> object:
        from shrinkray import service
        from shrinkray.config import load_config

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

        return record_outcome

    def _assert_catalog_refreshed_and_skipped(self) -> None:
        connection = db.connect(self.db_file)
        try:
            row = connection.execute(
                "SELECT size, mtime FROM files WHERE path = ?", (str(self.movie.resolve()),)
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

    def test_a_failed_scan_of_a_kept_original_is_retried_next_pass(self) -> None:
        from shrinkray.config import load_config

        self._seed_stale_kept()
        scans: list[Path] = []
        records: list[object] = []
        calls = 0

        def fake_scan(movie, root, config, db_file=None):
            nonlocal calls
            scans.append(Path(movie))
            calls += 1
            if calls == 1:
                raise OSError("transient read error")
            return _watch_scan_data(movie, root), None

        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2 and stop_event is not None:
                stop_event.set()

        stack = ExitStack()
        with (
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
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
                    record=self._record_callback(records),
                    load_config=load_config,
                )
        self.assertEqual(scans, [self.movie, self.movie])
        self.assertEqual([r.skipped_reason for r in records], [engine_plan.KEPT_ORIGINAL_REASON])
        self._assert_catalog_refreshed_and_skipped()

    def test_a_failed_skip_record_of_a_kept_original_is_retried_next_pass(self) -> None:
        import sqlite3

        from shrinkray import service
        from shrinkray.config import load_config

        self._seed_stale_kept()
        scans: list[Path] = []
        records: list[object] = []
        calls = 0

        def fake_scan(movie, root, config, db_file=None):
            scans.append(Path(movie))
            return _watch_scan_data(movie, root), None

        def flaky_record(movie, result, final_output):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sqlite3.OperationalError("database is locked")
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
            if sleeps >= 3 and stop_event is not None:
                stop_event.set()

        stack = ExitStack()
        with (
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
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
                    record=flaky_record,
                    load_config=load_config,
                )
        self.assertEqual(scans, [self.movie])
        self.assertEqual(calls, 2)
        self.assertEqual([r.skipped_reason for r in records], [engine_plan.KEPT_ORIGINAL_REASON])
        self._assert_catalog_refreshed_and_skipped()

    def test_a_matching_catalog_row_without_a_skip_row_gets_the_skip_recorded(self) -> None:
        from shrinkray.config import load_config

        connection = db.connect(self.db_file)
        try:
            file_id = db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie, mtime=self.old, size=1000, name="movie", category="C"
                ),
            )
            db.add_encode(connection, file_id, "VMAF>96.0", "svt_av1", 1000, 400, 60.0)
            db.record_kept_original(connection, self.movie, self.old, 1000)
        finally:
            connection.close()
        scans: list[Path] = []
        records: list[object] = []

        def fake_scan(movie, root, config, db_file=None):
            scans.append(Path(movie))
            return _watch_scan_data(movie, root), None

        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2 and stop_event is not None:
                stop_event.set()

        stack = ExitStack()
        with (
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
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
                    record=self._record_callback(records),
                    load_config=load_config,
                )
        self.assertEqual(scans, [])
        self.assertEqual([r.skipped_reason for r in records], [engine_plan.KEPT_ORIGINAL_REASON])
        self._assert_catalog_refreshed_and_skipped()

    def test_a_kept_original_is_refreshed_while_the_watcher_is_paused(self) -> None:
        from shrinkray.config import load_config

        self._seed_stale_kept()
        scans: list[Path] = []
        records: list[object] = []

        def fake_scan(movie, root, config, db_file=None):
            scans.append(Path(movie))
            return _watch_scan_data(movie, root), None

        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2 and stop_event is not None:
                stop_event.set()

        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "pause_reason", return_value="paused by operator"),
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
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
                    record=self._record_callback(records),
                    load_config=load_config,
                )
        self.assertEqual(scans, [self.movie])
        self.assertEqual([r.skipped_reason for r in records], [engine_plan.KEPT_ORIGINAL_REASON])
        self._assert_catalog_refreshed_and_skipped()

    def test_a_kept_original_is_refreshed_outside_the_encode_window(self) -> None:
        from shrinkray.config import load_config

        self._seed_stale_kept()
        scans: list[Path] = []
        records: list[object] = []

        def fake_scan(movie, root, config, db_file=None):
            scans.append(Path(movie))
            return _watch_scan_data(movie, root), None

        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2 and stop_event is not None:
                stop_event.set()

        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "encode_window_open", return_value=False),
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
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
                    record=self._record_callback(records),
                    load_config=load_config,
                )
        self.assertEqual(scans, [self.movie])
        self.assertEqual([r.skipped_reason for r in records], [engine_plan.KEPT_ORIGINAL_REASON])
        self._assert_catalog_refreshed_and_skipped()

    def test_a_failed_kept_lookup_holds_the_file_for_the_next_pass(self) -> None:
        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2 and stop_event is not None:
                stop_event.set()

        submitted: list[Path] = []
        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "_is_kept_original", side_effect=[None, False]) as lookup,
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=10.0) as probe,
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
                    submit=submitted.append,
                )
        self.assertEqual(lookup.call_count, 2)
        # the first pass held the file without deciding it; the second decided
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(submitted, [])

    def _seed_kept_check_failure(self, *, encode_row: bool, movie: Path | None = None) -> None:
        """Stores the fail-closed skip a resident job records when the db is unreadable."""
        from shrinkray import service
        from shrinkray.config import load_config

        movie = movie or self.movie
        found = movie.stat()
        result = engine_plan.QualityResult(
            input=movie,
            output=movie,
            success=False,
            error=engine_plan.kept_original_error(engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON),
            skipped_reason=engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON,
            input_size=found.st_size,
            input_mtime=found.st_mtime,
        )
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie.resolve(),
                    mtime=found.st_mtime,
                    size=found.st_size,
                    name=movie.stem,
                    category="C",
                ),
            )
            if encode_row:
                service.record_quality_results(connection, movie, result, load_config())
            service.record_plan(connection, movie, result, load_config())
        finally:
            connection.close()

    def _run_watch_passes(
        self,
        *,
        submitted: list[Path],
        scanned: list[Path],
        active_jobs=None,
        record=None,
        on_sleep=None,
        duration: float = 600.0,
        submit=None,
        handbrake: str | None = "hb",
        fail_scans: int = 0,
    ) -> None:
        stop = threading.Event()
        sleeps = 0

        def fake_sleep(interval, stop_event=None, **kwargs):
            nonlocal sleeps
            sleeps += 1
            if on_sleep is not None:
                on_sleep(sleeps)
            if sleeps >= 3 and stop_event is not None:
                stop_event.set()

        def fake_scan(movie, root, config, db_file=None):
            scanned.append(Path(movie))
            if len(scanned) <= fail_scans:
                return None, "cannot read"
            return _watch_scan_data(movie, root), None

        def queue_movie(movie: Path) -> bool:
            submitted.append(Path(movie))
            return True

        stack = ExitStack()
        with (
            mock.patch("shrinkray.engine.watch.process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=duration),
            mock.patch.object(watch_mod, "find_handbrake", return_value=handbrake),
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
                    submit=submit if submit is not None else queue_movie,
                    record=record,
                    active_jobs=active_jobs,
                )

    def test_a_recorded_kept_check_failure_is_retried_when_the_database_is_readable(self) -> None:
        """Issue #1047: a recorded fail-closed skip is offered again, once."""
        self._seed_kept_check_failure(encode_row=True)
        connection = db.connect(self.db_file)
        try:
            skip = db.recorded_skip(connection, self.movie)
            self.assertIsNotNone(skip)
            self.assertEqual(skip["outcome_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned)
        self.assertEqual(scanned, [self.movie], "the film is scanned once, not every pass")
        self.assertEqual(submitted, [self.movie], "the film is queued once, not every pass")

    def test_a_failed_kept_check_retry_leaves_identities_when_the_database_is_unreadable(
        self,
    ) -> None:
        self._seed_kept_check_failure(encode_row=False)
        identity = watch_mod._identity(self.movie)
        known = {identity}
        retried: set[int] = set()
        with mock.patch.object(
            watch_mod.db, "connect", side_effect=OSError("database folder unsearchable")
        ):
            watch_mod._retry_kept_check_failures(known, self.db_file, [self.root], retried)
        self.assertEqual(known, {identity})
        self.assertEqual(retried, set())

    def test_a_recorded_kept_check_failure_with_an_active_kept_original_is_not_retried(
        self,
    ) -> None:
        self._seed_kept_check_failure(encode_row=False)
        connection = db.connect(self.db_file)
        try:
            found = self.movie.stat()
            db.record_kept_original(connection, self.movie, found.st_mtime, found.st_size)
        finally:
            connection.close()
        identity = watch_mod._identity(self.movie)
        known = {identity}
        retried: set[int] = set()
        watch_mod._retry_kept_check_failures(known, self.db_file, [self.root], retried)
        self.assertEqual(known, {identity})
        self.assertEqual(retried, set())

    def test_a_plan_job_kept_check_failure_is_retried_without_an_encode_row(self) -> None:
        """Issue #1047: a plan job records only the plan, not an encode skip row."""
        self._seed_kept_check_failure(encode_row=False)
        connection = db.connect(self.db_file)
        try:
            self.assertIsNone(db.recorded_skip(connection, self.movie))
            latest = connection.execute("SELECT skipped_reason FROM plans").fetchone()
            self.assertEqual(latest["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned)
        self.assertEqual(scanned, [self.movie])
        self.assertEqual(submitted, [self.movie])

    def test_a_changed_file_stat_is_not_retried(self) -> None:
        """The stored plan describes other bytes, so its failure is not retried."""
        self._seed_kept_check_failure(encode_row=False)
        os.utime(self.movie, (self.old + 100, self.old + 100))
        identity = watch_mod._identity(self.movie)
        known = {identity}
        retried: set[int] = set()
        offered = watch_mod._retry_kept_check_failures(known, self.db_file, [self.root], retried)
        self.assertEqual(offered, {})
        self.assertEqual(known, {identity})
        self.assertEqual(retried, set())
        # a scan of the changed bytes has catalogued them, so the watcher
        # already knows the film and must not queue it for the stale plan
        found = self.movie.stat()
        connection = db.connect(self.db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie.resolve(),
                    mtime=found.st_mtime,
                    size=found.st_size,
                    name="movie",
                    category="C",
                ),
            )
        finally:
            connection.close()
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])

    def test_an_open_failure_is_not_retried(self) -> None:
        """A failure recorded since the skip stands over the retry."""
        self._seed_kept_check_failure(encode_row=True)
        connection = db.connect(self.db_file)
        try:
            db.record_failure(connection, self.movie, "a later run failed")
        finally:
            connection.close()
        identity = watch_mod._identity(self.movie)
        known = {identity}
        retried: set[int] = set()
        offered = watch_mod._retry_kept_check_failures(known, self.db_file, [self.root], retried)
        self.assertEqual(offered, {})
        self.assertEqual(known, {identity})
        self.assertEqual(retried, set())
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])

    def test_a_failed_enqueue_offers_the_retry_again(self) -> None:
        """Issue #1047: a queue refusal or error must not consume the retry."""
        import sqlite3

        self._seed_kept_check_failure(encode_row=False)
        submitted: list[Path] = []
        scanned: list[Path] = []
        attempts = 0

        def submit(movie: Path) -> bool:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise sqlite3.OperationalError("database or disk is full")
            submitted.append(Path(movie))
            return True

        self._run_watch_passes(submitted=submitted, scanned=scanned, submit=submit)
        self.assertEqual(attempts, 2)
        self.assertEqual(scanned, [self.movie, self.movie])
        self.assertEqual(submitted, [self.movie])

    def test_a_failed_scan_offers_the_retry_again(self) -> None:
        """Issue #1047: a failed scan forgets the identity so the retry returns."""
        self._seed_kept_check_failure(encode_row=False)
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned, fail_scans=1)
        self.assertEqual(scanned, [self.movie, self.movie])
        self.assertEqual(submitted, [self.movie])

    def test_a_cancelled_retry_is_not_offered_again(self) -> None:
        """Issue #1047: an operator cancel leaves the film alone until it changes."""
        from shrinkray.server import jobs as server_jobs

        self._seed_kept_check_failure(encode_row=False)
        submitted: list[Path] = []
        scanned: list[Path] = []
        job_ids: list[int] = []
        connection = db.connect(self.db_file)
        try:
            queue = server_jobs.JobQueue(connection)

            def submit(movie: Path) -> bool:
                job = queue.enqueue(
                    server_jobs.Job(
                        kind=server_jobs.JobKind.ENCODE,
                        payload={"paths": [str(movie)], "quality": True, "watcher": True},
                    )
                )
                job_ids.append(int(job.id or 0))
                submitted.append(Path(movie))
                return True

            def active_jobs() -> set[Path]:
                found: set[Path] = set()
                for job in queue.queued_jobs():
                    for path in server_jobs.payload_paths(job.payload):
                        found.add(path)
                        with suppress(OSError):
                            found.add(path.resolve())
                return found

            def on_sleep(count: int) -> None:
                if count == 1:
                    self.assertTrue(queue.cancel(job_ids[0]))
                elif count == 2:
                    self.movie.write_bytes(b"N" * 2000)
                    os.utime(self.movie, (self.old + 10, self.old + 10))

            self._run_watch_passes(
                submitted=submitted,
                scanned=scanned,
                submit=submit,
                active_jobs=active_jobs,
                on_sleep=on_sleep,
            )
            cancelled = queue.get(job_ids[0])
            self.assertIsNotNone(cancelled)
            assert cancelled is not None
            self.assertEqual(cancelled.state, server_jobs.JobState.CANCELLED)
        finally:
            connection.close()
        self.assertEqual(scanned, [self.movie, self.movie])
        self.assertEqual(submitted, [self.movie, self.movie])
        connection = db.connect(self.db_file)
        try:
            row = connection.execute("SELECT skipped_reason FROM plans").fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()

    def test_a_missing_handbrake_leaves_the_retry_for_a_later_watcher_run(self) -> None:
        """Issue #1047: a missing tool records nothing and waits for a restart or changed bytes."""
        from loguru import logger

        self._seed_kept_check_failure(encode_row=False)
        submitted: list[Path] = []
        scanned: list[Path] = []
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            self._run_watch_passes(submitted=submitted, scanned=scanned, handbrake=None)
        finally:
            logger.remove(sink_id)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        text = "".join(captured)
        self.assertEqual(text.count("Skipping 'movie.mkv': 'HandBrakeCLI' not found."), 1)
        self.assertEqual(text.count("Trying 'movie.mkv' again"), 1)
        connection = db.connect(self.db_file)
        try:
            row = connection.execute("SELECT skipped_reason FROM plans").fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()

    def test_a_failing_failure_query_retries_next_pass(self) -> None:
        """Issue #1047: a SQLite error from the failure check does not crash watch."""
        import sqlite3

        self._seed_kept_check_failure(encode_row=False)
        identity = watch_mod._identity(self.movie)
        known = {identity}
        retried: set[int] = set()
        with mock.patch.object(
            db, "_has_open_failure", side_effect=sqlite3.OperationalError("database is locked")
        ):
            offered = watch_mod._retry_kept_check_failures(
                known, self.db_file, [self.root], retried
            )
            self.assertEqual(offered, {})
            self.assertEqual(known, {identity})
            self.assertEqual(retried, set())
            submitted: list[Path] = []
            scanned: list[Path] = []
            self._run_watch_passes(submitted=submitted, scanned=scanned)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        connection = db.connect(self.db_file)
        try:
            row = connection.execute("SELECT skipped_reason FROM plans").fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()

    def test_a_folder_job_covering_the_film_suppresses_the_retry(self) -> None:
        """Issue #1047: a folder payload covers the films below it."""
        self._seed_kept_check_failure(encode_row=False)
        self.assertTrue(watch_mod._job_active(self.movie, {self.root}))
        self.assertFalse(watch_mod._job_active(self.movie, {self.root.parent / "elsewhere"}))
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(
            submitted=submitted, scanned=scanned, active_jobs=lambda: {self.root}
        )
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        connection = db.connect(self.db_file)
        try:
            row = connection.execute("SELECT skipped_reason FROM plans").fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()

    def test_a_swapped_in_outputs_stale_failure_plan_is_cleared_once(self) -> None:
        """Issue #1047: own outputs are never retried; their stale plan goes once."""
        from loguru import logger

        self._seed_kept_check_failure(encode_row=True)
        found = self.movie.stat()
        connection = db.connect(self.db_file)
        try:
            db.add_retained(
                connection, self.movie, retained_path_for(self.movie), None, 2000, found.st_size
            )
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie.resolve(),
                    mtime=found.st_mtime,
                    size=found.st_size,
                    name="movie",
                    category="C",
                ),
                from_swap=True,
            )
            self.assertTrue(db.is_swapped_in(connection, self.movie))
        finally:
            connection.close()
        submitted: list[Path] = []
        scanned: list[Path] = []
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            self._run_watch_passes(submitted=submitted, scanned=scanned)
        finally:
            logger.remove(sink_id)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        self.assertNotIn("Trying 'movie.mkv' again", "".join(captured))
        connection = db.connect(self.db_file)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 0)
        finally:
            connection.close()

    def test_a_symlink_under_a_watched_root_is_retried_when_its_target_is_outside(self) -> None:
        """Issue #1047: the walk reaches a link's target outside the watched roots."""
        outside = Path(self.tmp.name).resolve() / "outside"
        outside.mkdir()
        target = outside / "target.mkv"
        target.write_bytes(b"T" * 1000)
        os.utime(target, (self.old, self.old))
        link = self.root / "link.mkv"
        try:
            link.symlink_to(target)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        self.movie.unlink()
        self._seed_kept_check_failure(encode_row=False, movie=target)
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned)
        self.assertEqual(scanned, [link])
        self.assertEqual(submitted, [link])

    def test_a_symlinked_retry_stays_suppressed_after_a_transient_root_walk_failure(self) -> None:
        """Issue #1047: an unreachable link target keeps a consumed retry suppressed."""
        from loguru import logger

        outside = Path(self.tmp.name).resolve() / "outside"
        outside.mkdir()
        target = outside / "target.mkv"
        target.write_bytes(b"T" * 1000)
        os.utime(target, (self.old, self.old))
        link = self.root / "link.mkv"
        try:
            link.symlink_to(target)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        self.movie.unlink()
        self._seed_kept_check_failure(encode_row=False, movie=target)
        state = {"offline": False}
        real_discover = watch_mod.discover_movie_files
        real_find_movies = watch_mod.find_movies

        def discover(*args: object, **kwargs: object) -> object:
            if state["offline"]:
                return [], [self.root]
            return real_discover(*args, **kwargs)

        def find_movies(*args: object, **kwargs: object) -> object:
            if state["offline"]:
                raise OSError("the share is offline")
            return real_find_movies(*args, **kwargs)

        def on_sleep(count: int) -> None:
            if count == 1:
                state["offline"] = True
            elif count == 2:
                state["offline"] = False

        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        submitted: list[Path] = []
        scanned: list[Path] = []
        try:
            with (
                mock.patch.object(watch_mod, "discover_movie_files", side_effect=discover),
                mock.patch.object(watch_mod, "find_movies", side_effect=find_movies),
            ):
                self._run_watch_passes(
                    submitted=submitted,
                    scanned=scanned,
                    handbrake=None,
                    on_sleep=on_sleep,
                )
        finally:
            logger.remove(sink_id)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        self.assertEqual("".join(captured).count("Trying 'target.mkv' again"), 1)
        connection = db.connect(self.db_file)
        try:
            row = connection.execute(
                "SELECT skipped_reason FROM plans p JOIN files f ON f.id = p.file_id "
                "WHERE f.path = ?",
                (str(target.resolve()),),
            ).fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()

    def test_an_outside_failure_plan_does_not_walk_the_roots_a_second_time(self) -> None:
        """Issue #1047: an open pass walks the watched roots once, outside plan or not."""
        from shrinkray.engine import scan as scan_mod

        outside_dir = Path(self.tmp.name).resolve() / "outside"
        outside_dir.mkdir()
        outside = outside_dir / "outside.mkv"
        outside.write_bytes(b"O" * 1000)
        os.utime(outside, (self.old, self.old))
        self._seed_kept_check_failure(encode_row=False, movie=outside)
        self.movie.unlink()
        walks = {"n": 0}
        real_watch_discover = watch_mod.discover_movie_files
        real_scan_discover = scan_mod.discover_movie_files

        def counted_watch(*args: object, **kwargs: object) -> object:
            walks["n"] += 1
            return real_watch_discover(*args, **kwargs)

        def counted_scan(*args: object, **kwargs: object) -> object:
            walks["n"] += 1
            return real_scan_discover(*args, **kwargs)

        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "discover_movie_files", side_effect=counted_watch),
            mock.patch.object(scan_mod, "discover_movie_files", side_effect=counted_scan),
        ):
            _isolated_lock(stack, self.tmp.name)
            with stack:
                watch_mod.watch([self.root], None, once=True, db_file=self.db_file)
        self.assertEqual(walks["n"], 1)

    def test_a_failure_plan_outside_the_watched_roots_is_not_retried(self) -> None:
        """Issue #1047: a film outside the roots is never offered or logged."""
        from loguru import logger

        outside_dir = Path(self.tmp.name).resolve() / "outside"
        outside_dir.mkdir()
        outside = outside_dir / "outside.mkv"
        outside.write_bytes(b"O" * 1000)
        os.utime(outside, (self.old, self.old))
        self._seed_kept_check_failure(encode_row=False, movie=outside)
        self.movie.unlink()
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        submitted: list[Path] = []
        scanned: list[Path] = []
        try:
            self._run_watch_passes(submitted=submitted, scanned=scanned)
        finally:
            logger.remove(sink_id)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        self.assertNotIn("outside.mkv", "".join(captured))
        connection = db.connect(self.db_file)
        try:
            row = connection.execute(
                "SELECT skipped_reason FROM plans p JOIN files f ON f.id = p.file_id "
                "WHERE f.path = ?",
                (str(outside.resolve()),),
            ).fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
        finally:
            connection.close()

    def test_a_too_short_retry_records_the_verdict_and_clears_the_failure_plan(self) -> None:
        """The watcher's cheap too-short skip replaces the stale failure plan."""
        from shrinkray import service
        from shrinkray.config import load_config

        self._seed_kept_check_failure(encode_row=False)
        records: list[object] = []

        def record(movie, result, final_output):
            records.append(result)
            connection = db.connect(self.db_file)
            try:
                service.record_quality_results(
                    connection, movie, result, load_config(), final_output=final_output
                )
            finally:
                connection.close()
            return None

        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned, record=record, duration=30.0)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        self.assertEqual([r.skipped_reason for r in records], ["too short"])
        connection = db.connect(self.db_file)
        try:
            plan = connection.execute("SELECT skipped_reason FROM plans").fetchone()
            self.assertIsNotNone(plan)
            self.assertEqual(plan["skipped_reason"], "too short")
            skip = db.recorded_skip(connection, self.movie)
            self.assertIsNotNone(skip)
            self.assertEqual(skip["outcome_reason"], "too short")
            file_id = int(connection.execute("SELECT id FROM files").fetchone()[0])
            latest = db.get_latest_encode(connection, file_id)
            self.assertEqual(latest["outcome_reason"], "too short")
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM encodes WHERE outcome_reason = 'too short'"
                ).fetchone()[0],
                1,
            )
            from shrinkray.server import jobs as server_jobs

            decision = engine_plan.Decision(
                input=self.movie, eligible=False, skipped_reason="too short"
            )
            with mock.patch.object(server_jobs, "_decide", return_value=decision):
                decided = server_jobs._decided_skip(
                    connection, self.movie, load_config(), {"watcher": True}
                )
            self.assertEqual(decided, "too short")
        finally:
            connection.close()

    def test_a_failed_plan_replace_does_not_duplicate_the_too_short_history(self) -> None:
        """Issue #1047: retrying after the plan write failed keeps one skip row."""
        import sqlite3

        from shrinkray import service
        from shrinkray.config import load_config

        self._seed_kept_check_failure(encode_row=False)
        connection = db.connect(self.db_file)
        try:
            plan_id = int(connection.execute("SELECT id FROM plans").fetchone()[0])
        finally:
            connection.close()
        records: list[object] = []

        def record(movie, result, final_output):
            records.append(result)
            connection = db.connect(self.db_file)
            try:
                service.record_quality_results(
                    connection, movie, result, load_config(), final_output=final_output
                )
            finally:
                connection.close()
            return None

        with mock.patch.object(
            db, "retag_plan_skip", side_effect=sqlite3.OperationalError("database is locked")
        ):
            self.assertFalse(
                watch_mod._record_too_short(self.movie, 96.0, record, self.db_file, plan_id)
            )
        self.assertTrue(
            watch_mod._record_too_short(self.movie, 96.0, record, self.db_file, plan_id)
        )
        self.assertEqual(len(records), 1)
        connection = db.connect(self.db_file)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0], 1)
            row = connection.execute(
                "SELECT skipped_reason FROM plans WHERE id = ?", (plan_id,)
            ).fetchone()
            self.assertEqual(row["skipped_reason"], "too short")
        finally:
            connection.close()

    def test_a_retry_without_a_record_callback_leaves_the_failure_plan_alone(self) -> None:
        """Issue #1047: record-less watch writes no verdict and keeps the plan."""
        self._seed_kept_check_failure(encode_row=False)
        connection = db.connect(self.db_file)
        try:
            plan_id = int(connection.execute("SELECT id FROM plans").fetchone()[0])
        finally:
            connection.close()
        self.assertFalse(watch_mod._record_too_short(self.movie, 96.0, None, self.db_file, plan_id))
        connection = db.connect(self.db_file)
        try:
            row = connection.execute(
                "SELECT skipped_reason FROM plans WHERE id = ?", (plan_id,)
            ).fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0], 0)
        finally:
            connection.close()
        submitted: list[Path] = []
        scanned: list[Path] = []
        self._run_watch_passes(submitted=submitted, scanned=scanned, record=None, duration=30.0)
        self.assertEqual(scanned, [])
        self.assertEqual(submitted, [])
        connection = db.connect(self.db_file)
        try:
            row = connection.execute(
                "SELECT skipped_reason FROM plans WHERE id = ?", (plan_id,)
            ).fetchone()
            self.assertEqual(row["skipped_reason"], engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0], 0)
        finally:
            connection.close()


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
            # the stat no longer matches: the record is inactive and the
            # read-only lookup leaves it for the scan to clear
            self.movie.write_bytes(b"N" * 800)
            self.assertEqual(service.kept_originals(connection), [])
            self.assertIsNone(db.kept_original_active(connection, self.movie))
            self.assertIsNotNone(db.kept_original_for(connection, self.movie))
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
            self.assertIsNone(db.kept_original_for(connection, self.movie))
        finally:
            connection.close()

    def test_doctor_is_healthy_right_after_a_kept_restore(self) -> None:
        """The catalog still describes the encode when the restore finishes;
        the active kept record must not make doctor exit 1 (issue #776)."""
        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray import service
        from shrinkray.__main__ import app
        from shrinkray.engine.lock import try_encode_slot

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            movie = root / "movie.mkv"
            old = time.time() - 7200
            movie.write_bytes(b"S" * 400)
            os.utime(movie, (old, old))
            small_stat = movie.stat()
            retained = retained_path_for(movie)
            retained.write_bytes(b"O" * 1000)
            os.utime(retained, (old - 10, old - 10))
            connection = db.connect(db_file)
            try:
                db.upsert_file(
                    connection,
                    db.MovieRecord(
                        path=movie,
                        mtime=small_stat.st_mtime,
                        size=small_stat.st_size,
                        name="movie",
                        category="C",
                    ),
                )
                db.add_retained(connection, movie, retained, None, 1000, 400)
                service.restore_retained(
                    connection,
                    movie,
                    claim_folder=lambda folder: try_encode_slot(folder, "test-restore"),
                )
                with patch("shrinkray.service.stale_scratch_findings", return_value=[]):
                    self.assertEqual(service.doctor(connection), [])
                self.assertEqual([k.path for k in service.kept_originals(connection)], [str(movie)])
            finally:
                connection.close()
            out = io.StringIO()
            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch("shrinkray.service.stale_scratch_findings", return_value=[]),
                patch(
                    "shrinkray.__main__.console",
                    Console(file=out, width=200, color_system=None),
                ),
            ):
                result = CliRunner().invoke(app, ["doctor", "--db", str(db_file)])
            text = out.getvalue()
            self.assertEqual(result.exit_code, 0, text)
            self.assertIn("operator kept original", text)
            self.assertNotIn("original restored, catalog not updated yet", text)

    def test_doctor_names_recovery_for_a_restore_stopped_between_its_renames(self) -> None:
        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            movie = root / "film.mkv"
            original = replace.retained_path_for(movie)
            aside = replace.restore_aside_path_for(movie)
            original.write_bytes(b"O" * 1000)
            aside.write_bytes(b"S" * 400)
            replace.restore_marker_path_for(movie).write_bytes(b"")
            connection = db.connect(db_file)
            try:
                db.upsert_file(
                    connection,
                    db.MovieRecord(path=movie, mtime=1.0, size=400, name="film", category="C"),
                )
                with patch("shrinkray.service.stale_scratch_findings", return_value=[]):
                    findings = service.doctor(connection)
            finally:
                connection.close()
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertEqual(finding.issue, "source missing, original retained")
        self.assertIsNotNone(finding.command)
        assert finding.command is not None
        self.assertIn("retained recover --dir", finding.command)
        self.assertIn("shrinkray retained restore", finding.detail or "")
        # no kept record exists in this state: the detail must not claim one
        self.assertNotIn("kept-original record stands", finding.detail or "")

    def test_doctor_quotes_the_restore_suggestion_and_notes_a_record_when_present(self) -> None:
        import shlex

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "Bob's Movies"
            folder.mkdir()
            db_file = folder / "meta.db"
            movie = folder / "Film';reboot;#.mkv"
            original = replace.retained_path_for(movie)
            aside = replace.restore_aside_path_for(movie)
            original.write_bytes(b"O" * 1000)
            aside.write_bytes(b"S" * 400)
            replace.restore_marker_path_for(movie).write_bytes(b"")
            connection = db.connect(db_file)
            try:
                db.upsert_file(
                    connection,
                    db.MovieRecord(path=movie, mtime=1.0, size=400, name="film", category="C"),
                )
                with patch("shrinkray.service.stale_scratch_findings", return_value=[]):
                    findings = service.doctor(connection)
                detail = findings[0].detail or ""
                self.assertIn(
                    f"shrinkray retained restore {shlex.quote(str(movie))}",
                    detail,
                )
                self.assertNotIn("kept-original record stands", detail)
                original_stat = original.stat()
                db.record_kept_original(
                    connection, movie, original_stat.st_mtime, original_stat.st_size
                )
                with patch("shrinkray.service.stale_scratch_findings", return_value=[]):
                    findings = service.doctor(connection)
                self.assertIn("kept-original record stands", findings[0].detail or "")
            finally:
                connection.close()

    def test_doctor_reports_an_uninspectable_restore_marker_without_a_command(self) -> None:
        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            movie = root / "film.mkv"
            replace.retained_path_for(movie).write_bytes(b"O" * 1000)
            replace.restore_aside_path_for(movie).write_bytes(b"S" * 400)
            marker = replace.restore_marker_path_for(movie)
            marker.write_bytes(b"")
            connection = db.connect(db_file)
            try:
                db.upsert_file(
                    connection,
                    db.MovieRecord(path=movie, mtime=1.0, size=400, name="film", category="C"),
                )
                real_stat = Path.stat
                real_lstat = os.lstat

                def stat(path: Path, *args: object, **kwargs: object) -> os.stat_result:
                    if path == marker:
                        raise OSError(errno.EIO, "Input/output error")
                    return real_stat(path, *args, **kwargs)

                def lstat(path: object, *args: object, **kwargs: object) -> os.stat_result:
                    if Path(str(path)) == marker:
                        raise OSError(errno.EIO, "Input/output error")
                    return real_lstat(path, *args, **kwargs)

                with (
                    patch.object(Path, "stat", stat),
                    patch("os.lstat", lstat),
                    patch("shrinkray.service.stale_scratch_findings", return_value=[]),
                ):
                    findings = service.doctor(connection)
            finally:
                connection.close()
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].issue, "source missing, original retained")
        self.assertIsNone(findings[0].command)
        detail = findings[0].detail or ""
        self.assertIn("could not be checked", detail)
        self.assertIn("Input/output error", detail)
        self.assertNotIn(str(marker), detail)
        self.assertNotIn("restore stopped between its two renames", detail)

    def test_doctor_names_restore_for_an_interrupted_restore_without_a_marker(self) -> None:
        import shlex

        from shrinkray import replace, service

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            movie = root / "film.mkv"
            replace.retained_path_for(movie).write_bytes(b"O" * 1000)
            replace.restore_aside_path_for(movie).write_bytes(b"S" * 400)
            connection = db.connect(db_file)
            try:
                db.upsert_file(
                    connection,
                    db.MovieRecord(path=movie, mtime=1.0, size=400, name="film", category="C"),
                )
                with patch("shrinkray.service.stale_scratch_findings", return_value=[]):
                    findings = service.doctor(connection)
            finally:
                connection.close()
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertEqual(finding.issue, "source missing, original retained")
        self.assertIsNone(finding.command)
        detail = finding.detail or ""
        self.assertIn(
            f"shrinkray retained restore {shlex.quote(str(movie))}",
            detail,
        )
        self.assertIn("which also finishes a restore", detail)
        self.assertNotIn("restore stopped between its two renames", detail)
        self.assertNotIn("finish an interrupted restore", detail)


class TestRetainedListRestoredRow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.movie = self.root / "movie.mkv"
        old = time.time() - 7200
        self.movie.write_bytes(b"O" * 1000)
        os.utime(self.movie, (old, old))
        self.aside = restore_aside_path_for(self.movie)
        self.aside.write_bytes(b"S" * 400)
        os.utime(self.aside, (old, old))
        connection = db.connect(self.db_file)
        try:
            db.add_retained(
                connection,
                self.movie,
                retained_path_for(self.movie),
                encode_id=None,
                size_before=1000,
                size_after=400,
            )
            stat = self.movie.stat()
            db.record_kept_original(connection, self.movie, stat.st_mtime, stat.st_size)
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _states(self) -> list[object]:
        from shrinkray import service

        connection = db.connect(self.db_file)
        try:
            return service.retained_states(
                db.list_retained(connection), kept_records=db.list_kept_originals(connection)
            )
        finally:
            connection.close()

    def test_the_restored_row_names_the_aside_and_is_not_called_removed(self) -> None:
        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        states = self._states()
        self.assertEqual([(s.status, s.size, s.kept) for s in states], [("restored", 400, True)])
        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)):
            result = CliRunner().invoke(app, ["retained", "list", "--db", str(self.db_file)])
        text = out.getvalue()
        self.assertEqual(result.exit_code, 0, text)
        self.assertIn("restored; kept original; the smaller version is kept as", text)
        self.assertIn(str(self.aside), text)
        self.assertNotIn("already removed", text)
        self.assertNotIn("have no file on disk", text)
        self.assertIn("1 restored original(s)", text)
        self.assertIn("400 B", text)
        self.assertNotIn("no active kept-original record", text)

    def test_a_restored_row_without_the_aside_says_no_aside_is_kept(self) -> None:
        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        self.aside.unlink()
        states = self._states()
        self.assertEqual([(s.status, s.size, s.kept) for s in states], [("restored", 0, True)])
        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)):
            result = CliRunner().invoke(app, ["retained", "list", "--db", str(self.db_file)])
        text = out.getvalue()
        self.assertEqual(result.exit_code, 0, text)
        self.assertIn("no smaller version is kept aside", text)
        self.assertNotIn("no active kept-original record", text)
        self.assertNotIn("already removed", text)
        self.assertNotIn("have no file on disk", text)

    def test_a_hand_restore_without_a_kept_record_is_worded_as_such(self) -> None:
        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        connection = db.connect(self.db_file)
        try:
            db.drop_kept_original(connection, self.movie)
        finally:
            connection.close()
        states = self._states()
        self.assertEqual([(s.status, s.size, s.kept) for s in states], [("restored", 400, False)])
        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)):
            result = CliRunner().invoke(app, ["retained", "list", "--db", str(self.db_file)])
        text = out.getvalue()
        self.assertEqual(result.exit_code, 0, text)
        self.assertIn(
            "restored; no active kept-original record for these bytes; decided again;", text
        )
        self.assertNotIn("restored; kept original;", text)
        self.assertIn("have no active kept-original record and are decided again", text)

    def test_a_stale_kept_record_reads_as_no_active_record(self) -> None:
        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        old = time.time() - 7200
        os.utime(self.movie, (old + 60, old + 60))
        connection = db.connect(self.db_file)
        try:
            records = db.list_kept_originals(connection)
        finally:
            connection.close()
        self.assertEqual([record["path"] for record in records], [str(self.movie)])
        states = self._states()
        self.assertEqual([(s.status, s.size, s.kept) for s in states], [("restored", 400, False)])
        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)):
            result = CliRunner().invoke(app, ["retained", "list", "--db", str(self.db_file)])
        text = out.getvalue()
        self.assertEqual(result.exit_code, 0, text)
        self.assertIn(
            "restored; no active kept-original record for these bytes; decided again;", text
        )
        self.assertNotIn("restored; kept original;", text)
        self.assertIn("have no active kept-original record and are decided again", text)


class TestEscapedKeptOutput(unittest.TestCase):
    def test_kept_original_console_and_log_lines_escape_controls(self) -> None:
        from loguru import logger
        from rich.console import Console

        from shrinkray import service
        from shrinkray.__main__ import _print_kept_originals

        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)):
            _print_kept_originals(
                [service.KeptOriginal(path="/media/bad\nINJECTED\x1b[31m.mkv", size=1)]
            )
        text = out.getvalue()
        self.assertNotIn("\x1b", text)
        self.assertIn("/media/bad\\x0aINJECTED\\x1b[31m.mkv", text)

        with tempfile.TemporaryDirectory() as tmp:
            corrupt = Path(tmp) / "corrupt.db"
            corrupt.write_bytes(b"not a sqlite database")
            captured: list[str] = []
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                reason = engine_plan.kept_original_skip(
                    Path("/media/bad\nINJECTED\x1b[31m.mkv"), corrupt
                )
                self.assertEqual(reason, engine_plan.KEPT_ORIGINAL_UNREADABLE_REASON)
                lookup = watch_mod._is_kept_original(
                    Path("/media/bad\nINJECTED\x1b[31m.mkv"), corrupt
                )
                self.assertIsNone(lookup)
            finally:
                logger.remove(sink_id)
        for entry in captured:
            self.assertNotIn("\x1b", entry)
            self.assertNotIn("\n", entry.rstrip("\n"))
        self.assertIn("bad\\x0aINJECTED\\x1b[31m", "".join(captured))
