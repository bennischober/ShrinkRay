"""The status payload's watcher and worker fields (issues #648 and #649).

`watcher` says whether the resident watcher's thread is alive; `watcher_error`
says why it is not — the refusal reason watch() records (a held lock) or the
crash the server's run_watch wrapper records. `worker`/`worker_error` are the
job worker's analogue (alive; why it gave up). The dashboard reads the
/snapshot dict's copies (the WATCHER/WORKER chips and their strips); this
module pins the routes and the wiring so no field can silently disappear.
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import db, replace
from shrinkray.engine import lock as lock_mod
from shrinkray.engine import watch as watch_mod
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import healthcheck


class TestTheStatusCarriesTheWatcherError(unittest.TestCase):
    """The watcher fields on /api/status and /api/snapshot (issue #648)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.tmp.cleanup()

    def test_metrics_checks_the_originals_without_holding_the_lock(self) -> None:
        """Issue #790: one stat per retained original can hang on a slow
        share. /api/status needs the same lock and is the container's
        healthcheck, so it must answer meanwhile."""
        answered: list[int] = []
        during_the_check: list[int] = []

        def slow_check(rows):
            other = threading.Thread(
                target=lambda: answered.append(TestClient(fast_app).get("/api/status").status_code),
                daemon=True,
            )
            other.start()
            other.join(timeout=5)
            # read here: once the scrape ends, a waiting request gets its answer
            during_the_check.extend(answered)
            return []

        with mock.patch.object(app_module, "retained_states", side_effect=slow_check):
            self.assertEqual(TestClient(fast_app).get("/metrics").status_code, 200)
        self.assertEqual(during_the_check, [200], "/api/status waited for the scrape")

    def test_metrics_serves_the_retained_gauges(self) -> None:
        """Issue #790: the route hands the checked ledger to the renderer,
        which leaves the gauges out without it."""
        kept = Path(self.tmp.name) / "film.mkv.shrinkray-original"
        kept.write_bytes(b"K" * 9)
        app_module.state.with_lock(
            lambda c: db.add_retained(
                c,
                Path(self.tmp.name) / "film.mkv",
                kept,
                encode_id=None,
                size_before=12,
                size_after=3,
            )
        )
        lines = TestClient(fast_app).get("/metrics").text.splitlines()
        self.assertIn("shrinkray_retained_originals 1", lines)
        self.assertIn("shrinkray_retained_bytes 9", lines)

    def test_a_stopped_watcher_names_the_reason(self) -> None:
        client = TestClient(fast_app)
        with mock.patch.object(
            watch_mod,
            "WATCHER_ERROR",
            "another watcher holds the single-instance lock",
        ):
            body = client.get("/api/status").json()
        self.assertEqual(body["watcher"], "stopped")
        self.assertEqual(
            body["watcher_error"],
            "another watcher holds the single-instance lock",
        )

    def test_a_running_watcher_reports_no_reason(self) -> None:
        client = TestClient(fast_app)
        # a live THREAD would make shutdown's join (timeout=10) wait out a
        # dummy target's lifetime - a fixed wait a unit test must not pay;
        # the route reads watch_thread.is_alive(), which a mock states
        app_module.state.watch_thread = mock.Mock(is_alive=lambda: True)
        body = client.get("/api/status").json()
        self.assertEqual(body["watcher"], "running")
        self.assertIsNone(body["watcher_error"])

    def test_the_snapshot_status_carries_the_reason_too(self) -> None:
        """The dashboard reads /api/snapshot's status dict (App.svelte's
        strip and WATCHER chip), not /api/status - the field must survive
        there as well (issue #648 round 2)."""
        client = TestClient(fast_app)
        with mock.patch.object(
            watch_mod,
            "WATCHER_ERROR",
            "another watcher holds the single-instance lock",
        ):
            body = client.get("/api/snapshot").json()
        self.assertEqual(
            body["status"]["watcher_error"],
            "another watcher holds the single-instance lock",
        )


class TestTheJobRequestTargetPrecision(unittest.TestCase):
    """Issue #596: the server's request model enforces the same one-decimal
    rule the config loader does (the model is unwired today; the validator
    keeps it consistent with the other entry points)."""

    def test_a_finer_target_is_refused(self) -> None:
        import pydantic

        from shrinkray.server.app import JobKind, JobRequest

        with self.assertRaises(pydantic.ValidationError) as ctx:
            JobRequest(kind=JobKind.PLAN, target_vmaf=95.55)
        self.assertIn("more than one decimal place", str(ctx.exception))

    def test_a_one_decimal_target_is_accepted(self) -> None:
        from shrinkray.server.app import JobKind, JobRequest

        request = JobRequest(kind=JobKind.PLAN, target_vmaf=95.5)
        self.assertEqual(request.target_vmaf, 95.5)

    def test_a_target_below_80_is_refused_with_the_rule(self) -> None:
        """Issue #785: the request model enforces the same floor as the loader."""
        import pydantic

        from shrinkray.server.app import JobKind, JobRequest

        with self.assertRaises(pydantic.ValidationError) as ctx:
            JobRequest(kind=JobKind.PLAN, target_vmaf=40)
        self.assertIn("below the minimum 80", str(ctx.exception))

    def test_a_target_in_the_warning_band_is_accepted(self) -> None:
        from shrinkray.server.app import JobKind, JobRequest

        request = JobRequest(kind=JobKind.PLAN, target_vmaf=85)
        self.assertEqual(request.target_vmaf, 85)


class TestTheAppWiring(unittest.TestCase):
    """The queue/lock wiring the resident app builds (issue #649's root
    cause): the queue's connection use must hold the SAME lock the routes
    hold - a private lock keeps every other test green while the startup
    collision returns."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.tmp.cleanup()

    def test_the_app_queue_holds_the_app_lock(self) -> None:
        self.assertIs(
            app_module.state.queue._connection_lock,
            app_module.state.db_lock,
        )


class TestTheStatusCarriesTheWorkerFields(unittest.TestCase):
    """The worker analogue (issue #649): /api/status's `worker` says whether
    the worker thread is alive; `worker_error` says why it gave up."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.tmp.cleanup()

    def test_a_dead_worker_names_the_reason(self) -> None:
        """Issue #649's AC: /api/status exposes the worker's liveness and,
        when it gave up, the reason - dropping either field fails this."""
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: False),
            fatal_error="the worker gave up after 5 consecutive failed iterations",
        )
        body = client.get("/api/status").json()
        self.assertEqual(body["worker"], "stopped")
        self.assertEqual(
            body["worker_error"], "the worker gave up after 5 consecutive failed iterations"
        )

    def test_a_running_worker_reports_no_reason(self) -> None:
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: True), fatal_error=None
        )
        body = client.get("/api/status").json()
        self.assertEqual(body["worker"], "running")
        self.assertIsNone(body["worker_error"])

    def test_a_giving_up_worker_is_reported_stopped_with_the_reason(self) -> None:
        """Issue #660 round 13, finding 3: the running-with-error guard - an
        alive thread with a non-null fatal_error must report "stopped" with
        the reason (the give-up window), never running-with-error."""
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: True),
            fatal_error="the worker gave up after 5 consecutive failed iterations",
        )
        body = client.get("/api/status").json()
        self.assertEqual(body["worker"], "stopped")
        self.assertEqual(
            body["worker_error"],
            "the worker gave up after 5 consecutive failed iterations",
        )

    def test_the_boot_window_is_reported_as_starting(self) -> None:
        """Issue #773 after #774: while the boot's recovery walk holds the
        worker and the watcher back, both read stopped with no reason - and
        "starting" tells that wait from a dead thread, in /api/status and in
        the snapshot; it reads false otherwise."""
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(_thread=None, fatal_error=None)
        self.assertIs(client.get("/api/status").json()["starting"], False)
        self.assertIs(client.get("/api/snapshot").json()["status"]["starting"], False)
        app_module.state.starting.set()
        try:
            status = client.get("/api/status").json()
            snapshot = client.get("/api/snapshot").json()["status"]
        finally:
            app_module.state.starting.clear()
        for body in (status, snapshot):
            self.assertEqual((body["worker"], body["watcher"]), ("stopped", "stopped"))
            self.assertIs(body["starting"], True)

    def test_the_watched_folders_are_reported(self) -> None:
        """Issue #799: a run that failed over a folder that is not watched any
        more needs nobody, and only the server knows the folders. A name that is
        not valid UTF-8 is escaped, as in a job's payload."""
        client = TestClient(fast_app)
        roots = [Path("/films"), Path("/caf\udce9")]
        with mock.patch.object(app_module, "_allowed_roots", roots):
            for body in (
                client.get("/api/status").json(),
                client.get("/api/snapshot").json()["status"],
            ):
                self.assertEqual(body["roots"], [str(roots[0]), str(Path("/caf\\udce9"))])

    def test_the_boot_window_is_read_before_the_threads(self) -> None:
        """Round 5, finding 2: the window closes right after both first
        starts. A request straddling that moment must not read the threads
        before the starts and the window after the clear - a stopped pair with
        starting false, which the healthcheck fails. Here the starts complete
        (and the window closes) during the worker read; every surface still
        reports the window it saw first."""
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(_thread=None, fatal_error=None)

        def the_starts_land_now(s: Any) -> tuple[bool, None]:
            s.starting.clear()
            return False, None

        for route in ("/api/status", "/api/snapshot", "/metrics"):
            with self.subTest(route=route):
                app_module.state.starting.set()
                try:
                    with mock.patch.object(
                        app_module, "_worker_state", side_effect=the_starts_land_now
                    ):
                        response = client.get(route)
                finally:
                    app_module.state.starting.clear()
                if route == "/metrics":
                    self.assertIn("shrinkray_starting 1", response.text)
                else:
                    body = response.json()
                    body = body["status"] if route == "/api/snapshot" else body
                    self.assertIs(body["starting"], True)

    def test_the_snapshots_giving_up_worker_is_stopped_with_the_reason(self) -> None:
        """The snapshot builder's running-with-error guard (issue #660 round
        14, finding 1): an alive thread with a non-null fatal_error must
        report "stopped" with the reason there too."""
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: True),
            fatal_error="the worker gave up after 5 consecutive failed iterations",
        )
        body = client.get("/api/snapshot").json()
        self.assertEqual(body["status"]["worker"], "stopped")
        self.assertEqual(
            body["status"]["worker_error"],
            "the worker gave up after 5 consecutive failed iterations",
        )

    def test_the_snapshot_status_carries_the_worker_fields_too(self) -> None:
        """The dashboard reads /api/snapshot's status dict (the WORKER chip
        and its strip) - deleting the snapshot's worker fields fails this
        while /api/status stays green (issue #660 round 2, finding 3)."""
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: False),
            fatal_error="the worker gave up after 5 consecutive failed iterations",
        )
        body = client.get("/api/snapshot").json()
        self.assertEqual(body["status"]["worker"], "stopped")
        self.assertEqual(
            body["status"]["worker_error"],
            "the worker gave up after 5 consecutive failed iterations",
        )


