"""A library folder that cannot be read is reported, never skipped silently (issue #935).

`Path.glob`/`Path.rglob` swallowed the `PermissionError`, so a film folder the
process may not list disappeared from every walk: the watcher, the one-shot
listing, `plan`, `encode` and a scan job. The walks now record the folders they
could not list; the watcher publishes them in `status.unreadable_folders` (also
after the first scan) and every listing run reports them.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient
from typer.testing import CliRunner

import shrinkray.server.app as app_module
from shrinkray import db
from shrinkray.__main__ import app
from shrinkray.config import Conf
from shrinkray.engine import scan as scan_mod
from shrinkray.engine import watch as watch_mod
from shrinkray.engine.scan import find_movies, scan_movies
from shrinkray.server import jobs
from shrinkray.server.app import AppState, allow_roots
from shrinkray.server.app import app as fast_app


def _scandir_refusing(blocked: Path | None) -> Any:
    """Mocks `os.scandir` to refuse one folder while it is the blocked one."""
    real = os.scandir

    def scandir(path: Any = ".") -> Any:
        if blocked is not None and not isinstance(path, int) and Path(path) == blocked:
            raise PermissionError(13, "Permission denied", str(path))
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
        ):
            self.watch_once()
        self.assertEqual(logged.call_args.args[0].count(str(blocked)), 1)
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [str(blocked)])
            self.assertFalse(status["first_scan_done"])

    def test_a_readable_library_sends_an_empty_list(self) -> None:
        self.watch_once()
        for status in self.statuses():
            self.assertEqual(status["unreadable_folders"], [])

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

    def test_the_cli_plan_reports_the_folder(self) -> None:
        with (
            _scandir_refusing(self.blocked),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            result = CliRunner().invoke(app, ["plan", str(self.root), "--no-table"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(str(self.blocked), logged.call_args.args[0])

    def test_the_cli_encode_reports_the_folder(self) -> None:
        with (
            _scandir_refusing(self.blocked),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
            mock.patch.object(scan_mod, "log_error") as logged,
        ):
            result = CliRunner().invoke(app, ["encode", str(self.root)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(str(self.blocked), logged.call_args.args[0])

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
