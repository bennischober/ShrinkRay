"""A library folder that cannot be read is reported, never skipped silently (issue #935).

`Path.glob`/`Path.rglob` swallowed the `PermissionError`, so a film folder the
process may not list disappeared from every walk: the watcher, the one-shot
listing, `plan`, `encode` and a scan job. The walks now record the folders they
could not list; the watcher publishes them in `status.unreadable_folders` (also
after the first scan and while held back) and every listing run reports them.
"""

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient
from typer.testing import CliRunner

import shrinkray.server.app as app_module
from shrinkray import db
from shrinkray.__main__ import app
from shrinkray.config import Conf
from shrinkray.engine import pause
from shrinkray.engine import scan as scan_mod
from shrinkray.engine import watch as watch_mod
from shrinkray.engine.scan import find_movies, scan_movies
from shrinkray.server import jobs
from shrinkray.server.app import AppState, allow_roots
from shrinkray.server.app import app as fast_app


def _scandir_refusing(blocked: Path | None) -> Any:
    """Mocks `os.scandir` to refuse one folder while it is the blocked one."""
    real = os.scandir
    blocked = blocked.resolve() if blocked is not None else None

    def scandir(path: Any = ".") -> Any:
        if blocked is not None and not isinstance(path, int) and Path(path).resolve() == blocked:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    return mock.patch.object(os, "scandir", side_effect=scandir)


def _scandir_failing(failed: Path, error: OSError) -> Any:
    """Mocks `os.scandir` to fail one folder with a non-permission error."""
    real = os.scandir
    failed = failed.resolve()

    def scandir(path: Any = ".") -> Any:
        if not isinstance(path, int) and Path(path).resolve() == failed:
            raise OSError(error.errno, error.strerror, str(path))
        return real(path)

    return mock.patch.object(os, "scandir", side_effect=scandir)


