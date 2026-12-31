"""Tests for the open failures (issue #799).

The dashboard lists every file whose last failure nothing has settled. The job
history cannot say it: it is pruned, and it names files without their folder.
So the server records a failure per file, every decision about the file clears
it, whoever made it, and a scan drops it with the file.
"""

import contextlib
import errno
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, patch

import typer
from fastapi.testclient import TestClient

from shrinkray import db, service, telemetry
from shrinkray.__main__ import _record_encodes
from shrinkray.config import load_config
from shrinkray.engine import watch
from shrinkray.engine.lock import EncodeBusyError, EncodeSlotUnavailableError
from shrinkray.engine.pipeline import DiskFull
from shrinkray.engine.plan import QualityResult
from shrinkray.replace import STAGING_DIR_PREFIX, retained_path_for, staging_path_for
from shrinkray.server import app as app_module
from shrinkray.server import jobs
from shrinkray.tools.process import Cancelled
from tests.test_db import grace_days_pass, long_missing
from tests.test_watch_output import _eligible_decision, _encoded, _prediction


def _shrunk(movie, output, *args, **kwargs):
    """A smaller encode, in the form the command line reads."""
    output.write_bytes(b"x" * 8)
    return QualityResult(input=movie, output=output, success=True, input_size=16, output_size=8)


class FailuresCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "library"
        self.movie = self._file("A/S01E01.mkv")
        # the same file name in another folder
        self.twin = self._file("B/S01E01.mkv")
        self.connection = db.connect(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def _file(self, name: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 16)
        os.utime(path, (0, 0))  # old enough for the witness (#586)
        return path

    def _open(self) -> list[tuple[str, str]]:
        """The open failures as (path below the library, error), newest first."""
        ids, rows = db.open_failures(self.connection, 100)
        self.assertEqual(ids, [row["id"] for row in rows])
        return [(Path(row["path"]).relative_to(self.root).as_posix(), row["error"]) for row in rows]


class TestTheRecord(FailuresCase):
    def test_a_new_failure_replaces_the_files_earlier_one(self) -> None:
        for movie, error in ((self.movie, "one"), (self.twin, "two"), (self.movie, "three")):
            db.record_failure(self.connection, movie, error)
        self.assertEqual(self._open(), [("A/S01E01.mkv", "three"), ("B/S01E01.mkv", "two")])
        # with an id of its own, so a dismissed one shows up again, also when
        # the newest one was cleared
        self.assertEqual([row["id"] for row in db.open_failures(self.connection, 9)[1]], [3, 2])
        db.clear_failure(self.connection, self.movie)
        db.record_failure(self.connection, self.movie, "four")
        self.assertEqual([row["id"] for row in db.open_failures(self.connection, 9)[1]], [4, 2])

    def test_the_limit_returns_the_newest_and_the_ids_of_all(self) -> None:
        for error in ("one", "two"):
            db.record_failure(self.connection, self.movie, error)
        db.record_failure(self.connection, self.twin, "three")
        ids, rows = db.open_failures(self.connection, 1)
        self.assertEqual((ids, [row["error"] for row in rows]), ([3, 2], ["three"]))

    def test_a_decision_about_a_file_clears_its_failure(self) -> None:
        """By the server or by a run on the command line: both record through
        these functions. A plan says nothing about an encode that failed, also
        when a decision has failed since."""

        def skip() -> None:
            service.save_skip(self.connection, self.movie, "already efficient")

        def plan() -> None:
            service.record_plan(self.connection, self.movie, _prediction(self.movie), load_config())

        for scanned in (False, True):
            for encode_failed, decide, cleared in (
                ((True,), skip, True),
                ((True,), plan, False),
                ((True, False), plan, False),
                ((False,), skip, True),
                ((False,), plan, True),
            ):
                with self.subTest(scanned=scanned, failed=encode_failed, decide=decide.__name__):
                    self.connection.execute("DELETE FROM encodes")
                    self.connection.execute("DELETE FROM plans")
                    self.connection.execute("DELETE FROM failures")
                    self.connection.execute("DELETE FROM files")
                    if scanned:
                        service.ensure_file_row(self.connection, self.movie)
                    db.record_failure(self.connection, self.twin, "the other file")
                    for failed in encode_failed:
                        db.record_failure(self.connection, self.movie, "bad", encode_failed=failed)
                    decide()
                    still_open = [] if cleared else [("A/S01E01.mkv", "bad")]
                    self.assertEqual(
                        self._open(), [*still_open, ("B/S01E01.mkv", "the other file")]
                    )

    def test_an_encode_on_the_command_line_clears_the_failure_once_it_is_in_place(self) -> None:
        """A swap that is declined discards the encode, and the file is as it
        was: its failure stays. So it does when the encode does not get to its
        place in the output folder."""
        still = [("A/S01E01.mkv", "bad")]
        output = Path(self.tmp.name) / "out"
        placed = output / "A" / "S01E01.mkv"
        # move: how the move to the output folder ends; None: it is really made
        for replace, declined, move, still_open in (
            (True, True, None, still),
            (True, False, None, []),
            (False, False, None, []),
            (False, False, "the source changed during the encode", still),
            (False, False, OSError(5, "Input/output error"), still),
        ):
            with self.subTest(replace=replace, declined=declined, move=move):
                self._file("A/S01E01.mkv")
                retained = retained_path_for(self.movie)
                retained.unlink(missing_ok=True)
                placed.unlink(missing_ok=True)
                if declined:
                    retained.write_bytes(b"older")
                db.record_failure(self.connection, self.movie, "bad", encode_failed=True)
                recorded = SimpleNamespace(encode_id=None)
                moved = {"side_effect": [move]} if move else {"wraps": service.publish_output}
                failed = isinstance(move, OSError)
                with (
                    patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=_shrunk),
                    patch("shrinkray.__main__.record_quality_results", return_value=recorded),
                    patch("shrinkray.engine.watch.wait_until_settled", return_value=None),
                    patch("shrinkray.__main__.publish_output", **moved) as publish,
                    self.assertRaises(typer.Exit) if failed else contextlib.nullcontext(),
                ):
                    _record_encodes(
                        self.connection,
                        [self.movie],
                        output,
                        load_config(),
                        dry_run=False,
                        overwrite=False,
                        quality=True,
                        target_vmaf=96.0,
                        threads=None,
                        db_file=Path(self.tmp.name) / "test.db",
                        replace=replace,
                        # like the command: every run with an output folder has one
                        layout=service.MirroredLayout.of(output, [self.root]),
                    )
                self.assertEqual(publish.call_count, 0 if replace else 1)
                self.assertEqual(placed.exists(), not replace and move is None)
                self.assertEqual(self._open(), still_open)

    def test_a_link_clears_the_failure_of_its_target(self) -> None:
        target = self.root / "real.mkv"
        self.movie.rename(target)
        self.movie.symlink_to(target)
        db.record_failure(self.connection, target, "bad")
        db.clear_failure(self.connection, self.movie)
        self.assertEqual(self._open(), [])

    def _scan(self, times: int = 1, **scan) -> list[str]:
        """The files with an open failure after scans that found nothing."""
        for _ in range(times):
            db.prune_missing(self.connection, set(), **(scan or {"scope": str(self.root)}))
        return [path for path, _ in self._open()]

    @long_missing
    def test_scans_drop_the_failure_with_the_file(self) -> None:
        """After the grace period, listed or not: a file that could not be read
        never was. An empty folder does not matter, unlike for the watcher."""
        for listed in (True, False):
            with self.subTest(listed=listed):
                self._file("A/S01E01.mkv")
                if listed:
                    service.ensure_file_row(self.connection, self.movie)
                db.record_failure(self.connection, self.movie, "bad")
                self.movie.unlink()
                self.assertEqual(self._scan(db.MISSING_GRACE - 1), ["A/S01E01.mkv"])
                self.assertEqual(self._scan(), [])

    def test_the_failure_of_a_listed_file_stays_as_long_as_its_row(self) -> None:
        """Three scans can all fall within one start of the server (issue #874)."""
        service.ensure_file_row(self.connection, self.movie)
        db.record_failure(self.connection, self.movie, "bad")
        self.movie.unlink()
        self.assertEqual(self._scan(db.MISSING_GRACE + 1), ["A/S01E01.mkv"])
        grace_days_pass(self.connection)
        self.assertEqual(self._scan(), [])
        self.assertIsNone(db.get_file_by_path(self.connection, self.movie))

    @long_missing
    def test_a_file_that_the_library_leaves_out_takes_its_failure_along(self) -> None:
        """It is there, but its suffix is not one of the library's any more."""
        service.ensure_file_row(self.connection, self.movie)
        db.record_failure(self.connection, self.movie, "bad")
        self.assertEqual(self._scan(db.MISSING_GRACE - 1), ["A/S01E01.mkv"])
        self.assertEqual(self._scan(), [])

    def test_a_scan_keeps_the_failure_of_a_file_that_is_there(self) -> None:
        """It can have arrived after the scan had listed its files."""
        db.record_failure(self.connection, self.movie, "bad")
        aside = self.movie.rename(self.root / "aside")
        self._scan(db.MISSING_GRACE - 1)
        aside.rename(self.movie)
        self._scan()
        # the grace period starts anew
        self.movie.rename(aside)
        self.assertEqual(self._scan(db.MISSING_GRACE - 1), ["A/S01E01.mkv"])
        # a folder that cannot be read says nothing
        with patch.object(Path, "lstat", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self._scan(db.MISSING_GRACE), ["A/S01E01.mkv"])

    def test_a_write_that_is_refused_leaves_no_transaction_open(self) -> None:
        """The connection is the server's: every later write would fail."""
        db.record_failure(self.connection, self.movie, "bad")
        self.connection.execute("PRAGMA busy_timeout = 0")
        other = sqlite3.connect(Path(self.tmp.name) / "test.db", isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        for write, arguments in (
            (db.record_failure, (self.twin, "bad")),
            (db.clear_failure, (self.movie,)),
            (db.drop_failure, (1,)),
            (db.drop_unwatched_failures, ([self.root / "B"],)),
        ):
            with self.subTest(write.__name__):
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    write(self.connection, *arguments)
                self.assertFalse(self.connection.in_transaction)
        other.execute("COMMIT")
        # a name that the database cannot hold is not even tried
        odd = self.movie.with_name("caf\udce9.mkv")
        db.record_failure(self.connection, odd, "bad")
        db.clear_failure(self.connection, odd)
        self.assertFalse(self.connection.in_transaction)
        self.assertEqual(self._open(), [("A/S01E01.mkv", "bad")])

    def test_every_write_holds_the_lock_of_the_connection(self) -> None:
        """The routes and the watcher's enqueue use the connection meanwhile, and
        without the lock their transactions mix (issue #649)."""

        class Lock:
            held = False

            def __enter__(self) -> None:
                self.held = True

            def __exit__(self, *_: object) -> None:
                self.held = False

        self.connection.lock = lock = Lock()
        statements: list[tuple[str, bool]] = []
        for write, arguments in (
            (db.record_failure, (self.movie, "bad")),
            (db.clear_failure, (self.movie,)),
            (db.drop_failure, (2,)),
            (db.drop_unwatched_failures, ([self.root / "B"],)),
        ):
            with self.subTest(write.__name__):
                db.record_failure(self.connection, self.movie, "bad")
                statements.clear()
                self.connection.set_trace_callback(
                    lambda sql: statements.append((sql.split()[0], lock.held))
                )
                write(self.connection, *arguments)
                self.connection.set_trace_callback(None)
                self.assertIn(("COMMIT", True), statements)
                self.assertEqual({held for _, held in statements}, {True})

    def test_a_file_without_a_failure_costs_no_write(self) -> None:
        """A run over a finished library asks for every file. Another process
        that writes for long must not fail it."""
        db.record_failure(self.connection, self.movie, "bad", encode_failed=True)
        self.connection.execute("PRAGMA busy_timeout = 0")
        other = sqlite3.connect(Path(self.tmp.name) / "test.db", isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        db.clear_failure(self.connection, self.twin)
        db.clear_failure(self.connection, self.movie, planned=True)
        self.assertEqual(self._open(), [("A/S01E01.mkv", "bad")])

    def test_an_error_can_name_a_file_whose_name_is_not_utf8(self) -> None:
        """Only the file's own name can keep its failure from being recorded."""
        db.record_failure(self.connection, self.movie, "cannot search 'out\udcff'")
        self.assertEqual(self._open(), [("A/S01E01.mkv", "cannot search 'out\\udcff'")])

    def test_a_multi_line_error_keeps_its_line_breaks(self) -> None:
        """The dashboard splits ffmpeg/HandBrake errors on line breaks to keep
        the diagnosis line, so storing one keeps its prose."""
        error = "HandBrakeCLI failed (exit 1):\n[11:59:15] banner\nMuxing: invalid track\n"
        db.record_failure(self.connection, self.movie, error)
        self.assertEqual(self._open(), [("A/S01E01.mkv", error)])

    @long_missing
    def test_a_scan_asks_the_disk_before_it_writes(self) -> None:
        """Its answer can take long, and another process must be able to write
        meanwhile. A file that the scan has listed is not asked for."""
        for movie in (self.movie, self.twin):
            service.ensure_file_row(self.connection, movie)
            db.record_failure(self.connection, movie, "bad")
        self.movie.unlink()
        other = sqlite3.connect(Path(self.tmp.name) / "test.db", timeout=0)
        self.addCleanup(other.close)
        asked = []

        def asking(check):
            def answer(path):
                asked.append(path)
                other.execute("UPDATE jobs SET error = NULL")
                other.commit()
                return check(path)

            return patch.object(db, check.__name__, side_effect=answer)

        for _ in range(db.MISSING_GRACE):
            with asking(db._is_missing), asking(db.swap_leftover):
                db.prune_missing(self.connection, {str(self.twin)}, scope=str(self.root))
        self.assertEqual([path for path, _ in self._open()], ["B/S01E01.mkv"])
        self.assertEqual(asked, [self.movie, self.movie] * db.MISSING_GRACE)

    def test_a_scan_says_nothing_about_a_file_it_did_not_look_for(self) -> None:
        neighbour = self.root / "A2" / "S01E01.mkv"
        db.record_failure(self.connection, neighbour, "bad")
        for scan in (
            {"scope": str(self.root / "A")},  # its name starts the same
            {"only": {str(self.movie)}},
            {"only": set()},
        ):
            with self.subTest(scan):
                self.assertEqual(self._scan(db.MISSING_GRACE, **scan), ["A2/S01E01.mkv"])
        linked = Path(self.tmp.name) / "linked"
        linked.symlink_to(self.root)
        for scan in ({"scope": str(linked)}, {"only": {str(neighbour)}}, {"scope": None}):
            with self.subTest(scan):
                db.record_failure(self.connection, neighbour, "bad")
                self.assertEqual(self._scan(db.MISSING_GRACE, **scan), [])


class TestAFileThatIsGone(FailuresCase):
    """Nothing decides about it any more, and with the backlog off no scan runs."""

    def _pass(self, root: Path | None = None) -> list[tuple[str, str]]:
        """What is still open after one pass of the watcher, paused or not."""
        with (
            patch.object(watch, "WATCH_LOCK_FILE", Path(self.tmp.name) / "watch.lock"),
            patch.object(watch, "pause_reason", return_value="a manual encode"),
        ):
            db_file = Path(self.tmp.name) / "test.db"
            watch.watch([root or self.root], None, once=True, db_file=db_file)
        return self._open()

    def test_a_pass_of_the_watcher_drops_its_failure(self) -> None:
        third = self._file("C/S01E01.mkv")
        for movie in (third, self.twin, self.movie):
            db.record_failure(self.connection, movie, "bad")
        a, b, c = ("A/S01E01.mkv", "bad"), ("B/S01E01.mkv", "bad"), ("C/S01E01.mkv", "bad")
        self.assertEqual(self._pass(), [a, b, c])
        # renamed
        self.movie.rename(self.movie.with_name("S01E02.mkv"))
        self.assertEqual(self._pass(), [b, c])
        # removed with its folder, but outside the watched folder
        self.twin.unlink()
        self.twin.parent.rmdir()
        self.assertEqual(self._pass(self.root / "A"), [b, c])
        # the watched folder can be a link; the failures stand under real paths
        linked = Path(self.tmp.name) / "linked"
        linked.symlink_to(self.root)
        self.assertEqual(self._pass(linked), [c])
        # all that are gone, in one pass
        for name in ("one", "two"):
            db.record_failure(self.connection, self.root / "A" / f"{name}.mkv", "bad")
        self.assertEqual(self._pass(), [c])
        # an empty folder can be one that is not mounted
        third.unlink()
        self.assertEqual(self._pass(), [c])

    def test_an_unmounted_library_keeps_its_failures(self) -> None:
        """The watcher's own staging folder does not fill it."""
        db.record_failure(self.connection, self.movie, "bad")
        shutil.rmtree(self.root)
        (self.root / f"{STAGING_DIR_PREFIX}abc").mkdir(parents=True)
        self.assertEqual(self._pass(), [("A/S01E01.mkv", "bad")])

    def test_a_folder_replaced_by_a_link_drops_its_failures(self) -> None:
        """Its files moved with it, and fail under their new path from now on."""
        disk = Path(self.tmp.name).resolve() / "disk"
        disk.mkdir()
        for name, movie in (("still in there", self.movie), ("removed", self.twin)):
            with self.subTest(name):
                db.record_failure(self.connection, movie, "bad")
                folder = movie.parent.rename(disk / movie.parent.name)
                movie.parent.symlink_to(folder)
                if name == "removed":
                    movie.unlink()
                self.assertEqual(self._pass(), [])
        db.record_failure(self.connection, self.movie, "bad")
        with patch.object(watch, "WATCH_LOCK_FILE", Path(self.tmp.name) / "watch.lock"):
            watch._drop_failures_of_gone_files([self.root], Path(self.tmp.name) / "test.db")
        (row,) = db.open_failures(self.connection, 10)[1]
        self.assertEqual(row["path"], str(disk / "A" / "S01E01.mkv"))

    def test_a_link_that_leads_to_itself_keeps_its_failure(self) -> None:
        """Python before 3.13 cannot resolve it, which must not end the watcher."""
        db.record_failure(self.connection, self.movie, "bad")
        self.movie.unlink()
        self.movie.symlink_to(self.movie)
        self.assertEqual(self._pass(), [("A/S01E01.mkv", "bad")])
        with patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")):
            self.assertFalse(watch._is_gone(self.movie, [self.root]))

    def test_a_file_that_is_back_at_its_path_drops_only_the_failure_about_that(self) -> None:
        """An interrupted swap left the path empty, and a later start, another
        encoder or the operator has put the file back: nothing decides about it
        again, because the library knows it."""
        db.record_failure(self.connection, self.twin, "bad")
        staging = staging_path_for(self.movie)
        self.movie.rename(staging)
        db.record_failure(self.connection, self.movie, "not recovered", path_empty=True)
        self.assertEqual(self._pass(), [("A/S01E01.mkv", "not recovered"), ("B/S01E01.mkv", "bad")])
        staging.rename(self.movie)
        with patch.object(watch.os.path, "exists", return_value=False):
            self.assertEqual(len(self._pass()), 2)
        self.assertEqual(self._pass(), [("B/S01E01.mkv", "bad")])
        # a later failure of another kind is not about the empty path
        db.record_failure(self.connection, self.movie, "not recovered", path_empty=True)
        db.record_failure(self.connection, self.movie, "bad")
        self.assertEqual(self._pass(), [("A/S01E01.mkv", "bad"), ("B/S01E01.mkv", "bad")])
        # nor is one of an encode that had failed before the interrupted one
        db.record_failure(self.connection, self.movie, "bad", encode_failed=True)
        db.record_failure(self.connection, self.movie, "not recovered", path_empty=True)
        self.assertEqual(len(self._pass()), 2)

    @long_missing
    def test_a_file_with_a_swap_leftover_keeps_its_failure(self) -> None:
        """A swap that failed halfway left its path empty: something must be put
        back, and only the failure says so."""
        db.record_failure(self.connection, self.movie, "bad")
        for leftover in (retained_path_for(self.movie), staging_path_for(self.movie)):
            with self.subTest(leftover.name):
                service.ensure_file_row(self.connection, self.movie)
                self.movie.rename(leftover)
                self.assertEqual(self._pass(), [("A/S01E01.mkv", "bad")])
                for _ in range(db.MISSING_GRACE):  # its row goes
                    db.prune_missing(self.connection, set(), scope=str(self.root))
                self.assertIsNone(db.get_file_by_path(self.connection, self.movie))
                self.assertEqual(self._open(), [("A/S01E01.mkv", "bad")])
                leftover.rename(self.movie)

    def test_a_folder_that_cannot_be_read_keeps_its_failures(self) -> None:
        db.record_failure(self.connection, self.movie, "bad")
        with patch.object(Path, "lstat", side_effect=OSError(5, "Input/output error")):
            self.assertFalse(watch._is_gone(self.movie, [self.root]))
        self.movie.unlink()
        with patch.object(watch.os, "listdir", side_effect=OSError(5, "Input/output error")):
            self.assertFalse(watch._is_gone(self.movie, [self.root]))

    def test_a_database_that_cannot_be_read_does_not_end_the_watcher(self) -> None:
        locked = sqlite3.OperationalError("database is locked")
        with (
            patch.object(db, "open_failures", side_effect=locked),
            patch.object(watch, "log_error") as logged,
        ):
            watch._drop_failures_of_gone_files([self.root], Path(self.tmp.name) / "test.db")
        self.assertIn("database is locked", logged.call_args.args[0])


class TestTheWatcher(FailuresCase):
    """What it decides about a new file by itself, without a job."""

    def _pass(self, *, seconds: float | None, scan=None) -> list[Path]:
        """One pass over the library; returns the files it queued."""
        queued: list[Path] = []

        def submit(movie: Path) -> bool:
            queued.append(movie)
            return True

        with (
            patch.object(watch, "WATCH_LOCK_FILE", Path(self.tmp.name) / "watch.lock"),
            patch.object(watch, "disk_free_bytes", return_value=1 << 40),
            patch.object(watch, "find_handbrake", return_value="hb"),
            patch.object(watch, "probe_duration_seconds", return_value=seconds),
            patch.object(watch, "process_movie", side_effect=scan),
        ):
            db_file = Path(self.tmp.name) / "test.db"
            watch.watch([self.root], None, once=True, db_file=db_file, submit=submit)
        return queued

    def test_a_new_file_that_cannot_be_read_is_a_failure(self) -> None:
        """No job is queued for it, so no job can record it."""

        def refused(movie, *args, **kwargs):
            raise PermissionError(13, "Permission denied")

        for scan, error in (
            (lambda *a, **k: (None, "moov atom not found"), "moov atom not found"),
            (lambda *a, **k: (None, None), "the file cannot be read"),
            (refused, "[Errno 13] Permission denied"),
        ):
            with self.subTest(error):
                self.connection.execute("DELETE FROM failures")
                self.connection.commit()
                self.assertEqual(self._pass(seconds=None, scan=scan), [])
                files = ("A/S01E01.mkv", "B/S01E01.mkv")
                self.assertCountEqual(self._open(), [(file, error) for file in files])

    def test_a_file_that_is_too_short_now_has_no_open_failure(self) -> None:
        """It was replaced, and nothing else decides about the new one."""
        for movie in (self.movie, self.twin):
            db.record_failure(self.connection, movie, "bad", encode_failed=True)
        with patch.object(watch, "decide", return_value="'HandBrakeCLI' not found"):
            self._pass(seconds=30.0)
        self.assertEqual(len(self._open()), 2)
        self.assertEqual(self._pass(seconds=30.0), [])
        self.assertEqual(self._open(), [])

    def test_a_short_file_whose_name_is_not_utf8_does_not_end_the_watcher(self) -> None:
        """The database can hold no such name: it is reported and skipped, and
        the other short files still get their turn."""
        try:
            self._file("A/caf\udce9.mkv")
        except (OSError, UnicodeError):
            self.skipTest("the filesystem takes no such name")
        with (
            patch.object(watch, "log") as logged,
            patch.object(watch, "log_error") as logged_errors,
        ):
            self.assertEqual(self._pass(seconds=30.0), [])
        said = "".join(call.args[0] for call in logged.call_args_list)
        self.assertEqual(said.count("too short"), 2)
        errors = "".join(call.args[0] for call in logged_errors.call_args_list)
        self.assertIn("caf\\udce9.mkv", errors)
        self.assertIn("not valid UTF-8", errors)

    def test_a_database_that_cannot_be_written_does_not_end_the_watcher(self) -> None:
        failing = sqlite3.OperationalError("database is locked")
        with (
            patch("shrinkray.db.clear_failure", side_effect=failing),
            patch.object(watch, "log_error") as log_error,
        ):
            self._pass(seconds=30.0)
        self.assertIn("database is locked", str(log_error.call_args_list))


class TestTheJobs(FailuresCase):
    """A real run with the engine's stages faked, one stage failing at a time."""

    def setUp(self) -> None:
        super().setUp()
        self.queue = jobs.JobQueue(self.connection)
        self.seams = {
            "shrinkray.engine.plan.decide_quality": lambda movie, *a, **k: _eligible_decision(
                movie
            ),
            "shrinkray.engine.plan.stored_plan_row": lambda *a, **k: None,
            "shrinkray.engine.plan.search_quality": lambda decision, *a, **k: _prediction(
                decision.input
            ),
            "shrinkray.engine.pipeline.encode_with_quality": _encoded,
            "shrinkray.service.record_quality_results": self._recorded,
            "shrinkray.server.jobs.cap_threads": lambda *a: 1,
        }

    def _recorded(self, connection, movie, result, config, **kwargs):
        """The record of an encode or a skip, or none for a failed encode."""
        if getattr(result, "error", None):
            return SimpleNamespace(encoded=False, skipped=False, error=result.error, encode_id=None)
        encode_id = service.save_encode(connection, movie, "VMAF>96", "svt_av1", 16, 8)
        return SimpleNamespace(encoded=True, skipped=False, error=None, encode_id=encode_id)

    def _run(
        self,
        kind: jobs.JobKind,
        paths: list[Path],
        *,
        watcher: bool = False,
        output_dir: Path | None = None,
        **seams,
    ) -> str:
        """Runs one job through the worker; returns the state it ended in."""
        payload: dict = {"paths": [str(path) for path in paths], "quality": True}
        if output_dir is not None:
            payload |= {"output_dir": str(output_dir), "roots": [str(self.root)]}
            self.queue.output_folder = output_dir
        if watcher:
            payload["watcher"] = True
        job = self.queue.enqueue(jobs.Job(kind=kind, payload=payload))
        taken = self.queue.take_next()
        assert taken is not None and taken.id == job.id
        by_name = {name.rsplit(".", 1)[1]: name for name in self.seams}
        faked = {**self.seams, **{by_name.get(k, k): v for k, v in seams.items()}}
        stack = [patch(name, side_effect=fake) for name, fake in faked.items()]
        for entry in stack:
            entry.start()
        try:
            jobs.JobWorker(self.connection, self.queue)._execute(taken)
        finally:
            for entry in reversed(stack):
                entry.stop()
        assert job.id is not None
        stored = self.queue.get(job.id)
        assert stored is not None
        return stored.state.value

    @staticmethod
    def _raises(error: Exception, only: str = "A"):
        """A stage that raises for the files in one folder."""

        def stage(*args, **kwargs):
            movie = args[0] if isinstance(args[0], Path) else args[0].input
            if movie.parent.name == only:
                raise error
            if isinstance(args[0], Path):
                return _eligible_decision(movie)
            return _prediction(movie)

        return stage

    @staticmethod
    def _ineligible(movie, *args, **kwargs):
        decision = _eligible_decision(movie)
        decision.eligible, decision.skipped_reason = False, "too short"
        return decision

    @staticmethod
    def _raises_always(*args, **kwargs):
        raise RuntimeError("bad")

    def test_every_stage_of_an_encode_run_records_its_failure(self) -> None:
        def failed_encode(movie, output, *args, **kwargs):
            result = _encoded(movie, output)
            if movie == self.movie:
                result.error = "HandBrakeCLI exited with 3"
            return result

        def encode_raises(movie, output, *args, **kwargs):
            raise OSError("no space left")

        def busy(movie, output, *args, **kwargs):
            raise EncodeBusyError("another encode is running")

        bad = RuntimeError("ffprobe could not read the file")
        for name, seams, paths, state, error in (
            ("decision", {"decide_quality": self._raises(bad)}, [self.root], "done", str(bad)),
            ("search", {"search_quality": self._raises(bad)}, [self.root], "done", str(bad)),
            (
                "encode",
                {"encode_with_quality": failed_encode},
                [self.root],
                "done",
                "HandBrakeCLI exited with 3",
            ),
            (
                "raised",
                {"encode_with_quality": encode_raises},
                [self.movie],
                "failed",
                "OSError: no space left",
            ),
            ("busy", {"encode_with_quality": busy}, [self.movie], "done", None),
        ):
            with self.subTest(name):
                self.connection.execute("DELETE FROM failures")
                self.connection.execute("DELETE FROM encodes")
                for movie in (self.movie, self.twin):
                    for left in movie.parent.iterdir():
                        left.unlink()
                    self._file(str(movie.relative_to(self.root)))
                self.assertEqual(self._run(jobs.JobKind.ENCODE, paths, **seams), state)
                expected = [("A/S01E01.mkv", error)] if error else []
                self.assertEqual(self._open(), expected)
                # the same file in a later run that works settles it, although
                # another title of that name was encoded before
                self._run(jobs.JobKind.ENCODE, [self.movie])
                self.assertEqual(self._open(), [])

    def test_a_file_that_cannot_be_read_or_written_is_a_failure(self) -> None:
        """Although the run goes on and calls the file skipped."""
        out = Path(self.tmp.name) / "out"

        def unreadable(movie):
            raise PermissionError(13, "Permission denied")

        def full(path, *args, **kwargs):
            raise OSError(28, "No space left on device")

        self._run(
            jobs.JobKind.ENCODE,
            [self.movie],
            **{"shrinkray.engine.watch.check_stability": unreadable},
        )
        self.assertEqual(self._open(), [("A/S01E01.mkv", "[Errno 13] Permission denied")])
        with patch.object(Path, "mkdir", full):
            self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out)
        disk_full = [("A/S01E01.mkv", "[Errno 28] No space left on device")]
        self.assertEqual(self._open(), disk_full)
        self._run(jobs.JobKind.PLAN, [self.movie])
        self.assertEqual(self._open(), disk_full)
        self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out)
        self.assertEqual(self._open(), [])

    def test_an_error_that_ends_the_run_is_the_failure_of_its_file(self) -> None:
        """Whatever raised it: a stage with an error it does not expect, or the
        record of a verdict. No encode was started, so a good plan settles it."""
        denied = PermissionError(13, "Permission denied")
        no_gain = _prediction(self.movie)
        no_gain.skipped_reason = "no size gain"
        record = "shrinkray.service.record_quality_results"

        def record_raises(*args, **kwargs):
            raise denied

        encode, plan = jobs.JobKind.ENCODE, jobs.JobKind.PLAN
        for name, kinds, seams in (
            ("decision", (encode, plan), {"decide_quality": self._raises(denied)}),
            ("search", (encode, plan), {"search_quality": self._raises(denied)}),
            (
                "record after the decision",
                (encode,),
                {"decide_quality": self._ineligible, record: record_raises},
            ),
            (
                "record after the search",
                (encode,),
                {"search_quality": lambda *a, **k: no_gain, record: record_raises},
            ),
        ):
            for kind in kinds:
                for watcher in (False, True):
                    with self.subTest(name, kind=kind, watcher=watcher):
                        paths = [self.movie] if watcher else [self.root]
                        self.assertEqual(self._run(kind, paths, watcher=watcher, **seams), "failed")
                        error = "PermissionError: [Errno 13] Permission denied"
                        self.assertEqual(self._open(), [("A/S01E01.mkv", error)])
                        # its stage has ended with it: a row left running would
                        # count as live work
                        states = [job.state.value for job in self.queue.all_jobs()]
                        self.assertNotIn("running", states)
                        self.assertIn(states[0], ("failed", "done"))
                        self._run(plan, [self.movie])
                        self.assertEqual(self._open(), [])

    def test_the_stage_ends_with_its_run(self) -> None:
        """As the run ends: with the same error, or cancelled."""
        for stage in ("decide_quality", "search_quality", "encode_with_quality"):
            for error, state in (
                (ValueError("bad"), "failed"),
                (Cancelled("stopped"), "cancelled"),
            ):
                with self.subTest(stage, state=state):
                    self.connection.execute("DELETE FROM jobs")

                    def stage_raises(*args, error=error, **kwargs):
                        raise error

                    ended = self._run(jobs.JobKind.ENCODE, [self.movie], **{stage: stage_raises})
                    self.assertEqual(ended, state)
                    row = self.queue.all_jobs()[0]
                    self.assertEqual(row.payload.get("pipeline"), "encode")
                    self.assertEqual(row.state.value, state)

    def test_an_error_between_two_files_is_no_files_failure(self) -> None:
        """The run fails, and its row says so."""
        name = "shrinkray.config.refresh_config"
        skipped = {"decide_quality": self._ineligible}
        for kind, seams in (
            (jobs.JobKind.ENCODE, {}),
            (jobs.JobKind.ENCODE, skipped),
            (jobs.JobKind.PLAN, {}),
            (jobs.JobKind.PLAN, skipped),
        ):
            with self.subTest(kind, skipped=bool(seams)):
                answers = iter([load_config(), OSError("the config cannot be read")])

                def second_raises(answers=answers):
                    answer = next(answers)
                    if isinstance(answer, OSError):
                        raise answer
                    return answer

                state = self._run(kind, [self.root], **{name: second_raises}, **seams)
                self.assertEqual(state, "failed")
                self.assertEqual(self._open(), [])

    def test_an_error_after_the_encode_is_no_files_failure(self) -> None:
        """The report of the encode, or the removal of the staging folder."""

        def report_raises(queue, job, data):
            if str(data.get("detail", "")).endswith(": encoded"):
                raise sqlite3.OperationalError("disk I/O error")

        with patch.object(jobs.JobQueue, "report_progress", report_raises):
            self.assertEqual(self._run(jobs.JobKind.ENCODE, [self.movie]), "failed")
        self.assertEqual(self._open(), [])

        remove = tempfile.TemporaryDirectory.cleanup

        def cleanup_raises(folder):
            remove(folder)
            raise OSError("the folder is not empty")

        with patch.object(tempfile.TemporaryDirectory, "cleanup", cleanup_raises):
            state = self._run(jobs.JobKind.ENCODE, [self.twin], decide_quality=self._ineligible)
        self.assertEqual(state, "failed")
        self.assertEqual(self._open(), [])

    def test_a_database_error_after_the_encode_is_no_files_failure(self) -> None:
        """The encode is in its place, which also settles what failed before."""
        finish = jobs.JobQueue.finish_stage

        def locked(queue, job, result):
            if result.get("encoded"):
                raise sqlite3.OperationalError("database is locked")
            finish(queue, job, result)

        out = Path(self.tmp.name) / "out"
        for output_dir, proof in (
            (None, retained_path_for(self.movie)),
            (out, out / "A" / "S01E01.mkv"),
        ):
            with self.subTest(proof=proof.name):
                self._file("A/S01E01.mkv")
                self.connection.execute("DELETE FROM jobs")
                db.record_failure(self.connection, self.movie, "bad", encode_failed=True)
                with patch.object(jobs.JobQueue, "finish_stage", locked):
                    state = self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=output_dir)
                self.assertEqual(state, "failed")
                self.assertEqual(self._open(), [])
                self.assertEqual(self.queue.all_jobs()[0].state.value, "failed")
                self.assertTrue(proof.exists())
                self.connection.execute("DELETE FROM encodes")

    def test_a_database_error_after_the_move_to_the_output_folder_is_no_files_failure(self) -> None:
        out = Path(self.tmp.name) / "out"
        db.record_failure(self.connection, self.movie, "bad", encode_failed=True)
        locked = sqlite3.OperationalError("database is locked")
        with patch("shrinkray.db.complete_encode", side_effect=locked):
            state = self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out)
        self.assertEqual((state, self._open()), ("failed", []))
        self.assertTrue((out / "A" / "S01E01.mkv").exists())

    def test_an_error_after_the_swap_does_not_call_the_watchers_film_unchanged(self) -> None:
        """The failure stays (#799), with the kind that says the film is replaced."""
        locked = sqlite3.OperationalError("database is locked")

        def report_raises(queue, job, data):
            if str(data.get("detail", "")).endswith(": encoded"):
                raise locked

        for name, fault in (
            ("in the swap", patch("shrinkray.db.add_retained", side_effect=locked)),
            ("after the film", patch.object(jobs.JobQueue, "report_progress", report_raises)),
        ):
            with self.subTest(name):
                self._file("A/S01E01.mkv")
                retained_path_for(self.movie).unlink(missing_ok=True)
                self.connection.execute("DELETE FROM jobs")
                self.connection.execute("DELETE FROM encodes")
                with fault:
                    state = self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True)
                self.assertEqual(state, "failed")
                self.assertTrue(retained_path_for(self.movie).exists())
                (row,) = db.open_failures(self.connection, 2)[1]
                self.assertEqual(row["kind"], "after_replace")

    def test_a_later_film_of_a_folder_run_is_not_after_replace(self) -> None:
        """The swap of an earlier film says nothing about the one that ends the run."""
        for error, kind in (
            (DiskFull("cancelled: disk space exhausted"), "no_space"),
            (OSError("cannot be read"), "failed"),
        ):

            def second_raises(movie, output, *args, error=error, **kwargs):
                if movie == self.twin:
                    raise error
                return _encoded(movie, output)

            with self.subTest(kind):
                for movie in (self.movie, self.twin):
                    self._file(str(movie.relative_to(self.root)))
                    retained_path_for(movie).unlink(missing_ok=True)
                self.connection.execute("DELETE FROM jobs")
                self.connection.execute("DELETE FROM encodes")
                self.connection.execute("DELETE FROM failures")
                self._run(jobs.JobKind.ENCODE, [self.root], encode_with_quality=second_raises)
                self.assertTrue(retained_path_for(self.movie).exists())
                self.assertFalse(retained_path_for(self.twin).exists())
                (row,) = db.open_failures(self.connection, 2)[1]
                self.assertEqual((Path(row["path"]).parent.name, row["kind"]), ("B", kind))

    def test_a_folder_run_shows_a_failure_while_it_still_runs(self) -> None:
        """Issue #800: one file fails, one swap is declined, the third is still
        being encoded."""
        movies = [self.movie, self.twin, self._file("C/S01E01.mkv")]
        retained_path_for(self.twin).write_bytes(b"older")  # declines its swap
        app_module.state = app_module.AppState(Path(self.tmp.name) / "test.db")

        def stop() -> None:
            app_module.state.shutdown()
            app_module.state = None

        self.addCleanup(stop)
        client = TestClient(app_module.app)
        seen: dict = {}

        def encode(movie, output, *args, **kwargs):
            if movie == movies[2]:
                seen.update(client.get("/api/snapshot").json())
            result = _encoded(movie, output)
            if movie == self.movie:
                result.error = "HandBrakeCLI exited with 3"
            return result

        state = self._run(jobs.JobKind.ENCODE, [self.root], encode_with_quality=encode)
        self.assertEqual(state, "done")
        self.assertEqual(
            {Path(f["path"]).parent.name: f["error"] for f in seen["failures"]["newest"]},
            {"A": "HandBrakeCLI exited with 3", "B": ANY},
        )
        (run,) = [job for job in seen["jobs"] if not job["payload"].get("pipeline")]
        self.assertEqual(run["state"], "running")
        rows = {
            Path(job["payload"]["paths"][0]).parent.name: (job["state"], job["error"])
            for job in seen["jobs"]
            if job["kind"] == "encode" and job["payload"].get("pipeline")
        }
        self.assertEqual(rows["A"], ("failed", "HandBrakeCLI exited with 3"))
        self.assertEqual(rows["B"][0], "failed")
        self.assertIn("the swap was declined", rows["B"][1])
        self.assertEqual(rows["C"], ("running", None))

    def test_an_error_after_a_stage_leaves_its_row_as_it_ended(self) -> None:
        def raises(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        seams = {"decide_quality": self._ineligible, "record_quality_results": raises}
        self.assertEqual(self._run(jobs.JobKind.ENCODE, [self.movie], **seams), "failed")
        (stage,) = [job for job in self.queue.all_jobs() if job.payload.get("pipeline")]
        self.assertEqual(stage.state.value, "done")

    def test_a_link_to_itself_in_a_folder_run_is_its_files_failure(self) -> None:
        """It took the file's place after the run had listed its files."""
        resolve = Path.resolve

        def looped(path, strict=False):
            if path == self.movie:
                raise RuntimeError("Symlink loop")
            return resolve(path, strict=strict)

        patched = patch.object(Path, "resolve", looped)

        def replaced():
            if not self.movie.is_symlink():
                self.movie.unlink()
                self.movie.symlink_to(self.movie)
                patched.start()
                self.addCleanup(patched.stop)
            return load_config()

        seams = {
            "shrinkray.config.refresh_config": replaced,
            "decide_quality": self._raises(RuntimeError("cannot be read")),
        }
        self._run(jobs.JobKind.ENCODE, [self.movie], **seams)
        self.assertEqual([path for path, _ in self._open()], ["A/S01E01.mkv"])

    def test_a_database_error_after_a_failed_encode_is_the_files_failure(self) -> None:
        """Nothing was put in its place."""

        def locked(queue, job, result):
            raise sqlite3.OperationalError("database is locked")

        def fails(movie, output, *args, **kwargs):
            return SimpleNamespace(error="bad", input_size=16, output_size=0)

        with patch.object(jobs.JobQueue, "finish_stage", locked):
            self._run(
                jobs.JobKind.ENCODE,
                [self.movie],
                encode_with_quality=fails,
                **{"shrinkray.server.jobs.JobQueue.stage": lambda *a, **k: None},
            )
        self.assertEqual([path for path, _ in self._open()], ["A/S01E01.mkv"])

    def test_a_failed_decision_after_another_files_encode_is_a_failed_decision(self) -> None:
        """A good plan settles it."""

        def busy(movie, output, *args, **kwargs):
            raise EncodeBusyError("another encoder")

        self._run(
            jobs.JobKind.ENCODE,
            [self.root],
            encode_with_quality=busy,
            decide_quality=self._raises(KeyError("bad"), only="B"),
        )
        self.assertEqual([path for path, _ in self._open()], ["B/S01E01.mkv"])
        self._run(jobs.JobKind.PLAN, [self.twin])
        self.assertEqual(self._open(), [])

    def test_a_folder_that_can_never_be_encoded_in_is_a_failure(self) -> None:
        """Another encoder in the folder goes away again; a folder without
        write permission stays."""

        def no_slot(movie, output, *args, **kwargs):
            raise EncodeSlotUnavailableError("could not create the encode lock")

        state = self._run(jobs.JobKind.ENCODE, [self.root / "A"], encode_with_quality=no_slot)
        self.assertEqual(state, "done")
        self.assertEqual(self._open(), [("A/S01E01.mkv", "could not create the encode lock")])
        self._run(jobs.JobKind.PLAN, [self.movie])
        self.assertEqual(len(self._open()), 1)

    @unittest.skipIf(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "needs POSIX permission bits",
    )
    def test_an_output_folder_that_cannot_be_searched_is_a_failure(self) -> None:
        """An output path that a rule refuses is none: that is a decision."""
        out = Path(self.tmp.name) / "out"
        (out / "A").mkdir(parents=True)
        (out / "B").symlink_to(self.root)
        (out / "A").chmod(0)
        try:
            self._run(jobs.JobKind.ENCODE, [self.root], output_dir=out)
        finally:
            (out / "A").chmod(0o755)
        ((path, error),) = self._open()
        self.assertEqual(path, "A/S01E01.mkv")
        self.assertIn("cannot be inspected", error)
        self._run(jobs.JobKind.PLAN, [self.movie])
        self.assertEqual(self._open(), [(path, error)])

    def test_a_leftover_that_cannot_be_removed_is_a_failure(self) -> None:
        """Not a file that is kept: nothing was there to keep."""
        out = Path(self.tmp.name) / "out"
        partial = service.partial_output_path(out / "A" / "S01E01.mkv")
        partial.mkdir(parents=True)  # `unlink` refuses a folder
        self.assertEqual(self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out), "done")
        ((path, error),) = self._open()
        self.assertEqual(path, "A/S01E01.mkv")
        self.assertIn("cannot be removed", error)
        self._run(jobs.JobKind.PLAN, [self.movie])
        self.assertEqual(self._open(), [(path, error)])
        partial.rmdir()
        self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out)
        self.assertEqual(self._open(), [])

    def test_an_encode_for_the_output_folder_that_is_discarded_is_a_failure(self) -> None:
        """Hours of work are gone, unlike when a file stands at the output path
        already and is kept. When the move itself fails, that file is no excuse."""
        out = Path(self.tmp.name) / "out"
        target = out / "A" / "S01E01.mkv"
        for outcome, occupied, lost in (
            ("the source changed during the encode", False, True),
            ("a file is kept", True, False),
            (OSError(5, "Input/output error"), True, True),
        ):
            with (
                self.subTest(outcome),
                patch("shrinkray.service.publish_output", side_effect=[outcome]),
                patch("shrinkray.service.occupied_reason", return_value=None),
            ):
                self.connection.execute("DELETE FROM failures")
                if occupied:
                    target.write_bytes(b"kept")
                self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out)
                self.assertEqual(
                    [path for path, _ in self._open()], ["A/S01E01.mkv"] if lost else []
                )

    def test_a_swap_that_cannot_be_recovered_is_a_failure(self) -> None:
        """Only the operator can put the file back, until a run finds it again."""
        staging = staging_path_for(self.movie)
        self.movie.rename(staging)
        self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True)
        ((path, error),) = self._open()
        self.assertEqual(path, "A/S01E01.mkv")
        self.assertIn("interrupted swap not recovered", error)
        (row,) = db.open_failures(self.connection, 1)[1]
        self.assertTrue(row["path_empty"])
        staging.rename(self.movie)
        self._run(jobs.JobKind.PLAN, [self.movie])
        self.assertEqual(self._open(), [])

    def test_a_staging_folder_that_cannot_be_made_has_its_kind(self) -> None:
        """A watcher job makes it in the film's own folder, before the lock."""
        for error, kind in (
            (PermissionError(errno.EACCES, "Permission denied"), "folder_unusable"),
            (OSError(errno.ENOSPC, "No space left on device"), "no_space"),
        ):
            with self.subTest(kind):
                self.connection.execute("DELETE FROM failures")
                with patch("tempfile.TemporaryDirectory", side_effect=error):
                    self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True)
                (row,) = db.open_failures(self.connection, 1)[1]
                self.assertEqual(row["kind"], kind)

    def test_a_swap_that_the_start_cannot_recover_is_a_failure(self) -> None:
        """A folder run cannot see the file: its path stands empty."""
        original = retained_path_for(self.movie)
        self.movie.rename(original)
        staging_path_for(self.movie).write_bytes(b"x")
        # a leftover beside a file that is there is no failure of the file
        staging_path_for(self.twin).write_bytes(b"x")
        state = SimpleNamespace(with_lock=lambda fn: fn(self.connection))
        refused = PermissionError(13, "Permission denied")
        for walk in (app_module._recover_swaps_under, app_module._retry_held_folders):
            folders = (
                [self.movie.parent, self.twin.parent]
                if walk is app_module._recover_swaps_under
                else [
                    app_module._HeldFolder(self.movie.parent),
                    app_module._HeldFolder(self.twin.parent),
                ]
            )
            with (
                self.subTest(walk.__name__),
                patch.object(app_module, "state", state),
                patch("shrinkray.replace.os.rename", side_effect=refused),
                patch("shrinkray.replace._discard", return_value=False),
            ):
                self.connection.execute("DELETE FROM failures")
                walk(folders)
                ((path, error),) = self._open()
                self.assertEqual(path, "A/S01E01.mkv")
                self.assertIn("interrupted swap not recovered", error)
                (row,) = db.open_failures(self.connection, 1)[1]
                self.assertTrue(row["path_empty"])
                self.assertEqual(row["kind"], "swap_interrupted")
        # a job for the file fails earlier than its own look at the swap
        with patch("tempfile.TemporaryDirectory", side_effect=refused):
            self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True)
        self.assertEqual(
            self._open(), [("A/S01E01.mkv", "PermissionError: [Errno 13] Permission denied")]
        )
        (row,) = db.open_failures(self.connection, 1)[1]
        self.assertTrue(row["path_empty"])

    @unittest.skipIf(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "needs a folder that this user cannot enter",
    )
    def test_a_file_that_the_start_cannot_inspect_is_not_recorded_as_missing(self) -> None:
        """Its folder can be listed but not entered: the log names the file."""
        staging_path_for(self.movie).write_bytes(b"x")
        folder = self.movie.parent
        state = SimpleNamespace(with_lock=lambda fn: fn(self.connection))
        for walk in (app_module._recover_swaps_under, app_module._retry_held_folders):
            folders = (
                [folder]
                if walk is app_module._recover_swaps_under
                else [app_module._HeldFolder(folder)]
            )
            with (
                self.subTest(walk.__name__),
                patch.object(app_module, "state", state),
                patch.object(app_module, "log_error") as logged,
            ):
                folder.chmod(0o444)
                try:
                    walk(folders)
                finally:
                    folder.chmod(0o755)
                self.assertEqual(self._open(), [])
                (line,) = [call.args[0] for call in logged.call_args_list]
                self.assertIn(str(self.movie), line)
                self.assertIn("Permission denied", line)

    def test_a_recovery_goes_on_when_the_failure_cannot_be_recorded(self) -> None:
        for movie in (self.movie, self.twin):
            movie.rename(retained_path_for(movie))
            staging_path_for(movie).write_bytes(b"x")
        state = SimpleNamespace(with_lock=lambda fn: fn(self.connection))
        locked = sqlite3.OperationalError("database is locked")
        with (
            patch.object(app_module, "state", state),
            patch("shrinkray.replace.os.rename", side_effect=PermissionError(13, "denied")),
            patch("shrinkray.db.record_failure", side_effect=locked) as record,
        ):
            app_module._recover_swaps_under([self.root])
        self.assertEqual(record.call_count, 2)

    def test_a_declined_swap_is_a_failure(self) -> None:
        """Although the encode itself worked."""
        retained_path_for(self.movie).write_bytes(b"older")
        self._run(jobs.JobKind.ENCODE, [self.movie])
        ((path, error),) = self._open()
        self.assertEqual(path, "A/S01E01.mkv")
        self.assertIn("the swap was declined", error)

    def test_an_output_name_that_was_taken_is_no_failure(self) -> None:
        """The file at the output path is kept, and the encode discarded: no
        original waits for anything. An earlier failure is not settled by it."""
        out = Path(self.tmp.name) / "out"

        def taken(movie, output, *args, **kwargs):
            (out / "A" / "S01E01.mkv").write_bytes(b"theirs")
            return _encoded(movie, output)

        self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out, encode_with_quality=taken)
        (outcome,) = self.queue.all_jobs()[-1].result["outcomes"]
        self.assertIn("a file appeared at the output path", outcome["error"])
        self.assertEqual(self._open(), [])

        def taken_earlier(decision, *args, **kwargs):
            (out / "A" / "S01E01.mkv").write_bytes(b"theirs")
            return _prediction(decision.input)

        (out / "A" / "S01E01.mkv").unlink()
        self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out, search_quality=taken_earlier)
        self.assertEqual(self._open(), [])
        db.record_failure(self.connection, self.movie, "bad", encode_failed=True)
        (out / "A" / "S01E01.mkv").unlink()
        self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out, encode_with_quality=taken)
        self.assertEqual(self._open(), [("A/S01E01.mkv", "bad")])
        (out / "A" / "S01E01.mkv").unlink()
        self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out)
        self.assertEqual(self._open(), [])

    def test_an_encode_that_cannot_be_moved_to_its_place_is_a_failure(self) -> None:
        """The run goes on and calls the file skipped, but the encode is lost."""
        out = Path(self.tmp.name) / "out"
        broken = OSError(5, "Input/output error")
        with (
            patch("shrinkray.server.jobs.os.link", side_effect=broken),
            patch("shrinkray.server.jobs.os.rename", side_effect=broken),
        ):
            self._run(jobs.JobKind.ENCODE, [self.movie, self.twin], output_dir=out)
        failures = self._open()
        self.assertEqual([path for path, _ in failures], ["B/S01E01.mkv", "A/S01E01.mkv"])
        self.assertIn("the output could not be moved to", failures[0][1])
        self.assertEqual([path for path in out.rglob("*") if path.is_file()], [])
        # a good plan says nothing about it, the next encode does
        self._run(jobs.JobKind.PLAN, [self.movie, self.twin])
        self.assertEqual(self._open(), failures)
        self._run(jobs.JobKind.ENCODE, [self.movie, self.twin], output_dir=out)
        self.assertEqual(self._open(), [])

    def test_a_linked_file_settles_its_failure(self) -> None:
        """A one-file job names the link, and its swap puts a file in the place
        of the link. The failure is kept under the target."""
        target = Path(self.tmp.name).resolve() / "store" / "real.mkv"
        target.parent.mkdir()

        def swap_raises(*args, **kwargs):
            self.movie.unlink()
            raise OSError("the mount went away")

        encode_fails = {"encode_with_quality": self._raises(RuntimeError("bad"))}
        swap_fails = {"shrinkray.service.swap_encode_into_place": swap_raises}
        for name, seams in (("the encode", encode_fails), ("the swap", swap_fails)):
            with self.subTest(name):
                self._file("A/S01E01.mkv").rename(target)
                self.movie.symlink_to(target)
                self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True, **seams)
                (row,) = db.open_failures(self.connection, 10)[1]
                self.assertEqual(row["path"], str(target))
                if not self.movie.is_symlink():
                    self.movie.symlink_to(target)
                self._run(jobs.JobKind.ENCODE, [self.movie])
                self.assertFalse(self.movie.is_symlink())
                self.assertEqual(self._open(), [])
                retained_path_for(self.movie).unlink()
                # the second round encodes the file anew
                self.connection.execute("DELETE FROM encodes")

    def test_a_linked_file_settles_what_was_recorded_without_the_link(self) -> None:
        """An interrupted swap left the link's place empty."""
        target = Path(self.tmp.name) / "real.mkv"
        for kind in (jobs.JobKind.PLAN, jobs.JobKind.ENCODE):
            with self.subTest(kind):
                self.movie.unlink(missing_ok=True)
                # an encode also settles one of the file that the link replaced
                error, encode_failed = "interrupted swap", kind is jobs.JobKind.ENCODE
                db.record_failure(self.connection, self.movie, error, encode_failed=encode_failed)
                target.write_bytes(b"x" * 16)
                os.utime(target, (0, 0))  # old enough for the witness (#586)
                self.movie.symlink_to(target)
                self._run(kind, [self.movie])
                self.assertEqual(self._open(), [])

    def test_an_error_after_the_swap_of_a_linked_file_ends_with_the_next_decision(self) -> None:
        """The swap put a file in the place of the link, and nothing decides
        about the link's target any more."""

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        target = Path(self.tmp.name).resolve() / "real.mkv"
        for name in ("shrinkray.server.jobs.JobQueue.finish_stage", "shrinkray.db.add_retained"):
            for watcher in (False, True):
                with self.subTest(name, watcher=watcher):
                    retained_path_for(self.movie).unlink(missing_ok=True)
                    self.movie.unlink()
                    target.write_bytes(b"x" * 16)
                    os.utime(target, (0, 0))  # old enough for the witness (#586)
                    self.movie.symlink_to(target)
                    db.record_failure(self.connection, self.movie, "bad", encode_failed=True)
                    self.connection.execute("DELETE FROM encodes")

                    failing = {} if "finish" in name else {name: locked}
                    finish = jobs.JobQueue.finish_stage

                    def finish_locked(queue, job, result, name=name, finish=finish):
                        if "finish" in name and result.get("encoded"):
                            locked()
                        finish(queue, job, result)

                    with patch.object(jobs.JobQueue, "finish_stage", finish_locked):
                        state = self._run(
                            jobs.JobKind.ENCODE, [self.movie], watcher=watcher, **failing
                        )
                    self.assertEqual(state, "failed")
                    self.assertFalse(self.movie.is_symlink())
                    error = "OperationalError: database is locked"
                    self.assertEqual(self._open(), [("A/S01E01.mkv", error)] if watcher else [])
                    if watcher:  # the job's own error, which is not about the encode
                        self.assertFalse(
                            db.open_failures(self.connection, 1)[1][0]["encode_failed"]
                        )
                    service.save_skip(self.connection, self.movie, "already efficient")
                    self.assertEqual(self._open(), [])

    def test_a_job_for_a_link_that_leads_to_itself_records_its_failure(self) -> None:
        """Python before 3.13 raises for it where others only cannot read it."""
        self.movie.unlink()
        self.movie.symlink_to(self.movie)
        resolve = Path.resolve

        def looped(path, strict=False):
            if path == self.movie:
                raise RuntimeError("Symlink loop")
            return resolve(path, strict=strict)

        with patch.object(Path, "resolve", looped):
            state = self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True)
        self.assertEqual((state, [path for path, _ in self._open()]), ("failed", ["A/S01E01.mkv"]))

    def test_a_name_that_is_not_utf8_does_not_end_the_run(self) -> None:
        """The database cannot hold it, so its failure is only logged, and a
        job that fails over it still ends."""
        movie = self.movie.with_name("caf\udce9.mkv")
        with patch.object(db, "log_error") as logged:
            db.record_failure(self.connection, movie, "bad")
            raises = {"shrinkray.server.jobs.execute_encode": self._raises_always}
            state = self._run(jobs.JobKind.ENCODE, [movie], watcher=True, **raises)
        self.assertEqual(state, "failed")
        self.assertEqual(self._open(), [])
        self.assertEqual(logged.call_count, 2)
        self.assertIn("caf\\udce9.mkv", logged.call_args_list[0].args[0])

    def test_a_file_already_encoded_has_no_open_failure(self) -> None:
        """The run leaves it out without a new record, so nothing else would
        settle a failure that is older than its encode."""
        for movie in (self.movie, self.twin):
            db.record_failure(self.connection, movie, "bad")
        finished = {"shrinkray.service.finished_movies": lambda *a: {str(self.movie)}}
        self._run(jobs.JobKind.ENCODE, [self.movie], **finished)
        self.assertEqual(self._open(), [("B/S01E01.mkv", "bad")])
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0], 0)

    def test_every_stage_of_a_plan_run_records_its_failure(self) -> None:
        bad = RuntimeError("ffprobe could not read the file")

        def unstable(movie):
            raise OSError("the mount went away")

        def record_fails(*args, **kwargs):
            raise bad

        record = "shrinkray.service.record_plan"
        for name, seams, error in (
            ("stat", {"shrinkray.engine.watch.check_stability": unstable}, "the mount went away"),
            ("decision", {"decide_quality": self._raises(bad)}, str(bad)),
            ("search", {"search_quality": self._raises(bad)}, str(bad)),
            ("record", {record: record_fails}, str(bad)),
            (
                "record of a skip",
                {"decide_quality": self._ineligible, record: record_fails},
                str(bad),
            ),
        ):
            with self.subTest(name):
                self.assertEqual(self._run(jobs.JobKind.PLAN, [self.movie], **seams), "done")
                self.assertEqual(self._open(), [("A/S01E01.mkv", error)])
                self._run(jobs.JobKind.PLAN, [self.movie])
                self.assertEqual(self._open(), [])

    def test_a_one_file_job_that_fails_early_is_the_files_failure(self) -> None:
        """It names its file. A folder run that fails before its first file
        names none, and the job list shows it."""
        gone = "shrinkray.server.jobs.resolve_movies"

        def missing(*args, **kwargs):
            raise FileNotFoundError("the file is gone")

        state = self._run(jobs.JobKind.ENCODE, [self.root], **{gone: missing})
        self.assertEqual((state, self._open()), ("failed", []))
        state = self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True, **{gone: missing})
        self.assertEqual(state, "failed")
        self.assertEqual(self._open(), [("A/S01E01.mkv", "FileNotFoundError: the file is gone")])

    def test_only_a_path_that_a_swap_left_empty_counts_as_empty(self) -> None:
        """The watcher drops such a failure as soon as a file is there."""

        def missing(*args, **kwargs):
            raise FileNotFoundError("bad")

        gone = {"shrinkray.server.jobs.resolve_movies": missing}
        for there, leftover in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(there=there, leftover=leftover):
                self._file("A/S01E01.mkv")
                retained_path_for(self.movie).unlink(missing_ok=True)
                if leftover:
                    retained_path_for(self.movie).write_bytes(b"original")
                if not there:
                    self.movie.unlink()
                self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True, **gone)
                (row,) = db.open_failures(self.connection, 1)[1]
                self.assertEqual(bool(row["path_empty"]), leftover and not there)

    def test_a_kill_after_the_record_leaves_the_job_to_run_again(self) -> None:
        """The other order would lose the failure of a one-file job."""

        def killed(*args, **kwargs):
            raise KeyboardInterrupt

        def missing(*args, **kwargs):
            raise FileNotFoundError("the file is gone")

        gone = {"shrinkray.server.jobs.resolve_movies": missing}
        with (
            patch.object(self.queue, "fail", side_effect=killed),
            self.assertRaises(KeyboardInterrupt),
        ):
            self._run(jobs.JobKind.ENCODE, [self.movie], watcher=True, **gone)
        self.assertEqual(len(self._open()), 1)
        self.assertEqual(self.queue.all_jobs()[-1].state, jobs.JobState.RUNNING)

    def test_a_cancelled_encode_is_no_failure(self) -> None:
        def cancelled(movie, output, *args, cancel, **kwargs):
            cancel.set()
            raise jobs.Cancelled("cancelled")

        for watcher in (False, True):
            state = self._run(
                jobs.JobKind.ENCODE, [self.movie], watcher=watcher, encode_with_quality=cancelled
            )
            self.assertEqual(state, "cancelled")
            self.assertEqual(self._open(), [])

    def test_an_encode_that_a_full_disk_stops_is_a_failure(self) -> None:
        """The engine ends it like a cancel, but nobody asked for one."""

        def full(movie, output, *args, **kwargs):
            raise jobs.Cancelled("cancelled: disk space exhausted")

        state = self._run(jobs.JobKind.ENCODE, [self.root], encode_with_quality=full)
        self.assertEqual(state, "cancelled")
        disk_full = [("A/S01E01.mkv", "cancelled: disk space exhausted")]
        self.assertEqual(self._open(), disk_full)
        self._run(jobs.JobKind.PLAN, [self.movie])
        self.assertEqual(self._open(), disk_full)

    # what kind of failure each cause is, where the server knows it (issue #923)

    def _facts(self) -> tuple[str | None, int | None, int | None, bool]:
        (row,) = db.open_failures(self.connection, 9)[1]
        self.assertIsNotNone(row["failed_at"])
        return row["kind"], row["free_bytes"], row["needed_bytes"], bool(row["path_empty"])

    def _run_one(self, **seams) -> tuple[str | None, int | None, int | None, bool]:
        self.connection.execute("DELETE FROM failures")
        self.connection.execute("DELETE FROM encodes")
        self.connection.execute("DELETE FROM plans")
        self.connection.commit()
        self._run(jobs.JobKind.ENCODE, [self.movie], **seams)
        return self._facts()

    def test_each_cause_has_its_kind(self) -> None:
        def raising(error: BaseException):
            def stage(*args, **kwargs):
                raise error

            return stage

        def caused(error: Exception, cause: OSError):
            error.__cause__ = cause
            return error

        def short(movie, output, *args, **kwargs):
            return QualityResult(
                input=movie,
                output=output,
                success=False,
                error="not enough disk space",
                disk_free_bytes=38,
                disk_needed_bytes=42,
            )

        full = OSError(errno.ENOSPC, "No space left on device")
        denied = PermissionError(13, "Permission denied")
        for name, stage, facts in (
            ("preflight", short, ("no_space", 38, 42, False)),
            ("watchdog", raising(DiskFull("disk")), ("no_space", None, None, False)),
            (
                "slot",
                raising(caused(EncodeSlotUnavailableError("no slot"), denied)),
                ("folder_unusable", None, None, False),
            ),
            (
                "slot on a full disk",
                raising(caused(EncodeSlotUnavailableError("no slot"), full)),
                ("no_space", None, None, False),
            ),
            ("full disk", raising(full), ("no_space", None, None, False)),
            ("anything else", raising(RuntimeError("bad")), ("failed", None, None, False)),
        ):
            with self.subTest(name):
                self.assertEqual(self._run_one(encode_with_quality=stage), facts)

    def test_an_output_subfolder_that_cannot_be_made_has_its_kind(self) -> None:
        out = Path(self.tmp.name) / "out"
        for error, kind in (
            (PermissionError(errno.EACCES, "Permission denied"), "folder_unusable"),
            (OSError(errno.ENOSPC, "No space left on device"), "no_space"),
        ):
            with self.subTest(kind), patch.object(Path, "mkdir", side_effect=error):
                self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out)
                self.assertEqual(self._facts(), (kind, None, None, False))

    def test_a_declined_swap_is_a_version_that_was_not_used(self) -> None:
        declined = SimpleNamespace(replaced=False, reason="the source changed during the encode")
        facts = self._run_one(
            **{"shrinkray.service.swap_encode_into_place": lambda *a, **k: declined}
        )
        self.assertEqual(facts, ("not_used", None, None, False))

    def test_a_swap_that_failed_halfway_left_the_place_empty(self) -> None:
        def halfway(connection, movie, *args, **kwargs):
            movie.rename(retained_path_for(movie))
            return SimpleNamespace(replaced=False, reason="the move failed")

        facts = self._run_one(**{"shrinkray.service.swap_encode_into_place": halfway})
        self.assertEqual(facts, ("not_used", None, None, True))

    def test_a_swap_that_cannot_be_recovered(self) -> None:
        refused = {"shrinkray.engine.lock.restore_interrupted_source": lambda *a: "locked"}
        self.movie.rename(retained_path_for(self.movie))
        self.assertEqual(self._run_one(**refused), ("swap_interrupted", None, None, True))