class TestTheStatusAcrossTheBootWalk(unittest.TestCase):
    """Issue #840: a boot that walks a large library keeps the worker and the
    watcher back for minutes, and the status must tell that from two dead
    threads - during the walk and after it."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for patch in (
            mock.patch.object(app_module, "state", None),
            mock.patch.object(app_module, "_allowed_roots", []),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_both_routes_say_starting_until_the_worker_and_watcher_run(self) -> None:
        walking = threading.Event()
        release = threading.Event()
        seen: list[tuple[str, str, str | None, str | None, bool]] = []

        def walk(_roots: list[Path]) -> list[Path]:
            walking.set()
            release.wait(10.0)
            return []

        def start_watch(state: AppState, *_args: Any) -> None:
            state.watch_thread = mock.Mock(is_alive=lambda: True)

        def read_status() -> None:
            client = TestClient(fast_app)
            for body in (
                client.get("/api/status").json(),
                client.get("/api/snapshot").json()["status"],
            ):
                seen.append(
                    (
                        body["worker"],
                        body["watcher"],
                        body["worker_error"],
                        body["watcher_error"],
                        body["starting"],
                    )
                )

        def serve(*_args: Any) -> None:
            try:
                self.assertTrue(walking.wait(10.0))
                read_status()
            finally:
                release.set()
            state = app_module.state
            assert state is not None
            deadline = time.monotonic() + 10.0
            while state.starting.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            read_status()

        with (
            mock.patch.object(app_module, "_recover_swaps_under", side_effect=walk),
            mock.patch.object(app_module, "auto_backlog"),
            mock.patch.object(app_module, "start_watch", side_effect=start_watch),
            mock.patch.object(app_module, "_supervise_threads"),
            mock.patch.object(app_module, "_serve_forever", side_effect=serve),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(self.root / "test.db", allowed_roots=[self.root])

        booting = ("stopped", "stopped", None, None, True)
        running = ("running", "running", None, None, False)
        self.assertEqual(seen, [booting, booting, running, running])


class TestTheWatchLoopCrashIsRecorded(unittest.TestCase):
    """A watch-loop crash reaches /api/status (issue #648 round 2): the
    server's run_watch wrapper records the reason, so deleting that line
    fails this test."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.tmp.cleanup()

    def test_a_crashing_watch_loop_names_the_reason(self) -> None:
        import threading

        watch_stop = threading.Event()
        app_module.state.watch_stop = watch_stop
        with mock.patch.object(watch_mod, "watch", side_effect=OSError("the inbox vanished")):
            app_module.start_watch(app_module.state, [Path(self.tmp.name)], None)
        # the module state is reset even when an assertion above fails, so
        # the failure cannot poison the next test
        self.addCleanup(setattr, watch_mod, "WATCHER_ERROR", None)
        thread = app_module.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(watch_mod.WATCHER_ERROR)
        self.assertIn("the inbox vanished", watch_mod.WATCHER_ERROR or "")


def _recover(
    stop: Any,
    after_walk: Any,
    *,
    start_worker: Any = None,
    start_watcher: Any = None,
) -> None:
    """Runs the boot recovery with the worker and watcher starts stubbed
    unless a test passes its own (issue #774 round 11 added them)."""
    app_module._recover_interrupted_swaps(
        stop,
        after_walk,
        start_worker=start_worker or mock.Mock(),
        start_watcher=start_watcher or mock.Mock(),
    )


def _running() -> mock.Mock:
    """A stop event that is not set (no shutdown); its wait is scripted."""
    stop = mock.Mock(spec=threading.Event)
    stop.is_set.return_value = False
    return stop


class TestBootRecoveryWalksTheTree(unittest.TestCase):
    """Issue #774's acceptance test: the boot pass recovers an interrupted
    swap two folders deep, not only files directly in the root."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        # resolved: allow_roots and the walk report canonical paths (a
        # symlinked TMPDIR - macOS - would not match the unresolved root)
        self.root = Path(self.tmp.name).resolve()
        self.previous_roots = app_module.allowed_roots()
        app_module.allow_roots([self.root])
        # no app: another test can have left one with a closed database
        app = mock.patch.object(app_module, "state", None)
        app.start()
        self.addCleanup(app.stop)

    def tearDown(self) -> None:
        app_module.allow_roots(self.previous_roots)
        self.tmp.cleanup()

    def _interrupt(self, folder: Path) -> Path:
        folder.mkdir(parents=True)
        source = folder / "movie.mkv"
        replace.retained_path_for(source).write_bytes(b"ORIGINAL")
        replace.staging_path_for(source).write_bytes(b"NEW")
        return source

    def test_an_interrupted_swap_two_folders_deep_is_restored(self) -> None:
        source = self._interrupt(self.root / "Movies" / "Title (2020)")
        stop = _running()
        _recover(stop, mock.Mock())
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())
        stop.wait.assert_not_called()  # nothing held: no retry is armed

    def test_a_linked_target_outside_the_allowed_roots_is_named_not_restored(self) -> None:
        """Issue #896: the boot walk stays inside the allowed roots - a file
        link to an interrupted swap outside them is reported with the command
        that restores it, and nothing outside is locked or renamed."""
        from shrinkray.service import retained_recover_command

        library = self.root / "library"
        library.mkdir()
        store = self.root / "store"
        source = self._interrupt(store)
        try:
            (library / "shown.mkv").symlink_to(source)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        app_module.allow_roots([library])
        stop = _running()
        with mock.patch.object(app_module, "log_warning") as log_warning:
            _recover(stop, mock.Mock())
        self.assertFalse(source.exists())
        self.assertTrue(replace.staging_path_for(source).exists())
        self.assertEqual(list(store.glob(".shrinkray_encode.lock")), [])
        warnings = " ".join(call.args[0] for call in log_warning.call_args_list)
        self.assertIn(f"'{source.resolve()}'", warnings)
        self.assertIn("outside the allowed roots", warnings)
        self.assertIn(retained_recover_command(store), warnings)
        stop.wait.assert_not_called()

    def test_a_linked_target_inside_a_skipped_dot_folder_is_recovered(self) -> None:
        """Issue #896: a target folder inside an allowed root is recovered
        even when the walk skips it (a dot-directory), for the linked source
        only."""
        library = self.root / "library"
        library.mkdir()
        store = library / ".hidden" / "store"
        source = self._interrupt(store)
        other = store / "other.mkv"
        replace.retained_path_for(other).write_bytes(b"ORIGINAL")
        replace.staging_path_for(other).write_bytes(b"NEW")
        try:
            (library / "shown.mkv").symlink_to(source)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        app_module.allow_roots([library])
        stop = _running()
        with mock.patch.object(app_module, "log") as log:
            _recover(stop, mock.Mock())
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())
        self.assertTrue(replace.swap_interrupted(other))
        lines = [call.args[0] for call in log.call_args_list]
        self.assertIn(f"swap recovery: '{source.resolve()}' restored the original", lines)
        stop.wait.assert_not_called()

    def test_a_held_linked_target_retries_only_the_linked_source(self) -> None:
        """Issue #896: a linked-only target folder held at the walk is retried
        for the linked source only, not for an unrelated swap beside it."""
        library = self.root / "library"
        library.mkdir()
        store = library / ".hidden" / "store"
        source = self._interrupt(store)
        other = store / "other.mkv"
        replace.retained_path_for(other).write_bytes(b"ORIGINAL")
        replace.staging_path_for(other).write_bytes(b"NEW")
        try:
            (library / "shown.mkv").symlink_to(source)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        dead = store / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")

        def window_passes(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        app_module.allow_roots([library])
        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "log"):
            _recover(stop, mock.Mock())
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())
        self.assertTrue(replace.swap_interrupted(other))
        stop.wait.assert_called_once()

    def test_a_still_held_linked_target_keeps_its_restriction_across_retries(self) -> None:
        """Issue #896: a linked-only target folder still held at the retry
        keeps its staged-name restriction, so a later retry cannot recover an
        unrelated swap beside the linked source."""
        library = self.root / "library"
        library.mkdir()
        store = library / ".hidden" / "store"
        source = self._interrupt(store)
        other = store / "other.mkv"
        replace.retained_path_for(other).write_bytes(b"ORIGINAL")
        replace.staging_path_for(other).write_bytes(b"NEW")
        try:
            (library / "shown.mkv").symlink_to(source)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        held = lock_mod.acquire_encode_slot(store, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        app_module.allow_roots([library])
        with mock.patch.object(app_module, "log"):
            first = app_module._recover_swaps_under([library])
        self.assertEqual(
            first,
            [app_module._HeldFolder(store, (replace.staging_path_for(source).name,))],
        )
        with mock.patch.object(app_module, "log"):
            still = app_module._retry_held_folders(first)
        self.assertEqual(still, first)
        lock_mod.release_encode_slot(held)
        with mock.patch.object(app_module, "log"):
            after = app_module._retry_held_folders(still)
        self.assertEqual(after, [])
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())
        self.assertTrue(replace.swap_interrupted(other))

    def test_an_uninspectable_link_is_logged_as_an_error_at_boot(self) -> None:
        """Issue #896: a link whose target cannot be inspected is reported at
        boot, not silently skipped."""
        library = self.root / "library"
        library.mkdir()
        loop = library / "loop.mkv"
        try:
            loop.symlink_to(loop)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        app_module.allow_roots([library])
        stop = _running()
        with mock.patch.object(app_module, "log_error") as log_error:
            _recover(stop, mock.Mock())
        errors = " ".join(call.args[0] for call in log_error.call_args_list)
        self.assertIn(str(loop), errors)
        self.assertIn("was not checked for an interrupted swap", errors)

    def test_boot_runs_the_recovery_off_the_boot_path(self) -> None:
        """Round 4, finding 2: the walk can take minutes on a large library,
        so run_app hands it to a thread and goes on to bind the server."""
        with (
            mock.patch.object(app_module, "allow_roots"),
            mock.patch.object(app_module, "_allowed_roots", [Path(self.tmp.name)]),
            mock.patch.object(app_module, "AppState") as app_state,
            mock.patch.object(app_module, "auto_backlog") as backlog,
            mock.patch.object(app_module, "start_watch") as start_watch,
            mock.patch.object(app_module, "_serve_forever"),
            mock.patch.object(app_module.threading, "Thread") as thread,
            mock.patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(Path(self.tmp.name) / "test.db", allowed_roots=[Path(self.tmp.name)])

            def supervisors() -> list[Any]:
                return [
                    call
                    for call in thread.call_args_list
                    if call.kwargs.get("target") is app_module._supervise_threads
                ]

            # issue #773 after #774: the supervisor is not started at boot, where
            # it would take the not-yet-started worker for a dead one and start
            # it beside the walk
            self.assertEqual(supervisors(), [])
            recovery = [
                call
                for call in thread.call_args_list
                if call.kwargs.get("target") is app_module._recover_interrupted_swaps
            ]
            self.assertEqual(len(recovery), 1)
            stop, after_walk = recovery[0].kwargs["args"]
            starts = recovery[0].kwargs["kwargs"]
            self.assertIs(stop, app_state.return_value.app_shutdown)
            self.assertTrue(recovery[0].kwargs["daemon"])
            # round 11: run_app starts neither the worker nor the watcher; the
            # recovery thread does, after the walk, through the shutdown barrier
            app_state.return_value.worker.start.assert_not_called()
            start_watch.assert_not_called()
            # the boot window is open from before the thread starts until the
            # watcher's step has run (issue #773)
            starting = app_state.return_value.starting
            starting.set.assert_called_once()
            starting.clear.assert_not_called()
            starts["start_worker"]()
            starting.clear.assert_not_called()
            barrier = app_state.return_value.start_unless_shutting_down
            self.assertIs(barrier.call_args.args[0], app_state.return_value.worker.start)
            before_watcher = len(barrier.call_args_list)
            starts["start_watcher"]()
            starting.clear.assert_called_once()
            watcher_step, supervisor_step = (
                call.args[0] for call in barrier.call_args_list[before_watcher:]
            )
            watcher_step()
            start_watch.assert_called_once()
            # the supervisor comes last, through the same barrier
            self.assertEqual(supervisors(), [])
            supervisor_step()
            self.assertEqual(len(supervisors()), 1)
            # round 6 follow-up: run_app itself never starts the backlog; the
            # recovery thread does, through after_walk, with the same arguments
            backlog.assert_not_called()
            after_walk()
        backlog.assert_called_once()
        self.assertIs(backlog.call_args.args[0], app_state.return_value)
        self.assertIn("enabled", backlog.call_args.kwargs)

    def _boot_resuming_a_backlog_encode(
        self,
        *,
        auto_backlog: bool = True,
        resumed_paths: list[Path] | None = None,
        retry_wait: Any = None,
    ) -> tuple[int, list[Any]]:
        """Boots the real run_app over an interrupted folder-wide backlog
        ENCODE row and returns that row's id and the queued jobs after boot.

        The real AppState, queue, resume, walk and backlog decide the order;
        the recovery thread runs its target the moment it is started, which is
        the earliest the real thread could run. The worker, the watcher, the
        server and the memory monitor are not started. `retry_wait` stands in
        for the wait before the held-folder retry (it gets the seconds and
        returns whether the shutdown came)."""
        from shrinkray import db
        from shrinkray.config import Conf
        from shrinkray.server import jobs as jobs_mod

        db_file = Path(self.tmp.name) / "boot.db"
        roots = [self.root]
        targets = resumed_paths if resumed_paths is not None else roots
        payload = {"paths": [str(target) for target in targets], "quality": True}
        seeded = AppState(db_file)
        interrupted = seeded.queue.enqueue(
            jobs_mod.Job(kind=jobs_mod.JobKind.ENCODE, payload=payload)
        )
        seeded.connection.execute(
            "UPDATE jobs SET state = 'interrupted' WHERE id = ?", (interrupted.id,)
        )
        seeded.connection.commit()
        seeded.shutdown()

        class StartedAtOnce:
            """The recovery thread runs on start(); any other is not started
            (the memory monitor loops forever)."""

            def __init__(self, *, target, args=(), kwargs=None, name=None, daemon=None) -> None:
                self.target, self.args, self.kwargs, self.name = target, args, kwargs, name

            def start(self) -> None:
                if self.name == "swap-recovery":
                    stop, *rest = self.args
                    if retry_wait is not None:
                        stop = mock.Mock(wraps=stop)
                        stop.wait.side_effect = retry_wait
                    self.target(stop, *rest, **(self.kwargs or {}))

        conf = Conf()
        conf.auto_backlog = auto_backlog
        with (
            mock.patch.object(app_module, "load_config", return_value=conf),
            mock.patch.object(app_module, "apply_config"),
            mock.patch.object(app_module, "start_watch"),
            mock.patch.object(app_module, "_serve_forever"),
            mock.patch.object(app_module.JobWorker, "start"),
            mock.patch.object(app_module.threading, "Thread", StartedAtOnce),
            mock.patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(db_file, allowed_roots=roots)
        # run_app shuts its state down when the server returns: read the rows
        reopened = db.connect(db_file)
        self.addCleanup(reopened.close)
        return interrupted.id, jobs_mod.JobQueue(reopened).queued_jobs()

    def test_the_retry_adds_no_encode_job_of_its_own(self) -> None:
        """Round 23: the boot recovery creates no encode job on any path. A
        quick restart leaves a dead run's live lock on the folder; the retry
        restores the file once the lock went stale. The resumed single-file
        job and the backlog's folder-wide encode are the only encode rows -
        a job of the recovery's own duplicated the backlog's whenever that
        encode listed the folder after the retry."""
        from shrinkray.server import jobs as jobs_mod

        source = self._interrupt(self.root / "Title")
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh

        def the_dead_lock_goes_stale(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        interrupted, queued = self._boot_resuming_a_backlog_encode(
            resumed_paths=[source], retry_wait=the_dead_lock_goes_stale
        )
        self.assertEqual(source.read_bytes(), b"ORIGINAL")  # the retry restored it
        encodes = [(job.id, job.payload) for job in queued if job.kind is jobs_mod.JobKind.ENCODE]
        self.assertEqual(len(encodes), 2, encodes)
        self.assertEqual(encodes[0], (interrupted, {"paths": [str(source)], "quality": True}))
        self.assertEqual(encodes[1][1], {"paths": [str(self.root)], "quality": True})

    def test_the_boot_backlog_never_stacks_beside_an_interrupted_one(self) -> None:
        """Round 8, finding 1: the backlog's dedupe (#626) sees only queued and
        running rows, so it must run after the boot resume (#622) has
        re-queued an interrupted backlog row - or the restart stacks a second
        folder-wide encode."""
        from shrinkray.server import jobs as jobs_mod

        interrupted, queued = self._boot_resuming_a_backlog_encode()
        folder_wide = {"paths": [str(self.root)], "quality": True}
        encodes = [
            job
            for job in queued
            if job.kind is jobs_mod.JobKind.ENCODE and job.payload == folder_wide
        ]
        self.assertEqual([job.id for job in encodes], [interrupted])

    def test_a_source_the_first_walk_restores_gets_no_second_job(self) -> None:
        """Round 18: the worker starts only after the walk (round 11), so the
        resumed folder-wide encode lists the folder with the file already
        back. A single-file job beside it was a second job for the same
        file - one that re-encoded it after the first was cancelled."""
        from shrinkray.server import jobs as jobs_mod

        source = self._interrupt(self.root / "Title")
        (self.root / "Title" / "kept.mkv").write_bytes(b"PRESENT")
        interrupted, queued = self._boot_resuming_a_backlog_encode()
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        encodes = [job.id for job in queued if job.kind is jobs_mod.JobKind.ENCODE]
        self.assertEqual(encodes, [interrupted])

    def test_with_the_backlog_off_a_resumed_job_naming_the_file_is_its_only_job(self) -> None:
        """Round 18: an encode job resumed at this start names the file, and
        it runs after the walk has put the file back - so it is the one job
        for that file, never joined by a second."""
        source = self._interrupt(self.root / "Title")
        interrupted, queued = self._boot_resuming_a_backlog_encode(
            auto_backlog=False, resumed_paths=[source]
        )
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual(
            [(job.id, job.payload) for job in queued],
            [(interrupted, {"paths": [str(source)], "quality": True})],
        )

    def test_with_the_backlog_off_a_resumed_job_naming_the_folder_is_its_only_job(self) -> None:
        """Round 13, finding 2, and round 18: a resumed encode job naming the
        source's folder lists it once the walk has restored it - no second
        job is queued beside it."""
        source = self._interrupt(self.root / "Title")
        interrupted, queued = self._boot_resuming_a_backlog_encode(
            auto_backlog=False, resumed_paths=[source.parent]
        )
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual(
            [(job.id, job.payload) for job in queued],
            [(interrupted, {"paths": [str(source.parent)], "quality": True})],
        )

    def test_with_the_backlog_off_a_source_nobody_named_gets_no_job(self) -> None:
        """A source a crashed one-shot encode left (no resumed job names it)
        is restored but not queued with app.auto_backlog off: a started app
        must not begin encoding a library nobody handed it."""
        source = self._interrupt(self.root / "Title")
        other = self.root / "Elsewhere"
        other.mkdir()
        interrupted, queued = self._boot_resuming_a_backlog_encode(
            auto_backlog=False, resumed_paths=[other]
        )
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual([job.id for job in queued], [interrupted])

    def test_the_backlog_starts_only_after_the_walk_has_restored(self) -> None:
        """Round 6 follow-up: a folder-wide backlog job would not list a file
        the walk has not restored yet, and the watcher never re-submits it -
        so the backlog is enqueued only once the walk has returned."""
        source = self._interrupt(self.root / "Title")
        seen: list[bool] = []
        with mock.patch.object(
            app_module, "_recover_swaps_under", wraps=app_module._recover_swaps_under
        ) as walk:

            def backlog() -> None:
                seen.append(source.exists())
                self.assertEqual(walk.call_count, 1)  # the walk has returned

            _recover(threading.Event(), backlog)
        self.assertEqual(seen, [True])

    def test_a_shutdown_during_the_walk_enqueues_no_backlog(self) -> None:
        stop = threading.Event()
        backlog = mock.Mock()

        def walk(directories: list[Path]) -> list[Path]:
            stop.set()  # the shutdown arrives while the walk runs
            return []

        start_worker, start_watcher = mock.Mock(), mock.Mock()
        with mock.patch.object(app_module, "_recover_swaps_under", side_effect=walk):
            _recover(
                stop,
                backlog,
                start_worker=start_worker,
                start_watcher=start_watcher,
            )
        backlog.assert_not_called()
        # round 11: the worker and the watcher wait for the walk, so a
        # shutdown during it means they never start
        start_worker.assert_not_called()
        start_watcher.assert_not_called()

    def test_a_walk_that_raises_still_enqueues_the_backlog(self) -> None:
        """A recovery defect must not silently disable the boot backlog: it
        is logged as an error and the backlog still starts."""
        backlog = mock.Mock()
        stop = _running()
        with (
            mock.patch.object(app_module, "_recover_swaps_under", side_effect=ValueError("boom")),
            mock.patch.object(app_module, "log_error") as log_error,
        ):
            _recover(stop, backlog)
        backlog.assert_called_once_with()
        self.assertIn("boom", log_error.call_args.args[0])
        stop.wait.assert_not_called()

    def test_every_outcome_is_logged_by_its_full_path(self) -> None:
        """Round 3, finding 1: restores AND discards are logged with the
        full path - a name alone cannot be found in a library."""
        restored = self._interrupt(self.root / "A" / "Title")
        kept = self.root / "B" / "movie.mkv"
        kept.parent.mkdir()
        kept.write_bytes(b"ORIGINAL")
        replace.staging_path_for(kept).write_bytes(b"PARTIAL")
        with mock.patch.object(app_module, "log") as log:
            _recover(threading.Event(), mock.Mock())
        lines = [call.args[0] for call in log.call_args_list]
        self.assertIn(f"swap recovery: '{restored}' restored the original", lines)
        self.assertIn(f"swap recovery: '{kept}' discarded an orphaned staging copy", lines)

    def test_an_unreadable_folder_is_one_warning_never_an_error(self) -> None:
        """Round 4, finding 2: a folder the walk cannot list (a system
        folder on a drive root) is a warning once per boot - not an error,
        and not again at the retry."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        blocked = self.root / "System Folder"
        blocked.mkdir()
        held_source = self._interrupt(self.root / "Title")
        dead = held_source.parent / ".shrinkray_encode.lock"
        dead.write_text("1 watch deadbeef0000", encoding="ascii")  # live: forces a retry
        stop = _running()
        stop.wait.return_value = False
        blocked.chmod(0o000)
        try:
            with (
                mock.patch.object(app_module, "log_warning") as log_warning,
                mock.patch.object(app_module, "log_error") as log_error,
            ):
                _recover(stop, mock.Mock())
        finally:
            blocked.chmod(0o755)
        stop.wait.assert_called_once()
        mentions = [c.args[0] for c in log_warning.call_args_list if str(blocked) in c.args[0]]
        self.assertEqual(len(mentions), 1, mentions)
        log_error.assert_not_called()

    def test_a_folder_whose_slot_cannot_be_taken_is_an_error_without_a_retry(self) -> None:
        """Round 5, finding 1: a read-only folder (an errors=remount-ro
        remount) has no holder to wait for. Boot names the empty source path
        and the reason as an error and arms no retry."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        source = self._interrupt(self.root / "Title")
        stop = _running()
        source.parent.chmod(0o555)
        try:
            with (
                mock.patch.object(app_module, "log_error") as log_error,
                mock.patch.object(app_module, "log_warning") as log_warning,
            ):
                _recover(stop, mock.Mock())
        finally:
            source.parent.chmod(0o755)
        self.assertFalse(source.exists())
        stop.wait.assert_not_called()
        errors = [call.args[0] for call in log_error.call_args_list]
        # round 24: with no lock file there the restore is tried without the
        # slot; the read-only folder refuses the rename, named as the step
        # to do by hand
        retained = replace.retained_path_for(source)
        self.assertTrue(
            any(
                f"'{source}'" in line and f"rename '{retained}' back to '{source}' by hand" in line
                for line in errors
            ),
            errors,
        )
        warnings = " ".join(call.args[0] for call in log_warning.call_args_list)
        self.assertNotIn("holder", warnings)

    def test_a_held_folder_is_left_alone_and_retried_after_the_stale_window(self) -> None:
        """Round 3, finding 2: a folder whose encode slot is held is not
        touched at boot. The run a crash killed mid-swap held that very
        folder, so its lock looks live for the stale window after a quick
        restart: one retry once the window has passed resolves it."""
        source = self._interrupt(self.root / "Title")
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("1 watch deadbeef0000", encoding="ascii")  # fresh mtime

        def window_passes(seconds: float) -> bool:
            # the boot left the folder alone; now the window passes and the
            # dead run's lock is stale by the lock module's own rule
            self.assertEqual(seconds, lock_mod.stale_window_seconds())
            self.assertFalse(source.exists())
            self.assertTrue(replace.staging_path_for(source).exists())
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "log_warning") as log_warning:
            _recover(stop, mock.Mock())
        warnings = " ".join(call.args[0] for call in log_warning.call_args_list)
        self.assertIn(f"left '{source.parent}' alone", warnings)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")

    def test_a_quick_restart_restores_the_source_and_logs_it_by_full_path(self) -> None:
        """Round 7, finding 1, and round 23: after a quick restart the dead
        run's lock is live, so the walk leaves the folder and the backlog's
        scan does not see the file. The retry restores it and logs it by its
        full path - and queues no job of its own: every requeue the recovery
        tried duplicated another job in some timing window."""
        source = self._interrupt(self.root / "Title")
        other = self.root / "Title" / "kept.mkv"
        other.write_bytes(b"PRESENT")
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        backlog = mock.Mock()

        def window_passes(seconds: float) -> bool:
            backlog.assert_called_once_with()  # the backlog ran before the wait
            self.assertFalse(source.exists())
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "log") as log:
            _recover(stop, backlog)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        lines = [call.args[0] for call in log.call_args_list]
        self.assertIn(f"swap recovery: '{source}' restored the original", lines)

    def test_a_failing_backlog_still_lets_the_retry_run(self) -> None:
        """Round 10, finding 1: the steps after the walk are guarded one by
        one. A backlog that cannot be enqueued (a locked database) is an
        error naming it, and the held folder is still retried and its source
        restored."""
        import sqlite3

        restored_now = self._interrupt(self.root / "Free")
        held_source = self._interrupt(self.root / "Held")
        dead = held_source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        backlog = mock.Mock(side_effect=sqlite3.OperationalError("database is locked"))

        def window_passes(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "log_error") as log_error:
            _recover(stop, backlog)
        self.assertEqual(held_source.read_bytes(), b"ORIGINAL")
        self.assertEqual(restored_now.read_bytes(), b"ORIGINAL")
        errors = " ".join(call.args[0] for call in log_error.call_args_list)
        self.assertIn("boot backlog could not be enqueued: database is locked", errors)

    def test_the_worker_and_the_watcher_start_only_after_the_walk(self) -> None:
        """Round 11: encodes and the watcher run beside the walk no more. The
        order is walk, backlog, worker, watcher - so no encode restores a
        file mid-walk unseen and no watcher submission lands ahead of the
        backlog."""
        source = self._interrupt(self.root / "Title")
        order: list[str] = []

        real_walk = app_module._recover_swaps_under

        def walk(directories: list[Path]) -> list[Path]:
            result = real_walk(directories)
            order.append("walk")  # recorded once the walk has returned
            return result

        with mock.patch.object(app_module, "_recover_swaps_under", side_effect=walk):
            _recover(
                _running(),
                lambda: order.append("backlog"),
                start_worker=lambda: order.append("worker"),
                start_watcher=lambda: order.append("watcher"),
            )
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual(order, ["walk", "backlog", "worker", "watcher"])

    def test_a_failing_worker_start_still_starts_the_watcher_and_the_retry(self) -> None:
        held_source = self._interrupt(self.root / "Held")
        dead = held_source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        start_watcher = mock.Mock()

        def window_passes(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "log_error") as log_error:
            _recover(
                stop,
                mock.Mock(),
                start_worker=mock.Mock(side_effect=RuntimeError("no thread")),
                start_watcher=start_watcher,
            )
        start_watcher.assert_called_once_with()
        self.assertEqual(held_source.read_bytes(), b"ORIGINAL")
        self.assertIn("the job worker could not be started: no thread", log_error.call_args.args[0])

    def test_a_late_start_never_follows_the_shutdown(self) -> None:
        """Round 11: the worker and the watcher start from the recovery
        thread, after boot; once the shutdown is armed a late start does not
        run, so nothing starts against a database the teardown closed."""
        state = AppState(Path(self.tmp.name) / "late.db")
        started = mock.Mock()
        self.assertTrue(state.start_unless_shutting_down(started))
        started.assert_called_once_with()
        state.request_shutdown()
        late = mock.Mock()
        self.assertFalse(state.start_unless_shutting_down(late))
        late.assert_not_called()
        state.shutdown()

    def test_the_retry_recovers_the_held_folder_itself_not_its_subtree(self) -> None:
        """Round 12, finding 1: the retry of a held folder recovers that
        folder only. Its subfolders were covered by the first walk, and the
        worker runs by the retry and may hold one - so the retry neither
        claims them nor logs their failures a second time."""
        loose = self.root / "movie.mkv"
        replace.retained_path_for(loose).write_bytes(b"ORIGINAL")
        replace.staging_path_for(loose).write_bytes(b"NEW")
        dead = self.root / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        sub = self.root / "Sub"
        sub.mkdir()
        staged_only = sub / "other.mkv"
        replace.staging_path_for(staged_only).write_bytes(b"NEW")

        def window_passes(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        with (
            mock.patch.object(lock_mod, "try_encode_slot", wraps=lock_mod.try_encode_slot) as claim,
            mock.patch.object(app_module, "log_error") as log_error,
        ):
            _recover(stop, mock.Mock())
        self.assertEqual(loose.read_bytes(), b"ORIGINAL")
        about_sub = [c for c in log_error.call_args_list if str(staged_only) in c.args[0]]
        self.assertEqual(len(about_sub), 1, log_error.call_args_list)
        self.assertEqual(replace.staging_path_for(staged_only).read_bytes(), b"NEW")
        claimed = [c.args[0] for c in claim.call_args_list]
        self.assertEqual(claimed.count(sub), 1, claimed)  # by the first walk only

    def test_a_shutdown_during_the_wait_skips_the_retry(self) -> None:
        source = self._interrupt(self.root / "Title")
        (source.parent / ".shrinkray_encode.lock").write_text("1 watch x", encoding="ascii")
        stop = _running()
        stop.wait.return_value = True
        _recover(stop, mock.Mock())
        self.assertFalse(source.exists())

    def test_a_folder_still_held_at_the_retry_is_named_with_the_command(self) -> None:
        source = self._interrupt(self.root / "Title")
        held = lock_mod.acquire_encode_slot(source.parent, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        stop = _running()
        stop.wait.return_value = False
        with mock.patch.object(app_module, "log_warning") as log_warning:
            _recover(stop, mock.Mock())
        self.assertTrue(replace.staging_path_for(source).exists())
        warnings = " ".join(call.args[0] for call in log_warning.call_args_list)
        from shrinkray.service import retained_recover_command

        self.assertIn(retained_recover_command(source.parent), warnings)


class TestTheMetricsCarryTheLiveness(unittest.TestCase):
    """Issue #773: /metrics exposes the worker's and the watcher's liveness
    and the pause, computed from the same state /api/status reports."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.tmp.cleanup()

    def test_a_dead_worker_and_a_missing_watcher_read_zero(self) -> None:
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: False), fatal_error=None
        )
        app_module.state.watch_thread = None
        body = client.get("/metrics").text
        self.assertIn("shrinkray_worker_up 0", body)
        self.assertIn("shrinkray_watcher_up 0", body)
        self.assertIn("shrinkray_paused 0", body)

    def test_live_threads_read_one(self) -> None:
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: True), fatal_error=None
        )
        app_module.state.watch_thread = mock.Mock(is_alive=lambda: True)
        body = client.get("/metrics").text
        self.assertIn("shrinkray_worker_up 1", body)
        self.assertIn("shrinkray_watcher_up 1", body)

    def test_a_giving_up_worker_reads_zero(self) -> None:
        """The give-up window (an alive thread with a fatal_error) is a dead
        worker for the gauge too, exactly as /api/status reports it."""
        client = TestClient(fast_app)
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: True),
            fatal_error="the worker gave up after 5 consecutive failed iterations",
        )
        self.assertIn("shrinkray_worker_up 0", client.get("/metrics").text)

    def test_an_operator_pause_reads_one(self) -> None:
        from shrinkray.engine.pause import set_operator_paused

        set_operator_paused(Path(self.tmp.name), True)
        client = TestClient(fast_app)
        self.assertIn("shrinkray_paused 1", client.get("/metrics").text)