class TestTheWatcherReportsUnreadableFolders(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.lock = mock.patch.object(watch_mod, "WATCH_LOCK_FILE", self.root / "watch.lock")
        self.lock.start()
        self.addCleanup(self.lock.stop)
        app_module.state = AppState(self.root / "metadata.db")
        self.addCleanup(self._drop_state)
        allow_roots([self.media])
        self.client = TestClient(fast_app)

    def _drop_state(self) -> None:
        app_module.state.shutdown()
        app_module.state = None

    def statuses(self) -> tuple[dict, dict]:
        return (
            self.client.get("/api/status").json(),
            self.client.get("/api/snapshot").json()["status"],
        )

    def watch_once(self) -> None:
        watch_mod.watch(
            [self.media], self.root / "out", once=True, db_file=self.root / "metadata.db"
        )

    def test_both_status_routes_send_the_unreadable_folder(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        with (
            _scandir_refusing(blocked),
            mock.patch.object(watch_mod, "log_error") as logged,
            mock.patch.object(watch_mod, "_utc_stamp", return_value="2026-12-27 10:04:00"),
        ):
            self.watch_once()
        self.assertEqual(logged.call_args.args[0].count(str(blocked)), 1)
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [str(blocked)])
            self.assertEqual(status["unreadable_folders_at"], "2026-12-27 10:04:00")
            self.assertFalse(status["first_scan_done"])

    def test_a_readable_library_sends_an_empty_list(self) -> None:
        with mock.patch.object(watch_mod, "_utc_stamp", return_value="2026-12-27 10:04:00"):
            self.watch_once()
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [])
            self.assertEqual(status["unreadable_folders_at"], "2026-12-27 10:04:00")

    def test_a_hidden_folder_that_cannot_be_read_is_not_part_of_the_library(self) -> None:
        hidden = self.media / ".trash"
        hidden.mkdir()
        with _scandir_refusing(hidden), mock.patch.object(watch_mod, "log_error") as logged:
            self.watch_once()
        self.assertEqual(logged.call_count, 0)
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [])
            self.assertTrue(status["first_scan_done"])

    def test_a_folder_that_becomes_unreadable_after_the_first_scan_is_reported(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        stop = threading.Event()
        state = {"blocked": False}
        seen: list[dict] = []
        real = os.scandir

        def scandir(path: Any = ".") -> Any:
            if state["blocked"] and not isinstance(path, int) and Path(path) == blocked:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses()[0])
            if len(seen) == 1:
                state["blocked"] = True
            elif len(seen) == 2:
                state["blocked"] = False
            else:
                stop.set()

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "log_error") as logged,
        ):
            watch_mod.watch([self.media], self.root / "out", stop_event=stop)
        self.assertTrue(seen[0]["first_scan_done"])
        self.assertEqual(
            [status["unreadable_folders"] for status in seen],
            [[], [str(blocked)], []],
        )
        self.assertTrue(seen[1]["first_scan_done"])
        logged_text = "".join(str(call.args[0]) for call in logged.call_args_list)
        self.assertEqual(logged_text.count(str(blocked)), 1)

    def test_a_held_back_walk_publishes_the_unreadable_folders_without_a_full_look(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        stop = threading.Event()
        pause.set_operator_paused(self.root, True)
        seen: list[dict] = []

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses()[0])
            stop.set()

        with (
            _scandir_refusing(blocked),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "_utc_stamp", return_value="2026-12-27 10:04:00"),
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        self.assertEqual(seen[0]["unreadable_folders"], [str(blocked)])
        self.assertEqual(seen[0]["unreadable_folders_at"], "2026-12-27 10:04:00")
        self.assertIsNone(seen[0]["watcher_looked_at"])

    def test_a_paused_pass_refreshes_the_unreadable_folders(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        stop = threading.Event()
        state = {"blocked": True}
        seen: list[dict] = []
        real = os.scandir

        def scandir(path: Any = ".") -> Any:
            if state["blocked"] and not isinstance(path, int) and Path(path) == blocked:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses()[0])
            if len(seen) == 1:
                pause.set_operator_paused(self.root, True)
                state["blocked"] = False
            elif len(seen) == 2:
                pause.set_operator_paused(self.root, False)
            else:
                stop.set()

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40),
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        self.assertEqual(
            [status["unreadable_folders"] for status in seen],
            [[str(blocked)], [], []],
        )
        self.assertEqual([status["first_scan_done"] for status in seen], [False, False, True])

    def test_a_pass_outside_the_encode_window_refreshes_the_unreadable_folders(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        stop = threading.Event()
        state = {"blocked": False, "window": True}
        seen: list[dict] = []
        real = os.scandir

        def scandir(path: Any = ".") -> Any:
            if state["blocked"] and not isinstance(path, int) and Path(path) == blocked:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        def window(*args: object, **kwargs: object) -> bool:
            return bool(state["window"])

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses()[0])
            if len(seen) == 1:
                state["window"] = False
                state["blocked"] = True
            elif len(seen) == 2:
                state["window"] = True
                state["blocked"] = False
            else:
                stop.set()

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(watch_mod, "encode_window_open", side_effect=window),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40),
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        self.assertEqual(
            [status["unreadable_folders"] for status in seen],
            [[], [str(blocked)], []],
        )

    def test_paused_passes_refresh_on_the_backoff_and_ignore_fs_events(self) -> None:
        stop = threading.Event()
        pause.set_operator_paused(self.root, True)
        slept: list[bool] = []
        walk_count = {"n": 0}
        real_discover = watch_mod.discover_movie_files

        def counting_discover(*args: Any, **kwargs: Any) -> Any:
            walk_count["n"] += 1
            return real_discover(*args, **kwargs)

        def between_passes(*args: object, **kwargs: object) -> None:
            slept.append(len(args) == 3 or kwargs.get("waiter") is not None)
            if len(slept) >= 5:
                stop.set()

        with (
            mock.patch.object(watch_mod, "discover_movie_files", side_effect=counting_discover),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        # 5 held-back passes at the 60 s poll interval: the read-only walk runs
        # on the idle backoff (240 s), so on passes 1 and 5 only, and none of
        # the held-back sleeps waits on the fs-event waiter
        self.assertEqual(walk_count["n"], 2)
        self.assertEqual(slept, [False] * 5)

    def test_a_low_disk_pass_refreshes_the_unreadable_folders(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        stop = threading.Event()
        state = {"blocked": True, "free": 1 << 40}
        seen: list[dict] = []
        real = os.scandir

        def scandir(path: Any = ".") -> Any:
            if state["blocked"] and not isinstance(path, int) and Path(path) == blocked:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses()[0])
            if len(seen) == 1:
                state["blocked"] = False
                state["free"] = 1
            elif len(seen) == 2:
                state["free"] = 1 << 40
            else:
                stop.set()

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(watch_mod, "disk_free_bytes", side_effect=lambda *a: state["free"]),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        self.assertEqual(
            [status["unreadable_folders"] for status in seen],
            [[str(blocked)], [], []],
        )
        self.assertEqual([status["first_scan_done"] for status in seen], [False, False, True])

    def test_a_watch_root_that_vanished_keeps_the_first_scan_incomplete(self) -> None:
        missing = self.media
        real_discover = watch_mod.discover_movie_files
        reached = {"n": 0}

        def vanishing(root: Path, extensions: list[str], *args: Any, **kwargs: Any) -> Any:
            reached["n"] += 1
            if Path(root) == missing:
                shutil.rmtree(missing, ignore_errors=True)
            return real_discover(root, extensions, *args, **kwargs)

        with (
            mock.patch.object(watch_mod, "discover_movie_files", side_effect=vanishing),
            mock.patch.object(watch_mod, "log_error") as logged,
        ):
            watch_mod.watch(
                [self.media], self.root / "out", once=True, db_file=self.root / "metadata.db"
            )
        self.assertEqual(reached["n"], 1)
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [str(missing)])
            self.assertFalse(status["first_scan_done"])
        self.assertIn(str(missing), logged.call_args.args[0])

    def test_another_read_error_is_logged_once_over_passes(self) -> None:
        failed = self.media / "Broken"
        failed.mkdir()
        stop = threading.Event()
        real = os.scandir

        def scandir(path: Any = ".") -> Any:
            if not isinstance(path, int) and Path(path) == failed:
                raise OSError(5, "Input/output error", str(path))
            return real(path)

        passes = {"n": 0}

        def between_passes(*args: object, **kwargs: object) -> None:
            passes["n"] += 1
            if passes["n"] >= 3:
                stop.set()

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40),
            mock.patch.object(watch_mod, "log_warning") as warned,
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        self.assertEqual(warned.call_count, 1)
        self.assertIn("Input/output error", warned.call_args.args[0])

    def test_a_stopped_continuous_watcher_clears_the_unreadable_folders(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        stop = threading.Event()

        def stop_after_wait(*args: object, **kwargs: object) -> None:
            stop.set()

        with (
            _scandir_refusing(blocked),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=stop_after_wait),
            mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40),
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        # the last walk named a folder, so both the list and its stamp clear:
        # a finished scan's folder message is shown again while stopped
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [])
            self.assertIsNone(status["unreadable_folders_at"])

    def test_a_stopped_watcher_keeps_the_stamp_of_a_last_clean_walk(self) -> None:
        blocked = self.media / "Movies"
        blocked.mkdir()
        stop = threading.Event()
        state = {"blocked": True, "stamp": "2026-12-27 10:04:00"}
        seen: list[dict] = []
        real = os.scandir

        def scandir(path: Any = ".") -> Any:
            if state["blocked"] and not isinstance(path, int) and Path(path) == blocked:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses()[0])
            if len(seen) == 1:
                state["blocked"] = False
                state["stamp"] = "2026-12-27 10:05:00"
            else:
                stop.set()

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "_utc_stamp", side_effect=lambda: state["stamp"]),
            mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40),
            mock.patch.object(watch_mod, "log_error"),
        ):
            watch_mod.watch(
                [self.media],
                self.root / "out",
                stop_event=stop,
                db_file=self.root / "metadata.db",
            )
        self.assertEqual(
            [status["unreadable_folders"] for status in seen],
            [[str(blocked)], []],
        )
        # the last walk found every folder readable: its stamp survives the
        # stop, so a finished scan's folder message stays settled (issue #1040)
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [])
            self.assertEqual(status["unreadable_folders_at"], "2026-12-27 10:05:00")

    def test_an_odd_folder_name_is_published_in_the_scan_messages_escaped_form(self) -> None:
        folder = Path("/media/Movies\n2026")
        with (
            mock.patch.object(watch_mod, "log_error"),
            mock.patch.object(watch_mod, "_utc_stamp", return_value="2026-12-27 10:04:00"),
        ):
            watch_mod._publish_unreadable([folder], set())
        escaped = db.escaped_text(str(folder))
        self.assertEqual(escaped, "/media/Movies\\x0a2026")
        self.assertIn(escaped, watch_mod.unreadable_folder_message(folder))
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [escaped])
            self.assertEqual(status["unreadable_folders_at"], "2026-12-27 10:04:00")


