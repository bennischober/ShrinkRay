"""Tests for swap-in-place with a retained original (issue #35).

The library is sacred: no code path in this module deletes a source. A
replaced original is renamed aside and recorded, and every crash state leaves
the source path holding either the original or the new file, never neither.
"""

import errno
import os
import tempfile
import time
import unittest
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import patch

from shrinkray import db, replace
from shrinkray.engine import lock as lock_mod


def _claim(folder: Path) -> AbstractContextManager[replace.ClaimRefused | None]:
    """The real slot claim the three production callers pass in (the boot
    walk, the boot retry and `retained recover`)."""
    return lock_mod.try_encode_slot(folder, "test-recovery")


_real_unlink = Path.unlink


def _staging_in_use(path: Path, missing_ok: bool = False) -> None:
    """Path.unlink that refuses staging files only (one held open on
    Windows); the encode lock's own release still works."""
    if path.name.endswith(replace.STAGING_SUFFIX):
        raise PermissionError(13, "in use", str(path))
    _real_unlink(path, missing_ok=missing_ok)


def _interrupt(folder: Path) -> Path:
    """Leaves the between-the-renames state in a folder: the original
    retained, the staged copy present, the source path empty."""
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / "movie.mkv"
    replace.retained_path_for(source).write_bytes(b"ORIGINAL")
    replace.staging_path_for(source).write_bytes(b"NEW")
    return source


def _symlink_or_skip(test: unittest.TestCase, link: Path, target: Path) -> None:
    """Creates a symbolic link, or skips where the host cannot (Windows
    without the symlink privilege), as the suite's other symlink tests do."""
    try:
        link.symlink_to(target)
    except OSError as error:
        test.skipTest(f"no symlinks here: {error}")


class TestSwap(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "movie.mkv"
        self.source.write_bytes(b"ORIGINAL" * 100)
        self.output = self.root / "enc" / "movie.mkv"
        self.output.parent.mkdir()
        self.output.write_bytes(b"NEW" * 10)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_source_path_holds_the_new_file(self) -> None:
        staged = replace.stage(self.output, self.source)
        replace.swap(self.source, staged)
        self.assertEqual(self.source.read_bytes(), b"NEW" * 10)

    def test_the_original_is_retained_not_deleted(self) -> None:
        staged = replace.stage(self.output, self.source)
        retained = replace.swap(self.source, staged)
        self.assertEqual(retained, replace.retained_path_for(self.source))
        self.assertEqual(retained.read_bytes(), b"ORIGINAL" * 100)

    def test_the_staged_file_is_complete_and_moved_on_one_filesystem(self) -> None:
        staged = replace.stage(self.output, self.source)
        self.assertEqual(staged.stat().st_size, len(b"NEW" * 10))
        self.assertEqual(staged.read_bytes(), b"NEW" * 10)
        self.assertFalse(self.output.exists(), "a same-filesystem stage moves the output")

    def test_the_source_directory_holds_the_staging_file(self) -> None:
        """The staged copy must be a same-directory sibling: a cross-device
        rename is a copy, which cannot be atomic."""
        staged = replace.stage(self.output, self.source)
        self.assertEqual(staged.parent, self.source.parent)

    def test_swap_refuses_when_a_retained_original_exists(self) -> None:
        """Never overwrite a retained original: it is the operator's only copy
        of that file until they reclaim the space themselves."""
        replace.retained_path_for(self.source).write_bytes(b"OLDER")
        staged = replace.stage(self.output, self.source)
        with self.assertRaises(replace.SwapError):
            replace.swap(self.source, staged)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)

    def test_swap_refuses_when_an_orphan_restore_marker_cannot_be_removed(self) -> None:
        """Issue #1034 review: a marker beside a present source that cannot be
        removed must refuse the swap before a retained original is created, so
        the stale marker cannot make a later delete look like an interrupted
        restore."""
        marker = replace.restore_marker_path_for(self.source)
        marker.write_bytes(b"")
        staged = replace.stage(self.output, self.source)
        real_unlink = Path.unlink

        def unlink(path: Path, missing_ok: bool = False) -> None:
            if path == marker:
                raise PermissionError(13, "in use", str(path))
            real_unlink(path, missing_ok=missing_ok)

        with (
            mock.patch.object(Path, "unlink", autospec=True, side_effect=unlink),
            self.assertRaisesRegex(replace.SwapError, "could not be removed"),
        ):
            replace.swap(self.source, staged)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(replace.retained_path_for(self.source).exists())
        self.assertTrue(marker.exists())

    def test_a_source_changed_during_the_encode_declines_the_swap(self) -> None:
        """Issue #585: the swap is the most consequential write - a source whose
        size or mtime moved since the run identity must not be replaced by an
        encode of its old bytes. The original stays in place, the encode is
        discarded, and the reason is visible."""
        from shrinkray import service

        before = self.source.stat()
        self.source.write_bytes(b"CHANGED-DURING-THE-ENCODE" * 10)
        outcome = service.swap_encode_into_place(
            None,
            self.source,
            self.output,
            None,
            input_size=before.st_size,
            input_mtime=before.st_mtime,
        )
        self.assertFalse(outcome.replaced)
        self.assertIn("changed during the encode", outcome.reason or "")
        self.assertEqual(self.source.read_bytes(), b"CHANGED-DURING-THE-ENCODE" * 10)

    def test_a_same_size_source_with_a_moved_mtime_declines_the_swap(self) -> None:
        """Issue #585: the mtime comparison is strict, like
        `engine.identity.ensure_unchanged` - a same-size rewrite whose mtime
        moved by half a second is still a changed source. The 1 s tolerance in
        `db.py` belongs to the plan cache's fingerprint, a different mechanism,
        and was never the run identity's."""
        import os

        from shrinkray import service

        before = self.source.stat()
        os.utime(self.source, ns=(before.st_atime_ns, before.st_mtime_ns + 500_000_000))
        outcome = service.swap_encode_into_place(
            None,
            self.source,
            self.output,
            None,
            input_size=before.st_size,
            input_mtime=before.st_mtime,
        )
        self.assertFalse(outcome.replaced)
        self.assertIn("changed during the encode", outcome.reason or "")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)

    def test_a_declined_swap_corrects_the_encode_row(self) -> None:
        """Issue #585 with the #232 contract: a declined swap discards the
        encode with its staging directory, so its row must stop pointing at
        the staging path."""
        from shrinkray import service

        db_file = self.root / "metadata.db"
        connection = db.connect(db_file)
        file_id = db.upsert_file(
            connection,
            db.MovieRecord(
                path=self.source,
                mtime=self.source.stat().st_mtime,
                size=self.source.stat().st_size,
                name="movie",
                category="Cat",
            ),
        )
        encode_id = db.add_encode(
            connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            self.source.stat().st_size,
            self.output.stat().st_size,
            96.0,
            chosen_crf=30,
            achieved_vmaf=95.2,
            output_file=str(self.output),
        )
        before = self.source.stat()
        self.source.write_bytes(b"CHANGED-DURING-THE-ENCODE" * 10)
        outcome = service.swap_encode_into_place(
            connection,
            self.source,
            self.output,
            encode_id,
            input_size=before.st_size,
            input_mtime=before.st_mtime,
        )
        self.assertFalse(outcome.replaced)
        row = connection.execute(
            "SELECT output_file FROM encodes WHERE id = ?", (encode_id,)
        ).fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(self.source.read_bytes(), b"CHANGED-DURING-THE-ENCODE" * 10)
        connection.close()

    def test_a_verification_finding_declines_the_swap(self):
        """Review finding 1: a swap on an artifact with a verification finding
        (a lost track, an unverifiable probe) would make the finding permanent:
        it is declined, the source is untouched, and the encode row is corrected
        to discarded (issue #232 contract)."""
        from shrinkray import db, service

        db_file = self.root / "metadata.db"
        connection = db.connect(db_file)
        outcome = service.swap_encode_into_place(
            connection,
            self.source,
            self.output,
            None,
            error="output lost 1 audio track(s)",
        )
        self.assertFalse(outcome.replaced)
        self.assertIn("failed verification", outcome.reason or "")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        connection.close()

    def test_a_failed_copy_raises_and_leaves_the_source_alone(self) -> None:
        missing = self.root / "enc" / "gone.mkv"
        with self.assertRaises(replace.SwapError):
            replace.stage(missing, self.source)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)