class TestAnEndThatCannotBeWritten(FailuresCase):
    """The run's row stays running, which the dashboard shows as live work."""

    def test_the_worker_repeats_the_write_before_the_next_job(self) -> None:
        def ended(*args, **kwargs):
            return {"plans": [], "outcomes": []}

        def raised(*args, **kwargs):
            raise RuntimeError("bad")

        def stopped(*args, **kwargs):
            raise Cancelled("stopped")

        def gave_up(*args, **kwargs):
            return {"plans": [], "cancelled": True}

        for run, state in (
            (ended, "done"),
            (raised, "failed"),
            (stopped, "cancelled"),
            (gave_up, "cancelled"),
        ):
            with self.subTest(run.__name__):
                queue = jobs.JobQueue(self.connection)
                worker = jobs.JobWorker(self.connection, queue)
                first, second = (
                    queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": []}))
                    for _ in range(2)
                )
                full = sqlite3.OperationalError("database or disk is full")
                with patch("shrinkray.server.jobs.execute_plan", run):
                    with patch.object(queue, "_prune_history", side_effect=full):
                        for _ in range(2):  # the disk is still full
                            with self.assertRaises(sqlite3.OperationalError):
                                worker._run_one()
                    states = [queue.get(job.id).state.value for job in (first, second)]
                    self.assertEqual(states, ["running", "queued"])
                    worker._run_one()
                states = [queue.get(job.id).state.value for job in (first, second)]
                self.assertEqual(states, [state, state])
                self.assertEqual(queue.queued_jobs(), [])

    def test_a_run_ends_once_another_process_releases_the_database(self) -> None:
        """The dashboard reads on the worker's connection meanwhile. With the
        refused write's transaction still open, that read would keep an old
        snapshot, and no later write would work until a restart."""
        queue = jobs.JobQueue(self.connection)
        worker = jobs.JobWorker(self.connection, queue)
        self.connection.execute("PRAGMA busy_timeout = 0")
        other = sqlite3.connect(Path(self.tmp.name) / "test.db", isolation_level=None)
        self.addCleanup(other.close)
        first, second = (
            queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": []})) for _ in range(2)
        )

        def raising(job, *args, at_work, **kwargs):
            if job.id == first.id:
                at_work.move_to(self.movie)
                other.execute("BEGIN IMMEDIATE")
                raise RuntimeError("bad")
            return {"plans": []}

        with patch("shrinkray.server.jobs.execute_plan", raising):
            for _ in range(2):  # the other process is still writing
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    worker._run_one()
                self.assertEqual(len(queue.all_jobs()), 2)
            other.execute("UPDATE jobs SET created_at = '2026-01-01 00:00:00'")
            other.execute("COMMIT")
            worker._run_one()
        states = [queue.get(job.id).state.value for job in (first, second)]
        self.assertEqual(states, ["failed", "done"])
        self.assertEqual(self._open(), [("A/S01E01.mkv", "RuntimeError: bad")])

    def test_an_error_that_would_come_back_does_not_end_the_worker(self) -> None:
        """Only the database gets a second chance."""
        queue = jobs.JobQueue(self.connection)
        worker = jobs.JobWorker(self.connection, queue)
        first, second = (
            queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": []})) for _ in range(2)
        )
        refusals = [TypeError("bad"), SystemError("bad"), None]
        with (
            patch("shrinkray.server.jobs.execute_plan", return_value={"plans": []}),
            patch.object(queue, "finish", side_effect=refusals) as finish,
        ):
            with self.assertRaises(TypeError):
                worker._run_one()
            with self.assertRaises(SystemError):  # sqlite3's commit raised one (#649)
                worker._run_one()
            for _ in range(2):  # the write that worked is not repeated
                worker._run_one()
        ended = [call.args[0].id for call in finish.call_args_list]
        self.assertEqual(ended, [first.id, second.id, second.id])

    def test_a_job_of_an_unknown_kind_ends_like_any_other(self) -> None:
        queue = jobs.JobQueue(self.connection)
        worker = jobs.JobWorker(self.connection, queue)
        job = queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": []}))
        full = sqlite3.OperationalError("database or disk is full")
        with patch.object(queue, "_prune_history", side_effect=full):
            taken = queue.take_next()
            taken.kind = SimpleNamespace(value="other")
            with self.assertRaises(sqlite3.OperationalError):
                worker._execute(taken)
        taken.kind = jobs.JobKind.PLAN
        worker._run_one()
        self.assertEqual(queue.get(job.id).state.value, "failed")

    def test_a_run_ends_whatever_its_error_names(self) -> None:
        """A name that is not UTF-8, a folder that cannot be read, a link to
        itself: before Python 3.14 the last two raise when they are looked at."""
        queue = jobs.JobQueue(self.connection)
        worker = jobs.JobWorker(self.connection, queue)

        def plan(job, connection, cancel, progress, queue, at_work):
            at_work.move_to(self.movie)
            raise RuntimeError("cannot read 'caf\udce9.mkv'")

        for name, error in (
            ("exists", PermissionError(13, "Permission denied")),
            ("resolve", RuntimeError("Symlink loop")),
        ):
            with self.subTest(name):
                job = queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": []}))
                with (
                    patch("shrinkray.server.jobs.execute_plan", plan),
                    patch.object(Path, name, side_effect=error),
                ):
                    worker._execute(queue.take_next())
                stored = queue.get(job.id)
                self.assertEqual(stored.state.value, "failed")
                self.assertEqual(stored.error, "RuntimeError: cannot read 'caf\\udce9.mkv'")

    def test_the_failure_log_takes_a_name_that_is_not_utf8(self) -> None:
        name = "caf\udce9.mkv"
        try:
            raise RuntimeError(name)
        except RuntimeError:
            db_file = Path(self.tmp.name) / "test.db"
            bundle = telemetry.save_failure(
                db_file, "encode", command=["ffmpeg", name], stderr=name
            )
        assert bundle is not None
        for file in ("traceback.txt", "command.txt", "stderr.txt"):
            self.assertIn("caf\\udce9.mkv", (bundle / file).read_text(encoding="utf-8"))