class TestTheListingRunsReportUnreadableFolders(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.blocked = self.root / "Movies"
        self.blocked.mkdir()
        (self.blocked / "hidden.mkv").write_bytes(b"x" * 16)

    def test_find_movies_logs_the_folder_and_still_lists_the_others(self) -> None:
        good = self.root / "good.mkv"
        good.write_bytes(b"x" * 16)
        with (
            _scandir_refusing(self.blocked),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            found = find_movies(self.root, [".mkv"])
        self.assertEqual(found, [good.resolve()])
        self.assertIn(str(self.blocked), logged.call_args.args[0])

    def test_find_movies_does_not_report_an_unreadable_excluded_folder(self) -> None:
        library = self.root / "lib"
        library.mkdir()
        out = library / "out"
        out.mkdir()
        (out / "old.mkv").write_bytes(b"x" * 16)
        with (
            _scandir_refusing(out),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            found = find_movies(library, [".mkv"], exclude=out)
        self.assertEqual(found, [])
        logged.assert_not_called()

    def test_scan_movies_returns_the_folder_in_its_errors(self) -> None:
        with (
            _scandir_refusing(self.blocked),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            _, movies, errors = scan_movies(self.root, Conf(), workers=1)
        self.assertEqual(movies, [])
        self.assertEqual(len(errors), 1)
        self.assertIn(str(self.blocked), errors[0])
        self.assertIn(str(self.blocked), logged.call_args.args[0])

    def test_scan_movies_keeps_the_other_files_and_adds_the_folder_error(self) -> None:
        good = self.root / "good.mkv"
        good.write_bytes(b"x" * 16)
        with (
            _scandir_refusing(self.blocked),
            mock.patch.object(scan_mod, "process_movie", return_value=(None, "unreadable file")),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            _, movies, errors = scan_movies(self.root, Conf(), workers=1)
        self.assertEqual(movies, [good.resolve()])
        self.assertEqual(len(errors), 2)
        self.assertTrue(any(str(self.blocked) in error for error in errors))
        self.assertIn(str(self.blocked), logged.call_args.args[0])

    def _settled_movie(self, name: str = "good.mkv") -> Path:
        movie = self.root / name
        movie.write_bytes(b"x" * 16)
        old = time.time() - 7200
        os.utime(movie, (old, old))
        return movie

    def test_the_cli_plan_reports_the_folder_and_fails_when_nothing_was_planned(self) -> None:
        with (
            _scandir_refusing(self.blocked),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            result = CliRunner().invoke(app, ["plan", str(self.root), "--no-table"])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn(str(self.blocked), result.output)
        # plan prints the folder itself: the resolver does not log it as well
        self.assertEqual(result.output.count("Cannot list the folder"), 1, result.output)
        logged.assert_not_called()

    def test_the_cli_plan_keeps_other_files_and_counts_the_folder(self) -> None:
        self._settled_movie()
        skipped = SimpleNamespace(
            skipped_reason="too short",
            chosen_crf=None,
            achieved_vmaf=None,
            input_size=16,
            output_size=16,
            saved_percent=0.0,
            crop=None,
            hdr=False,
        )
        with (
            _scandir_refusing(self.blocked),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch("shrinkray.engine.plan.plan_quality", return_value=skipped),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            result = CliRunner().invoke(app, ["plan", str(self.root), "--no-table"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(str(self.blocked), result.output)
        self.assertEqual(result.output.count("Cannot list the folder"), 1, result.output)
        self.assertIn("folder(s) could not be listed", result.output)
        logged.assert_not_called()

    def test_the_cli_encode_reports_the_folder_and_fails_the_run(self) -> None:
        with (
            _scandir_refusing(self.blocked),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            result = CliRunner().invoke(app, ["encode", str(self.root)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("failed 0", result.output)
        self.assertIn("1 folder(s) could not be listed", result.output)
        self.assertIn(str(self.blocked), logged.call_args.args[0])

    def test_encode_does_not_repeat_the_recovery_warning_for_a_reported_folder(self) -> None:
        with (
            _scandir_refusing(self.blocked),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch.object(scan_mod, "log_error") as listing_logged,
            mock.patch("shrinkray.__main__.log_warning") as recovery_warned,
        ):
            result = CliRunner().invoke(app, ["encode", str(self.root)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn(str(self.blocked), listing_logged.call_args.args[0])
        recovery_warned.assert_not_called()

    def test_a_cancelled_plan_still_names_the_unreadable_folder(self) -> None:
        from shrinkray.tools.process import Cancelled

        self._settled_movie()
        logged: list[str] = []
        with (
            _scandir_refusing(self.blocked),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch(
                "shrinkray.engine.plan.plan_quality",
                side_effect=Cancelled("cancelled by user"),
            ),
            mock.patch("shrinkray.__main__.log_error", side_effect=lambda m: logged.append(str(m))),
        ):
            result = CliRunner().invoke(app, ["plan", str(self.root), "--no-table"])
        self.assertEqual(result.exit_code, 1, result.output)
        named = [m for m in logged if str(self.blocked) in m]
        self.assertEqual(len(named), 1, logged)
        self.assertIn("Cannot list the folder", named[0])
        self.assertIn("cancelled by user", logged)

    def test_encode_dry_run_logs_an_eio_folder_once(self) -> None:
        library = self.root / "library"
        library.mkdir()
        broken = library / "Broken"
        broken.mkdir()
        with (
            _scandir_failing(broken, OSError(5, "Input/output error")),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch.object(scan_mod, "log_warning") as listing_warned,
            mock.patch.object(scan_mod, "log_error") as listing_error,
            mock.patch("shrinkray.__main__.log_warning") as recovery_warned,
        ):
            result = CliRunner().invoke(app, ["encode", "--dry-run", str(library)])
        self.assertEqual(result.exit_code, 0, result.output)
        warnings = [str(call.args[0]) for call in listing_warned.call_args_list]
        named = [m for m in warnings if str(broken) in m]
        self.assertEqual(len(named), 1, warnings)
        self.assertIn("Input/output error", named[0])
        listing_error.assert_not_called()
        recovery_warned.assert_not_called()

    def test_a_missing_or_non_folder_root_is_reported(self) -> None:
        movie = self._settled_movie()
        missing = self.root / "missing"
        self.assertEqual(scan_mod.discover_movie_files(missing, [".mkv"]), ([], [missing]))
        self.assertEqual(scan_mod.discover_movie_files(movie, [".mkv"]), ([], [movie]))
        with mock.patch.object(scan_mod, "log_error") as logged:
            self.assertEqual(find_movies(missing, [".mkv"]), [])
        self.assertIn(str(missing), logged.call_args.args[0])
        self.assertIn("Cannot list the folder", logged.call_args.args[0])
        with mock.patch.object(scan_mod, "log_error"):
            _, _, errors = scan_movies(missing, Conf(), workers=1)
        self.assertEqual(errors, [scan_mod.unreadable_folder_message(missing)])

    @unittest.skipIf(
        os.name == "nt" or os.geteuid() == 0, "POSIX permission bits, and root ignores them"
    )
    def test_a_listable_folder_that_cannot_be_entered_is_reported_once(self) -> None:
        library = self.root / "library"
        library.mkdir()
        listable = library / "Listable"
        listable.mkdir()
        (listable / "film.mkv").write_bytes(b"x" * 16)
        listable.chmod(0o444)
        try:
            with mock.patch.object(scan_mod, "log_error") as logged:
                movies, unreadable = scan_mod.discover_movie_files(library, [".mkv"])
            self.assertEqual(movies, [])
            self.assertEqual(unreadable, [listable])
            logged.assert_not_called()
            with mock.patch.object(scan_mod, "log_error") as logged:
                self.assertEqual(find_movies(library, [".mkv"]), [])
            self.assertIn(str(listable), logged.call_args.args[0])
            self.assertNotIn("film.mkv", logged.call_args.args[0])
        finally:
            listable.chmod(0o755)

    def test_a_folder_that_vanishes_mid_walk_is_not_unreadable(self) -> None:
        real = os.scandir
        vanished = self.root / "Gone"
        vanished.mkdir()
        reached = {"gone": False}

        def scandir(path: Any = ".") -> Any:
            if not isinstance(path, int) and Path(path) == vanished:
                reached["gone"] = True
                raise FileNotFoundError(2, "No such file or directory", str(path))
            return real(path)

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(scan_mod, "log_error") as logged,
            mock.patch.object(scan_mod, "log_warning") as warned,
        ):
            _, unreadable = scan_mod.discover_movie_files(self.root, [".mkv"])
        self.assertTrue(reached["gone"])
        self.assertEqual(unreadable, [])
        logged.assert_not_called()
        warned.assert_not_called()

    def test_another_read_error_is_reported_with_its_reason(self) -> None:
        real = os.scandir
        failed = self.root / "Broken"
        failed.mkdir()

        def scandir(path: Any = ".") -> Any:
            if not isinstance(path, int) and Path(path) == failed:
                raise OSError(5, "Input/output error", str(path))
            return real(path)

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(scan_mod, "log_warning") as warned,
        ):
            _, unreadable = scan_mod.discover_movie_files(self.root, [".mkv"])
        self.assertEqual(unreadable, [])
        self.assertIn("Input/output error", warned.call_args.args[0])
        self.assertNotIn("permissions", warned.call_args.args[0])

    def test_a_silent_listing_logs_no_other_read_error(self) -> None:
        real = os.scandir
        failed = self.root / "Broken"
        failed.mkdir()

        def scandir(path: Any = ".") -> Any:
            if not isinstance(path, int) and Path(path) == failed:
                raise OSError(5, "Input/output error", str(path))
            return real(path)

        with (
            mock.patch.object(os, "scandir", side_effect=scandir),
            mock.patch.object(scan_mod, "log_warning") as warned,
        ):
            find_movies(self.root, [".mkv"], report=False)
        warned.assert_not_called()

    @unittest.skipIf(os.name == "nt", "control characters are not legal in Windows folder names")
    def test_a_folder_name_with_control_characters_is_escaped(self) -> None:
        library = self.root / "library"
        library.mkdir()
        bad = library / "Movies\n2026-12-29 ERROR \x1b[2J"
        bad.mkdir()
        with (
            _scandir_refusing(bad),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            _, movies, errors = scan_movies(library, Conf(), workers=1)
        self.assertEqual(movies, [])
        self.assertEqual(len(errors), 1)
        for message in (*errors, logged.call_args.args[0]):
            self.assertNotIn("\n", message)
            self.assertNotIn("\x1b", message)
            self.assertIn("\\x0a", message)
            self.assertIn("\\x1b", message)

    def test_a_scan_job_returns_the_folder_error(self) -> None:
        connection = db.connect(self.root / "metadata.db")
        self.addCleanup(connection.close)
        with (
            _scandir_refusing(self.blocked),
            mock.patch.object(scan_mod, "log_error"),
        ):
            result = jobs.execute_scan(
                jobs.Job(kind=jobs.JobKind.SCAN, payload={"paths": [str(self.root)]}),
                connection,
                threading.Event(),
            )
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn(str(self.blocked), result["errors"][0])

    def test_a_plan_job_reports_the_folder(self) -> None:
        connection = db.connect(self.root / "metadata.db")
        self.addCleanup(connection.close)
        with (
            _scandir_refusing(self.blocked),
            mock.patch.object(scan_mod, "log_error") as logged,
            mock.patch("shrinkray.config.load_config", return_value=Conf()),
            mock.patch("shrinkray.server.jobs.apply_config"),
        ):
            jobs.execute_plan(
                jobs.Job(
                    kind=jobs.JobKind.PLAN,
                    payload={"paths": [str(self.root)], "quality": True},
                ),
                connection,
                threading.Event(),
            )
        self.assertIn(str(self.blocked), logged.call_args.args[0])

    def test_an_encode_job_reports_the_folder(self) -> None:
        connection = db.connect(self.root / "metadata.db")
        self.addCleanup(connection.close)
        with (
            _scandir_refusing(self.blocked),
            mock.patch.object(scan_mod, "log_error") as logged,
            mock.patch("shrinkray.config.load_config", return_value=Conf()),
            mock.patch("shrinkray.server.jobs.apply_config"),
        ):
            jobs.execute_encode(
                jobs.Job(
                    kind=jobs.JobKind.ENCODE,
                    payload={"paths": [str(self.root)], "quality": True},
                ),
                connection,
                threading.Event(),
            )
        self.assertIn(str(self.blocked), logged.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
