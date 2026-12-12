"""The status payload's watcher and worker fields (issues #648 and #649).

`watcher` says whether the resident watcher's thread is alive; `watcher_error`
says why it is not — the refusal reason watch() records (a held lock) or the
crash the server's run_watch wrapper records. `worker`/`worker_error` are the
job worker's analogue (alive; why it gave up). The dashboard reads the
/snapshot dict's copies (the WATCHER/WORKER chips and their strips); this
module pins the routes and the wiring so no field can silently disappear.
"""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import replace
from shrinkray.engine import lock as lock_mod
from shrinkray.engine import watch as watch_mod
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app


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


def _recover(
    stop: Any,
    after_walk: Any,
    requeue: Any,
    *,
    start_worker: Any = None,
    start_watcher: Any = None,
) -> None:
    """Runs the boot recovery with the worker and watcher starts stubbed
    unless a test passes its own (issue #774 round 11 added them)."""
    app_module._recover_interrupted_swaps(
        stop,
        after_walk,
        requeue,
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
        self.root = Path(self.tmp.name)
        self.previous_roots = app_module.allowed_roots()
        app_module.allow_roots([self.root])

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
        _recover(stop, mock.Mock(), mock.Mock())
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())
        stop.wait.assert_not_called()  # nothing held: no retry is armed

    def test_boot_runs_the_recovery_off_the_boot_path(self) -> None:
        """Round 4, finding 2: the walk can take minutes on a large library,
        so run_app hands it to a thread and goes on to bind the server."""
        with (
            mock.patch.object(app_module, "allow_roots"),
            mock.patch.object(app_module, "AppState") as app_state,
            mock.patch.object(app_module, "auto_backlog") as backlog,
            mock.patch.object(app_module, "start_watch") as start_watch,
            mock.patch.object(app_module, "_serve_forever"),
            mock.patch.object(app_module.threading, "Thread") as thread,
            mock.patch("shrinkray.service.all_problems", return_value=[]),
        ):
            app_module.run_app(Path(self.tmp.name) / "test.db")
            recovery = [
                call
                for call in thread.call_args_list
                if call.kwargs.get("target") is app_module._recover_interrupted_swaps
            ]
            self.assertEqual(len(recovery), 1)
            stop, after_walk, requeue = recovery[0].kwargs["args"]
            starts = recovery[0].kwargs["kwargs"]
            self.assertIs(stop, app_state.return_value.app_shutdown)
            self.assertTrue(recovery[0].kwargs["daemon"])
            # round 11: run_app starts neither the worker nor the watcher; the
            # recovery thread does, after the walk, through the shutdown barrier
            app_state.return_value.worker.start.assert_not_called()
            start_watch.assert_not_called()
            starts["start_worker"]()
            barrier = app_state.return_value.start_unless_shutting_down
            self.assertIs(barrier.call_args.args[0], app_state.return_value.worker.start)
            starts["start_watcher"]()
            barrier.call_args.args[0]()
            start_watch.assert_called_once()
            # round 6 follow-up: run_app itself never starts the backlog; the
            # recovery thread does, through after_walk, with the same arguments
            backlog.assert_not_called()
            after_walk()
            # round 13: the requeue decides through _requeue_restored, with
            # the targets of the encode jobs this start resumed
            movie = self.root / "Title" / "movie.mkv"
            with mock.patch.object(app_module, "_requeue_restored") as requeue_restored:
                requeue(movie)
            requeue_restored.assert_called_once_with(
                app_state.return_value, movie, resumed_targets=[]
            )
        backlog.assert_called_once()
        self.assertIs(backlog.call_args.args[0], app_state.return_value)
        self.assertIn("enabled", backlog.call_args.kwargs)

    def _boot_resuming_a_backlog_encode(
        self, *, auto_backlog: bool = True, resumed_paths: list[Path] | None = None
    ) -> tuple[int, list[Any]]:
        """Boots the real run_app over an interrupted folder-wide backlog
        ENCODE row and returns that row's id and the queued jobs after boot.

        The real AppState, queue, resume, walk and backlog decide the order;
        the recovery thread runs its target the moment it is started, which is
        the earliest the real thread could run. The worker, the watcher, the
        server and the memory monitor are not started."""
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
                    self.target(*self.args, **(self.kwargs or {}))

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

    def test_a_retry_restore_nobody_named_is_logged_with_the_encode_command(self) -> None:
        """Round 13: the retry's restore of a source no resumed job names is
        not queued with app.auto_backlog off, and the log says so, with the
        command that encodes it."""
        from shrinkray.config import Conf
        from shrinkray.service import encode_command

        source = self.root / "Title" / "movie.mkv"
        state = AppState(Path(self.tmp.name) / "requeue.db")
        self.addCleanup(state.shutdown)
        with (
            mock.patch.object(app_module, "load_config", return_value=Conf()),
            mock.patch.object(app_module, "log_warning") as log_warning,
        ):
            queued = app_module._requeue_restored(
                state, source, resumed_targets=[self.root / "Elsewhere"]
            )
        self.assertFalse(queued)
        self.assertEqual(state.queue.queued_jobs(), [])
        warning = log_warning.call_args.args[0]
        self.assertIn(f"'{source}' restored, not queued for encode", warning)
        self.assertIn(encode_command(source), warning)
        self.assertIn("app.auto_backlog", warning)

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

            _recover(threading.Event(), backlog, mock.Mock())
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
                mock.Mock(),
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
            _recover(stop, backlog, mock.Mock())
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
            _recover(threading.Event(), mock.Mock(), mock.Mock())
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
                _recover(stop, mock.Mock(), mock.Mock())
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
                _recover(stop, mock.Mock(), mock.Mock())
        finally:
            source.parent.chmod(0o755)
        self.assertFalse(source.exists())
        stop.wait.assert_not_called()
        errors = [call.args[0] for call in log_error.call_args_list]
        self.assertTrue(
            any(f"'{source}'" in line and "source path is empty" in line for line in errors),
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
            _recover(stop, mock.Mock(), mock.Mock())
        warnings = " ".join(call.args[0] for call in log_warning.call_args_list)
        self.assertIn(f"left '{source.parent}' alone", warnings)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")

    def test_a_quick_restart_queues_the_source_the_retry_restores(self) -> None:
        """Round 7, finding 1: after a quick restart the dead run's lock is
        live, so the walk leaves the folder and the backlog's scan does not
        see the file. The source the retry restores is queued for encode
        with the watcher's single-file job - exactly that source, once."""
        source = self._interrupt(self.root / "Title")
        other = self.root / "Title" / "kept.mkv"
        other.write_bytes(b"PRESENT")  # present all along: never re-queued
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        requeue = mock.Mock()
        backlog = mock.Mock()

        def window_passes(seconds: float) -> bool:
            backlog.assert_called_once_with()  # the backlog ran before the wait
            requeue.assert_not_called()
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        _recover(stop, backlog, requeue)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        requeue.assert_called_once_with(source)

    def test_a_failing_backlog_still_lets_the_retry_run_and_queue(self) -> None:
        """Round 10, finding 1: the steps after the walk are guarded one by
        one. A backlog that cannot be enqueued (a locked database) is an
        error naming it, and the held folder is still retried and its source
        restored and queued. The first walk's restore is never queued
        (round 18): the backlog or a resumed job covers it."""
        import sqlite3

        restored_now = self._interrupt(self.root / "Free")
        held_source = self._interrupt(self.root / "Held")
        dead = held_source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        backlog = mock.Mock(side_effect=sqlite3.OperationalError("database is locked"))
        requeue = mock.Mock()

        def window_passes(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "log_error") as log_error:
            _recover(stop, backlog, requeue)
        self.assertEqual(held_source.read_bytes(), b"ORIGINAL")
        self.assertEqual(restored_now.read_bytes(), b"ORIGINAL")
        self.assertEqual(requeue.call_args_list, [mock.call(held_source)])
        errors = " ".join(call.args[0] for call in log_error.call_args_list)
        self.assertIn("boot backlog could not be enqueued: database is locked", errors)

    def test_one_failing_requeue_does_not_cost_the_next_source_its_job(self) -> None:
        first = self._interrupt(self.root / "A")
        second = self._interrupt(self.root / "B")
        dead_locks = [source.parent / ".shrinkray_encode.lock" for source in (first, second)]
        for dead in dead_locks:
            dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        queued: list[Path] = []

        def window_passes(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            for dead in dead_locks:
                os.utime(dead, (long_ago, long_ago))
            return False

        def requeue(movie: Path) -> None:
            if movie == first:
                raise RuntimeError("queue full")
            queued.append(movie)

        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "log_error") as log_error:
            _recover(stop, mock.Mock(), requeue)
        self.assertEqual(queued, [second])
        log_error.assert_called_once()
        self.assertIn(f"could not queue '{first}'", log_error.call_args.args[0])
        self.assertIn("queue full", log_error.call_args.args[0])

    def test_the_worker_and_the_watcher_start_only_after_the_walk(self) -> None:
        """Round 11: encodes and the watcher run beside the walk no more. The
        order is walk, backlog, worker, watcher - so no encode restores a
        file mid-walk unseen and no watcher submission lands ahead of the
        backlog. The walk's restores get no job of their own (round 18)."""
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
                lambda movie: order.append(f"requeue {movie}"),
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
                mock.Mock(),
                start_worker=mock.Mock(side_effect=RuntimeError("no thread")),
                start_watcher=start_watcher,
            )
        start_watcher.assert_called_once_with()
        self.assertEqual(held_source.read_bytes(), b"ORIGINAL")
        self.assertIn("the job worker could not be started: no thread", log_error.call_args.args[0])

    def test_a_source_another_encode_restores_before_the_retry_is_not_queued(self) -> None:
        """Round 19: an encode whose slot takes the held folder once its dead
        lock goes stale restores the file itself (`guard_encodes`), and the
        retry finds nothing to restore. Only the retry's own restores are
        queued: that encode's restore is logged by it, and the file is the
        backlog's (when on) or the operator's - a documented limit."""
        source = self._interrupt(self.root / "Title")
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        requeue = mock.Mock()

        def an_encode_takes_the_folder_first(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            with lock_mod.guard_encodes(source.parent, holder="watch"):
                self.assertEqual(source.read_bytes(), b"ORIGINAL")  # restored here
            return False

        stop = _running()
        stop.wait.side_effect = an_encode_takes_the_folder_first
        _recover(stop, mock.Mock(), requeue)
        requeue.assert_not_called()

    def test_a_resumed_job_that_restores_its_file_before_the_retry_gets_no_second_job(
        self,
    ) -> None:
        """Round 19: the resumed job naming the file reaches it after the dead
        lock went stale, restores it (`restore_interrupted_source`) and
        encodes it. A requeue by the retry would be a second job for the same
        file - one that re-encodes it after a cancel, failure or decline.
        Through the real queue and requeue rule, nothing is queued."""
        from shrinkray.config import Conf

        source = self._interrupt(self.root / "Title")
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        state = AppState(Path(self.tmp.name) / "resumed.db")
        self.addCleanup(state.shutdown)

        def the_resumed_job_restores_it(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            self.assertIsNone(lock_mod.restore_interrupted_source(source, "encode-job"))
            self.assertEqual(source.read_bytes(), b"ORIGINAL")
            return False

        stop = _running()
        stop.wait.side_effect = the_resumed_job_restores_it
        with mock.patch.object(app_module, "load_config", return_value=Conf()):
            _recover(
                stop,
                mock.Mock(),
                lambda movie: app_module._requeue_restored(state, movie, resumed_targets=[source]),
            )
        self.assertEqual(state.queue.queued_jobs(), [])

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
        requeue = mock.Mock()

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
            _recover(stop, mock.Mock(), requeue)
        self.assertEqual(loose.read_bytes(), b"ORIGINAL")
        requeue.assert_called_once_with(loose)
        about_sub = [c for c in log_error.call_args_list if str(staged_only) in c.args[0]]
        self.assertEqual(len(about_sub), 1, log_error.call_args_list)
        self.assertEqual(replace.staging_path_for(staged_only).read_bytes(), b"NEW")
        claimed = [c.args[0] for c in claim.call_args_list]
        self.assertEqual(claimed.count(sub), 1, claimed)  # by the first walk only

    def test_a_source_the_first_walk_restores_is_never_requeued(self) -> None:
        """Round 18: no job runs before the first walk has returned (round
        11), so a backlog or resumed job lists the restored file itself; a
        requeue would be a second job for it."""
        source = self._interrupt(self.root / "Title")
        backlog, requeue = mock.Mock(), mock.Mock()
        _recover(_running(), backlog, requeue)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        backlog.assert_called_once_with()
        requeue.assert_not_called()

    def test_the_retry_queues_its_restored_source_exactly_once(self) -> None:
        """Round 18: the retry's restore is the one the requeue is for - the
        resumed job that named it met the dead run's live lock and was used
        up on a skip. Through the real queue and requeue rule, it is queued
        exactly once."""
        from shrinkray.config import Conf

        source = self._interrupt(self.root / "Title")
        dead = source.parent / ".shrinkray_encode.lock"
        dead.write_text("999999 encode-job deadbeef0000", encoding="ascii")  # fresh
        state = AppState(Path(self.tmp.name) / "retry.db")
        self.addCleanup(state.shutdown)

        def window_passes(seconds: float) -> bool:
            long_ago = time.time() - lock_mod.stale_window_seconds() - 60
            os.utime(dead, (long_ago, long_ago))
            return False

        stop = _running()
        stop.wait.side_effect = window_passes
        with mock.patch.object(app_module, "load_config", return_value=Conf()):
            _recover(
                stop,
                mock.Mock(),
                lambda movie: app_module._requeue_restored(
                    state, movie, resumed_targets=[source.parent]
                ),
            )
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertEqual(
            [job.payload for job in state.queue.queued_jobs()],
            [app_module.watch_encode_job(source).payload],
        )

    def test_a_shutdown_during_the_wait_skips_the_retry(self) -> None:
        source = self._interrupt(self.root / "Title")
        (source.parent / ".shrinkray_encode.lock").write_text("1 watch x", encoding="ascii")
        stop = _running()
        stop.wait.return_value = True
        _recover(stop, mock.Mock(), mock.Mock())
        self.assertFalse(source.exists())

    def test_a_folder_still_held_at_the_retry_is_named_with_the_command(self) -> None:
        source = self._interrupt(self.root / "Title")
        held = lock_mod.acquire_encode_slot(source.parent, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        stop = _running()
        stop.wait.return_value = False
        with mock.patch.object(app_module, "log_warning") as log_warning:
            _recover(stop, mock.Mock(), mock.Mock())
        self.assertTrue(replace.staging_path_for(source).exists())
        warnings = " ".join(call.args[0] for call in log_warning.call_args_list)
        from shrinkray.service import retained_recover_command

        self.assertIn(retained_recover_command(source.parent), warnings)