class TestTheStart(FailuresCase):
    def test_a_start_with_other_folders_drops_the_failures_outside_them(self) -> None:
        """The operator moved the library, or watches less: nothing decides
        about those files again, whether they still exist or not."""
        neighbour = self._file("A2/S01E01.mkv")
        gone = Path(self.tmp.name) / "old" / "S01E01.mkv"
        previous = app_module.allowed_roots()
        self.addCleanup(app_module.allow_roots, previous)
        for roots, left in (
            ([self.root], ["A/S01E01.mkv", "A2/S01E01.mkv", "B/S01E01.mkv"]),
            ([self.root / "A", self.root / "B"], ["A/S01E01.mkv", "B/S01E01.mkv"]),
            ([self.root / "B"], ["B/S01E01.mkv"]),
        ):
            for movie in (gone, self.movie, self.twin, neighbour):
                db.record_failure(self.connection, movie, "bad")
            with (
                self.subTest(roots),
                patch.object(app_module, "state", None),
                patch.object(app_module.threading, "Thread"),
                patch.object(app_module, "_serve_forever"),
                patch("shrinkray.service.all_problems", return_value=[]),
            ):
                app_module.run_app(Path(self.tmp.name) / "test.db", allowed_roots=roots)
                self.assertEqual(sorted(path for path, _ in self._open()), left)


