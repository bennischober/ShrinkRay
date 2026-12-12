"""The status payload's watcher and worker fields (issues #648 and #649).

`watcher` says whether the resident watcher's thread is alive; `watcher_error`
says why it is not — the refusal reason watch() records (a held lock) or the
crash the server's run_watch wrapper records. `worker`/`worker_error` are the
job worker's analogue (alive; why it gave up). The dashboard reads the
/snapshot dict's copies (the WATCHER/WORKER chips and their strips); this
module pins the routes and the wiring so no field can silently disappear.
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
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

        with mock.patch.object(
            app_module, "start_watch", side_effect=fake_start_watch
        ) as start_watch:
            app_module._supervise_cycle(
                state, [Path(self.tmp.name)], None, memory, time.monotonic()
            )
        start_watch.assert_called_once_with(state, [Path(self.tmp.name)], None)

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