class TestTheSwapNeedsNoSecondCopy(unittest.TestCase):
    """Issue #915: on the film's own filesystem the swap renames the finished
    output into the staging name instead of copying it, so the disk needs room
    for the new version once; a refused swap leaves neither a staging copy nor
    the refused output."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "films" / "movie.mkv"
        self.source.parent.mkdir()
        self.source.write_bytes(b"ORIGINAL" * 100)
        self.output = self.root / "work" / "movie.mkv"
        self.output.parent.mkdir()
        self.output.write_bytes(b"NEW" * 10)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_same_filesystem_swap_renames_and_never_copies(self) -> None:
        from shrinkray import service

        with mock.patch(
            "shrinkray.replace.shutil.copyfileobj",
            side_effect=AssertionError("the swap made a second copy"),
        ):
            outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertTrue(outcome.replaced)
        self.assertEqual(self.source.read_bytes(), b"NEW" * 10)
        self.assertEqual(replace.retained_path_for(self.source).read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertFalse(self.output.exists(), "the moved output must not be left behind")

    def test_across_filesystems_stage_copies_and_keeps_the_output(self) -> None:
        real_replace = os.replace

        def cross_device(src: object, dst: object) -> None:
            if str(dst).endswith(replace.STAGING_SUFFIX):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real_replace(src, dst)

        with mock.patch("shrinkray.replace.os.replace", side_effect=cross_device):
            staged = replace.stage(self.output, self.source)
        self.assertEqual(staged.read_bytes(), b"NEW" * 10)
        self.assertTrue(self.output.exists(), "a copy across filesystems keeps the caller's output")

    def test_a_refused_swap_leaves_no_staging_copy_or_output(self) -> None:
        from shrinkray import service

        replace.retained_path_for(self.source).write_bytes(b"OLDER")
        outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertFalse(outcome.replaced)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertEqual(replace.retained_path_for(self.source).read_bytes(), b"OLDER")
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertFalse(self.output.exists(), "the refused encode must not stay on disk")

    def test_a_refused_swap_across_filesystems_discards_the_copy_and_output(self) -> None:
        from shrinkray import service

        real_replace = os.replace

        def cross_device(src: object, dst: object) -> None:
            if str(dst).endswith(replace.STAGING_SUFFIX):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real_replace(src, dst)

        replace.retained_path_for(self.source).write_bytes(b"OLDER")
        with mock.patch("shrinkray.replace.os.replace", side_effect=cross_device):
            outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertFalse(outcome.replaced)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertEqual(replace.retained_path_for(self.source).read_bytes(), b"OLDER")
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertFalse(self.output.exists(), "the refused output must not stay on disk")

    def test_a_source_that_vanishes_around_the_swap_keeps_the_staging_copy(self) -> None:
        """Issue #915: the source removed after `stage` moved the encode to the
        staging name leaves that copy as the last one; it stays beside the
        empty source path for recovery instead of moving back into the run's
        temporary working folder."""
        from shrinkray import service

        def vanish_then_refuse(source: Path, staged: Path) -> Path:
            source.unlink()
            raise replace.SwapError("the source vanished")

        with mock.patch("shrinkray.service.swap_into_library", side_effect=vanish_then_refuse):
            outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertFalse(outcome.replaced)
        staged = replace.staging_path_for(self.source)
        self.assertEqual(staged.read_bytes(), b"NEW" * 10)
        self.assertFalse(
            self.output.exists(), "the moved output is not put back in the working folder"
        )
        with self.assertRaises(replace.StagingOnly):
            replace.recover(self.source)
        self.assertEqual(staged.read_bytes(), b"NEW" * 10)

    def test_a_copied_encode_stays_staged_when_the_source_vanishes(self) -> None:
        from shrinkray import service

        real_replace = os.replace

        def cross_device(src: object, dst: object) -> None:
            if str(dst).endswith(replace.STAGING_SUFFIX):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            real_replace(src, dst)

        def vanish_then_refuse(source: Path, staged: Path) -> Path:
            source.unlink()
            raise replace.SwapError("the source vanished")

        with (
            mock.patch("shrinkray.replace.os.replace", side_effect=cross_device),
            mock.patch("shrinkray.service.swap_into_library", side_effect=vanish_then_refuse),
        ):
            outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertFalse(outcome.replaced)
        staged = replace.staging_path_for(self.source)
        self.assertEqual(staged.read_bytes(), b"NEW" * 10)
        with self.assertRaises(replace.StagingOnly):
            replace.recover(self.source)
        self.assertEqual(staged.read_bytes(), b"NEW" * 10)

    def test_a_failed_restore_leaves_the_staging_copy_for_recovery(self) -> None:
        """When the swap's second rename and the restore both fail, the
        retained original and the staging copy stay for `recover`, which puts
        the original back and removes the staging copy."""
        from shrinkray import service

        real_rename = os.rename

        def rename_then_refuse(src: object, dst: object) -> None:
            if str(src).endswith(replace.STAGING_SUFFIX):
                raise OSError(errno.EIO, "Input/output error")
            if str(src).endswith(replace.RETAINED_SUFFIX):
                raise OSError(errno.EIO, "Input/output error")
            real_rename(src, dst)

        with mock.patch("shrinkray.replace.os.rename", side_effect=rename_then_refuse):
            outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertFalse(outcome.replaced)
        staged = replace.staging_path_for(self.source)
        retained = replace.retained_path_for(self.source)
        self.assertFalse(self.source.exists())
        self.assertEqual(retained.read_bytes(), b"ORIGINAL" * 100)
        self.assertEqual(staged.read_bytes(), b"NEW" * 10)
        self.assertEqual(replace.recover(self.source), "restored the original")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(staged.exists())

    def test_a_refused_rename_leaves_the_output_and_source_alone(self) -> None:
        def refuse(src: object, dst: object) -> None:
            raise OSError(errno.EIO, "Input/output error")

        with (
            mock.patch("shrinkray.replace.os.replace", side_effect=refuse),
            self.assertRaises(replace.SwapError) as ctx,
        ):
            replace.stage(self.output, self.source)
        self.assertIn("Input/output error", str(ctx.exception))
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertEqual(self.output.read_bytes(), b"NEW" * 10)

    def test_a_symlink_in_the_working_folder_is_never_swapped_in(self) -> None:
        from shrinkray import service

        target = self.root / "target.txt"
        target.write_bytes(b"TARGET")
        self.output.unlink()
        try:
            self.output.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertFalse(outcome.replaced)
        self.assertIn("not a regular file", outcome.reason or "")
        self.assertFalse(self.source.is_symlink(), "a symlink must not enter the library")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(replace.retained_path_for(self.source).exists())
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertFalse(os.path.lexists(self.output), "the refused symlink is removed")
        self.assertEqual(target.read_bytes(), b"TARGET", "the link's target is untouched")

    def test_a_symlink_planted_after_the_rename_is_refused_and_removed(self) -> None:
        """Issue #915: the rename moves the directory entry itself, so the
        staging name is checked again after the rename; a symlink that lands
        there is discarded instead of entering the library."""
        target = self.root / "target.txt"
        target.write_bytes(b"TARGET")
        real_replace = os.replace
        staged = replace.staging_path_for(self.source)

        def rename_then_plant_symlink(src: object, dst: object) -> None:
            real_replace(src, dst)
            if str(dst).endswith(replace.STAGING_SUFFIX):
                Path(dst).unlink()
                try:
                    Path(dst).symlink_to(target)
                except (OSError, NotImplementedError):
                    self.skipTest("symlinks are not available here")

        with (
            mock.patch("shrinkray.replace.os.replace", side_effect=rename_then_plant_symlink),
            self.assertRaises(replace.SwapError) as ctx,
        ):
            replace.stage(self.output, self.source)
        self.assertIn("not a regular file", str(ctx.exception))
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(os.path.lexists(staged), "the planted symlink is removed")
        self.assertFalse(replace.staging_path_for(self.source).is_symlink())
        self.assertEqual(target.read_bytes(), b"TARGET", "the link's target is untouched")

    def test_a_copy_across_filesystems_that_runs_out_of_space_leaves_nothing(self) -> None:
        """The issue's reproduction across filesystems: the swap needs a copy
        and the disk refuses it. The film is untouched, no partial staging file
        stays, and the refused output is removed at once."""
        from shrinkray import service

        def cross_device(src: object, dst: object) -> None:
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        with (
            mock.patch("shrinkray.replace.os.replace", side_effect=cross_device),
            mock.patch(
                "shrinkray.replace.shutil.copyfileobj",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
        ):
            outcome = service.swap_encode_into_place(None, self.source, self.output, in_place=True)
        self.assertFalse(outcome.replaced)
        self.assertIn("No space left on device", outcome.reason or "")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertFalse(self.output.exists(), "the refused output must not stay on disk")


class TestTheSwapRecordsTheNewFile(unittest.TestCase):
    """Issue #780: after a swap the files row carries the new file's probed
    identity. The watcher's memory and the scan's cache hit both read
    path:mtime:size from that row, and a scan trusts a row whose mtime and
    size match - so the row must describe the swapped-in bytes, not the
    original's."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "Filme" / "Sub" / "movie.mkv"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"ORIGINAL" * 100)
        self.output = self.root / "enc" / "movie.mkv"
        self.output.parent.mkdir()
        self.output.write_bytes(b"NEW" * 10)
        self.connection = db.connect(self.root / "metadata.db")
        self.addCleanup(self.connection.close)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.source,
                mtime=self.source.stat().st_mtime,
                size=self.source.stat().st_size,
                name="Title (2020)",
                category="Filme",
                duration="00:01:00",
                duration_raw=60.0,
                codec="h264",
                bitrate=5000,
                aspect_ratio="16x9",
                width=1920,
                height=1080,
                crop=False,
                hdr=0,
                other_codecs="",
                audio_languages="",
            ),
        )

    def _swap(self, **kwargs):
        from shrinkray import service

        return service.swap_encode_into_place(self.connection, self.source, self.output, **kwargs)

    def test_a_successful_swap_writes_the_probed_values_and_the_new_identity(self) -> None:
        from tests.test_scan_stability import _probe_data

        probed = _probe_data("movie.mkv")
        probed["codec"] = "av1"
        with (
            patch("shrinkray.engine.scan.get_data", return_value=probed) as probe,
            patch("shrinkray.engine.scan.has_black_bars", return_value=False),
        ):
            outcome = self._swap()
        self.assertTrue(outcome.replaced)
        # the freshly placed file is younger than the completeness witness's
        # quiet window; the swap knows it is whole and probes it anyway
        probe.assert_called_once()
        row = db.get_file_by_path(self.connection, self.source)
        self.assertEqual(row["size"], len(b"NEW" * 10))
        self.assertEqual(row["mtime"], self.source.stat().st_mtime)
        self.assertEqual(row["codec"], "av1")
        self.assertEqual(row["duration_raw"], 10.0)
        self.assertEqual(row["width"], 1920)
        self.assertEqual(row["height"], 1080)
        # the swap changed the file's bytes, not where the catalog keeps it
        self.assertEqual(row["name"], "Title (2020)")
        self.assertEqual(row["category"], "Filme")

    def test_a_declined_swap_leaves_the_row_alone(self) -> None:
        with patch("shrinkray.engine.scan.get_data") as probe:
            outcome = self._swap(error="output lost 1 audio track(s)")
        self.assertFalse(outcome.replaced)
        probe.assert_not_called()
        row = db.get_file_by_path(self.connection, self.source)
        self.assertEqual(row["codec"], "h264")
        self.assertEqual(row["size"], self.source.stat().st_size)

    def test_a_failed_identity_write_is_logged_and_the_swap_stands(self) -> None:
        import sqlite3

        from tests.test_scan_stability import _probe_data

        with (
            patch(
                "shrinkray.engine.scan.get_data",
                side_effect=lambda path, config: _probe_data(path.name),
            ),
            patch("shrinkray.engine.scan.has_black_bars", return_value=False),
            patch(
                "shrinkray.db.upsert_file",
                side_effect=sqlite3.OperationalError("database is locked"),
            ),
            patch("shrinkray.service.log_error") as logged,
        ):
            outcome = self._swap()
        self.assertTrue(outcome.replaced)
        self.assertEqual(self.source.read_bytes(), b"NEW" * 10)
        self.assertTrue(replace.retained_path_for(self.source).exists())
        self.assertTrue(logged.called, "a failed identity write must be logged")
        self.assertIn(
            "database is locked",
            " ".join(str(call.args[0]) for call in logged.call_args_list if call.args),
        )
        # the swap's ledger row was committed before the write and stands; the
        # connection still works after the failed write
        self.assertEqual(len(db.list_retained(self.connection)), 1)
        self.assertEqual(self.connection.execute("SELECT 1").fetchone()[0], 1)

    def test_the_identity_write_holds_the_connections_lock(self) -> None:
        """The worker shares its connection with the routes and the watcher's
        enqueue: a write (or its rollback) outside the lock mixes with theirs."""
        import threading

        from tests.test_scan_stability import _probe_data

        free: list = []

        def try_lock() -> None:
            got = self.connection.lock.acquire(blocking=False)
            free.append(got)
            if got:
                self.connection.lock.release()

        def ask(*args, **kwargs) -> None:
            other = threading.Thread(target=try_lock)
            other.start()
            other.join()

        def probe(path, config):
            ask()
            return _probe_data(path.name)

        with (
            patch("shrinkray.engine.scan.get_data", side_effect=probe),
            patch("shrinkray.engine.scan.has_black_bars", return_value=False),
            patch("shrinkray.db.upsert_file", side_effect=ask),
        ):
            self._swap()
        # free during the probe (a disk that hangs must not block the
        # dashboard), held during the write
        self.assertEqual(free, [True, False])

    def test_a_failed_probe_is_logged_and_the_swap_stands(self) -> None:
        """A probe that cannot read the output (process_movie returns an
        error) logs and leaves the row as it was - the swap already happened."""
        with (
            patch("shrinkray.engine.scan.get_data", side_effect=RuntimeError("ffprobe failed")),
            patch("shrinkray.service.log_error") as logged,
        ):
            outcome = self._swap()
        self.assertTrue(outcome.replaced)
        self.assertEqual(self.source.read_bytes(), b"NEW" * 10)
        self.assertTrue(logged.called)
        self.assertIn(
            "ffprobe failed",
            " ".join(str(call.args[0]) for call in logged.call_args_list if call.args),
        )
        row = db.get_file_by_path(self.connection, self.source)
        self.assertEqual(row["codec"], "h264")
        self.assertEqual(row["size"], len(b"ORIGINAL" * 100))

    def test_a_stateless_swap_probes_nothing(self) -> None:
        from shrinkray import service

        with patch("shrinkray.engine.scan.get_data") as probe:
            outcome = service.swap_encode_into_place(None, self.source, self.output)
        self.assertTrue(outcome.replaced)
        probe.assert_not_called()