class TestTheSnapshot(FailuresCase):
    def setUp(self) -> None:
        super().setUp()
        app_module.state = app_module.AppState(Path(self.tmp.name) / "test.db")
        self.addCleanup(self._stop)
        self.client = TestClient(app_module.app)

    def _stop(self) -> None:
        assert app_module.state is not None
        app_module.state.shutdown()
        app_module.state = None

    def test_the_routes_and_the_queue_hold_the_lock_of_the_failure_writes(self) -> None:
        lock = app_module.state.connection.lock
        self.assertIs(app_module.state.db_lock, lock)
        self.assertIs(app_module.state.queue._connection_lock, lock)

    def test_a_job_over_a_name_that_is_not_utf8_is_served(self) -> None:
        """Its row stays for a hundred newer runs, and with it every poll of the
        dashboard would fail."""
        name = "caf\udce9.mkv"
        queue = app_module.state.queue
        run = queue.enqueue(jobs.Job(jobs.JobKind.PLAN, {"paths": [f"/m/{name}"]}))
        routes = {
            "/api/snapshot": lambda body: body["jobs"],
            "/api/jobs": lambda body: body,
            f"/api/jobs/{run.id}": lambda body: [body],
        }
        for finished in (False, True):
            if finished:
                queue.finish(queue.take_next(), {"plans": [{"movie": name, "state": "error"}]})
            for route, listed in routes.items():
                with self.subTest(route, finished=finished):
                    answer = self.client.get(route)
                    self.assertEqual(answer.status_code, 200)
                    (job,) = listed(answer.json())
                    self.assertEqual(job["payload"], {"paths": ["/m/caf\\udce9.mkv"]})
                    if finished:
                        self.assertEqual(job["result"]["plans"][0]["movie"], "caf\\udce9.mkv")
        # the job itself keeps the name that opens the file
        self.assertEqual(queue.get(run.id).payload, {"paths": [f"/m/{name}"]})

    def test_the_open_failures_come_with_the_jobs(self) -> None:
        """And again when only they have changed: a run on the command line can
        settle one without a job."""

        def poll(etag: str = "") -> dict:
            return self.client.get("/api/snapshot", headers={"If-None-Match": etag}).json()

        body = poll()
        self.assertEqual(body["failures"], {"ids": [], "newest": []})
        with patch.object(app_module, "LISTED_FAILURES", 1):
            for number, movie in enumerate((self.twin, self.movie, self.movie), start=1):
                db.record_failure(self.connection, movie, f"bad {number}")
                body = poll(body["jobs_etag"])
                self.assertEqual(body["jobs"], [])
                self.assertEqual(
                    body["failures"],
                    {
                        "ids": [[1], [2, 1], [3, 1]][number - 1],
                        "newest": [
                            {
                                "id": number,
                                "path": str(movie),
                                "error": f"bad {number}",
                                "failed_at": ANY,
                                "kind": "failed",
                                "free_bytes": None,
                                "needed_bytes": None,
                                "path_empty": False,
                                "empty_now": None,
                            }
                        ],
                    },
                )
            db.clear_failure(self.connection, self.twin)
            body = poll(body["jobs_etag"])
            self.assertEqual(body["failures"]["ids"], [3])
        body = poll(body["jobs_etag"])
        self.assertEqual((body["jobs"], body["failures"]), (None, None))

    def test_an_empty_place_is_looked_at_on_every_poll(self) -> None:
        """Nothing is written when somebody puts the file back, and the client
        must still learn it. A place that cannot be judged is unknown."""

        def poll(etag: str = "") -> dict:
            return self.client.get("/api/snapshot", headers={"If-None-Match": etag}).json()

        original = retained_path_for(self.movie)
        self.movie.rename(original)
        db.record_failure(self.connection, self.movie, "bad", path_empty=True)
        body = poll()
        (row,) = body["failures"]["newest"]
        self.assertEqual((row["path_empty"], row["empty_now"]), (True, True))
        self.assertIsNone(poll(body["jobs_etag"])["failures"])
        original.rename(self.movie)
        body = poll(body["jobs_etag"])
        self.assertIs(body["failures"]["newest"][0]["empty_now"], False)
        # nothing there and nothing beside it: an unmounted folder looks the same
        self.movie.unlink()
        body = poll(body["jobs_etag"])
        self.assertIsNone(body["failures"]["newest"][0]["empty_now"])

    def test_a_failure_from_before_the_update_has_no_time_and_no_kind(self) -> None:
        self.connection.execute(
            "INSERT INTO failures (path, error, encode_failed, path_empty) VALUES (?, 'old', 0, 0)",
            (str(self.movie),),
        )
        self.connection.commit()
        (row,) = self.client.get("/api/snapshot").json()["failures"]["newest"]
        self.assertEqual((row["failed_at"], row["kind"]), (None, None))
