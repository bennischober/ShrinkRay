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

import contextlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import uvicorn

from shrinkray import service
from shrinkray.engine import watch as watch_mod
from shrinkray.server import app as app_module
from shrinkray.server import jobs as jobs_module
from shrinkray.server.app import WATCH_OUTPUT_ENV
from shrinkray.service import MirroredLayout, library_root_of


def _symlink_or_skip(test, link, target, *, target_is_directory=False):
    """Creates a symlink, or skips where the host cannot (Windows without
    symlink privilege), as tests/test_jobs.py's symlink test does."""
    if not hasattr(os, "symlink"):
        test.skipTest("symlinks unavailable on this platform")
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError:  # e.g. no symlink privilege on Windows
        test.skipTest("cannot create symlinks on this platform")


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

    def _boot(self, roots=None, **kwargs):
        """Boots run_app with everything except the knob mocked away.

        The toolchain preflight (issue #194) must see a complete toolchain:
        these tests exercise the OUTPUT KNOB, not the preflight (CI has no
        ffprobe/HandBrake). The allowed roots are pinned (default: a library
        folder beside the output folders the tests use), never whatever an
        earlier test left in the module global; `self.app_state` and
        `self.recover` record whether the boot got past the refusals.
        """
        if roots is None:
            roots = [Path(self.tmp.name).resolve() / "library"]

        def recovery_starts_at_once(stop, after_walk, *, start_worker, start_watcher):
            # the backlog and the watcher start from the recovery thread once
            # its walk is done (issue #774 round 11); here that thread runs
            # inline
            after_walk()
            start_watcher()

        class RunsAtOnce:
            """The recovery thread runs on start(); any other is not started."""

            def __init__(self, *, target, args=(), kwargs=None, name=None, daemon=None):
                self.target, self.args, self.kwargs, self.name = target, args, kwargs, name

            def start(self) -> None:
                if self.name == "swap-recovery":
                    self.target(*self.args, **(self.kwargs or {}))

        with (
            patch.object(app_module, "allow_roots"),
            patch.object(app_module, "_allowed_roots", roots),
            patch.object(app_module, "AppState") as self.app_state,
            patch.object(app_module, "auto_backlog") as self.backlog,
            patch.object(
                app_module, "_recover_interrupted_swaps", side_effect=recovery_starts_at_once
            ) as self.recover,
            patch.object(app_module.threading, "Thread", RunsAtOnce),
            patch.object(app_module, "start_watch") as start_watch,
            # patch the seam run_app resolves, never a third-party attribute: uvicorn
            # re-exports Server from its __init__, so patch("uvicorn.Server") raises
            # AttributeError whenever that re-export has not materialized yet - an
            # import-order dependency that failed on a fresh CI session (issue #373)
            patch.object(app_module, "_serve_forever") as serve,
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            self.app_state.return_value.start_unless_shutting_down.side_effect = lambda start: (
                start()
            )
            # the roots a real boot would pass (issue #771: serve needs one);
            # allow_roots is patched, so _allowed_roots stays the pinned list
            app_module.run_app(Path(self.tmp.name) / "test.db", allowed_roots=roots, **kwargs)
        # the seam must actually be reached: without this the tests stay green even
        # if run_app never calls the server (verified by deleting the call)
        self.assertIsNotNone(serve.call_args, "run_app must reach the ASGI server")
        return start_watch

    def test_unset_starts_the_watcher_in_place(self) -> None:
        start_watch = self._boot()
        args = start_watch.call_args[0]
        self.assertIsNone(args[2], "no env var must mean in-place (None)")
        self.assertIsNone(self.app_state.call_args.kwargs["output_folder"])

    def test_a_set_var_is_threaded_to_the_watcher(self) -> None:
        out = Path(self.tmp.name) / "out"
        out.mkdir()
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        start_watch = self._boot()
        args = start_watch.call_args[0]
        self.assertEqual(args[2], out.resolve())
        self.assertTrue(out.is_dir(), "the output dir is created at boot")
        # the queue learns the folder this start validated (round 29)
        self.assertEqual(self.app_state.call_args.kwargs["output_folder"], out.resolve())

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

    def test_roots_with_no_common_folder_refuse_to_start(self) -> None:
        """The output folder mirrors the library below the roots' common
        folder (issue #775): roots on different Windows drives have none, so
        the app refuses at boot instead of failing every encode job. The
        drive split is faked (a POSIX host has one root); the refusal is the
        unit under test."""
        out = Path(self.tmp.name) / "out"
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        with (
            patch.object(app_module, "library_root_of", side_effect=ValueError("drives")),
            self.assertRaises(SystemExit) as caught,
        ):
            self._boot()
        self.assertEqual(caught.exception.code, 1)

    def _assert_overlap_refused(self, out: Path, root: Path) -> None:
        """The boot refuses `out` against the allowed root `root` before the
        database opens or any recovery, backlog or watcher starts."""
        root.mkdir(parents=True, exist_ok=True)
        existed = out.exists()
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        with self.assertRaises(SystemExit) as caught:
            self._boot(roots=[root.resolve()])
        self.assertEqual(caught.exception.code, 1)
        self.app_state.assert_not_called()
        self.recover.assert_not_called()
        # a refused folder is never created inside the library (round 6)
        self.assertEqual(out.exists(), existed)

    def test_the_watched_folder_under_another_path_refuses_to_start(self) -> None:
        """Round 11: `-v lib:/media:ro -v lib:/output` gives two disjoint paths
        to one folder; the boot compares identity too. A bind mount cannot be
        made here, so samefile reports the two as one."""
        library = Path(self.tmp.name) / "media"
        out = Path(self.tmp.name) / "out"
        out.mkdir()
        with patch.object(app_module.os.path, "samefile", return_value=True):
            self._assert_overlap_refused(out, library)

    def test_an_output_inside_a_watched_folder_refuses_to_start(self) -> None:
        """Issue #775 round 4: an output folder inside the library lets a
        mirrored output path be another source file."""
        library = Path(self.tmp.name) / "media"
        self._assert_overlap_refused(library / "A", library)

    @unittest.skipIf(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "POSIX permission bits do not bind on Windows or as root",
    )
    def test_an_output_inside_a_read_only_library_refuses_with_one_line(self) -> None:
        """Issue #775 round 6: the overlap refusal comes before the mkdir, so
        a read-only library gets the refusal line, not a PermissionError."""
        library = Path(self.tmp.name) / "media"
        library.mkdir()
        library.chmod(0o555)
        try:
            self._assert_overlap_refused(library / "encoded", library)
        finally:
            library.chmod(0o755)

    def test_an_output_above_a_watched_folder_refuses_to_start(self) -> None:
        base = Path(self.tmp.name) / "data"
        self._assert_overlap_refused(base, base / "media")

    def test_an_output_equal_to_a_watched_folder_refuses_to_start(self) -> None:
        library = Path(self.tmp.name) / "media"
        self._assert_overlap_refused(library, library)

    def test_an_output_outside_every_watched_folder_starts(self) -> None:
        library = Path(self.tmp.name) / "media"
        library.mkdir()
        out = Path(self.tmp.name) / "out"
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        start_watch = self._boot(roots=[library.resolve()])
        self.assertEqual(start_watch.call_args[0][2], out.resolve())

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
            app_module.run_app(Path(self.tmp.name) / "test.db", allowed_roots=[Path(self.tmp.name)])
        shutdown = state_cls.return_value.shutdown
        self.assertEqual(shutdown.call_count, 1, "the shutdown must run exactly once per stop")
        # the log lies were half the issue: "app stopped" must appear once
        stopped = [c for c in log_mock.call_args_list if c.args and c.args[0] == "app stopped"]
        self.assertEqual(len(stopped), 1, "the stop must be logged exactly once")


class TestServeRequiresARoot(unittest.TestCase):
    """The resident app must not guess the folder it may re-encode in place.

    Issue #771: the old default (every drive on Windows, the working directory
    elsewhere) turned the dashboard command into an unreviewed in-place encoder.
    No root means no boot; `--root ""` reaches `Path(".")` through typer and is
    refused as the same hazard, while a named root is the operator's consent even
    when it equals the working directory (the maintainer's decision on the issue);
    and every watched root is logged before the server starts, so the operator
    reads what will happen first.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(WATCH_OUTPUT_ENV, None)

    def _run_refused(self, **kwargs):
        """Runs run_app with every boot seam mocked and asserts nothing booted."""
        with (
            patch.object(app_module, "allow_roots") as allow_roots,
            patch.object(app_module, "AppState") as app_state,
            patch.object(app_module, "auto_backlog") as auto_backlog,
            patch.object(app_module, "_recover_interrupted_swaps") as recover,
            patch.object(app_module, "start_watch") as start_watch,
            patch.object(app_module, "_serve_forever") as serve,
            patch("shrinkray.service.all_problems", return_value=[]),
            # the CLI renders exactly this class as one line (issue #771); a
            # plain ValueError would reach the operator as a traceback
            self.assertRaises(app_module.StartupRefusal) as caught,
        ):
            app_module.run_app(Path(self.tmp.name) / "test.db", **kwargs)
        for name, seam in (
            ("allow_roots", allow_roots),
            ("AppState", app_state),
            ("auto_backlog", auto_backlog),
            ("_recover_interrupted_swaps", recover),
            ("start_watch", start_watch),
            ("_serve_forever", serve),
        ):
            self.assertFalse(seam.called, f"{name} ran before the refusal")
        return caught.exception

    def test_no_root_refuses_before_anything_boots(self) -> None:
        error = self._run_refused()
        self.assertIn("--root", str(error))

    def test_an_empty_or_dot_root_refuses_before_anything_boots(self) -> None:
        # typer turns `--root ""` into Path("."); an explicit `--root .` is
        # the same hazard, and a whitespace-only entry names no folder either
        for label, root in (
            ("empty", Path("")),
            ("dot", Path(".")),
            ("whitespace", Path("   ")),
        ):
            with self.subTest(label=label):
                error = self._run_refused(allowed_roots=[root])
                self.assertIn("--root", str(error))

    def _run_booted(self, roots):
        """Runs run_app with every boot seam mocked; returns the logged lines."""
        with (
            # the real allow_roots, so _watch_output_folder checks THIS test's
            # roots, never a global an earlier test left behind; the patched
            # global is restored afterwards
            patch.object(app_module, "_allowed_roots", []),
            patch.object(app_module, "allow_roots", wraps=app_module.allow_roots) as allow_roots,
            patch.object(app_module, "AppState"),
            patch.object(app_module, "auto_backlog"),
            patch.object(app_module, "_recover_interrupted_swaps"),
            patch.object(app_module, "start_watch"),
            patch.object(app_module, "_serve_forever") as serve,
            patch.object(app_module, "log") as log_mock,
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(Path(self.tmp.name) / "test.db", allowed_roots=roots)
        allow_roots.assert_called_once_with(roots)
        self.assertTrue(serve.called, "run_app must reach the ASGI server")
        return [str(call.args[0]) for call in log_mock.call_args_list if call.args]

    def test_a_named_root_equal_to_the_working_directory_starts(self) -> None:
        # `cd /srv/media && shrinkray serve --root /srv/media` names its folder:
        # only the literal empty/"." token is the unset-variable accident
        root = Path(self.tmp.name).resolve()
        previous = Path.cwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        lines = self._run_booted([root])
        self.assertIn(f"Watching '{root}': eligible files under it are re-encoded in place.", lines)

    def test_the_watched_root_line_names_the_watch_output_folder(self) -> None:
        # with $SHRINKRAY_WATCH_OUTPUT set the jobs write there (issue #775), so
        # the consent line must say so instead of claiming in-place re-encoding
        root = Path(self.tmp.name) / "media"
        root.mkdir()
        out = Path(self.tmp.name) / "output"
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        lines = self._run_booted([root])
        watched = [line for line in lines if line.startswith("Watching ")]
        self.assertEqual(
            watched,
            [
                f"Watching '{root.resolve()}': eligible files under it are re-encoded "
                f"into '{out.resolve()}' (from ${WATCH_OUTPUT_ENV}), not in place."
            ],
        )

    def test_each_watched_root_is_logged_before_the_server_runs(self) -> None:
        root_a = Path(self.tmp.name) / "root-a"
        root_b = Path(self.tmp.name) / "root-b"
        root_a.mkdir()
        root_b.mkdir()
        serve_log_offsets = []
        with (
            # the real allow_roots, so _watch_output_folder checks THIS test's
            # roots, never a global an earlier test left behind; the patched
            # global is restored afterwards
            patch.object(app_module, "_allowed_roots", []),
            patch.object(app_module, "allow_roots", wraps=app_module.allow_roots) as allow_roots,
            patch.object(app_module, "AppState"),
            patch.object(app_module, "auto_backlog"),
            patch.object(app_module, "_recover_interrupted_swaps"),
            patch.object(app_module, "start_watch"),
            patch.object(app_module, "_serve_forever") as serve,
            patch.object(app_module, "log") as log_mock,
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            serve.side_effect = lambda host, port: serve_log_offsets.append(
                len(log_mock.call_args_list)
            )
            app_module.run_app(
                Path(self.tmp.name) / "test.db",
                allowed_roots=[root_a, root_b],
            )
        allow_roots.assert_called_once_with([root_a, root_b])
        watched = [
            call.args[0]
            for call in log_mock.call_args_list
            if call.args and "re-encoded in place" in str(call.args[0])
        ]
        self.assertEqual(
            watched,
            [
                f"Watching '{root_a.resolve()}': eligible files under it are re-encoded in place.",
                f"Watching '{root_b.resolve()}': eligible files under it are re-encoded in place.",
            ],
        )
        self.assertEqual(len(serve_log_offsets), 1, "run_app must reach the ASGI server")
        watched_indexes = [
            index
            for index, call in enumerate(log_mock.call_args_list)
            if call.args and "re-encoded in place" in str(call.args[0])
        ]
        self.assertTrue(
            all(index < serve_log_offsets[0] for index in watched_indexes),
            "a watched-root line was logged after the server started",
        )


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
            app_module.run_app(
                Path(self.tmp.name) / "umbrella.db",
                allowed_roots=[Path(self.tmp.name)],
            )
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
        # handed to the background swap recovery as its stop event (#774)
        self.app_shutdown = mock.Mock()
        # the boot window flag run_app sets before the recovery thread (#773)
        self.starting = mock.Mock()
        # the drop of the failures outside the watched folders (#799)
        self.with_lock = mock.Mock()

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
    A.run_app(Path(tmp) / "harness.db", allowed_roots=[Path(tmp)])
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
        # a missing --root refuses to boot; that refusal is not a SIGTERM
        # survival result and must fail with its own named reason
        self.assertNotIn(
            "refusing to start without a root",
            r.stderr,
            "the subprocess harness was refused for a missing root; pass allowed_roots",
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

    def _captured_submit(self, output_dir: Path | None, roots=None):
        """Starts the watcher with watch() faked away and returns the submit
        callback the watch loop would call for a discovered file (roots:
        the tmp folder unless given)."""
        captured = {}

        def fake_watch(roots, output, **kwargs):
            captured["submit"] = kwargs["submit"]

        with patch.object(watch_mod, "watch", side_effect=fake_watch):
            app_module.start_watch(self.state, roots or [Path(self.tmp.name)], output_dir)
        thread = self.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        return captured["submit"]

    def test_only_the_watchers_jobs_are_marked_as_one_file_jobs(self) -> None:
        """Issue #799: the job history gives the marked jobs a limit of their
        own, so they never push the boot backlog's folder run out."""
        root = Path(self.tmp.name)
        movie = root / "movie.mkv"
        movie.write_bytes(b"x")
        app_module.auto_backlog(self.state, [root], enabled=True)
        backlog = {job.id for job in self.state.queue.queued_jobs()}
        self.assertTrue(backlog)
        self._captured_submit(None)(movie)
        for job in self.state.queue.queued_jobs():
            with self.subTest(kind=job.kind.value, paths=job.payload["paths"]):
                self.assertEqual("watcher" in job.payload, job.id not in backlog)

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
        # the payload names one file: the root it is relative to rides along
        # (issue #775), so the job mirrors the library instead of flattening
        self.assertEqual(queued[0].payload.get("roots"), [self.tmp.name])

    def test_the_boot_backlog_payload_carries_the_output_dir(self) -> None:
        """run_app threads the validated output folder into auto_backlog, so
        the boot backlog's encode job stages there too."""
        out = Path(self.tmp.name) / "out"
        os.environ[WATCH_OUTPUT_ENV] = str(out)
        with (
            patch.object(app_module, "allow_roots"),
            patch.object(app_module, "_allowed_roots", [Path(self.tmp.name).resolve() / "library"]),
            patch.object(app_module, "AppState"),
            patch.object(app_module, "auto_backlog") as auto_backlog,
            patch.object(app_module, "_recover_interrupted_swaps") as recover,
            patch.object(app_module.threading, "Thread") as thread,
            patch.object(app_module, "start_watch"),
            patch.object(app_module, "_serve_forever"),
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(
                Path(self.tmp.name) / "test.db",
                allowed_roots=[Path(self.tmp.name).resolve() / "library"],
            )
            # the backlog is enqueued by the recovery thread once its first
            # walk is done (issue #774 round 11): run that hand-off here
            (recovery,) = [
                c for c in thread.call_args_list if c.kwargs.get("name") == "swap-recovery"
            ]
            self.assertIs(recovery.kwargs["target"], recover)
            _stop, after_walk = recovery.kwargs["args"]
            after_walk()
        self.assertEqual(auto_backlog.call_args.kwargs.get("output_dir"), out.resolve())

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
        # the output folder lies outside the watched library, as the boot
        # demands (issue #775 round 4)
        submit = self._captured_submit(out, roots=[library])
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
                lambda *a, **k: SimpleNamespace(
                    encoded=True, skipped=False, error=None, encode_id=None
                ),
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


# what publish_output takes from an encode without a finding
FIT: dict = {"error": None, "input_size": None, "input_mtime": None}


def _encode_seams(encode):
    """The stage seams of one measured encode job, with `encode` standing in
    for the engine (eligible decision, passing search, recording faked)."""
    return (
        patch(
            "shrinkray.engine.plan.decide_quality",
            side_effect=lambda movie, *a, **k: _eligible_decision(movie),
        ),
        patch("shrinkray.engine.plan.stored_plan_row", return_value=None),
        patch(
            "shrinkray.engine.plan.search_quality",
            side_effect=lambda decision, *a, **k: _prediction(decision.input),
        ),
        patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=encode),
        patch(
            "shrinkray.service.record_quality_results",
            lambda *a, **k: SimpleNamespace(
                encoded=True, skipped=False, error=None, encode_id=None
            ),
        ),
        patch("shrinkray.server.jobs.cap_threads", return_value=1),
    )


def _encoded(movie, output, *args, **kwargs):
    """A smaller encode whose bytes name its source's folder."""
    output.write_bytes(movie.parent.name.encode() * 2)
    return SimpleNamespace(
        input_size=16,
        output_size=8,
        chosen_crf=21,
        achieved_vmaf=95.4,
        error=None,
        input_mtime=None,
    )


class TestTheOutputFolderMirrorsTheLibrary(unittest.TestCase):
    """Issue #775, the maintainer's decision on review round 3: with
    $SHRINKRAY_WATCH_OUTPUT set, each encode lands at its library-relative
    path in the output folder (/media/A/x.mkv -> /output/A/x.mkv), so two
    library files with the same name never share an output path."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.state = app_module.AppState(self.base / "test.db")
        self.library = self.base / "media"
        self.out = self.base / "out"
        self.out.mkdir()
        self.movies = []
        for folder in ("A", "B"):
            (self.library / folder).mkdir(parents=True)
            movie = self.library / folder / "movie.mkv"
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the witness (#586)
            self.movies.append(movie)

    def tearDown(self) -> None:
        self.state.shutdown()
        self.tmp.cleanup()

    def _watcher_jobs(self):
        """Submits both files through the watcher's builder (roots: the
        library) and returns the queued encode jobs."""
        captured = {}

        def fake_watch(roots, output, **kwargs):
            captured["submit"] = kwargs["submit"]

        with patch.object(watch_mod, "watch", side_effect=fake_watch):
            app_module.start_watch(self.state, [self.library], self.out)
        thread = self.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        for movie in self.movies:
            captured["submit"](movie)
        return self.state.queue.queued_jobs()

    def _run(self, job, encode=_encoded):
        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(encode):
                stack.enter_context(seam)
            return jobs_module.execute_encode(job, self.state.connection, threading.Event())

    def test_same_named_watcher_files_each_keep_their_own_output(self) -> None:
        for job in self._watcher_jobs():
            self.assertEqual(self._run(job)["outcomes"][0]["state"], "encoded")
        self.assertEqual((self.out / "A" / "movie.mkv").read_bytes(), b"AA")
        self.assertEqual((self.out / "B" / "movie.mkv").read_bytes(), b"BB")
        self.assertFalse((self.out / "movie.mkv").exists(), "no flat output")

    def test_the_backlog_job_mirrors_the_library_below_its_roots(self) -> None:
        """The backlog's payload names the roots themselves, so the job takes
        their common folder as the library root without a separate key."""
        app_module.auto_backlog(self.state, [self.library], enabled=True, output_dir=self.out)
        job = next(
            j for j in self.state.queue.queued_jobs() if j.kind == jobs_module.JobKind.ENCODE
        )
        self.assertNotIn("roots", job.payload)
        with patch.object(jobs_module, "resolve_movies", return_value=list(self.movies)):
            result = self._run(job)
        self.assertEqual([o["state"] for o in result["outcomes"]], ["encoded", "encoded"])
        self.assertEqual((self.out / "A" / "movie.mkv").read_bytes(), b"AA")
        self.assertEqual((self.out / "B" / "movie.mkv").read_bytes(), b"BB")

    def test_a_not_smaller_result_unlinks_only_its_own_output(self) -> None:
        """The engine's not-smaller gate unlinks the path it was handed
        (pipeline.encode_with_quality): with a flat name that was A's
        verified encode. Each file is handed its own path, so B's discard
        leaves A's output alone."""
        job_a, job_b = self._watcher_jobs()
        self._run(job_a)
        self.assertEqual((self.out / "A" / "movie.mkv").read_bytes(), b"AA")
        handed = []

        def not_smaller(movie, output, *args, **kwargs):
            # the engine's own sequence: write the output, find it is not
            # smaller, unlink it, report the skip
            handed.append(output)
            output.write_bytes(b"z" * 32)
            output.unlink(missing_ok=True)
            return SimpleNamespace(
                input_size=16,
                output_size=None,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error="output not smaller",
                input_mtime=None,
            )

        self._run(job_b, encode=not_smaller)
        self.assertEqual(handed, [service.partial_output_path(self.out / "B" / "movie.mkv")])
        self.assertEqual((self.out / "A" / "movie.mkv").read_bytes(), b"AA")

    def test_a_symlinked_output_subfolder_is_refused(self) -> None:
        """Containment (invariant 3): a subfolder of the output folder that
        resolves elsewhere must not carry the write out of it."""
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        _symlink_or_skip(self, self.out / "A", elsewhere, target_is_directory=True)
        job_a = self._watcher_jobs()[0]
        result = self._run(job_a, encode=AssertionError("a refused target must not encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("resolves outside", result["outcomes"][0]["error"])
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_symlink_at_the_target_name_is_refused(self) -> None:
        """Round 8: a link at the mirrored file name would send the encode's
        write into whatever it points at - here another library source."""
        other = self.movies[1]
        before = other.read_bytes()
        (self.out / "A").mkdir()
        _symlink_or_skip(self, self.out / "A" / self.movies[0].name, other)
        job_a = self._watcher_jobs()[0]
        result = self._run(job_a, encode=AssertionError("a refused target must not encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("symbolic link", result["outcomes"][0]["error"])
        self.assertEqual(other.read_bytes(), before)

    def test_a_hard_link_at_the_target_name_is_refused(self) -> None:
        """Round 9: a hard link at the mirrored file name shares the inode of
        another library source, so the encode's write would overwrite it."""
        other = self.movies[1]
        before = other.read_bytes()
        (self.out / "A").mkdir()
        os.link(other, self.out / "A" / self.movies[0].name)
        job_a = self._watcher_jobs()[0]
        result = self._run(job_a, encode=AssertionError("a refused target must not encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("hard link", result["outcomes"][0]["error"])
        self.assertEqual(other.read_bytes(), before)

    @unittest.skipIf(sys.platform == "win32", "POSIX permission bits")
    def test_an_unsearchable_output_subfolder_skips_only_that_file(self) -> None:
        """Round 10: inspecting the target in a folder the process cannot
        search is a per-file refusal, never an exception that fails the job
        (pathlib raises PermissionError there before Python 3.14)."""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root ignores permission bits")
        blocked = self.out / "A"
        blocked.mkdir()
        job_a, job_b = self._watcher_jobs()
        blocked.chmod(0)
        try:
            result = self._run(
                job_a, encode=AssertionError("an uninspectable target must not encode")
            )
        finally:
            blocked.chmod(0o755)  # before tearDown removes the tree
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("cannot be inspected", result["outcomes"][0]["error"])
        self.assertEqual(self._run(job_b)["outcomes"][0]["state"], "encoded")

    def test_an_existing_file_at_the_target_is_never_overwritten(self) -> None:
        """Round 11: a file ShrinkRay did not record as this file's output (a
        user's copy, another source under a second mount) is never written
        over; the job skips that file and the next one still encodes."""
        (self.out / "A").mkdir()
        theirs = self.out / "A" / self.movies[0].name
        theirs.write_bytes(b"not ours")
        job_a, job_b = self._watcher_jobs()
        result = self._run(job_a, encode=AssertionError("an occupied target must not encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("never overwritten", result["outcomes"][0]["error"])
        self.assertEqual(theirs.read_bytes(), b"not ours")
        self.assertEqual(self._run(job_b)["outcomes"][0]["state"], "encoded")

    def test_a_killed_runs_partial_is_replaced_by_the_retry(self) -> None:
        """Rounds 12, 20 and 21: a kill mid-encode leaves the partial under
        ShrinkRay's own partial name; the retry removes it under the slot
        before the engine writes (so a link planted there is never written
        through), and the output name only ever holds a recorded encode."""
        target = self.out / "A" / self.movies[0].name
        target.parent.mkdir()
        partial = service.partial_output_path(target)
        partial.write_bytes(b"trunc")

        def engine_writing_a_fresh_name(movie, output, *args, **kwargs):
            self.assertFalse(os.path.lexists(output), "the stale partial is removed first")
            return _encoded(movie, output, *args, **kwargs)

        job_a = self._watcher_jobs()[0]
        result = self._run(job_a, encode=engine_writing_a_fresh_name)
        self.assertEqual(result["outcomes"][0]["state"], "encoded")
        self.assertEqual(target.read_bytes(), b"AA")
        self.assertFalse(partial.exists(), "the encode moved onto the output name")

    def _run_recorded(self, job, publish=None, encode_seconds=60.0, error=None):
        """Runs a job with the real record of its encode."""
        from shrinkray.engine.plan import QualityResult

        def encode(movie, output, *args, **kwargs):
            _encoded(movie, output)
            return QualityResult(
                input=movie,
                output=output,
                success=True,
                chosen_crf=21,
                achieved_vmaf=95.4,
                input_size=movie.stat().st_size,
                input_mtime=movie.stat().st_mtime,
                output_size=output.stat().st_size,
                encode_seconds=encode_seconds,
                error=error,
            )

        real = service.record_quality_results
        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(encode):
                stack.enter_context(seam)
            stack.enter_context(patch("shrinkray.service.record_quality_results", real))
            stack.enter_context(
                patch("shrinkray.engine.pipeline.durations_match", return_value=True)
            )
            if publish is not None:
                stack.enter_context(patch("shrinkray.service.publish_output", publish))
            return jobs_module.execute_encode(job, self.state.connection, threading.Event())

    def _rows(self):
        rows = self.state.connection.execute(
            "SELECT output_file, outcome, outcome_reason FROM encodes ORDER BY id"
        )
        return [tuple(row) for row in rows]

    def test_the_row_counts_as_discarded_until_the_encode_is_at_its_output_path(self) -> None:
        """A run killed in between must not leave a claim to a file that its
        encode never replaced (issue #837). The metric does not count it, a
        Prometheus counter must never fall."""
        from shrinkray.server.metrics import render_metrics

        target = self.out / "A" / self.movies[0].name
        before_the_move = []
        real = service.publish_output

        def publish(*args, **kwargs):
            before_the_move.extend(self._rows())
            self.assertFalse(target.exists())
            metrics = render_metrics(self.state.connection, None)
            self.assertIn("shrinkray_encodes_discarded_total 0\n", metrics)
            return real(*args, **kwargs)

        self._run_recorded(self._watcher_jobs()[0], publish)
        ended = "the run ended before the encode was recorded at its output path"
        self.assertEqual(before_the_move, [(None, "discarded", ended)])
        self.assertEqual(target.read_bytes(), b"AA")
        self.assertEqual(self._rows(), [(str(target.resolve()), "applied", None)])

    def test_the_move_hears_what_speaks_against_the_encode(self) -> None:
        """A source that changed while it was encoded, and a lost track."""
        movie = self.movies[0]
        target = self.out / "A" / movie.name
        real = service.publish_output

        def changed(*args, **kwargs):
            movie.write_bytes(movie.read_bytes() + b" and more")
            return real(*args, **kwargs)

        def occupied(*args, **kwargs):
            target.write_bytes(b"THEIRS")
            return real(*args, **kwargs)

        lost = "output lost 1 audio track(s)"
        job = self._watcher_jobs()[0]
        job.payload["overwrite"] = True
        for publish, error, reason, left in (
            (changed, None, "the source changed during the encode", []),
            (occupied, lost, f"the encode failed verification: {lost}", [target]),
        ):
            with self.subTest(reason):
                os.utime(movie, (0, 0))  # old enough to be complete
                (entry,) = self._run_recorded(job, publish, error=error)["outcomes"]
                self.assertEqual(entry["state"], "skipped")
                self.assertIn(reason, entry["error"])
                self.assertEqual(list(target.parent.iterdir()), left)

    def test_an_open_dashboard_sees_why_the_move_was_refused(self) -> None:
        """A poll can fall between the record and the refusal, which changes
        only the reason of the row (issue #837). Neither library request may
        answer "unchanged" then."""
        from fastapi.testclient import TestClient

        target = self.out / "A" / self.movies[0].name
        self.addCleanup(setattr, app_module, "state", app_module.state)
        app_module.state = self.state
        client = TestClient(app_module.app)
        etags = {}
        real = service.publish_output

        def publish(*args, **kwargs):
            etags["library"] = client.get("/api/library").headers["ETag"]
            etags["snapshot"] = client.get("/api/snapshot").json()["library_etag"]
            target.write_bytes(b"THEIRS")
            return real(*args, **kwargs)

        self._run_recorded(self._watcher_jobs()[0], publish)
        listed = client.get("/api/library", headers={"If-None-Match": etags["library"]})
        polled = client.get("/api/snapshot", headers={"If-None-Match": etags["snapshot"]}).json()
        self.assertEqual(listed.status_code, 200)
        for movies in (listed.json(), polled["library"]):
            (encode,) = [movie["encode"] for movie in movies if movie["encode"]]
            self.assertIn("a file appeared at the output path", encode["outcome_reason"])

    def _finished(self, layout) -> set[str]:
        with patch("shrinkray.engine.pipeline.durations_match", return_value=True):
            return service.finished_movies(
                self.state.connection, self.movies, layout.output_dir, layout
            )

    def test_an_encode_killed_after_its_move_is_finished(self) -> None:
        """The database had no time to say so. The row names the real path,
        also when the output folder is reached through a link."""
        link = self.base / "link"
        _symlink_or_skip(self, link, self.out, target_is_directory=True)
        layout = service.MirroredLayout.of(link, [self.library])
        jobs = self._watcher_jobs()
        for movie, job, seconds in zip(self.movies, jobs, (60.0, None), strict=True):
            target = self.out / movie.parent.name / movie.name
            with self.subTest(seconds=seconds):
                with (
                    patch("shrinkray.db.complete_encode", side_effect=KeyboardInterrupt),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    self._run_recorded(job, encode_seconds=seconds)
                self.assertEqual(self._rows()[-1][:2], (None, "discarded"))
                # written in the same second as the row
                recorded = self.state.connection.execute(
                    "SELECT strftime('%s', encoded_at) FROM encodes ORDER BY id DESC"
                ).fetchone()[0]
                os.utime(target, (int(recorded),) * 2)
                self.assertIn(str(movie.resolve()), self._finished(layout))
                self.assertEqual(self._rows()[-1], (str(target.resolve()), "applied", None))

    def test_the_row_names_the_real_path_of_a_linked_output_folder(self) -> None:
        link = self.base / "link"
        _symlink_or_skip(self, link, self.out, target_is_directory=True)
        job = self._watcher_jobs()[0]
        linked = jobs_module.Job(kind=job.kind, payload={**job.payload, "output_dir": str(link)})
        self._run_recorded(linked)
        target = self.out / "A" / self.movies[0].name
        self.assertEqual(self._rows(), [(str(target.resolve()), "applied", None)])

    def test_a_killed_runs_row_is_left_alone_outside_the_library(self) -> None:
        """The library folder changed since: no output path belongs to the file."""
        with self.assertRaises(KeyboardInterrupt):
            self._run_recorded(self._watcher_jobs()[0], MagicMock(side_effect=KeyboardInterrupt))
        before = self._rows()
        layout = service.MirroredLayout.of(self.out, [self.library / "B"])
        self.assertEqual(self._finished(layout), set())
        self.assertEqual(self._rows(), before)

    def test_a_killed_runs_encode_is_made_again_for_another_output_folder(self) -> None:
        """The operator changed $SHRINKRAY_WATCH_OUTPUT after the crash. The
        only copy of that encode is a hidden file in the old folder."""
        job = self._watcher_jobs()[0]
        with self.assertRaises(KeyboardInterrupt):
            self._run_recorded(job, MagicMock(side_effect=KeyboardInterrupt))
        other = self.out.parent / "other"
        moved = jobs_module.Job(kind=job.kind, payload={**job.payload, "output_dir": str(other)})
        result = self._run_recorded(moved)
        self.assertEqual([o["state"] for o in result["outcomes"]], ["encoded"])
        self.assertEqual((other / "A" / self.movies[0].name).read_bytes(), b"AA")

    def test_the_mirrored_folder_is_held_during_the_encode(self) -> None:
        """Issue #837: a CLI run into a subfolder of the output folder writes
        the same file and the same partial name as this job, so the job holds
        the folder the file lands in as well as the output folder."""
        from shrinkray.engine.lock import EncodeBusyError, guard_encodes

        refused = []

        def contended(movie, output, *args, **kwargs):
            for folder in (self.out, Path(output).parent):
                try:
                    with guard_encodes(folder, holder="other"):
                        pass
                except EncodeBusyError:
                    refused.append(folder)
            return _encoded(movie, output, *args, **kwargs)

        job_a = self._watcher_jobs()[0]
        self.assertEqual(self._run(job_a, encode=contended)["outcomes"][0]["state"], "encoded")
        self.assertEqual(refused, [self.out, self.out / "A"])

    def test_a_link_at_the_partial_name_is_never_written_through(self) -> None:
        """Round 21: a symbolic link left at the partial name is removed, not
        followed, so the encode never writes into the file it points at."""
        target = self.out / "A" / self.movies[0].name
        target.parent.mkdir()
        elsewhere = self.base / "elsewhere.mkv"
        elsewhere.write_bytes(b"KEEP")
        _symlink_or_skip(self, service.partial_output_path(target), elsewhere)
        job_a = self._watcher_jobs()[0]
        self.assertEqual(self._run(job_a)["outcomes"][0]["state"], "encoded")
        self.assertEqual(elsewhere.read_bytes(), b"KEEP")
        self.assertEqual(target.read_bytes(), b"AA")

    def test_a_partial_name_that_cannot_be_dropped_keeps_the_published_output(self) -> None:
        """Round 21: once linked, the output stands; an error removing the
        partial name is logged, never reported as a discarded encode."""
        target = self.out / "A" / self.movies[0].name
        target.parent.mkdir()
        partial = service.partial_output_path(target)
        partial.write_bytes(b"AA")
        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if path == partial:
                raise PermissionError("held by a scanner")
            return real_unlink(path, *args, **kwargs)

        with (
            patch.object(Path, "unlink", failing_unlink),
            patch("shrinkray.service.log_error") as logged,
        ):
            reason = service.publish_output(
                None, target, partial, target, overwrite=False, encode_id=None, **FIT
            )
        self.assertIsNone(reason)
        self.assertEqual(target.read_bytes(), b"AA")
        self.assertIn("remove it by hand", logged.call_args[0][0])

    def test_the_encode_is_on_disk_before_it_gets_the_output_name(self) -> None:
        """After a power loss the name could otherwise stand for a cut-off
        file, which a run without a database keeps as finished (issue #837)."""
        target = self.out / "A" / self.movies[0].name
        target.parent.mkdir()
        partial = service.partial_output_path(target)
        real_fsync, real_link = os.fsync, os.link
        for case in ("link", "rename", "overwrite", "disk error"):
            with self.subTest(case=case):
                partial.write_bytes(b"OURS")
                target.unlink(missing_ok=True)
                if case == "overwrite":
                    target.write_bytes(b"EARLIER")
                earlier = target.read_bytes() if target.exists() else None
                flushed = []

                def fsync(
                    descriptor, flushed=flushed, earlier=earlier, broken=case == "disk error"
                ):
                    self.assertTrue(os.path.samestat(os.fstat(descriptor), partial.stat()))
                    self.assertEqual(target.read_bytes() if target.exists() else None, earlier)
                    if broken:
                        raise OSError("input/output error")
                    flushed.append(descriptor)
                    real_fsync(descriptor)

                refused = PermissionError("no links") if case == "rename" else real_link
                with (
                    patch("shrinkray.service.os.fsync", side_effect=fsync),
                    patch("shrinkray.service.os.link", side_effect=refused),
                    patch("shrinkray.service._overwrite_refusal", return_value=None),
                    patch("shrinkray.service._is_recorded_output", return_value=True),
                ):
                    arguments = (None, self.movies[0], partial, target)
                    if case == "disk error":
                        with self.assertRaisesRegex(OSError, "input/output error"):
                            service.publish_output(
                                *arguments, overwrite=False, encode_id=None, **FIT
                            )
                        self.assertFalse(target.exists())
                    else:
                        overwrite = case == "overwrite"
                        service.publish_output(
                            *arguments, overwrite=overwrite, encode_id=None, **FIT
                        )
                        self.assertEqual(len(flushed), 1)
                        self.assertEqual(target.read_bytes(), b"OURS")
                service.settle_partial(self.movies[0], partial, target, None)
                self.assertFalse(partial.exists())

    def test_without_hard_links_the_publish_still_never_replaces_a_file(self) -> None:
        """Round 21: where the filesystem has no hard links, the checked
        rename publishes onto a free name and refuses an occupied one."""
        folder = self.out / "A"
        folder.mkdir()
        free, taken = folder / "free.mkv", folder / "taken.mkv"
        taken.write_bytes(b"THEIRS")
        for target in (free, taken):
            service.partial_output_path(target).write_bytes(b"OURS")
        with (
            patch("shrinkray.server.jobs.os.link", side_effect=PermissionError("no links")),
            patch("shrinkray.service.log_error") as log_error,
        ):
            self.assertIsNone(
                service.publish_output(
                    None,
                    free,
                    service.partial_output_path(free),
                    free,
                    overwrite=False,
                    encode_id=None,
                    **FIT,
                )
            )
            log_error.assert_not_called()
            reason = service.publish_output(
                None,
                taken,
                service.partial_output_path(taken),
                taken,
                overwrite=False,
                encode_id=None,
                **FIT,
            )
        self.assertEqual(free.read_bytes(), b"OURS")
        self.assertIn("appeared", reason or "")
        self.assertEqual(taken.read_bytes(), b"THEIRS")
        service.settle_partial(taken, service.partial_output_path(taken), taken, None)
        self.assertFalse(service.partial_output_path(taken).exists())

    def test_a_job_that_loses_its_source_keeps_the_encode(self) -> None:
        """The same rule as on the command line (issue #837): the engine ends
        the job, and the whole encode can be the last copy."""

        def losing(movie, output, *args, **kwargs):
            _encoded(movie, output)
            movie.unlink()
            raise FileNotFoundError(2, "No such file or directory", str(movie))

        job = self._watcher_jobs()[0]
        with (
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0),
            patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=100.0),
            patch("shrinkray.service._flush", wraps=service._flush) as flush,
            self.assertRaises(FileNotFoundError),
        ):
            self._run(job, encode=losing)
        flush.assert_called_once()
        left = [path for path in self.out.rglob("*") if path.is_file()]
        self.assertEqual(left, [self.out / "A" / f"{self.movies[0].name}.shrinkray-kept"])
        self.assertEqual(left[0].read_bytes(), b"AA")

        # another file takes the path: it is encoded like any other
        self.movies[0].write_bytes(b"A" * 32)
        os.utime(self.movies[0], (0, 0))  # old enough for the witness (#586)
        self.assertEqual(self._run(job)["outcomes"][0]["state"], "encoded")
        self.assertEqual(left[0].read_bytes(), b"AA")

        # an encode that is shorter than its source was is no copy of it
        left[0].unlink()
        (self.out / "A" / self.movies[0].name).unlink()
        self.movies[0].write_bytes(b"A" * 32)
        os.utime(self.movies[0], (0, 0))
        with (
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0),
            patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=50.0),
            self.assertRaises(FileNotFoundError),
        ):
            self._run(job, encode=losing)
        self.assertEqual([path for path in self.out.rglob("*") if path.is_file()], [])

    def test_a_job_says_that_an_encode_is_discarded_only_if_it_is(self) -> None:
        job = self._watcher_jobs()[0]
        movie = self.movies[0]
        source = movie.read_bytes()
        broken = OSError(5, "Input/output error")
        for gone in (False, True):
            movie.write_bytes(source)
            os.utime(movie, (0, 0))  # old enough for the witness (#586)

            def flush(partial, gone=gone):
                if gone:
                    movie.unlink(missing_ok=True)
                raise broken

            with (
                self.subTest(gone=gone),
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0),
                patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=100.0),
                patch("shrinkray.service._flush", side_effect=flush),
            ):
                outcome = self._run(job)["outcomes"][0]
                left = [path for path in self.out.rglob("*") if path.is_file()]
                self.assertEqual("(the encode is discarded)" in str(outcome), not gone, outcome)
                self.assertEqual(len(left), int(gone))

    def test_a_failed_encode_leaves_no_partial_behind(self) -> None:
        """Round 12: a failed or truncated encode writes a partial the engine
        does not unlink; the job removes it, so nothing unrecorded is left in
        the output folder."""

        def truncated(movie, output, *args, **kwargs):
            output.write_bytes(b"trunc")
            return SimpleNamespace(
                input_size=16,
                output_size=5,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error="output is truncated (duration mismatch)",
                input_mtime=None,
            )

        job_a = self._watcher_jobs()[0]
        target = self.out / "A" / self.movies[0].name
        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(truncated):
                stack.enter_context(seam)
            stack.enter_context(
                patch(
                    "shrinkray.service.record_quality_results",
                    lambda *a, **k: SimpleNamespace(
                        encoded=False, skipped=False, error="output is truncated"
                    ),
                )
            )
            result = jobs_module.execute_encode(job_a, self.state.connection, threading.Event())
        self.assertEqual(result["outcomes"][0]["state"], "failed")
        self.assertFalse(target.exists(), "a partial never passes for an encode")
        self.assertEqual(list((self.out / "A").iterdir()), [], "no partial left")
        self.assertEqual(self._run(job_a)["outcomes"][0]["state"], "encoded")

    def test_a_skipped_file_keeps_nothing_of_a_killed_run(self) -> None:
        """A kill can leave a whole encode under the partial name; a file that
        is skipped from then on never reaches its encode (issue #837)."""
        from shrinkray import service as service_module

        job_a = self._watcher_jobs()[0]
        self.assertEqual(self._run(job_a)["outcomes"][0]["state"], "encoded")
        target = self.out / "A" / self.movies[0].name
        before = target.read_bytes()
        partial = service_module.partial_output_path(target)
        for finished, state in (({str(self.movies[0])}, "already_encoded"), (set(), "skipped")):
            with (
                self.subTest(state=state),
                patch("shrinkray.service.finished_movies", return_value=finished),
            ):
                partial.write_bytes(b"a killed run's encode")
                self.assertEqual(self._run(job_a)["outcomes"][0]["state"], state)
                self.assertFalse(partial.exists())
                self.assertEqual(target.read_bytes(), before)

    @unittest.skipIf(
        os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
        "needs a folder this user cannot enter",
    )
    def test_a_closed_output_folder_costs_only_its_own_files(self) -> None:
        """Before Python 3.14 `Path.is_file` raises for such a folder, which
        ended the job before its first file (issue #837)."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a, movie_b = self.movies
        (self.out / "A").mkdir()
        target = self.out / "A" / movie_a.name
        target.write_bytes(b"AA")
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            movie_a.stat().st_size,
            2,
            50.0,
            output_file=str(target),
        )
        app_module.auto_backlog(self.state, [self.library], enabled=True, output_dir=self.out)
        job = next(
            j for j in self.state.queue.queued_jobs() if j.kind == jobs_module.JobKind.ENCODE
        )
        (self.out / "A").chmod(0)
        try:
            with patch.object(jobs_module, "resolve_movies", return_value=[movie_a, movie_b]):
                outcomes = self._run(job)["outcomes"]
        finally:
            (self.out / "A").chmod(0o755)
        self.assertEqual([o["state"] for o in outcomes], ["skipped", "encoded"])
        self.assertIn("cannot be inspected", outcomes[0]["error"])

    def test_an_unverified_recorded_output_is_kept_with_an_honest_reason(self) -> None:
        """Rounds 13-14: this file's own recorded output that finished_movies
        rejects (its duration no longer verifies) is never deleted implicitly
        (a re-encode may decline and leave nothing), and the skip says what
        it is instead of calling it a foreign file."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a = self.movies[0]
        job_a = self._watcher_jobs()[0]
        self.assertEqual(self._run(job_a)["outcomes"][0]["state"], "encoded")
        target = self.out / "A" / movie_a.name
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            16,
            target.stat().st_size,
            50.0,
            output_file=str(target),
        )
        target.write_bytes(b"ZZ")  # same size, different content: unverified
        with patch("shrinkray.engine.pipeline.durations_match", return_value=False):
            result = self._run(job_a)
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("did not accept as finished", result["outcomes"][0]["error"])
        self.assertIn(str(target), result["outcomes"][0]["error"])
        self.assertEqual(target.read_bytes(), b"ZZ", "the earlier output is kept")

    def test_a_file_at_the_output_name_is_never_removed(self) -> None:
        """Round 20: nothing vouches for a file at the output name, so even
        beside an interrupted partial a file ShrinkRay did not record there
        is kept and the file skipped, never removed."""
        target = self.out / "A" / self.movies[0].name
        target.parent.mkdir()
        service.partial_output_path(target).write_bytes(b"trunc")
        # the round-20 reproduction: the former marker's name beside a file
        # the job never wrote; nothing at the output name is ever removed
        target.with_name(target.name + ".shrinkray-partial").touch()
        target.write_bytes(b"FOREIGN FINISHED FILE")
        job_a = self._watcher_jobs()[0]
        result = self._run(job_a, encode=AssertionError("a foreign file must not be replaced"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("never overwritten", result["outcomes"][0]["error"])
        self.assertEqual(target.read_bytes(), b"FOREIGN FINISHED FILE")

    def test_a_moved_output_folder_names_the_recorded_path(self) -> None:
        """Round 15: a row recording an old output path and a same-size file
        at the mirrored target: the skip names the recorded path instead of
        claiming a duration check that never ran."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a = self.movies[0]
        (self.out / "A").mkdir()
        target = self.out / "A" / movie_a.name
        target.write_bytes(b"AA")
        old = self.base / "old-mount" / "A" / movie_a.name
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            16,
            2,
            50.0,
            output_file=str(old),
        )
        job_a = self._watcher_jobs()[0]
        result = self._run(job_a, encode=AssertionError("a kept output must not encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn(str(old), result["outcomes"][0]["error"])
        self.assertNotIn("duration", result["outcomes"][0]["error"])
        self.assertEqual(target.read_bytes(), b"AA")

    def test_a_raising_encode_never_claims_the_output_name(self) -> None:
        """Round 16: an engine that raises before writing anything (a missing
        binary) leaves nothing at the output name, so a file that later sits
        there is kept by the next run."""
        job_a = self._watcher_jobs()[0]
        with self.assertRaises(RuntimeError):
            self._run(job_a, encode=RuntimeError("'HandBrakeCLI' not found!"))
        target = self.out / "A" / self.movies[0].name
        self.assertFalse(os.path.lexists(target))
        target.write_bytes(b"USERFILE")
        result = self._run(job_a, encode=AssertionError("a foreign file must not be replaced"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertEqual(target.read_bytes(), b"USERFILE")

    def test_the_finished_check_warning_matches_the_mirrored_skip(self) -> None:
        """Round 16: with the mirrored layout a recorded output whose duration
        does not verify is kept, so the warning must not promise a re-encode."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a = self.movies[0]
        (self.out / "A").mkdir()
        target = self.out / "A" / movie_a.name
        target.write_bytes(b"AA")
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            16,
            2,
            50.0,
            output_file=str(target),
        )
        layout = MirroredLayout.of(self.out, [self.library])
        with (
            patch("shrinkray.engine.pipeline.durations_match", return_value=False),
            patch("shrinkray.logger.log_warning") as warn,
        ):
            service_module.finished_movies(self.state.connection, [movie_a], self.out, layout)
        text = warn.call_args[0][0]
        self.assertIn("it is kept", text)
        self.assertNotIn("will be re-encoded", text)
        self.assertNotIn("skipped", text, "round 17: the job may still encode into a free path")

    def test_a_source_replaced_with_the_same_duration_is_not_finished(self) -> None:
        """Round 25: with the mirrored layout the output's identity says
        nothing about the source; a source replaced at its path (other bytes,
        same running time) is not reported finished, and the warning says
        why. The CLI's two-folder mode passes the layout too (issue #837)."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a = self.movies[0]
        (self.out / "A").mkdir()
        target = self.out / "A" / movie_a.name
        target.write_bytes(b"AA")
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            movie_a.stat().st_size,
            2,
            50.0,
            output_file=str(target),
        )
        layout = MirroredLayout.of(self.out, [self.library])
        with patch("shrinkray.engine.pipeline.durations_match", return_value=True):
            self.assertEqual(
                service_module.finished_movies(self.state.connection, [movie_a], self.out, layout),
                {str(movie_a)},
            )
            movie_a.write_bytes(b"y" * (movie_a.stat().st_size + 5))  # another release
            with patch("shrinkray.logger.log_warning") as warn:
                finished = service_module.finished_movies(
                    self.state.connection, [movie_a], self.out, layout
                )
        self.assertEqual(finished, set())
        self.assertIn("changed since its encode", warn.call_args[0][0])
        self.assertIn("it is kept", warn.call_args[0][0])

    def test_a_file_swapped_in_place_stays_finished_under_the_layout(self) -> None:
        """Round 28: an in-place encode records the source's own path, where
        the swapped-in output is smaller than its input by design; switching
        the container to an output folder must not call it changed."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a = self.movies[0]
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            movie_a.stat().st_size + 100,  # the source before the swap
            movie_a.stat().st_size,
            50.0,
            output_file=str(movie_a),
        )
        layout = MirroredLayout.of(self.out, [self.library])
        with (
            patch("shrinkray.engine.pipeline.durations_match", return_value=True),
            patch("shrinkray.logger.log_warning") as warn,
        ):
            finished = service_module.finished_movies(
                self.state.connection, [movie_a], self.out, layout
            )
        self.assertEqual(finished, {str(movie_a)})
        warn.assert_not_called()

    def test_a_replaced_sources_skip_says_the_source_changed(self) -> None:
        """Round 26: with the mirrored layout the earlier output is never
        written over, so the job skips the changed source; the skip names the
        change and what the operator can do, instead of a generic reason."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a = self.movies[0]
        job_a = self._watcher_jobs()[0]
        self.assertEqual(self._run(job_a)["outcomes"][0]["state"], "encoded")
        target = self.out / "A" / movie_a.name
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            movie_a.stat().st_size,
            target.stat().st_size,
            50.0,
            output_file=str(target),
        )
        movie_a.write_bytes(b"y" * 40)  # another release, same running time
        os.utime(movie_a, (0, 0))  # old enough for the witness (#586)
        with patch("shrinkray.engine.pipeline.durations_match", return_value=True):
            result = self._run(job_a, encode=AssertionError("the earlier output is kept"))
        outcome = result["outcomes"][0]
        self.assertEqual(outcome["state"], "skipped")
        self.assertIn(
            "source changed since its encode (40 bytes now, 16 when encoded)", outcome["error"]
        )
        self.assertIn("remove it to have the file re-encoded", outcome["error"])
        self.assertEqual(target.read_bytes(), b"AA")

    def test_a_restored_job_for_another_output_folder_writes_nothing(self) -> None:
        """Round 29: a queued job keeps the folder it was queued with; after
        a restart that unset the variable or named another folder, the job is
        refused per file with the reason, and nothing is created in the old
        folder (which this start never checked)."""
        gone = self.base / "unmounted-output"
        job = self.state.queue.enqueue(
            jobs_module.Job(
                kind=jobs_module.JobKind.ENCODE,
                payload={
                    "paths": [str(self.movies[0])],
                    "roots": [str(self.library)],
                    "output_dir": str(gone),
                    "quality": True,
                },
            )
        )
        for current, expected in ((None, "encodes in place"), (self.out, f"uses '{self.out}'")):
            with self.subTest(current=current):
                self.state.queue.output_folder = current
                with contextlib.ExitStack() as stack:
                    for seam in _encode_seams(AssertionError("no encode for a stale folder")):
                        stack.enter_context(seam)
                    result = jobs_module.execute_encode(
                        job, self.state.connection, threading.Event(), queue=self.state.queue
                    )
                outcome = result["outcomes"][0]
                self.assertEqual(outcome["movie"], str(self.movies[0]))
                # nothing was decided about a file: no page joins it (#801)
                self.assertNotIn("path", outcome)
                self.assertEqual(outcome["state"], "skipped")
                self.assertIn(f"queued for the output folder '{gone}'", outcome["error"])
                self.assertIn(expected, outcome["error"])
                self.assertFalse(gone.exists(), "nothing is created in the old folder")

    def test_a_restored_in_place_job_never_swaps_the_library_under_an_output_folder(
        self,
    ) -> None:
        """Round 30: a job queued in place by an earlier start is refused when
        this start writes to an output folder; a writable library is never
        swapped, and the reason names what queues the file again."""
        job = self.state.queue.enqueue(
            jobs_module.Job(
                kind=jobs_module.JobKind.ENCODE,
                payload={"paths": [str(self.movies[0])], "quality": True},
            )
        )
        self.state.queue.output_folder = self.out
        before = sorted(p.name for p in self.movies[0].parent.iterdir())
        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(AssertionError("no in-place encode")):
                stack.enter_context(seam)
            result = jobs_module.execute_encode(
                job, self.state.connection, threading.Event(), queue=self.state.queue
            )
        outcome = result["outcomes"][0]
        self.assertEqual(outcome["state"], "skipped")
        self.assertIn(
            f"queued in place, which this start does not use (it uses '{self.out}')",
            outcome["error"],
        )
        self.assertIn("app.auto_backlog", outcome["error"])
        self.assertNotIn("queue it again", outcome["error"])
        self.assertEqual(sorted(p.name for p in self.movies[0].parent.iterdir()), before)

    def test_a_mirrored_job_writes_nothing_under_the_library(self) -> None:
        """Round 35: with the variable set nothing is written under the
        library - not a lock file either (issue #775's Expected); the job's
        encode slots are the output folder's and the mirrored folder's below
        it (issue #837)."""
        job = self._watcher_jobs()[0]
        before = sorted(p.relative_to(self.library) for p in self.library.rglob("*"))
        from shrinkray.engine import lock as lock_module

        slots: list[Path] = []
        real_guard = lock_module.guard_encodes

        def recording_guard(target, *args, **kwargs):
            slots.append(Path(target))
            return real_guard(target, *args, **kwargs)

        with patch.object(lock_module, "guard_encodes", side_effect=recording_guard):
            result = self._run(job)
        self.assertEqual(result["outcomes"][0]["state"], "encoded")
        self.assertEqual(slots, [self.out, self.out / "A"])
        self.assertEqual(
            sorted(p.relative_to(self.library) for p in self.library.rglob("*")), before
        )

    def test_a_job_for_this_starts_output_folder_runs(self) -> None:
        """The check lets a job through when its folder is the one this start
        validated."""
        job = self._watcher_jobs()[0]
        self.state.queue.output_folder = self.out
        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(_encoded):
                stack.enter_context(seam)
            result = jobs_module.execute_encode(
                job, self.state.connection, threading.Event(), queue=self.state.queue
            )
        self.assertEqual(result["outcomes"][0]["state"], "encoded")

    def test_a_turned_away_run_removes_nothing_outside_the_slot(self) -> None:
        """Rounds 18-19: the resident pipeline can turn the file away before
        the encode slot (here an ineligible decision); nothing is removed
        there, and the next run removes the interrupted partial under the
        slot and encodes."""
        target = self.out / "A" / self.movies[0].name
        target.parent.mkdir()
        partial = service.partial_output_path(target)
        partial.write_bytes(b"trunc")
        job_a = self._watcher_jobs()[0]

        def ineligible(movie, *a, **k):
            return SimpleNamespace(
                **{**vars(_eligible_decision(movie)), "eligible": False, "skipped_reason": "x"}
            )

        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(AssertionError("an ineligible file must not encode")):
                stack.enter_context(seam)
            stack.enter_context(
                patch("shrinkray.engine.plan.decide_quality", side_effect=ineligible)
            )
            stack.enter_context(
                patch("shrinkray.engine.plan.skipped_result", return_value=SimpleNamespace())
            )
            jobs_module.execute_encode(
                job_a, self.state.connection, threading.Event(), queue=self.state.queue
            )
        self.assertEqual(partial.read_bytes(), b"trunc")
        self.assertFalse(os.path.lexists(target))
        result = self._run(job_a)
        self.assertEqual(result["outcomes"][0]["state"], "encoded")
        self.assertFalse(partial.exists())

    def test_a_partial_that_cannot_be_removed_skips_only_that_file(self) -> None:
        """Round 14: an OSError removing an interrupted partial (here a
        directory at the partial name) is a per-file skip, never a failed
        job."""
        service.partial_output_path(self.out / "A" / self.movies[0].name).mkdir(parents=True)
        job_a, job_b = self._watcher_jobs()
        result = self._run(job_a, encode=AssertionError("an unremovable partial must not encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("cannot be removed", result["outcomes"][0]["error"])
        self.assertEqual(self._run(job_b)["outcomes"][0]["state"], "encoded")

    def test_a_busy_slot_leaves_nothing_behind(self) -> None:
        """Round 13: an encode that never started (a busy slot) writes
        nothing at the output name or the partial name."""
        from shrinkray.engine.lock import EncodeBusyError

        job_a = self._watcher_jobs()[0]
        result = self._run(job_a, encode=EncodeBusyError("another encoder is busy"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        folder = self.out / "A"
        self.assertEqual(list(folder.iterdir()) if folder.exists() else [], [])

    def test_a_busy_slot_never_costs_another_writers_file(self) -> None:
        """Round 19: nothing is removed outside the encode slot, and a file
        at the output name is never removed, so another encoder writing into
        the output folder while this job waits keeps its file, now and on
        the next run."""
        from shrinkray.engine.lock import EncodeBusyError

        target = self.out / "A" / self.movies[0].name

        @contextlib.contextmanager
        def other_writer_holds(*args, **kwargs):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"OTHER WRITER")
            raise EncodeBusyError("another encoder is busy")
            yield  # pragma: no cover

        job_a = self._watcher_jobs()[0]
        with patch("shrinkray.engine.lock.guard_encodes", side_effect=other_writer_holds):
            result = self._run(job_a, encode=AssertionError("a busy slot must not encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        result = self._run(job_a, encode=AssertionError("another writer's file must stay"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertEqual(target.read_bytes(), b"OTHER WRITER")

    def test_a_file_appearing_during_the_encode_is_kept(self) -> None:
        """Round 20: the encode is moved onto the output name only if the
        name is still free; a file that appeared meanwhile is kept, the
        encode discarded and its row cleared, so the record never claims an
        output that is not there."""
        from shrinkray import db
        from shrinkray import service as service_module

        movie_a = self.movies[0]
        target = self.out / "A" / movie_a.name
        file_id = service_module.ensure_file_row(self.state.connection, movie_a)
        encode_id = db.add_encode(
            self.state.connection,
            file_id,
            "VMAF>95",
            "svt_av1",
            16,
            2,
            50.0,
            output_file=str(target),
        )

        def encode_while_another_appears(movie, output, *args, **kwargs):
            result = _encoded(movie, output, *args, **kwargs)
            target.write_bytes(b"APPEARED")
            return result

        job_a = self._watcher_jobs()[0]
        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(encode_while_another_appears):
                stack.enter_context(seam)
            stack.enter_context(
                patch(
                    "shrinkray.service.record_quality_results",
                    lambda *a, **k: SimpleNamespace(
                        encoded=True, skipped=False, error=None, encode_id=encode_id
                    ),
                )
            )
            result = jobs_module.execute_encode(job_a, self.state.connection, threading.Event())
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("appeared", result["outcomes"][0]["error"])
        self.assertEqual(target.read_bytes(), b"APPEARED")
        self.assertFalse(service.partial_output_path(target).exists(), "the encode is removed")
        self.assertIsNone(db.get_latest_encode_output(self.state.connection, file_id))

    def test_the_partial_name_fits_wherever_the_output_name_fits(self) -> None:
        """Rounds 22-23: the partial name has a fixed length, so an output
        name at the filesystem's limit (in bytes or in UTF-16 units) never
        yields an unwritable partial; distinct outputs get distinct names."""
        folder = self.out / "A"
        folder.mkdir()
        for name in (
            "x" * 251 + ".mkv",
            "\U0001f3ac" * 10 + "x" * 220 + ".mkv",
            "é" * 120 + ".mkv",
        ):
            partial = service.partial_output_path(folder / name)
            self.assertLessEqual(len(partial.name), 40)
            self.assertTrue(partial.name.startswith(service.PARTIAL_OUTPUT_PREFIX))
            self.assertEqual(partial.suffix, ".mkv")
            partial.write_bytes(b"ok")
        self.assertEqual(len(list(folder.iterdir())), 3)

    def test_a_partial_that_cannot_be_removed_after_a_failure_skips_only_that_file(self) -> None:
        """Round 22: an OSError removing a failed encode's partial is logged;
        the job goes on to the next file instead of failing."""

        def failed(movie, output, *args, **kwargs):
            output.write_bytes(b"trunc")
            return SimpleNamespace(
                input_size=16,
                output_size=5,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error="output is truncated",
                input_mtime=None,
            )

        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if path.name.startswith(service.PARTIAL_OUTPUT_PREFIX):
                raise PermissionError("held by a scanner")
            return real_unlink(path, *args, **kwargs)

        job = self._watcher_jobs()[0]
        with contextlib.ExitStack() as stack:
            for seam in _encode_seams(failed):
                stack.enter_context(seam)
            stack.enter_context(
                patch(
                    "shrinkray.service.record_quality_results",
                    lambda *a, **k: SimpleNamespace(
                        encoded=False, skipped=False, error="output is truncated", encode_id=None
                    ),
                )
            )
            stack.enter_context(patch.object(Path, "unlink", failing_unlink))
            logged = stack.enter_context(patch("shrinkray.service.log_error"))
            result = jobs_module.execute_encode(job, self.state.connection, threading.Event())
        self.assertEqual(result["outcomes"][0]["state"], "failed")
        self.assertIn("Could not remove the partial output", logged.call_args[0][0])

    def test_a_source_in_the_partial_namespace_is_refused(self) -> None:
        """Round 20: a source whose output name lies in ShrinkRay's partial
        namespace could collide with another file's partial; it is refused."""
        target = self.out / "A" / (service.PARTIAL_OUTPUT_PREFIX + "0123456789abcdef.mkv")
        reason = service.occupied_reason(self.state.connection, self.movies[0], target)
        self.assertIn("namespace", reason or "")

    def test_a_target_that_is_the_source_itself_is_refused(self) -> None:
        """Round 11: the output folder as the library under another mount maps
        a movie onto its own inode with one name; identity, not the path,
        catches it. A bind mount cannot be made here, so the movie's stat is
        the target's."""
        (self.out / "A").mkdir()
        target = self.out / "A" / self.movies[0].name
        target.write_bytes(b"x" * 16)
        layout = MirroredLayout.of(self.out, [self.library])
        with (
            patch("shrinkray.service.os.stat", return_value=os.lstat(target)),
            self.assertRaises(ValueError) as caught,
        ):
            layout.target(self.movies[0])
        self.assertIn("the source file itself", str(caught.exception))

    def test_a_vanished_source_with_an_occupied_target_is_a_value_error(self) -> None:
        """Round 36: a source deleted after it was listed, with a file already
        at its mirrored path, is refused per file (ValueError, which both
        callers catch), never a FileNotFoundError that fails the whole job."""
        (self.out / "A").mkdir()
        (self.out / "A" / self.movies[0].name).write_bytes(b"x" * 16)
        self.movies[0].unlink()
        with self.assertRaises(ValueError) as caught:
            MirroredLayout.of(self.out, [self.library]).target(self.movies[0])
        self.assertIn("cannot be inspected", str(caught.exception))

    def test_a_subfolder_that_cannot_be_made_skips_only_that_file(self) -> None:
        """A file standing where the mirrored subfolder belongs: the file is
        skipped with the reason, and the next file still encodes."""
        (self.out / "A").write_bytes(b"in the way")
        job_a, job_b = self._watcher_jobs()
        result = self._run(job_a, encode=AssertionError("no folder, no encode"))
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertEqual(self._run(job_b)["outcomes"][0]["state"], "encoded")
        self.assertEqual((self.out / "A").read_bytes(), b"in the way")

    def test_an_output_folder_that_is_the_library_root_never_targets_the_source(self) -> None:
        """Invariant 1: with the output folder set to the library root, the
        mirrored path of every file is the file itself - refused, never
        handed to the engine as its output."""
        with self.assertRaises(ValueError):
            MirroredLayout.of(self.library, [self.library]).target(self.movies[0])

    def test_an_output_folder_inside_the_library_never_targets_another_source(self) -> None:
        """Round 4's case: root media/, output media/A/, source media/movie.mkv
        maps onto media/A/movie.mkv - an existing OTHER source, which the
        encode would overwrite and a not-smaller result unlink."""
        top = self.library / "movie.mkv"
        top.write_bytes(b"x" * 16)
        with self.assertRaises(ValueError):
            MirroredLayout.of(self.library / "A", [self.library]).target(top)
        self.assertEqual(self.movies[0].read_bytes(), b"x" * 16)

    def test_an_output_folder_above_the_library_never_targets_a_source(self) -> None:
        """The ancestor case: root base/media, output base/, so the source
        base/media/media/movie.mkv maps onto base/media/movie.mkv - inside
        the library, refused."""
        nested = self.library / "media" / "movie.mkv"
        nested.parent.mkdir()
        nested.write_bytes(b"x" * 16)
        (self.library / "movie.mkv").write_bytes(b"x" * 16)
        with self.assertRaises(ValueError):
            MirroredLayout.of(self.base, [self.library]).target(nested)

    def test_a_relative_output_folder_is_returned_resolved(self) -> None:
        """Round 7: the boot validates the resolved folder, so it must also
        hand that folder on; the value as typed would be persisted in job
        payloads and resolved against a later working directory."""
        previous = os.getcwd()
        os.chdir(self.base)
        try:
            with (
                patch.dict(os.environ, {WATCH_OUTPUT_ENV: "out"}),
                patch.object(app_module, "_allowed_roots", [self.library.resolve()]),
            ):
                returned = app_module._watch_output_folder()
        finally:
            os.chdir(previous)
        self.assertEqual(returned, (self.base / "out").resolve())
        self.assertTrue(returned.is_absolute())

    def test_two_roots_with_an_output_folder_beside_them_boot_and_encode(self) -> None:
        """Round 5's NAS layout: roots user/movies and user/tv, output
        user/out. The output folder lies outside every watched folder, so
        the boot accepts it, and each file lands at its path below the
        roots' common folder (user/) - inside that common folder, but never
        inside a scanned root."""
        user = self.base / "user"
        movies = user / "movies" / "film" / "x.mkv"
        shows = user / "tv" / "show" / "x.mkv"
        for movie in (movies, shows):
            movie.parent.mkdir(parents=True)
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the witness (#586)
        roots = [user / "movies", user / "tv"]
        out = user / "out"
        with (
            patch.dict(os.environ, {WATCH_OUTPUT_ENV: str(out)}),
            patch.object(app_module, "_allowed_roots", roots),
        ):
            self.assertEqual(app_module._watch_output_folder(), out)
        captured = {}

        def fake_watch(watched, output, **kwargs):
            captured["submit"] = kwargs["submit"]

        with patch.object(watch_mod, "watch", side_effect=fake_watch):
            app_module.start_watch(self.state, roots, out)
        thread = self.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        captured["submit"](movies)
        captured["submit"](shows)
        for job in self.state.queue.queued_jobs():
            self.assertEqual(self._run(job)["outcomes"][0]["state"], "encoded")
        self.assertEqual((out / "movies" / "film" / "x.mkv").read_bytes(), b"filmfilm")
        self.assertEqual((out / "tv" / "show" / "x.mkv").read_bytes(), b"showshow")

    def test_a_root_absent_at_boot_is_a_folder(self) -> None:
        """Round 5, finding 2: a root is a folder by its role. The watcher
        creates a missing root after boot; computing the layout from it as
        if it were a file made its parent the library root, so the watcher
        and the backlog wrote one library in two layouts."""
        root = self.base / "srv" / "media"
        self.assertEqual(library_root_of([root]), root)
        captured = {}

        def fake_watch(watched, output, **kwargs):
            captured["submit"] = kwargs["submit"]

        with patch.object(watch_mod, "watch", side_effect=fake_watch):
            app_module.start_watch(self.state, [root], self.out)
        thread = self.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        # the watch loop creates the root and a file arrives in it
        movie = root / "movie.mkv"
        root.mkdir(parents=True)
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))
        captured["submit"](movie)
        result = self._run(self.state.queue.queued_jobs()[0])
        self.assertEqual(result["outcomes"][0]["state"], "encoded")
        self.assertTrue((self.out / "movie.mkv").exists(), "the backlog's layout, not media/")

    def test_a_file_outside_the_library_root_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            MirroredLayout.of(self.out, [self.library / "A"]).target(self.movies[1])

    def test_finished_movies_looks_for_a_pathless_row_at_the_mirrored_output(self) -> None:
        """A row that records no output path is looked for where the job
        writes: B's same-named flat file is not A's encode, and A's mirrored
        output is (issue #775 - the check and the write agree)."""
        from shrinkray import db, service

        movie_a, movie_b = self.movies
        (self.out / "movie.mkv").write_bytes(b"f" * 500)  # a flat foreign file
        (self.out / "A").mkdir()
        (self.out / "A" / "movie.mkv").write_bytes(b"y" * 500)
        for movie in (movie_a, movie_b):
            file_id = service.ensure_file_row(self.state.connection, movie)
            db.add_encode(self.state.connection, file_id, "VMAF>95", "svt_av1", 16, 500, 50.0)
        with patch("shrinkray.engine.pipeline.durations_match", return_value=True):
            finished = service.finished_movies(
                self.state.connection,
                [movie_a, movie_b],
                self.out,
                MirroredLayout.of(self.out, [self.library]),
            )
        self.assertEqual(finished, {str(movie_a)})


if __name__ == "__main__":
    unittest.main()