class TestAStoppedThreadFailsTheHealthcheck(unittest.TestCase):
    """Issue #773's acceptance test: each thread is stopped for real, and
    both signals an unattended operator watches - the container healthcheck
    and the gauges - follow the payload."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.tmp.cleanup()

    def _cmdline(self) -> Path:
        path = Path(self.tmp.name) / "cmdline"
        path.write_bytes(b"serve\0")
        return path

    def _healthcheck(self, body: dict) -> int:
        """Runs tools/healthcheck.py's main against one /api/status payload."""
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = json.dumps(body).encode("utf-8")
        response.__enter__.return_value = response
        with mock.patch.object(healthcheck.urllib.request, "urlopen", return_value=response):
            return healthcheck.main(self._cmdline())

    def test_a_stopped_worker_fails_the_check_and_reads_zero_on_the_gauge(self) -> None:
        state = app_module.state
        state.worker.start()
        thread = state.worker._thread
        assert thread is not None
        state.worker.request_stop()
        thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive())
        client = TestClient(fast_app)
        body = client.get("/api/status").json()
        self.assertEqual(body["worker"], "stopped")
        self.assertEqual(self._healthcheck(body), 1)
        self.assertIn("shrinkray_worker_up 0", client.get("/metrics").text)

    def test_a_stopped_watcher_fails_the_check_and_reads_zero_on_the_gauge(self) -> None:
        with mock.patch.object(watch_mod, "watch", side_effect=OSError("the inbox vanished")):
            app_module.start_watch(app_module.state, [Path(self.tmp.name)], None)
        self.addCleanup(setattr, watch_mod, "WATCHER_ERROR", None)
        thread = app_module.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive())
        client = TestClient(fast_app)
        body = client.get("/api/status").json()
        self.assertEqual(body["watcher"], "stopped")
        self.assertEqual(self._healthcheck(body), 1)
        self.assertIn("shrinkray_watcher_up 0", client.get("/metrics").text)

    def test_healthy_threads_pass_the_check_and_read_one(self) -> None:
        app_module.state.worker = mock.Mock(
            _thread=mock.Mock(is_alive=lambda: True), fatal_error=None
        )
        app_module.state.watch_thread = mock.Mock(is_alive=lambda: True)
        client = TestClient(fast_app)
        body = client.get("/api/status").json()
        self.assertEqual(self._healthcheck(body), 0)
        metrics = client.get("/metrics").text
        self.assertIn("shrinkray_worker_up 1", metrics)
        self.assertIn("shrinkray_watcher_up 1", metrics)


