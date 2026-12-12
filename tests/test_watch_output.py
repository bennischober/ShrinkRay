"""The resident watcher's output directory knob (issue #193).

In place is the default and needs a writable library mount; a read-only
/media (test containers, special setups) crashed the watch thread on its
staging directory with no way to point the encodes elsewhere. Zef-X's
decision on the issue: compose mounts /media writable by default (done in
#198), and an env var ($SHRINKRAY_WATCH_OUTPUT) covers testing and special
usecases. The app validates the path AT BOOT — a typo must refuse to start,
not crash the watch thread hours later (the issue's silent-loss failure
mode).
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn

from shrinkray.engine import watch as watch_mod
from shrinkray.server import app as app_module
from shrinkray.server import jobs as jobs_module
from shrinkray.server.app import WATCH_OUTPUT_ENV


class FakeHookServer(uvicorn.Server):
    """Records the hook's behaviour for the exit-hook test (module-level so
    the class statement itself keeps exercising the real subclassing)."""

    last_instance = None

    def __init__(self, config):
        self.config = config
        self.run_called = False
        self.super_called = False
        FakeHookServer.last_instance = self

    def run(self, sockets=None):
        self.run_called = True

    def handle_exit(self, sig, frame):
        self.super_called = True


class TestWatchOutputEnv(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(WATCH_OUTPUT_ENV, None)

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def _boot(self, **kwargs):
        """Boots run_app with everything except the knob mocked away.

        The toolchain preflight (issue #194) must see a complete toolchain:
        these tests exercise the OUTPUT KNOB, not the preflight (CI has no
        ffprobe/HandBrake).
        """
        with (
            patch.object(app_module, "allow_roots"),
            patch.object(app_module, "AppState"),
            patch.object(app_module, "auto_backlog"),
            patch.object(app_module, "_recover_interrupted_swaps"),
            patch.object(app_module, "start_watch") as start_watch,
            # patch the seam run_app resolves, never a third-party attribute: uvicorn
            # re-exports Server from its __init__, so patch("uvicorn.Server") raises
            # AttributeError whenever that re-export has not materialized yet - an
            # import-order dependency that failed on a fresh CI session (issue #373)
            patch.object(app_module, "_serve_forever") as serve,
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(Path(self.tmp.name) / "test.db", **kwargs)
        # the seam must actually be reached: without this the tests stay green even
        # if run_app never calls the server (verified by deleting the call)
        self.assertIsNotNone(serve.call_args, "run_app must reach the ASGI server")
        return start_watch

    def test_unset_starts_the_watcher_in_place(self) -> None:
        start_watch = self._boot()
        args = start_watch.call_args[0]
        self.assertIsNone(args[2], "no env var must mean in-place (None)")

    def test_a_set_var_is_threaded_to_the_watcher(self) -> None:
        out = Path(self.tmp.name) / "out"
        out.mkdir()
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        start_watch = self._boot()
        args = start_watch.call_args[0]
        self.assertEqual(args[2], out)
        self.assertTrue(out.is_dir(), "the output dir is created at boot")

    def test_a_missing_dir_is_created_at_boot(self) -> None:
        out = Path(self.tmp.name) / "made" / "by" / "boot"
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        self._boot()
        self.assertTrue(out.is_dir())

    def test_an_unwritable_dir_refuses_to_start(self) -> None:
        # a READ-ONLY directory inside the tmp tree: os.access(W_OK) is False
        out = Path(self.tmp.name) / "ro"
        out.mkdir()
        out.chmod(0o555)
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        with self.assertRaises(SystemExit) as caught:
            self._boot()
        self.assertEqual(caught.exception.code, 1)
        out.chmod(0o755)

    def test_the_shutdown_runs_exactly_once(self) -> None:
        """Issue #386: a copy-paste had run_app's finally block shut the app
        down twice - the second call against an already-closed AppState, and
        the log reading "app stopped" twice per stop. The boot tests' mocked
        AppState records every shutdown call; one boot, one stop.
        """
        with (
            patch.object(app_module, "allow_roots"),
            patch.object(app_module, "AppState") as state_cls,
            patch.object(app_module, "auto_backlog"),
            patch.object(app_module, "_recover_interrupted_swaps"),
            patch.object(app_module, "start_watch"),
            patch.object(app_module, "_serve_forever"),
            patch.object(app_module, "log") as log_mock,
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(Path(self.tmp.name) / "test.db")
        shutdown = state_cls.return_value.shutdown
        self.assertEqual(shutdown.call_count, 1, "the shutdown must run exactly once per stop")
        # the log lies were half the issue: "app stopped" must appear once
        stopped = [c for c in log_mock.call_args_list if c.args and c.args[0] == "app stopped"]
        self.assertEqual(len(stopped), 1, "the stop must be logged exactly once")


class TestServeForever(unittest.TestCase):
    """The seam's own body, which every other test here patches away.

    Without this the seam could construct a wrong `uvicorn.Config` - or none at all -
    and the whole file would stay green (verified: an invalid Config kwarg passed all
    four output-knob tests before this class existed).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_it_builds_the_config_from_its_arguments_and_runs_the_server(self) -> None:
        # a non-wildcard host on purpose: the assertion is about the arguments being
        # threaded through, and bandit flags a hardcoded bind-all address (S104)
        # FakeServer subclasses uvicorn.Server like the seam does, so the
        # subclassing itself is exercised on every run.
        class FakeServer(uvicorn.Server):
            def __init__(self, config):
                self.config = config
                self.run_called = False

            def run(self, sockets=None):
                self.run_called = True

        with (
            patch("uvicorn.Config") as config,
            patch("uvicorn.Server", FakeServer),
        ):
            app_module._serve_forever("127.0.0.2", 9999)
        config.assert_called_once_with(
            app_module.app,
            host="127.0.0.2",
            port=9999,
            log_level="info",
            # the SSE stream's graceful-wait bound (issue #431)
            timeout_graceful_shutdown=15,
            # uvicorn's access line records the full request line, query
            # string included, and /api/events must accept the token as
            # ?token= (EventSource cannot set a header): every dashboard
            # visit would write the token into the container log (issue
            # #823). The middleware's own line keeps the path only.
            access_log=False,
        )
        self.assertTrue(config.return_value.run_called)

    def test_the_exit_hook_arms_without_teardown(self) -> None:
        """Issue #431 (review round 6, finding 2; round 7, finding 6): the hook
        runs in signal context - it must arm the shutdown (the SSE flag AND
        the running job's cancel event) and call super(), and must NOT run the
        joining teardown there."""
        import shrinkray.server.jobs as jobs_module
        from shrinkray.server.app import AppState

        app_module.state = AppState(Path(self.tmp.name) / "hook.db")
        try:
            # a running job with a real cancel event: the hook must reach it
            job = app_module.state.queue.enqueue(
                jobs_module.Job(
                    kind=jobs_module.JobKind.ENCODE,
                    payload={
                        "path": str(Path(self.tmp.name) / "movies"),
                        "output_dir": str(Path(self.tmp.name) / "out"),
                        "quality": True,
                    },
                )
            )
            cancel = threading.Event()
            app_module.state.queue.register_cancel_event(job.id, cancel)
            app_module.state.worker._running_cancel = cancel
            with (
                patch("uvicorn.Config"),
                patch("uvicorn.Server", FakeHookServer),
            ):
                app_module._serve_forever("127.0.0.2", 9999)
            server = FakeHookServer.last_instance
            # the signal arrives while uvicorn serves: drive the handler
            # directly, the way the signal dispatch does
            server.handle_exit(2, None)
            self.assertTrue(app_module.state.app_shutdown.is_set(), "the hook did not arm the flag")
            self.assertTrue(cancel.is_set(), "the hook did not set the running job's cancel event")
            self.assertFalse(
                app_module.state.app_torn_down.is_set(),
                "the hook ran the joining teardown in signal context",
            )
            self.assertTrue(server.super_called, "super().handle_exit was skipped")
        finally:
            app_module.state.worker._running_cancel = None
            app_module.state.shutdown()
            app_module.state = None

    def test_run_app_holds_the_stop_signal_umbrella_across_the_teardown(self) -> None:
        """Issue #431 (review rounds 8-9): the SIGTERM protection must span
        capture AND teardown - uvicorn restores the handlers when serve
        returns, so a SIGTERM during run_app's teardown (the joins) would hit
        the default disposition and kill the process mid-unwind. run_app must
        hold SIG_IGN from before serve until after state.shutdown(), then
        restore what was there."""
        import signal as signal_module

        observed: dict = {}
        pre = signal_module.getsignal(signal_module.SIGTERM)

        def recording_serve(host, port):
            observed["during"] = signal_module.getsignal(signal_module.SIGTERM)

        with (
            patch.object(app_module, "allow_roots"),
            patch.object(app_module, "AppState"),
            patch.object(app_module, "auto_backlog"),
            patch.object(app_module, "_recover_interrupted_swaps"),
            patch.object(app_module, "start_watch"),
            patch.object(app_module, "_serve_forever", recording_serve),
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(Path(self.tmp.name) / "umbrella.db")
        self.assertIs(
            observed.get("during"),
            signal_module.SIG_IGN,
            "SIGTERM was not ignored while the server ran",
        )
        self.assertIs(
            signal_module.getsignal(signal_module.SIGTERM),
            pre,
            "run_app did not restore the previous SIGTERM handler",
        )

    def test_a_sigterm_reraise_cannot_kill_the_teardown_window(self) -> None:
        """Issue #431 (review round 8, finding 4): the survival check runs in
        a SUBPROCESS - on the pre-fix tree the re-raised SIGTERM killed the
        test process itself (exit 143, no named failure). The harness boots
        run_app with a fake serve that replays uvicorn's real signal cycle:
        capture, a SIGTERM arrives, restore, re-raise. Surviving to print
        SURVIVED is the assertion."""
        import subprocess
        import sys

        harness = """
import signal, sys, tempfile
from pathlib import Path
from unittest import mock

import uvicorn

import shrinkray.server.app as A


class FakeServer(uvicorn.Server):
    def __init__(self, config):
        self.config = config
        self._captured_signals = []
        self.should_exit = False
        self.force_exit = False

    def run(self, sockets=None):
        # uvicorn.Server.run's real signal cycle (server.py:85-113, 332-349):
        # capture, serve, restore, re-raise every captured signal
        with self.capture_signals():
            self.handle_exit(signal.SIGTERM, None)
        for s in reversed(self._captured_signals):
            signal.raise_signal(s)


def fake_serve(host, port):
    FakeServer(uvicorn.Config(A.app, host=host, port=port)).run()


class SlowShutdown:
    # a state stub whose shutdown() raises SIGTERM at itself: the teardown
    # window is exactly where the review's finding said the process dies

    def __init__(self):
        self.shutdown_calls = 0
        self.worker = mock.Mock()
        self.watch_thread = None
        self.watch_stop = mock.Mock()

    def resume_interrupted_jobs(self):
        # the boot resume step runs before the worker (issue #622)
        return []

    def shutdown(self):
        self.shutdown_calls += 1
        signal.raise_signal(signal.SIGTERM)


tmp = tempfile.mkdtemp()
state = SlowShutdown()
with (
    mock.patch("shrinkray.service.all_problems", return_value=[]),
    mock.patch.object(A, "allow_roots"),
    mock.patch.object(A, "auto_backlog"),
    mock.patch.object(A, "_recover_interrupted_swaps"),
    mock.patch.object(A, "start_watch"),
    mock.patch.object(A, "_serve_forever", fake_serve),
    mock.patch.object(A, "AppState", lambda *a, **k: state),
):
    A.run_app(Path(tmp) / "harness.db")
assert state.shutdown_calls == 1, "shutdown did not run exactly once"
print("SURVIVED")
"""
        repo_root = Path(__file__).resolve().parents[1]
        r = subprocess.run(
            [sys.executable, "-c", harness],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
            env={
                **os.environ,
                "VIRTUAL_ENV": str(repo_root / ".venv"),
                "PATH": str(repo_root / ".venv" / "bin") + os.pathsep + os.environ["PATH"],
            },
        )
        self.assertEqual(
            r.returncode,
            0,
            f"the teardown window did not survive the re-raised SIGTERM "
            f"(rc={r.returncode}); stderr: {r.stderr[-400:]}",
        )
        self.assertIn("SURVIVED", r.stdout)


def _eligible_decision(movie):
    """A passing eligibility decision for the stage seams (issue #602)."""
    from shrinkray.engine import search as engine_search

    return SimpleNamespace(
        input=movie,
        eligible=True,
        skipped_reason=None,
        error=None,
        identity=SimpleNamespace(size=16, mtime=None),
        hdr=False,
        encoder="svt_av1",
        duration=7200.0,
        width=1920,
        height=1080,
        crf_range=engine_search.DEFAULT_CRF_RANGE,
        sample_count=3,
        sample_seconds=10.0,
        bit_depth=None,
    )


def _prediction(movie):
    """A passing CRF-search prediction for the stage seams (issue #602)."""
    from shrinkray.engine import search as engine_search

    return SimpleNamespace(
        input=movie,
        output=movie,
        success=True,
        skipped_reason=None,
        error=None,
        chosen_crf=21,
        achieved_vmaf=95.4,
        probes=[],
        input_size=16,
        output_size=8,
        crf_range=engine_search.DEFAULT_CRF_RANGE,
        sample_count=3,
        sample_seconds=10.0,
        crop_sample_count=10,
        vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
        hdr=False,
        encoder="svt_av1",
        input_mtime=None,
        probe_encoder_preset="5",
        encoder_preset="3",
        crop=None,
        vmaf_statistic="mean",
        target_vmaf=95.0,
        min_saving_percent=15,
        saved_percent=50.0,
        plan_created_at=None,
    )


class TestTheOutputDirReachesTheJobs(unittest.TestCase):
    """Issue #775: with $SHRINKRAY_WATCH_OUTPUT set, every encode job - the
    backlog's and the watcher's - stages in the output folder, never inside
    a read-only library."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state = app_module.AppState(Path(self.tmp.name) / "test.db")
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(WATCH_OUTPUT_ENV, None)

    def tearDown(self) -> None:
        self.env.stop()
        self.state.shutdown()
        self.tmp.cleanup()

    def _captured_submit(self, output_dir: Path):
        """Starts the watcher with watch() faked away and returns the submit
        callback the watch loop would call for a discovered file."""
        captured = {}

        def fake_watch(roots, output, **kwargs):
            captured["submit"] = kwargs["submit"]

        with patch.object(watch_mod, "watch", side_effect=fake_watch):
            app_module.start_watch(self.state, [Path(self.tmp.name)], output_dir)
        thread = self.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        return captured["submit"]

    def test_the_watcher_submitted_payload_carries_the_output_dir(self) -> None:
        # no env var here: the env reaches start_watch only through run_app
        # (pinned by test_a_set_var_is_threaded_to_the_watcher); this test
        # pins the builder given the folder directly (issue #775 review,
        # finding 2 - the env set here was a fixture nothing read)
        out = Path(self.tmp.name) / "out"
        out.mkdir()
        submit = self._captured_submit(out)
        movie = Path(self.tmp.name) / "movie.mkv"
        movie.write_bytes(b"x")
        submit(movie)
        queued = self.state.queue.queued_jobs()
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].payload.get("output_dir"), str(out))

    def test_the_boot_backlog_payload_carries_the_output_dir(self) -> None:
        """run_app threads the validated output folder into auto_backlog, so
        the boot backlog's encode job stages there too."""
        out = Path(self.tmp.name) / "out"
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        with (
            patch.object(app_module, "allow_roots"),
            patch.object(app_module, "AppState"),
            patch.object(app_module, "auto_backlog") as auto_backlog,
            patch.object(app_module, "_recover_interrupted_swaps"),
            patch.object(app_module, "start_watch"),
            patch.object(app_module, "_serve_forever"),
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(Path(self.tmp.name) / "test.db")
        self.assertEqual(auto_backlog.call_args.kwargs.get("output_dir"), out)

    def test_the_backlog_attaches_the_output_dir_to_the_encode_job_only(self) -> None:
        """The scan and plan read paths/quality and ignore the key: the
        output folder rides the encode payload only, so their payloads - and
        the restart dedupe's keys - stay free of it (issue #775 review,
        finding 1)."""
        from shrinkray.server.jobs import JobKind

        out = Path(self.tmp.name) / "out"
        out.mkdir()
        app_module.auto_backlog(self.state, [Path(self.tmp.name)], enabled=True, output_dir=out)
        by_kind = {job.kind: job for job in self.state.queue.queued_jobs()}
        self.assertEqual(by_kind[JobKind.ENCODE].payload.get("output_dir"), str(out))
        self.assertNotIn("output_dir", by_kind[JobKind.SCAN].payload)
        self.assertNotIn("output_dir", by_kind[JobKind.PLAN].payload)

    def test_a_watcher_job_runs_against_a_read_only_library(self) -> None:
        """The end-to-end shape: the payload the watcher's builder produced
        runs through execute_encode against a READ-ONLY source folder - the
        encode must land in the output folder and nothing may be written
        under the library (the pre-fix job died with [Errno 30] here)."""
        out = Path(self.tmp.name) / "out"
        out.mkdir()
        library = Path(self.tmp.name) / "library"
        library.mkdir()
        movie = library / "movie.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        library.chmod(0o555)
        # tearDown's TemporaryDirectory cleanup removes the tree before this
        # runs, so the restore must tolerate a dir that is already gone
        self.addCleanup(lambda: library.exists() and library.chmod(0o755))
        submit = self._captured_submit(out)
        submit(movie)
        job = self.state.queue.queued_jobs()[0]

        def fake_encode(movie, output, *args, **kwargs):
            output.write_bytes(b"y" * 8)
            return SimpleNamespace(
                input_size=16,
                output_size=8,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error=None,
                input_mtime=None,
            )

        with (
            patch("shrinkray.engine.plan.decide_quality", return_value=_eligible_decision(movie)),
            patch("shrinkray.engine.plan.stored_plan_row", return_value=None),
            patch("shrinkray.engine.plan.search_quality", return_value=_prediction(movie)),
            patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_encode),
            patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: SimpleNamespace(encoded=True, skipped=False, error=None),
            ),
            patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            result = jobs_module.execute_encode(job, self.state.connection, threading.Event())
        self.assertEqual(result["outcomes"][0]["state"], "encoded")
        self.assertTrue((out / "movie.mkv").exists(), "the encode landed in the output folder")
        self.assertEqual(
            [p.name for p in library.iterdir()],
            ["movie.mkv"],
            "nothing may be written under the read-only library",
        )


if __name__ == "__main__":
    unittest.main()