class TestRecovery(unittest.TestCase):
    """Every crash state leaves the source present, and recovery resolves it."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "movie.mkv"
        self.source.write_bytes(b"ORIGINAL")
        self.retained = replace.retained_path_for(self.source)
        self.staged = replace.staging_path_for(self.source)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_clean_when_nothing_happened(self) -> None:
        self.assertEqual(replace.recover(self.source), "clean")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")

    def test_crash_after_the_first_rename_restores_the_original(self) -> None:
        """source moved aside, staging written, second rename never ran."""
        self.retained.write_bytes(b"ORIGINAL")
        self.staged.write_bytes(b"NEW")
        self.source.unlink()
        self.assertEqual(replace.recover(self.source), "restored the original")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertFalse(self.staged.exists())

    def test_an_orphaned_staging_copy_is_discarded(self) -> None:
        self.staged.write_bytes(b"NEW")
        self.assertEqual(replace.recover(self.source), "discarded an orphaned staging copy")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")

    def test_a_staging_only_source_is_never_discarded(self) -> None:
        """Issue #774 round 7, finding 2: the source path empty and ONLY its
        staging copy left is not a state ShrinkRay's own swap produces - the
        retained original was removed from outside, and the staging copy may
        be the file's only content. recover refuses and touches nothing."""
        self.staged.write_bytes(b"NEW")
        self.source.unlink()
        with self.assertRaises(replace.StagingOnly) as ctx:
            replace.recover(self.source)
        self.assertEqual(self.staged.read_bytes(), b"NEW")
        self.assertIn("may be the file's only content", str(ctx.exception))
        self.assertIn(f"rename it to '{self.source}'", str(ctx.exception))

    def test_a_completed_swap_is_left_alone(self) -> None:
        """source and retained both present: the swap finished (or never
        started), so recovery must not touch either file."""
        self.retained.write_bytes(b"OLDER")
        self.assertEqual(replace.recover(self.source), "clean")
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertEqual(self.retained.read_bytes(), b"OLDER")

    def test_a_missing_source_with_its_original_is_reported(self) -> None:
        self.retained.write_bytes(b"ORIGINAL")
        self.source.unlink()
        self.assertEqual(replace.recover(self.source), "source missing with its original retained")

    def test_an_uninspectable_restore_marker_is_not_read_as_absent(self) -> None:
        """A marker that cannot be stat'ed surfaces as an uninspected recovery
        entry instead of demoting a genuine interrupted restore to a missing
        source (issue #1034 review)."""
        aside = replace.restore_aside_path_for(self.source)
        marker = replace.restore_marker_path_for(self.source)
        self.retained.write_bytes(b"ORIGINAL")
        aside.write_bytes(b"SMALLER")
        marker.write_bytes(b"")
        self.source.unlink()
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
            mock.patch.object(Path, "stat", stat),
            mock.patch("os.lstat", lstat),
        ):
            with self.assertRaises(OSError):
                replace.recover(self.source)
            report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(report.resolved, {})
        self.assertIn(str(aside), report.unchecked)
        self.assertIn("Input/output error", report.unchecked[str(aside)])
        self.assertEqual(self.retained.read_bytes(), b"ORIGINAL")

    def test_a_directory_at_the_restore_marker_is_not_an_interrupted_restore(self) -> None:
        """Issue #1034 review: the marker is only ever a regular file; a
        directory at that name is not evidence of a restore stopped between
        its renames."""
        aside = replace.restore_aside_path_for(self.source)
        marker = replace.restore_marker_path_for(self.source)
        self.retained.write_bytes(b"ORIGINAL")
        aside.write_bytes(b"SMALLER")
        marker.mkdir()
        self.source.unlink()
        self.assertFalse(replace.restore_interrupted(self.source))
        with self.assertRaises(OSError):
            replace.recover(self.source)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.retained.read_bytes(), b"ORIGINAL")
        self.assertTrue(marker.is_dir())

    def test_a_marker_left_by_a_finished_restore_is_discarded_by_recovery(self) -> None:
        """Issue #1034 review: a restore that crashed after its second rename
        (or before its first) leaves the marker beside a present source; the
        recovery walk cleans it and reports it."""
        aside = replace.restore_aside_path_for(self.source)
        marker = replace.restore_marker_path_for(self.source)
        aside.write_bytes(b"SMALLER")
        marker.write_bytes(b"")
        preview = replace.preview_recovery(self.root)
        self.assertEqual(
            preview.resolved,
            {str(self.source): "would discard an orphaned restore marker"},
        )
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(
            report.resolved,
            {str(self.source): "discarded an orphaned restore marker"},
        )
        self.assertFalse(marker.exists())
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertEqual(aside.read_bytes(), b"SMALLER")

    def test_recover_directory_cleans_a_marker_left_before_the_first_rename(self) -> None:
        marker = replace.restore_marker_path_for(self.source)
        self.retained.write_bytes(b"ORIGINAL")
        marker.write_bytes(b"")
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(
            report.resolved,
            {str(self.source): "discarded an orphaned restore marker"},
        )
        self.assertFalse(marker.exists())
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertEqual(self.retained.read_bytes(), b"ORIGINAL")

    def test_recover_folder_keeps_recovering_when_one_marker_cannot_be_inspected(self) -> None:
        """Issue #1034 review: one uninspectable marker is recorded, not a
        whole folder reported unreadable, so the other swaps in it recover."""
        other = self.root / "other.mkv"
        replace.retained_path_for(other).write_bytes(b"ORIGINAL")
        replace.staging_path_for(other).write_bytes(b"NEW")
        aside = replace.restore_aside_path_for(self.source)
        marker = replace.restore_marker_path_for(self.source)
        aside.write_bytes(b"SMALLER")
        marker.write_bytes(b"")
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
            mock.patch.object(Path, "stat", stat),
            mock.patch("os.lstat", lstat),
        ):
            preview = replace.preview_folder(self.root)
            report = replace.recover_folder(self.root)
        self.assertEqual(preview.unreadable, {})
        self.assertIn(str(aside), preview.unchecked)
        self.assertEqual(
            preview.resolved.get(str(other)),
            "would restore the original",
        )
        self.assertEqual(report.unreadable, {})
        self.assertIn(str(aside), report.unchecked)
        self.assertEqual(
            report.resolved.get(str(other)),
            "restored the original",
        )
        self.assertEqual(other.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(other).exists())

    def test_folder_listing_records_an_aside_whose_kind_cannot_be_inspected(self) -> None:
        """Issue #1034 review: an entry whose kind cannot be read is recorded
        unchecked by the folder listing, as the recovery walk records it."""
        aside = replace.restore_aside_path_for(self.source)
        _symlink_or_skip(self, aside, aside)
        preview = replace.preview_folder(self.root)
        report = replace.recover_folder(self.root)
        self.assertEqual(preview.unreadable, {})
        self.assertEqual(report.unreadable, {})
        self.assertIn(str(aside), preview.unchecked)
        self.assertIn(str(aside), report.unchecked)
        self.assertIn("was not checked for an interrupted swap", preview.unchecked[str(aside)])

    def test_folder_listing_diagnoses_a_link_loop_as_the_walk_does(self) -> None:
        """Issue #1034 review: a recovery sibling that is a symbolic link loop
        gets the walk's link diagnosis and manual step from `preview_folder`
        and `recover_folder` too."""
        aside = replace.restore_aside_path_for(self.source)
        _symlink_or_skip(self, aside, aside)
        preview = replace.preview_folder(self.root)
        report = replace.recover_folder(self.root)
        walked = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertIn(str(aside), walked.unchecked)
        self.assertEqual(preview.unchecked, walked.unchecked)
        self.assertEqual(report.unchecked, walked.unchecked)
        self.assertIn("the link leads to itself", report.unchecked[str(aside)])
        self.assertIn("remove the link", report.unchecked[str(aside)])

    def test_preview_reports_an_orphan_marker_beside_a_retained_original(self) -> None:
        """Issue #1034 review: preview lists the marker recovery discards even
        when the source path is empty and the original is retained."""
        marker = replace.restore_marker_path_for(self.source)
        self.retained.write_bytes(b"ORIGINAL")
        marker.write_bytes(b"")
        self.source.unlink()
        preview = replace.preview_recovery(self.root)
        self.assertEqual(
            preview.resolved.get(str(self.source)),
            "would discard an orphaned restore marker",
        )
        self.assertTrue(marker.exists())
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(
            report.resolved.get(str(self.source)),
            "source missing with its original retained",
        )
        self.assertFalse(marker.exists())
        self.assertEqual(self.retained.read_bytes(), b"ORIGINAL")

    def test_a_symbolic_link_at_the_restore_marker_is_not_an_interrupted_restore(self) -> None:
        """Issue #1034 review: the marker is only ever created as a regular
        file, so a symbolic link at its name is not taken for one."""
        aside = replace.restore_aside_path_for(self.source)
        marker = replace.restore_marker_path_for(self.source)
        victim = self.root / "victim.mkv"
        victim.write_bytes(b"VICTIM")
        self.retained.write_bytes(b"ORIGINAL")
        aside.write_bytes(b"SMALLER")
        self.source.unlink()
        _symlink_or_skip(self, marker, victim)
        self.assertFalse(replace.restore_interrupted(self.source))
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(
            report.resolved.get(str(self.source)),
            "source missing with its original retained",
        )
        self.assertFalse(self.source.exists())
        self.assertEqual(self.retained.read_bytes(), b"ORIGINAL")
        self.assertEqual(victim.read_bytes(), b"VICTIM")

    def test_taking_the_slot_logs_an_uninspected_entry(self) -> None:
        """Issue #1034 review: the slot holder's recovery names an entry it
        could not inspect, as the boot walk and `retained recover` do."""
        aside = replace.restore_aside_path_for(self.source)
        marker = replace.restore_marker_path_for(self.source)
        aside.write_bytes(b"SMALLER")
        marker.write_bytes(b"")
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
            mock.patch.object(Path, "stat", stat),
            mock.patch("os.lstat", lstat),
            mock.patch.object(lock_mod, "log_error") as log_error,
            mock.patch.object(lock_mod, "log"),
            mock.patch.object(lock_mod, "log_warning"),
            lock_mod.guard_encodes(self.root, holder="watch"),
        ):
            pass
        messages = [call.args[0] for call in log_error.call_args_list]
        self.assertTrue(
            any(str(aside) in message and "Input/output error" in message for message in messages),
            messages,
        )

    def test_a_named_source_reports_an_entry_that_could_not_be_inspected(self) -> None:
        """Issue #1034 review: when the folder's listing could not inspect the
        entry recovery needed, `restore_interrupted_source` returns that reason
        instead of the generic 'still empty'."""
        folder = self.root / "Title"
        folder.mkdir()
        source = folder / "movie.mkv"
        replace.retained_path_for(source).write_bytes(b"ORIGINAL")
        staging = replace.staging_path_for(source)
        staging.write_bytes(b"NEW")
        real_scandir = os.scandir

        class UnreadableEntry:
            def __init__(self, name: str) -> None:
                self.name = name

            def is_dir(self) -> bool:
                raise PermissionError(13, "Permission denied")

            def is_symlink(self) -> bool:
                raise PermissionError(13, "Permission denied")

        class FakeScandir:
            def __init__(self) -> None:
                self._entries = [UnreadableEntry(staging.name)]

            def __enter__(self) -> list[UnreadableEntry]:
                return self._entries

            def __exit__(self, *args: object) -> bool:
                return False

        def scandir(directory: object) -> object:
            if Path(str(directory)) == folder:
                return FakeScandir()
            return real_scandir(directory)

        with (
            mock.patch("shrinkray.replace.os.scandir", side_effect=scandir),
            mock.patch.object(lock_mod, "log_error"),
        ):
            reason = lock_mod.restore_interrupted_source(source, "encode-job")
        self.assertIsNotNone(reason)
        self.assertIn(f"'{staging}' was not checked for an interrupted swap", reason or "")
        self.assertIn("could not inspect the entry", reason or "")
        self.assertIn("Permission denied", reason or "")
        self.assertEqual(staging.read_bytes(), b"NEW")
        self.assertFalse(source.exists())
        self.assertEqual(replace.retained_path_for(source).read_bytes(), b"ORIGINAL")

    def test_recover_directory_resolves_every_interrupted_swap(self) -> None:
        second = self.root / "other.mkv"
        second.write_bytes(b"ORIGINAL")
        replace.retained_path_for(second).write_bytes(b"ORIGINAL")
        replace.staging_path_for(second).write_bytes(b"NEW")
        second.unlink()
        self.staged.write_bytes(b"NEW")
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(report.resolved[str(self.source)], "discarded an orphaned staging copy")
        self.assertEqual(report.resolved[str(second)], "restored the original")
        self.assertEqual(second.read_bytes(), b"ORIGINAL")
        self.assertEqual((report.held, report.failed), ({}, {}))

    def test_recover_directory_walks_subfolders(self) -> None:
        """Issue #774: a library is one folder per title, so an interrupted
        swap two folders deep must be recovered when the boot pass inspects
        the root - a non-recursive walk leaves the source path missing."""
        deep = self.root / "Movies" / "Title (2020)"
        deep.mkdir(parents=True)
        source = deep / "movie.mkv"
        source.write_bytes(b"ORIGINAL")
        replace.retained_path_for(source).write_bytes(b"ORIGINAL")
        replace.staging_path_for(source).write_bytes(b"NEW")
        source.unlink()
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())
        self.assertEqual(report.resolved[str(source)], "restored the original")

    def test_recover_directory_never_descends_into_a_working_directory(self) -> None:
        """The scan never reads inside ShrinkRay's own working directories
        (STAGING_DIR_PREFIX); the recovery walk applies the same exclusion."""
        workdir = self.root / ".shrinkray-abc123"
        workdir.mkdir()
        debris = workdir / "movie.mkv.shrinkray-staging"
        debris.write_bytes(b"NEW")
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertTrue(debris.exists())
        self.assertEqual(report, replace.RecoveryReport())

    def test_recover_directory_skips_every_dot_directory_like_the_scan(self) -> None:
        """Issue #774 round 3, finding 1: the criterion asks for the scan's
        own exclusions, and the scan skips every dot-directory below its root
        (issue #439) - a read-only snapshot tree inside the library must not
        be walked or touched."""
        snapshot = _interrupt(self.root / ".snapshots" / "Title")
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertTrue(replace.staging_path_for(snapshot).exists())
        self.assertTrue(replace.retained_path_for(snapshot).exists())
        self.assertEqual(report, replace.RecoveryReport())

    def test_a_dot_directory_named_as_the_root_is_still_recovered(self) -> None:
        """The dot rule is scoped to the walk root, as the scan's is: naming
        the folder itself is how an operator recovers a swap there."""
        source = _interrupt(self.root / ".hidden")
        report = replace.recover_directory(self.root / ".hidden", claim_folder=_claim)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual(report.resolved, {str(source): "restored the original"})

    def test_one_read_only_title_folder_does_not_strand_the_others(self) -> None:
        """Issue #774 round 3, finding 1, the reviewer's case: twenty title
        folders with an interrupted swap, one read-only. A failure there
        aborted the whole walk and stranded the folders after it; now each
        recoverable source is restored and the read-only one is reported by
        its full path."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        sources = [_interrupt(self.root / f"Title {index:02d}") for index in range(20)]
        stuck = sources[7].parent
        stuck.chmod(0o555)
        try:
            report = replace.recover_directory(self.root, claim_folder=_claim)
        finally:
            # before tearDown: the temp tree cannot be removed read-only
            stuck.chmod(0o755)
        for index, source in enumerate(sources):
            if index == 7:
                continue
            self.assertEqual(source.read_bytes(), b"ORIGINAL")
            self.assertEqual(report.resolved[str(source)], "restored the original")
        self.assertFalse(sources[7].exists())
        self.assertTrue(replace.retained_path_for(sources[7]).exists())
        # the slot cannot be created in a read-only folder: nobody holds it
        # and nobody can, so its source is a failure, never a "held" folder
        # waiting for a holder (round 5, finding 1). With no lock file there
        # the restore is tried without the slot (round 24); the read-only
        # folder refuses the rename, and the failure names the manual step
        self.assertNotIn(str(stuck), report.held)
        self.assertNotIn(str(sources[7]), report.resolved)
        retained = replace.retained_path_for(sources[7])
        self.assertIn(
            f"rename '{retained}' back to '{sources[7]}' by hand", report.failed[str(sources[7])]
        )

    def test_an_unreadable_folder_is_reported_and_the_walk_goes_on(self) -> None:
        """A folder the walk cannot list is named in the report; the
        folders beside it are still recovered."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        blocked = self.root / "Blocked"
        blocked.mkdir()
        source = _interrupt(self.root / "Title")
        blocked.chmod(0o000)
        try:
            report = replace.recover_directory(self.root, claim_folder=_claim)
        finally:
            blocked.chmod(0o755)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertIn(str(blocked), report.unreadable)

    def test_a_failed_rename_is_reported_and_the_walk_goes_on(self) -> None:
        """A rename the filesystem refuses (a file held open on Windows)
        stops that one source, by its full path, not the walk."""
        refused = _interrupt(self.root / "A")
        restored = _interrupt(self.root / "B")
        real_rename = os.rename

        def rename(src: Path, dst: Path) -> None:
            if Path(dst) == refused:
                raise PermissionError(13, "in use", str(src))
            real_rename(src, dst)

        with mock.patch.object(replace.os, "rename", side_effect=rename):
            report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(restored.read_bytes(), b"ORIGINAL")
        self.assertEqual(report.resolved, {str(restored): "restored the original"})
        self.assertIn("in use", report.failed[str(refused)])
        self.assertTrue(replace.retained_path_for(refused).exists())

    def test_a_folder_a_live_encoder_holds_is_left_alone(self) -> None:
        """Issue #774 round 3, finding 2: a staging copy beside a present
        source is a running stage's in-flight copy while an encoder holds the
        folder - recovery must not discard it, and says why it stayed."""
        folder = self.root / "Title"
        folder.mkdir()
        source = folder / "movie.mkv"
        source.write_bytes(b"ORIGINAL")
        staged = replace.staging_path_for(source)
        staged.write_bytes(b"IN FLIGHT")
        held = lock_mod.acquire_encode_slot(folder, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(staged.read_bytes(), b"IN FLIGHT")
        self.assertEqual(report.resolved, {})
        self.assertIn("rival-encode", report.held[str(folder)])

    def test_an_uninspectable_lock_is_a_failure_not_a_holder(self) -> None:
        """Round 5, finding 1: a lock that exists but cannot be inspected
        names no live holder - waiting for one cannot help, so the source
        is reported as failed, untouched."""
        source = _interrupt(self.root / "Title")
        (source.parent / ".shrinkray_encode.lock").write_text("1 x y", encoding="ascii")
        unreadable = lock_mod.LockUnreadableError("could not inspect it: EIO")
        with mock.patch.object(lock_mod, "_silence_seconds", side_effect=unreadable):
            report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertFalse(source.exists())
        self.assertEqual(report.held, {})
        self.assertIn("could not inspect the encode lock", report.failed[str(source)])

    def test_a_stale_lock_does_not_hold_the_folder(self) -> None:
        """A lock silent past the stale window is a dead run's (the lock
        module's own rule): recovery takes the slot and resolves the swap."""
        source = _interrupt(self.root / "Title")
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("1 watch deadbeef0000", encoding="ascii")
        long_ago = time.time() - lock_mod.stale_window_seconds() - 60
        os.utime(dead, (long_ago, long_ago))
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual(report.resolved, {str(source): "restored the original"})
        self.assertFalse(dead.exists())

    def test_whoever_takes_the_slot_recovers_the_folder_first(self) -> None:
        """Issue #774 round 4, finding 1, the reviewer's race: a run killed
        mid-swap leaves its lock live, so the boot walk leaves the folder
        alone; before the one retry, the watcher reclaims the now-stale lock
        for ANOTHER file in the same season folder and holds it for hours.
        Taking the slot must first put the missing source back, before that
        encode stages anything."""
        season = self.root / "Show" / "Season 1"
        source = _interrupt(season)
        dead = season / ".shrinkray_encode.lock"
        dead.write_text("1 watch deadbeef0000", encoding="ascii")
        # boot: the dead run's lock is still live, so the walk leaves it
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertIn(str(season), report.held)
        self.assertFalse(source.exists())
        # the stale window passes; the watcher's pass for the next episode
        long_ago = time.time() - lock_mod.stale_window_seconds() - 60
        os.utime(dead, (long_ago, long_ago))
        with lock_mod.guard_encodes(season, holder="watch"):
            self.assertEqual(source.read_bytes(), b"ORIGINAL")
            self.assertFalse(replace.staging_path_for(source).exists())

    def test_a_staging_copy_that_cannot_be_removed_is_a_failure(self) -> None:
        """Round 4, finding 4: a discard that fails (a file held open on
        Windows) must not be reported as discarded."""
        folder = self.root / "Title"
        folder.mkdir()
        source = folder / "movie.mkv"
        source.write_bytes(b"ORIGINAL")
        staged = replace.staging_path_for(source)
        staged.write_bytes(b"PARTIAL")
        with mock.patch.object(Path, "unlink", autospec=True, side_effect=_staging_in_use):
            report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertTrue(staged.exists())
        self.assertEqual(report.resolved, {})
        self.assertIn("could not be removed", report.failed[str(source)])

    def test_a_restore_whose_staging_copy_stays_says_both(self) -> None:
        """The original IS back even when its staging copy cannot be
        removed: the failure says so instead of 'could not be recovered'."""
        source = _interrupt(self.root / "Title")
        with mock.patch.object(Path, "unlink", autospec=True, side_effect=_staging_in_use):
            report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertIn("original restored", report.failed[str(source)])
        self.assertEqual(report.resolved, {})

    def test_the_walk_files_a_staging_only_source_as_failed(self) -> None:
        folder = self.root / "Title"
        folder.mkdir()
        source = folder / "movie.mkv"
        staged = replace.staging_path_for(source)
        staged.write_bytes(b"NEW")
        report = replace.recover_directory(self.root, claim_folder=_claim)
        self.assertEqual(staged.read_bytes(), b"NEW")
        self.assertEqual(report.resolved, {})
        self.assertIn("only a staging copy remains", report.failed[str(source)])

    def test_taking_the_slot_never_discards_a_staging_only_source(self) -> None:
        """guard_encodes' recovery on taking the slot - before every encode
        in the folder - leaves the staging-only state alone and logs it."""
        folder = self.root / "Title"
        folder.mkdir()
        source = folder / "movie.mkv"
        staged = replace.staging_path_for(source)
        staged.write_bytes(b"NEW")
        with (
            mock.patch.object(lock_mod, "log_error") as log_error,
            lock_mod.guard_encodes(folder, holder="watch"),
        ):
            self.assertEqual(staged.read_bytes(), b"NEW")
        self.assertTrue(staged.exists())
        self.assertIn(str(source), log_error.call_args.args[0])
        self.assertIn("only a staging copy remains", log_error.call_args.args[0])

    def test_a_named_staging_only_source_takes_no_slot(self) -> None:
        """restore_interrupted_source returns the manual step for the
        caller's visible skip, without taking the slot."""
        folder = self.root / "Title"
        folder.mkdir()
        source = folder / "movie.mkv"
        replace.staging_path_for(source).write_bytes(b"NEW")
        with mock.patch.object(lock_mod, "guard_encodes") as guard:
            reason = lock_mod.restore_interrupted_source(source, "encode-job")
        guard.assert_not_called()
        self.assertIn("only a staging copy remains", reason or "")

    def _lock_cannot_be_created(self) -> AbstractContextManager[object]:
        """The lock file's creation fails as on a full disk; every other
        open goes through. An existing lock file still answers EEXIST, as a
        real `O_CREAT | O_EXCL` does before it needs any space (round 25)."""
        real_open = os.open

        def full_disk(path: str, flags: int, *args: int) -> int:
            if str(path).endswith(".shrinkray_encode.lock") and not os.path.lexists(path):
                raise OSError(28, "No space left on device")
            return real_open(path, flags, *args)

        return mock.patch.object(lock_mod.os, "open", side_effect=full_disk)

    def test_a_full_disk_still_restores_when_no_encoder_holds_the_folder(self) -> None:
        """Issue #774 round 24: the restore is a rename and needs no free
        space, but taking the slot writes the lock file. With the lock not
        creatable and no lock file in the folder, nobody can be mid-swap
        there: the walk restores without the slot and says so."""
        source = _interrupt(self.root / "Title")
        with (
            self._lock_cannot_be_created(),
            mock.patch.object(lock_mod, "log_warning") as log_warning,
        ):
            report = replace.recover_directory(
                self.root,
                claim_folder=lambda folder: lock_mod.try_encode_slot(folder, "swap-recovery"),
            )
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual(report.resolved, {str(source): "restored the original"})
        self.assertEqual(report.failed, {})
        warning = log_warning.call_args.args[0]
        self.assertIn(f"'{source.parent}'", warning)
        self.assertIn("without the encode slot", warning)
        self.assertIn("No space left on device", warning)

    def test_a_live_holder_is_held_on_a_full_disk_too(self) -> None:
        """Round 24/25: a live encoder's lock file answers EEXIST before the
        full disk matters, so the claim takes the busy path: the folder is
        held, as on a disk with space, and nothing is renamed."""
        source = _interrupt(self.root / "Title")
        held = lock_mod.acquire_encode_slot(source.parent, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        with self._lock_cannot_be_created():
            report = replace.recover_directory(
                self.root,
                claim_folder=lambda folder: lock_mod.try_encode_slot(folder, "swap-recovery"),
            )
        self.assertFalse(source.exists())
        self.assertEqual(report.resolved, {})
        self.assertIn("rival-encode", report.held[str(source.parent)])

    def test_a_lock_left_behind_by_a_failed_stamp_still_refuses(self) -> None:
        """Round 25: on a full disk the lock file may be created (an inode)
        while its stamp cannot be written; `_claim` then removes it. When
        that removal fails too, a lock file is in the folder and the claim
        cannot tell it from a holder's: the folder is refused, never
        recovered without the slot. This is one of the two cases the
        lock-file check guards; the other, a claimant creating the lock
        between the failed create and the check, is a race not reproduced."""
        source = _interrupt(self.root / "Title")
        real_open, real_fdopen, real_unlink = os.open, os.fdopen, Path.unlink
        lock_fds: set[int] = set()

        def track_the_lock(path: str, flags: int, *args: int) -> int:
            fd = real_open(path, flags, *args)
            if str(path).endswith(".shrinkray_encode.lock"):
                lock_fds.add(fd)
            return fd

        def no_space_for_the_stamp(fd: int, *args: Any, **kwargs: Any) -> Any:
            if fd in lock_fds:
                raise OSError(28, "No space left on device")
            return real_fdopen(fd, *args, **kwargs)

        def the_lock_stays(path: Path, missing_ok: bool = False) -> None:
            if path.name == ".shrinkray_encode.lock":
                raise PermissionError("cannot remove it")
            real_unlink(path, missing_ok=missing_ok)

        with (
            mock.patch.object(lock_mod.os, "open", side_effect=track_the_lock),
            mock.patch.object(lock_mod.os, "fdopen", side_effect=no_space_for_the_stamp),
            mock.patch.object(Path, "unlink", autospec=True, side_effect=the_lock_stays),
        ):
            report = replace.recover_directory(
                self.root,
                claim_folder=lambda folder: lock_mod.try_encode_slot(folder, "swap-recovery"),
            )
        self.assertFalse(source.exists())
        self.assertEqual(report.resolved, {})
        self.assertIn("could not write the encode lock", report.failed[str(source)])

    def test_a_named_source_is_restored_on_a_full_disk(self) -> None:
        """Round 24: the same through `restore_interrupted_source`, which a
        job or `shrinkray encode` naming the file calls before reading it."""
        source = _interrupt(self.root / "Title")
        with self._lock_cannot_be_created():
            reason = lock_mod.restore_interrupted_source(source, "encode-job")
        self.assertIsNone(reason)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")

    def test_a_refused_restore_names_the_rename_to_do_by_hand(self) -> None:
        """Round 24: when the restoring rename itself is refused, the failure
        names the manual step, through both the walk and a named source."""
        source = _interrupt(self.root / "Title")
        retained = replace.retained_path_for(source)
        real_rename = os.rename

        def refuse_the_original(src: str, dst: str) -> None:
            if str(src).endswith(replace.RETAINED_SUFFIX):
                raise PermissionError("the file is in use")
            real_rename(src, dst)

        manual = f"rename '{retained}' back to '{source}' by hand"
        with mock.patch.object(replace.os, "rename", side_effect=refuse_the_original):
            report = replace.recover_directory(self.root, claim_folder=_claim)
            reason = lock_mod.restore_interrupted_source(source, "encode-job")
        self.assertIn(manual, report.failed[str(source)])
        self.assertIn(manual, reason or "")
        self.assertEqual(retained.read_bytes(), b"ORIGINAL")

    def test_recover_folder_does_not_descend(self) -> None:
        """The slot holder's recovery covers its own folder only: a
        subfolder has its own slot and its own holder."""
        top = _interrupt(self.root / "Title")
        below = _interrupt(self.root / "Title" / "Extras")
        report = replace.recover_folder(self.root / "Title")
        self.assertEqual(top.read_bytes(), b"ORIGINAL")
        self.assertFalse(below.exists())
        self.assertEqual(report.resolved, {str(top): "restored the original"})

    def test_recover_claimed_folder_claims_and_recovers_its_own_folder_only(self) -> None:
        """Issue #774 round 12: the boot retry's per-folder step takes the
        named folder's slot alone and does not descend."""
        top = _interrupt(self.root / "Title")
        below = _interrupt(self.root / "Title" / "Extras")
        claimed: list[Path] = []

        def claim(folder: Path):
            claimed.append(folder)
            return _claim(folder)

        report = replace.recover_claimed_folder(self.root / "Title", claim_folder=claim)
        self.assertEqual(claimed, [self.root / "Title"])
        self.assertEqual(top.read_bytes(), b"ORIGINAL")
        self.assertFalse(below.exists())
        self.assertEqual(report.resolved, {str(top): "restored the original"})

    def test_recover_directory_follows_a_file_link_to_its_target(self) -> None:
        """Issue #896: a library holds a movie as a symbolic link; the swap's
        siblings sit beside the file the link leads to, in that folder, and
        that folder's encode slot is the one taken."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        replace.retained_path_for(target).write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        _symlink_or_skip(self, library / "shown.mkv", target)
        claimed: list[Path] = []

        def claim(folder: Path):
            claimed.append(folder)
            return _claim(folder)

        report = replace.recover_directory(library, claim_folder=claim)
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(target).exists())
        self.assertEqual(report.resolved, {str(target): "restored the original"})
        self.assertEqual(claimed, [target.parent])

    def test_recover_directory_recovers_only_the_linked_source_outside_the_walk(self) -> None:
        """Issue #896: a link outside the walked folder recovers the source it
        points at, not another interrupted swap beside the target."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        store = root / "store"
        target = _interrupt(store)
        other = store / "other.mkv"
        replace.retained_path_for(other).write_bytes(b"ORIGINAL")
        replace.staging_path_for(other).write_bytes(b"NEW")
        _symlink_or_skip(self, library / "shown.mkv", target)
        report = replace.recover_directory(library, claim_folder=_claim)
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertEqual(report.resolved, {str(target): "restored the original"})
        self.assertTrue(replace.swap_interrupted(other))

    def test_recover_directory_recovers_a_linked_target_in_a_walked_folder_once(self) -> None:
        """Issue #896: when the walk already covers the target folder, the link
        does not add a second recovery of it."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        target = _interrupt(library / "store")
        _symlink_or_skip(self, library / "shown.mkv", target)
        claimed: list[Path] = []

        def claim(folder: Path):
            claimed.append(folder)
            return _claim(folder)

        report = replace.recover_directory(library, claim_folder=claim)
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertEqual(report.resolved, {str(target): "restored the original"})
        self.assertEqual(claimed, [target.parent])

    def test_preview_recovery_names_a_linked_files_swap_without_touching_it(self) -> None:
        """Issue #896: the dry-run twin lists the target's swap and changes
        nothing."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        replace.retained_path_for(target).write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        _symlink_or_skip(self, library / "shown.mkv", target)
        report = replace.preview_recovery(library)
        self.assertEqual(report.resolved, {str(target): "would restore the original"})
        self.assertFalse(target.exists())
        self.assertTrue(replace.staging_path_for(target).exists())
        self.assertEqual(list(root.rglob(".shrinkray_encode.lock")), [])

    def test_recover_directory_never_discards_a_linked_staging_only_target(self) -> None:
        """Issue #896: a link to a target whose retained original is gone
        reports the staging-only state and leaves the only bytes alone."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        replace.staging_path_for(target).write_bytes(b"NEW")
        _symlink_or_skip(self, library / "shown.mkv", target)
        report = replace.recover_directory(library, claim_folder=_claim)
        self.assertTrue(replace.staging_path_for(target).exists())
        self.assertEqual(report.resolved, {})
        self.assertIn("only a staging copy remains", report.failed[str(target)])

    def test_restore_interrupted_source_follows_a_file_link(self) -> None:
        """Issue #896: the named-file recovery of `encode <link>` and an
        encode job resolves the link and restores the target under its slot."""
        root = Path(self.tmp.name).resolve()
        link = root / "library" / "shown.mkv"
        link.parent.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        replace.retained_path_for(target).write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        _symlink_or_skip(self, link, target)
        reason = lock_mod.restore_interrupted_source(link, "encode-job")
        self.assertIsNone(reason)
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(target).exists())

    def test_restore_interrupted_source_claims_the_linked_files_target_folder(self) -> None:
        """Issue #896: the encode slot taken for a named link is the target
        folder's, not the link folder's."""
        root = Path(self.tmp.name).resolve()
        link = root / "library" / "shown.mkv"
        link.parent.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        replace.retained_path_for(target).write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        _symlink_or_skip(self, link, target)
        held = lock_mod.acquire_encode_slot(target.parent, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        reason = lock_mod.restore_interrupted_source(link, "encode-job")
        self.assertIn("rival-encode", reason or "")
        self.assertFalse(target.exists())
        self.assertTrue(replace.staging_path_for(target).exists())
        self.assertFalse((link.parent / ".shrinkray_encode.lock").exists())

    def test_recover_directory_keeps_a_linked_target_inside_allowed_roots_only(self) -> None:
        """Issue #896: the boot walk's containment boundary - a link whose
        target folder is outside the allowed roots is named, not written to;
        a target in another allowed root is recovered."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        store = root / "store"
        target = _interrupt(store)
        _symlink_or_skip(self, library / "shown.mkv", target)
        claimed: list[Path] = []

        def claim(folder: Path):
            claimed.append(folder)
            return _claim(folder)

        report = replace.recover_directory(library, claim_folder=claim, allowed_roots=[library])
        self.assertEqual(claimed, [])
        self.assertFalse(target.exists())
        self.assertTrue(replace.staging_path_for(target).exists())
        self.assertEqual(report.outside, {str(target): "outside the allowed roots"})

        report = replace.recover_directory(
            library, claim_folder=claim, allowed_roots=[library, store]
        )
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertEqual(report.outside, {})
        self.assertEqual(claimed, [store])

    def test_recover_directory_reports_a_link_it_cannot_inspect(self) -> None:
        """Issue #896: a link whose target cannot be inspected is recorded,
        so `retained recover --dir` fails instead of reporting a clean tree."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        loop = library / "loop.mkv"
        _symlink_or_skip(self, loop, loop)
        report = replace.recover_directory(library, claim_folder=_claim)
        self.assertIn(str(loop), report.unchecked)
        reason = report.unchecked[str(loop)]
        self.assertIn("was not checked for an interrupted swap", reason)
        self.assertNotIn(str(loop), reason)
        self.assertIn("remove the link", reason)
        self.assertIn("target folder's permissions", reason)
        preview = replace.preview_recovery(library)
        self.assertIn(str(loop), preview.unchecked)

    def test_recover_directory_discards_an_orphaned_staging_copy_behind_a_link(self) -> None:
        """Issue #896: a linked target left present with its staging copy
        beside it (a recovery killed between its rename and unlink, or a
        crash during staging) is cleaned through the live link."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        target.write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        _symlink_or_skip(self, library / "shown.mkv", target)
        preview = replace.preview_recovery(library)
        self.assertEqual(preview.resolved, {str(target): "would discard an orphaned staging copy"})
        self.assertTrue(replace.staging_path_for(target).exists())
        report = replace.recover_directory(library, claim_folder=_claim)
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(target).exists())
        self.assertEqual(report.resolved, {str(target): "discarded an orphaned staging copy"})

    def test_a_held_linked_target_retries_only_the_linked_source(self) -> None:
        """Issue #896: a target outside the walk listed for one link keeps
        that restriction when its folder is held and retried after release."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        store = root / "store"
        target = _interrupt(store)
        other = store / "other.mkv"
        replace.retained_path_for(other).write_bytes(b"ORIGINAL")
        replace.staging_path_for(other).write_bytes(b"NEW")
        _symlink_or_skip(self, library / "shown.mkv", target)
        held = lock_mod.acquire_encode_slot(store, holder="rival-encode")
        report = replace.recover_directory(library, claim_folder=_claim)
        self.assertIn("rival-encode", report.held[str(store)])
        self.assertEqual(report.held_staged[str(store)], [replace.staging_path_for(target).name])
        lock_mod.release_encode_slot(held)
        retried = replace.recover_claimed_folder(
            store,
            claim_folder=_claim,
            staged_names=report.held_staged[str(store)],
        )
        self.assertEqual(retried.resolved, {str(target): "restored the original"})
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertTrue(replace.swap_interrupted(other))

    def test_swap_source_for_rejects_a_loop(self) -> None:
        """Issue #896: a link that leads to itself is unresolvable on every
        Python version, never returned as its own target."""
        root = Path(self.tmp.name).resolve()
        loop = root / "loop.mkv"
        _symlink_or_skip(self, loop, loop)
        with self.assertRaises((OSError, RuntimeError)):
            replace.swap_source_for(loop)

    def test_a_link_to_a_long_named_source_does_not_fail_the_walk(self) -> None:
        """Issue #896: a healthy live link whose target name leaves no room
        for the staging suffix (`NAME_MAX`) is not an uninspectable link - the
        staging copy is simply absent (Python before 3.14 raised ENAMETOOLONG
        from Path.exists)."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        store = root / "store"
        store.mkdir()
        try:
            name_max = os.pathconf(store, "PC_NAME_MAX")
        except (AttributeError, OSError, ValueError):
            name_max = 255
        if name_max <= len(".mkv") + len(replace.STAGING_SUFFIX) + 10:
            self.skipTest("file names on this filesystem are too short to test NAME_MAX")
        length = name_max - len(replace.STAGING_SUFFIX) + 1
        target = store / ("a" * (length - len(".mkv")) + ".mkv")
        try:
            target.write_bytes(b"FILM")
        except OSError as error:
            self.skipTest(f"cannot create a long file name here: {error}")
        _symlink_or_skip(self, library / "shown.mkv", target)
        self.assertGreater(len(replace.staging_path_for(target).name), name_max)
        self.assertIsNone(replace.swap_behind_link(library / "shown.mkv"))
        report = replace.recover_directory(library, claim_folder=_claim)
        self.assertEqual(report.unchecked, {})
        self.assertEqual(report.resolved, {})
        self.assertEqual(report.failed, {})

    def test_recover_directory_matches_a_linked_target_spelled_in_a_different_case(self) -> None:
        """Issue #896: on a case-insensitive filesystem a link's stored target
        spelling can differ in case from the swap siblings' names; the walk
        matches the present staging file under the folder's name folding."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        store = root / "store"
        store.mkdir()
        actual = store / "film.mkv"
        replace.retained_path_for(actual).write_bytes(b"ORIGINAL")
        replace.staging_path_for(actual).write_bytes(b"NEW")
        _symlink_or_skip(self, library / "shown.mkv", actual)
        spelled = store / "Film.mkv"
        real_lstat = os.lstat

        def lstat(path: object) -> os.stat_result:
            # what a case-insensitive filesystem does for the link's stored
            # target spelling: the wanted staging name resolves to the present
            # staging file
            proposed = Path(str(path))
            if proposed.parent == store and proposed.name == "Film.mkv.shrinkray-staging":
                return real_lstat(store / "film.mkv.shrinkray-staging")
            return real_lstat(path)

        with (
            mock.patch.object(replace, "swap_behind_link", return_value=spelled),
            mock.patch.object(replace.os, "lstat", side_effect=lstat),
        ):
            report = replace.recover_directory(library, claim_folder=_claim)
        self.assertEqual(report.resolved, {str(actual): "restored the original"})
        self.assertEqual(actual.read_bytes(), b"ORIGINAL")

    def test_degenerate_inode_numbers_do_not_match_unrelated_staging_names(self) -> None:
        """Issue #896: a mount that reports `st_ino == 0` for every entry
        (some FAT/exFAT, SMB and FUSE mounts) has no identity to compare; a
        wanted staging name must not match an unrelated present one."""
        root = Path(self.tmp.name).resolve()
        folder = root / "store"
        folder.mkdir()
        (folder / "aaa.mkv.shrinkray-staging").write_bytes(b"OTHER")
        (folder / "film.mkv.shrinkray-staging").write_bytes(b"NEW")
        real_lstat = os.lstat

        def lstat(path: object) -> os.stat_result:
            proposed = Path(str(path))
            if proposed.parent == folder and proposed.name == "Film.mkv.shrinkray-staging":
                result = real_lstat(folder / "film.mkv.shrinkray-staging")
            else:
                result = real_lstat(path)
            fields = list(result)
            fields[1] = 0
            return os.stat_result(fields)

        with mock.patch.object(replace.os, "lstat", side_effect=lstat):
            matched = replace._match_staged_names(
                {"Film.mkv.shrinkray-staging"},
                ["aaa.mkv.shrinkray-staging", "film.mkv.shrinkray-staging"],
                folder,
            )
            exact = replace._match_staged_names(
                {"film.mkv.shrinkray-staging"},
                ["aaa.mkv.shrinkray-staging", "film.mkv.shrinkray-staging"],
                folder,
            )
        self.assertEqual(matched, set())
        self.assertEqual(exact, {"film.mkv.shrinkray-staging"})

    def test_a_degenerate_inode_number_does_not_let_a_linked_target_inside_an_allowed_root(
        self,
    ) -> None:
        """Issue #896: a mount that reports `st_ino == 0` for every entry
        cannot prove two folders are the same; the containment check must fall
        back to the real-path comparison and keep the target outside."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        store = root / "store"
        source = _interrupt(store)
        _symlink_or_skip(self, library / "shown.mkv", source)
        real_stat = os.stat

        def stat_without_inode(path: object, *, follow_symlinks: bool = True) -> os.stat_result:
            result = real_stat(path, follow_symlinks=follow_symlinks)
            fields = list(result)
            fields[1] = 0
            return os.stat_result(fields)

        with mock.patch.object(replace.os, "stat", side_effect=stat_without_inode):
            self.assertFalse(replace._same_folder(store, library))
            self.assertFalse(replace._under_any_root(store, [library]))
            report = replace.recover_directory(
                library, claim_folder=_claim, allowed_roots=[library]
            )
        self.assertEqual(report.resolved, {})
        self.assertEqual(report.outside, {str(source): "outside the allowed roots"})
        self.assertFalse(source.exists())
        self.assertTrue(replace.staging_path_for(source).exists())
        self.assertEqual(list(store.glob(".shrinkray_encode.lock")), [])

    def test_a_folder_whose_entries_cannot_be_statted_still_reports_its_swap(self) -> None:
        """Issue #896: on a filesystem that does not report the entry kind,
        `DirEntry.is_dir`/`is_symlink` stat; in a folder that can be listed
        but not searched the walk still finds the staging file by name and
        records the entry it could not inspect, never a clean tree."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        source = _interrupt(library)
        names = [path.name for path in sorted(library.iterdir())]
        real_scandir = os.scandir

        class UnreadableEntry:
            def __init__(self, name: str) -> None:
                self.name = name

            def is_dir(self) -> bool:
                raise PermissionError(13, "Permission denied")

            def is_symlink(self) -> bool:
                raise PermissionError(13, "Permission denied")

        class FakeScandir:
            def __init__(self) -> None:
                self._entries = [UnreadableEntry(name) for name in names]

            def __enter__(self) -> list[UnreadableEntry]:
                return self._entries

            def __exit__(self, *args: object) -> bool:
                return False

        def scandir(folder: object) -> object:
            if Path(str(folder)) == library:
                return FakeScandir()
            return real_scandir(folder)

        with mock.patch("shrinkray.replace.os.scandir", side_effect=scandir):
            report = replace.recover_directory(library, claim_folder=_claim)
        self.assertEqual(report.resolved, {str(source): "restored the original"})
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        retained = str(library / (source.name + replace.RETAINED_SUFFIX))
        self.assertIn(retained, report.unchecked)
        reason = report.unchecked[retained]
        self.assertIn("was not checked for an interrupted swap", reason)
        self.assertIn("Permission denied", reason)
        self.assertNotIn("link", reason)
        self.assertIn("folder's permissions", reason)

    def test_allowed_roots_compare_by_filesystem_identity(self) -> None:
        """Issue #896: a linked target whose stored spelling differs only in
        what the filesystem folds is inside an allowed root on that platform,
        and a spelling the filesystem keeps apart is outside."""
        root = Path(self.tmp.name).resolve()
        library = root / "Library"
        store = library / "Store"
        store.mkdir(parents=True)
        spelled = root / "library" / "store"
        self.assertTrue(replace._under_any_root(store, [library]))
        # on a case-sensitive filesystem `spelled` is a different folder; on a
        # case-insensitive one it resolves to the same Store
        self.assertEqual(
            replace._under_any_root(spelled, [library]),
            spelled.exists() and os.path.samefile(store, spelled),
        )
        outside = root / "Elsewhere" / "Store"
        outside.mkdir(parents=True)
        self.assertFalse(replace._under_any_root(outside, [library]))

    def test_linked_target_in_a_distinct_unicode_sibling_folder_stays_outside(self) -> None:
        """Issue #896: NTFS keeps Straße and Strasse apart; the containment
        check asks the filesystem instead of folding Unicode case."""
        root = Path(self.tmp.name).resolve()
        media = root / "Media"
        allowed = media / "Straße"
        allowed.mkdir(parents=True)
        if (media / "Strasse").exists():
            self.skipTest("this filesystem folds Straße and Strasse")
        store = media / "Strasse" / "store"
        source = _interrupt(store)
        _symlink_or_skip(self, allowed / "shown.mkv", source)
        with mock.patch.object(
            replace.os.path, "normcase", side_effect=lambda path: os.fspath(path).lower()
        ):
            self.assertFalse(replace._under_any_root(store, [allowed]))
            report = replace.recover_directory(
                allowed, claim_folder=_claim, allowed_roots=[allowed]
            )
        self.assertEqual(report.resolved, {})
        self.assertEqual(report.outside, {str(source): "outside the allowed roots"})
        self.assertFalse(source.exists())
        self.assertTrue(replace.staging_path_for(source).exists())
        self.assertEqual(list(store.glob(".shrinkray_encode.lock")), [])

    def test_allowed_roots_match_inside_a_root_though_a_case_alias_sits_below_it(self) -> None:
        """Issue #896: a case-variant symlink below an allowed root must not
        make the root and its target use different folding; the walk recovers
        the linked target as inside the allowed root."""
        root = Path(self.tmp.name).resolve()
        media = root / "Media"
        hidden = media / ".hidden"
        store = hidden / "Store"
        source = _interrupt(store)
        alias = hidden / "sTORE"
        try:
            alias.symlink_to(store, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"no symlinks here: {error}")
        library = root / "library"
        library.mkdir()
        _symlink_or_skip(self, library / "shown.mkv", source)
        report = replace.recover_directory(library, claim_folder=_claim, allowed_roots=[media])
        self.assertEqual(report.outside, {})
        self.assertEqual(report.resolved, {str(source): "restored the original"})
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())


class TestLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.connection = db.connect(Path(self.tmp.name) / "metadata.db")
        self.source = Path(self.tmp.name) / "movie.mkv"
        self.source.write_bytes(b"ORIGINAL" * 100)

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_a_swapped_original_is_listed(self) -> None:
        retained = replace.retained_path_for(self.source)
        db.add_retained(self.connection, self.source, retained, None, 800, 30)
        rows = db.list_retained(self.connection)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["retained_path"], str(retained))
        self.assertEqual(rows[0]["size_before"], 800)
        self.assertEqual(rows[0]["size_after"], 30)

    def test_the_ledger_links_the_encode(self) -> None:
        file_id = db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.source,
                mtime=self.source.stat().st_mtime,
                size=self.source.stat().st_size,
                name="movie",
                category="Cat",
            ),
        )
        encode_id = db.add_encode(
            self.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            800,
            30,
            96.25,
            chosen_crf=30,
            achieved_vmaf=95.2,
        )
        retained = replace.retained_path_for(self.source)
        db.add_retained(self.connection, self.source, retained, encode_id, 800, 30)
        rows = db.list_retained(self.connection)
        self.assertEqual(rows[0]["encode_id"], encode_id)
        self.assertEqual(rows[0]["file_id"], file_id)

    def test_an_empty_ledger_lists_nothing(self) -> None:
        self.assertEqual(db.list_retained(self.connection), [])

    def test_the_retained_table_exists_from_v14_onwards(self) -> None:
        version = self.connection.execute("SELECT version FROM schema_version").fetchone()[0]
        # the ledger landed in migration 14; later migrations must not drop it
        self.assertGreaterEqual(version, 14)
        columns = [row[1] for row in self.connection.execute("PRAGMA table_info(retained)")]
        for expected in (
            "source_path",
            "retained_path",
            "encode_id",
            "size_before",
            "size_after",
            "created_at",
        ):
            self.assertIn(expected, columns)


class TestSwapGate(unittest.TestCase):
    """Issue #130: the swap gate is the last code before a file enters the
    library, so it re-checks size even though the engine already refused a grown
    encode. A bug upstream must not be able to make the library bigger."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "movie.mkv"
        self.source.write_bytes(b"ORIGINAL" * 100)
        self.output = self.root / "enc" / "movie.mkv"
        self.output.parent.mkdir()
        self.connection = db.connect(self.root / "metadata.db")

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def _swap(self) -> None:
        from shrinkray.__main__ import _swap_into_place

        _swap_into_place(self.connection, self.source, self.output)

    def test_a_grown_output_is_refused(self) -> None:
        self.output.write_bytes(b"BIGGER" * 200)
        self._swap()
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)
        self.assertFalse(replace.retained_path_for(self.source).exists())

    def test_an_identical_output_is_refused(self) -> None:
        """Equal size is not a shrink: nothing gained, a generation loss paid."""
        self.output.write_bytes(self.source.read_bytes())
        self._swap()
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL" * 100)

    def test_a_smaller_output_is_swapped(self) -> None:
        """The regression guard: the gate must not block the normal case."""
        self.output.write_bytes(b"new" * 10)
        self._swap()
        self.assertEqual(self.source.read_bytes(), b"new" * 10)
        self.assertTrue(replace.retained_path_for(self.source).exists())
        rows = db.list_retained(self.connection)
        self.assertEqual(len(rows), 1)


class TestNoSourceDeletion(unittest.TestCase):
    """The product rule: no code path in ShrinkRay deletes a source."""

    def test_the_module_never_unlinks_a_source(self) -> None:
        import ast

        tree = ast.parse(Path(replace.__file__).read_text())
        unlinks = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("unlink", "remove", "rmtree", "trash")
        ]
        self.assertEqual(len(unlinks), 1, "only _discard may remove a file")
        discard = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_discard"
        )
        self.assertIn(unlinks[0], list(ast.walk(discard)))


if __name__ == "__main__":
    unittest.main()