class TestTheSupervisorRestartsDeadThreads(unittest.TestCase):
    """Issue #773's recovery: a dead thread is restarted; a thread that dies
    again waits longer each time (capped), and a healthy streak resets the
    backoff. The cycle body is driven directly, so no test pays a sleep.

    A cycle visits both components, so every test starts with a live fake
    watcher, and start_watch fails loudly unless a test patches it: a real
    watcher here would take the process-wide single-instance lock that every
    other test points at a temp file (issue #176), and its refusal would
    leave WATCHER_ERROR set for whichever test runs next (round 3, finding 1).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        app_module.state.watch_thread = mock.Mock(is_alive=lambda: True)
        for patcher in (
            mock.patch.object(watch_mod, "WATCHER_ERROR", None),
            mock.patch.object(
                app_module,
                "start_watch",
                side_effect=AssertionError("a supervisor test started a real watcher"),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        self.tmp.cleanup()

    @staticmethod
    def _memory() -> dict[str, app_module._RestartMemory]:
        return {
            "worker": app_module._RestartMemory(),
            "watcher": app_module._RestartMemory(),
        }

    @staticmethod
    def _dead_thread() -> threading.Thread:
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join()
        return thread

    def test_a_dead_worker_is_restarted_with_a_grown_backoff(self) -> None:
        state = app_module.state
        state.worker._thread = self._dead_thread()
        memory = self._memory()
        app_module._supervise_cycle(state, [Path(self.tmp.name)], None, memory, time.monotonic())
        thread = state.worker._thread
        assert thread is not None
        self.assertTrue(thread.is_alive())
        self.assertEqual(memory["worker"].backoff, app_module.SUPERVISOR_INTERVAL_SECONDS * 2)

    def test_a_too_early_restart_is_skipped(self) -> None:
        state = app_module.state
        dead = self._dead_thread()
        state.worker._thread = dead
        memory = self._memory()
        memory["worker"].backoff = 60.0
        memory["worker"].last_restart = time.monotonic() - 5.0
        app_module._supervise_cycle(state, [Path(self.tmp.name)], None, memory, time.monotonic())
        self.assertIs(state.worker._thread, dead)

    def test_a_healthy_streak_resets_the_backoff(self) -> None:
        state = app_module.state
        state.worker._thread = mock.Mock(is_alive=lambda: True)
        memory = self._memory()
        memory["worker"].backoff = 480.0
        memory["worker"].streak = app_module.SUPERVISOR_BACKOFF_RESET_CHECKS - 1
        app_module._supervise_cycle(state, [Path(self.tmp.name)], None, memory, time.monotonic())
        self.assertEqual(memory["worker"].backoff, app_module.SUPERVISOR_INTERVAL_SECONDS)

    def test_a_dead_watcher_is_restarted_through_start_watch(self) -> None:
        state = app_module.state
        state.watch_thread = self._dead_thread()
        memory = self._memory()

        def fake_start_watch(state: AppState, roots: list[Path], output_dir: Path | None) -> None:
            state.watch_thread = mock.Mock(is_alive=lambda: True)

        with (
            mock.patch.object(
                app_module, "start_watch", side_effect=fake_start_watch
            ) as start_watch,
            mock.patch.object(app_module, "log") as log_mock,
        ):
            app_module._supervise_cycle(
                state, [Path(self.tmp.name)], None, memory, time.monotonic()
            )
        start_watch.assert_called_once_with(state, [Path(self.tmp.name)], None)
        # round 9: the restart is announced, like the worker's - never left to
        # a racy is-alive check right after the start
        lines = [str(call.args[0]) for call in log_mock.call_args_list if call.args]
        self.assertTrue(
            any(line.startswith("Supervisor: restarted the dead watcher") for line in lines), lines
        )

    def test_a_failing_cycle_does_not_end_the_supervisor(self) -> None:
        """Issue #773 review, finding 4: one unexpected exception inside a
        cycle must not end the supervisor - a dead supervisor is exactly
        #773's broken state, minus the recovery. The loop keeps going and
        ends only on shutdown."""
        state = app_module.state
        calls: list[int] = []

        def flaky_cycle(state, roots, output_dir, memory, now):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("thread start failed")
            if len(calls) >= 3:
                state.app_shutdown.set()

        with (
            mock.patch.object(app_module, "_supervise_cycle", side_effect=flaky_cycle),
            mock.patch.object(app_module, "SUPERVISOR_INTERVAL_SECONDS", 0.01),
        ):
            app_module._supervise_threads(state, [], None)
        self.assertGreaterEqual(len(calls), 3, "the supervisor stopped after the failure")
