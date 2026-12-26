"""Tests for the watcher as a thin loop over the job queue (issue #231).

The watcher was a second engine: it wrote no database rows, kept its memory
in an in-process set (a restart re-probed the whole library), never retried a
failure, and never verified. The queue owns the work now; the watcher discovers
and scans, and the app hands it the enqueue seam.
"""

import os
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from shrinkray import db
from shrinkray.engine import watch as watch_mod
from shrinkray.engine.plan import QualityResult
from shrinkray.server import app as app_module
from shrinkray.server import jobs as jobs_mod


def _isolated_lock(stack: ExitStack, tmp) -> None:
    # the lock path AND the pass guard's free-space reading (a busy CI
    # runner's disk dip must not eat a pass - the #303 CI face of #291)
    stack.enter_context(mock.patch.object(watch_mod, "WATCH_LOCK_FILE", Path(tmp) / "watch.lock"))
    stack.enter_context(mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40))


class TestWatcherSeedsItsMemoryFromTheDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.connection = db.connect(self.db_file)
        self.movie = self.root / "one.mkv"
        self.movie.write_bytes(b"x" * 100)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=str(self.movie),
                mtime=self.movie.stat().st_mtime,
                size=self.movie.stat().st_size,
                name="one",
                category="movies",
                # the probe metadata a DECIDED row carries: a stat-only row
                # is no decision (issue #738) and is not the watcher's memory
                # (issue #780)
                codec="h264",
                duration="00:01:00",
                duration_raw=60.0,
            ),
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_a_probed_mkv_row_is_remembered_even_with_no_duration_raw(self) -> None:
        """Issue #780 final-wave finding: a real probed Matroska file carries
        the duration tag and no frame-count tags, so `get_raw_duration`
        returns None for it. `duration_raw` therefore cannot tell a decided
        row from the #738 stat-only row - the probe's `codec` does."""
        mkv = self.root / "real.mkv"
        mkv.write_bytes(b"x" * 64)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=mkv,
                mtime=mkv.stat().st_mtime,
                size=mkv.stat().st_size,
                name="real",
                category="movies",
                codec="h264",
                duration="00:01:31",
                duration_raw=None,
            ),
        )
        known = watch_mod._known_identities_from_db(self.db_file)
        self.assertIn(watch_mod._identity(mkv), known)
        candidates = watch_mod.find_new_movies(self.root, [".mkv"], known)
        self.assertNotIn(mkv, candidates)

    def test_a_stat_only_row_is_no_decision_to_remember(self) -> None:
        """Issue #780 round 1: the #738 stat-only row (no duration) a scan
        writes for a file a copy is still writing must not hide the file
        from the watcher once it has settled - `db.is_unchanged` does not
        accept that row either."""
        young = self.root / "young.mkv"
        young.write_bytes(b"x" * 64)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=young,
                mtime=young.stat().st_mtime,
                size=young.stat().st_size,
                name="young",
                category="movies",
            ),
        )
        known = watch_mod._known_identities_from_db(self.db_file)
        self.assertNotIn(watch_mod._identity(young), known)
        self.assertIn(watch_mod._identity(self.movie), known)
        found = watch_mod.find_new_movies(self.root, [".mkv"], known)
        self.assertEqual(found, [young])

    def test_a_row_that_cannot_be_resolved_is_skipped(self) -> None:
        """Issue #780 round 3: on Python 3.10-3.12 a symlink loop raises
        RuntimeError from Path.resolve(); the watcher's memory skips that row
        instead of crashing the pass."""
        looped = self.root / "looped"
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=looped,
                mtime=1.0,
                size=1,
                name="looped",
                category="movies",
                codec="h264",
                duration="00:00:10",
                duration_raw=10.0,
            ),
        )
        real = Path.resolve

        def resolve(path, strict=False):
            if path.name == "looped":
                raise RuntimeError("Symlink loop from 'looped'")
            return real(path, strict=strict)

        with mock.patch.object(Path, "resolve", resolve):
            known = watch_mod._known_identities_from_db(self.db_file)
        self.assertEqual(known, {watch_mod._identity(self.movie)})

    def test_a_scanned_file_is_not_a_candidate_after_a_restart(self) -> None:
        """The database is the memory: a restart does not re-probe.

        The old shape started from an empty in-process set, so every container
        restart re-derived every decision (hours of CPU on a real library).
        """
        found = watch_mod.find_new_movies(
            self.root, [".mkv"], watch_mod._known_identities_from_db(self.db_file)
        )
        self.assertEqual(found, [])

    def test_a_changed_file_is_a_candidate_again(self) -> None:
        """A changed file is a new question: its mtime/size differ."""
        # the SIZE changes, not just the mtime: inode timestamps are quantized
        # to the kernel's tick (~10 ms on WSL2 and loaded CI runners), so two
        # same-size writes inside one tick carry the SAME mtime and the
        # identity would not change - the flake of issue #291. A rewrite that
        # changes only the mtime within one tick is undetectable by ANY
        # metadata; the watcher's memory contract degrades there, and the
        # test must not depend on the clock having ticked.
        self.movie.write_bytes(b"y" * 140)
        found = watch_mod.find_new_movies(
            self.root, [".mkv"], watch_mod._known_identities_from_db(self.db_file)
        )
        self.assertEqual(found, [self.movie])

    def test_a_restart_seeds_the_watch_loop(self) -> None:
        """The watch loop itself starts with the database's identities."""
        submitted: list = []

        def fake_encode(movie, output, **kwargs):
            raise AssertionError("the encode path must not run when submit is given")

        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "encode_with_quality", side_effect=fake_encode),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
        ):
            _isolated_lock(stack, self.tmp.name)
            with stack:
                watch_mod.watch(
                    [self.root],
                    None,
                    once=True,
                    db_file=self.db_file,
                    submit=lambda movie: (submitted.append(movie), True)[1],
                )
        self.assertEqual(submitted, [], "a scanned file was re-decided after a restart")


class TestWatcherSubmitsToTheQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "meta.db"
        self.connection = db.connect(self.db_file)
        self.movie = self.root / "one.mkv"
        self.movie.write_bytes(b"x" * 100)
        old = time.time() - 3600
        os.utime(self.movie, (old, old))

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_a_stable_candidate_is_scanned_then_submitted(self) -> None:
        """The contract's two halves: scanned into the db, then handed over."""
        submitted: list = []

        def fake_encode(movie, output, **kwargs):
            raise AssertionError("the queue owns the encode; the watcher must not encode")

        def fake_scan(filename, root, config, **kwargs):
            # the scan RECORDS now (issue #574): _scan_into_db's write-back
            # makes the row from the returned data, so the fake returns the
            # full record shape - the old manual upsert stood in for the
            # recording this fix adds, and its comment taught the false
            # claim that process_movie writes the row itself
            from tests.test_watch import _watch_scan_data

            return _watch_scan_data(filename, root), None

        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "encode_with_quality", side_effect=fake_encode),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
            mock.patch.object(watch_mod, "process_movie", side_effect=fake_scan),
        ):
            _isolated_lock(stack, self.tmp.name)
            with stack:
                watch_mod.watch(
                    [self.root],
                    None,
                    once=True,
                    db_file=self.db_file,
                    submit=lambda movie: (submitted.append(movie), True)[1],
                )
        self.assertEqual(submitted, [self.movie])
        row = self.connection.execute(
            "SELECT path FROM files WHERE path = ?", (str(self.movie),)
        ).fetchone()
        self.assertIsNotNone(row)

    def test_no_submit_keeps_the_direct_path(self) -> None:
        """A stateless/test run without the seam encodes directly (unchanged)."""
        encoded: list = []

        def fake_encode(movie, output, **kwargs):
            encoded.append(movie)
            return QualityResult(
                input=movie, output=output, success=False, skipped_reason="no size gain"
            )

        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "encode_with_quality", side_effect=fake_encode),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
        ):
            _isolated_lock(stack, self.tmp.name)
            with stack:
                watch_mod.watch([self.root], None, once=True)
        self.assertEqual(encoded, [self.movie])

    def test_a_failed_scan_stays_eligible(self) -> None:
        """An unreadable file is logged, not submitted, and retried on change."""
        submitted: list = []

        def fake_encode(movie, output, **kwargs):
            raise AssertionError("the encode path must not run")

        stack = ExitStack()
        with (
            mock.patch.object(watch_mod, "encode_with_quality", side_effect=fake_encode),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
            mock.patch.object(watch_mod, "process_movie", return_value=(None, "unreadable")),
        ):
            _isolated_lock(stack, self.tmp.name)
            with stack:
                watch_mod.watch(
                    [self.root],
                    None,
                    once=True,
                    db_file=self.db_file,
                    submit=lambda movie: (submitted.append(movie), True)[1],
                )
        self.assertEqual(submitted, [])


class TestTheWatcherQueuesNoFileAFolderJobAlreadyCovers(unittest.TestCase):
    """Issue #780: a file a queued or running folder job covers is not queued again.

    On first start the boot backlog queues scan, plan and encode over the
    roots while the watcher independently queued one encode job per discovered
    file, so every file ran twice. A RUNNING job covers only the files it
    listed at its start, so a file arriving mid-run must be queued by the
    watcher exactly once (invariant 9).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "library"
        self.root.mkdir()
        self.state = app_module.AppState(Path(self.tmp.name).resolve() / "metadata.db")
        self.addCleanup(self.state.shutdown)

    def _movie(self, category: str) -> Path:
        movie = self.root / category / "movie.mkv"
        movie.parent.mkdir(parents=True, exist_ok=True)
        movie.write_bytes(b"x" * 100)
        old = time.time() - 3600
        os.utime(movie, (old, old))
        return movie

    def _write(self, movie: Path, content: bytes) -> None:
        """New content whose last write is long past."""
        movie.write_bytes(content)
        old = time.time() - 3600
        os.utime(movie, (old, old))

    def _watch_submit(self, output_dir: Path | None = None):
        """The submit seam start_watch hands the watch loop, with watch()
        faked away so no loop runs in the background."""
        captured: dict = {}

        def fake_watch(roots, output, **kwargs):
            captured["submit"] = kwargs["submit"]
            self.left_over = kwargs["left_over"]

        with mock.patch.object(watch_mod, "watch", side_effect=fake_watch):
            app_module.start_watch(self.state, [self.root], output_dir)
        thread = self.state.watch_thread
        assert thread is not None
        thread.join(timeout=10.0)
        return captured["submit"]

    def _watch_pass(self, submit, output_dir: Path | None = None) -> None:
        """One real pass of the watch loop over the library; the scan's probe
        is faked (the temp files are not videos)."""
        from tests.test_watch import _watch_scan_data

        def fake_scan(filename, root, config, **kwargs):
            return _watch_scan_data(filename, root), None

        stack = ExitStack()
        with (
            stack,
            mock.patch.object(watch_mod, "process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=None),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
        ):
            _isolated_lock(stack, self.tmp.name)
            watch_mod.watch(
                [self.root],
                output_dir,
                once=True,
                db_file=self.state.db_file,
                submit=submit,
            )

    def _watcher_jobs(self) -> list:
        return [job for job in self.state.queue.queued_jobs() if job.payload.get("watcher")]

    def test_a_fresh_start_queues_the_backlog_once_with_no_file_beside_it(self) -> None:
        """Acceptance (1): on a fresh database with a small library the queued
        list is the backlog's three jobs and no per-file job."""
        self._movie("Alpha")
        self._movie("Beta")
        self.assertEqual(
            app_module.auto_backlog(self.state, [self.root], enabled=True),
            ["scan", "plan", "encode"],
        )
        self._watch_pass(self._watch_submit())
        queued = self.state.queue.queued_jobs()
        self.assertEqual(
            [(job.kind.value, job.payload["paths"]) for job in queued],
            [
                ("scan", [str(self.root)]),
                ("plan", [str(self.root)]),
                ("encode", [str(self.root)]),
            ],
        )

    def test_a_file_arriving_while_a_folder_job_runs_is_queued_exactly_once(self) -> None:
        """Acceptance (4): a running folder job made its movie list at its
        start, so the watcher queues a file that is not in it once."""
        folder = self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(self.root)], "quality": True},
            )
        )
        self.assertIs(self.state.queue.take_next(), folder)
        self.state.queue.take_on(folder.id, [])
        movie = self._movie("Arrival")
        self._watch_pass(self._watch_submit())
        watcher_jobs = self._watcher_jobs()
        self.assertEqual(len(watcher_jobs), 1, watcher_jobs)
        self.assertEqual(watcher_jobs[0].kind, jobs_mod.JobKind.ENCODE)
        self.assertEqual(watcher_jobs[0].payload["paths"], [str(movie)])

    def _run_folder_job(self, during, payload: dict | None = None) -> None:
        """Runs a folder encode job on the worker and calls `during` while the
        job works on its files, with every decision faked to a skip."""
        job = self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload=payload or {"paths": [str(self.root)], "quality": True},
            )
        )
        taken = self.state.queue.take_next()
        assert taken is not None
        self.assertEqual(taken.id, job.id)
        called: list = []

        def hold(connection, cancel, progress, movie):
            if not called:
                called.append(movie)
                during()
            cancel.set()

        from tests.test_watch import _watch_scan_data

        with (
            mock.patch.object(jobs_mod, "_hold_while_paused", side_effect=hold),
            mock.patch(
                "shrinkray.engine.scan.get_data",
                side_effect=lambda path, config: _watch_scan_data(path, path.parent.parent),
            ),
            mock.patch("shrinkray.engine.scan.has_black_bars", return_value=False),
        ):
            self.state.worker._execute(taken)
        self.assertEqual(len(called), 1, "the job never reached a file")

    def test_a_running_folder_job_covers_the_files_it_listed(self) -> None:
        """Acceptance (1), "queued or running": the watcher first looks while
        the job already runs (it was paused, or the encode window opened), and
        queues neither file the job took on."""
        self._movie("Alpha")
        self._movie("Beta")

        def during() -> None:
            # a watcher that started before the job's scan wrote its rows: a
            # fresh start would know both files from the table
            with mock.patch.object(watch_mod, "_known_identities_from_db", return_value=set()):
                self._watch_pass(self._watch_submit())

        self._run_folder_job(during)
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_running_folder_job_does_not_cover_what_came_after_its_list(self) -> None:
        """A file that arrived after the running job listed its files, or
        changed after the job reached it, is queued: the job never reads it,
        or has read it already."""
        changed = self._movie("Alpha")
        self._movie("Beta")
        arrived: list[Path] = []
        self._folder_job()

        def decide(movie: Path) -> None:
            if movie == changed:
                self._write(changed, b"y" * 140)
                arrived.append(self._movie("Gamma"))
                self._watch_pass(self._watch_submit())

        self._run_next_job(decide)
        self.assertEqual(self._queued_files(), sorted([str(changed), str(arrived[0])]))

    def test_a_listed_file_that_settles_or_changes_before_its_turn_is_decided_once(self) -> None:
        """The job judges a file when it reaches it. One that was still being
        written when the job listed it is whole by then, so the job decides
        it, and the watcher queues nothing beside it."""
        alpha = self._movie("Alpha")
        young, growing = self._movie("Young"), self._movie("Zeta")
        written = time.time() - 10
        os.utime(young, (written, written))
        os.utime(growing, (written, written))
        self._folder_job()
        decided: list[Path] = []

        def decide(movie: Path) -> None:
            decided.append(movie)
            if movie == alpha:
                # the quiet window passes while the job is at the first file
                old = time.time() - 3600
                os.utime(young, (old, old))
                self._write(growing, b"y" * 140)
                self._watch_pass(submit)

        submit = self._watch_submit()
        self._run_next_job(decide)
        self._watch_pass(submit)
        self.assertEqual(decided, [alpha, young, growing])
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_file_the_running_job_found_unfinished_is_queued(self) -> None:
        """The job skips a file that is still being written when it reaches it
        and says a later pass decides it, so that pass must queue it, also
        while the job is still at work."""
        young = self._movie("Alpha")
        self._movie("Beta")
        written = time.time() - 10
        os.utime(young, (written, written))
        self._folder_job()

        def decide(movie: Path) -> None:
            self.assertNotEqual(movie, young)
            # the quiet window has passed since: same mtime, same size
            with mock.patch.object(watch_mod, "STABLE_MIN_AGE", 0.0):
                self._watch_pass(self._watch_submit())

        self._run_next_job(decide)
        self.assertEqual(self._queued_files(), [str(young)])

    def test_a_file_first_seen_after_its_job_decided_it_is_not_queued(self) -> None:
        """The watcher's first pass over a large library can come to a file
        after the folder job has decided it, during the job or after it."""
        alpha, beta = self._movie("Alpha"), self._movie("Beta")
        self._folder_job()
        submit = self._watch_submit()
        during: list[list] = []

        def decide(movie: Path) -> None:
            if movie == beta:
                submit(alpha)
                during.append(self._watcher_jobs())

        self._run_next_job(decide)
        self.assertEqual(during, [[]])
        self.assertTrue(submit(alpha))
        self.assertTrue(submit(beta))
        self.assertEqual(self._watcher_jobs(), [])

    def test_the_cover_check_does_not_walk_the_queue(self) -> None:
        """A first start without the backlog queues one job per file: a check
        that reads every waiting job takes quadratic time in the library."""
        submit = self._watch_submit()
        real = Path.resolve
        resolved: list[Path] = []

        def resolve(path, strict=False):
            resolved.append(path)
            return real(path, strict=strict)

        def cost(movie: Path) -> int:
            resolved.clear()
            with (
                mock.patch.object(Path, "resolve", resolve),
                mock.patch.object(self.state.queue, "queued_jobs", side_effect=AssertionError),
            ):
                self.assertTrue(submit(movie))
            return len(resolved)

        first = cost(self._movie("First"))
        for number in range(20):
            submit(self._movie(f"Other{number}"))
        self.assertEqual(cost(self._movie("Last")), first)

    def test_an_ended_job_covers_nothing(self) -> None:
        """Every way a job ends takes it out of the cover check."""
        movie = self._movie("Alpha")
        queue = self.state.queue
        for end in (
            lambda job: queue.finish(job, {}),
            lambda job: queue.fail(job, "error"),
            queue.mark_cancelled,
            lambda job: queue.cancel(job.id),
        ):
            job = self._folder_job(movie, self.root)
            self.assertEqual(queue.encodes_over(movie), [job, job])
            end(job)
            self.assertEqual(queue.encodes_over(movie), [])
            self.assertEqual((queue._encodes_by_path, queue._encodes), ({}, {}))

    def _stop_during_the_next_job(self) -> list[tuple[str, list[str]]]:
        """A stop signal while the next job is at its first file, one more
        watcher pass before the watcher is stopped too, then the next start.
        Returns the kind and paths of the jobs that start has waiting."""
        from shrinkray.tools.process import Cancelled

        def decide(movie: Path) -> None:
            self.state.request_shutdown()
            raise Cancelled("stopped")

        def stop() -> None:
            self._run_next_job(decide)
            self._movie("Gamma")

        self._watch_passes(stop)
        self.state.shutdown()
        restarted = app_module.AppState(self.state.db_file)
        self.addCleanup(restarted.shutdown)
        restarted.resume_interrupted_jobs()
        return [(job.kind.value, job.payload["paths"]) for job in restarted.queue.queued_jobs()]

    def test_a_folder_job_a_stop_interrupted_covers_its_files_until_the_end(self) -> None:
        """The next start resumes the job, which then decides every file, also
        one that arrived after the interruption."""
        self._movie("Alpha")
        self._movie("Beta")
        self._folder_job()
        self.assertEqual(self._stop_during_the_next_job(), [("encode", [str(self.root)])])

    def test_an_interrupted_job_that_is_not_resumed_again_covers_nothing(self) -> None:
        """At the resume cap nothing will decide the files but their own jobs."""
        movies = [self._movie("Alpha"), self._movie("Beta")]
        folder = self._folder_job()
        self.state.connection.execute(
            "UPDATE jobs SET result = ? WHERE id = ?",
            (f'{{"resume_count": {jobs_mod.MAX_RESUME_ATTEMPTS}}}', folder.id),
        )
        self.state.connection.commit()
        movies.append(self.root / "Gamma" / "movie.mkv")
        self.assertCountEqual(
            self._stop_during_the_next_job(), [("encode", [str(movie)]) for movie in movies]
        )

    def test_a_queued_job_from_before_a_restart_covers_its_files(self) -> None:
        movie = self._movie("Alpha")
        folder = self._folder_job()
        restarted = jobs_mod.JobQueue(self.state.connection)
        self.assertEqual([job.id for job in restarted.encodes_over(movie)], [folder.id])

    def _folder_job(self, *paths: Path) -> jobs_mod.Job:
        return self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(path) for path in paths or (self.root,)], "quality": True},
            )
        )

    def _run_next_job(self, decide) -> None:
        """Runs the next queued job on the worker; `decide(movie)` stands in
        for the decision, and an ordinary return is a file it skips."""
        from tests.test_watch import _watch_scan_data

        def fake_decide(movie, **kwargs):
            decide(movie)
            raise RuntimeError("unreadable")

        taken = self.state.queue.take_next()
        assert taken is not None
        with (
            mock.patch("shrinkray.engine.plan.decide_quality", side_effect=fake_decide),
            mock.patch(
                "shrinkray.engine.scan.get_data",
                side_effect=lambda path, config: _watch_scan_data(path, path.parent.parent),
            ),
            mock.patch("shrinkray.engine.scan.has_black_bars", return_value=False),
        ):
            self.state.worker._execute(taken)

    def _watch_passes(self, *between) -> list[Path]:
        """One watcher that stays up: a pass, then each step followed by a
        pass. Returns the files it scanned."""
        from tests.test_watch import _watch_scan_data

        submit = self._watch_submit()
        steps = list(between)
        scanned: list[Path] = []
        stop = threading.Event()

        def step(seconds, stop_event, waiter=None):
            if steps:
                steps.pop(0)()
            else:
                stop.set()

        def fake_scan(filename, root, config, **kwargs):
            scanned.append(filename)
            return _watch_scan_data(filename, root), None

        stack = ExitStack()
        with (
            stack,
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=step),
            mock.patch.object(watch_mod, "process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=None),
        ):
            _isolated_lock(stack, self.tmp.name)
            watch_mod.watch(
                [self.root],
                None,
                stop_event=stop,
                db_file=self.state.db_file,
                submit=submit,
                left_over=self.left_over,
            )
        return scanned

    def _queued_files(self) -> list[str]:
        return sorted(job.payload["paths"][0] for job in self._watcher_jobs())

    def test_the_files_a_failed_folder_job_did_not_decide_are_queued(self) -> None:
        """A folder job that one file ends leaves the rest undecided: the
        watcher queues that file and the ones behind it, each once, and not
        the one the job was through with."""
        self._movie("Alpha")
        beta, gamma = self._movie("Beta"), self._movie("Gamma")
        folder = self._folder_job()

        def decide(movie: Path) -> None:
            if movie == beta:
                raise ValueError("unexpected")

        scanned = self._watch_passes(
            lambda: self.assertEqual(self._watcher_jobs(), []),
            lambda: self._run_next_job(decide),
            lambda: None,
        )
        job = self.state.queue.get(folder.id)
        assert job is not None
        self.assertEqual(job.state, jobs_mod.JobState.FAILED)
        self.assertEqual(self._queued_files(), [str(beta), str(gamma)])
        self.assertEqual(len(scanned), 3, "a covered file was probed again")

    def test_the_files_a_full_disk_kept_from_the_folder_job_are_queued(self) -> None:
        from shrinkray.tools.process import Cancelled

        alpha, beta = self._movie("Alpha"), self._movie("Beta")
        self._folder_job()

        def decide(movie: Path) -> None:
            raise Cancelled("disk full")

        self._watch_passes(lambda: self._run_next_job(decide))
        self.assertEqual(self._queued_files(), [str(alpha), str(beta)])

    def _restart(self) -> None:
        """The next start on the same database, before its worker and watcher run."""
        self.state.shutdown()
        self.state = app_module.AppState(self.state.db_file)
        self.addCleanup(self.state.shutdown)
        self.state.resume_interrupted_jobs()

    def _fail(self, movie: Path) -> None:
        raise ValueError("unexpected")

    def test_the_files_a_resumed_folder_job_did_not_decide_are_queued(self) -> None:
        """The watcher scanned the files before the restart, so the next start
        takes them for known although no job has decided them."""
        from shrinkray.tools.process import Cancelled

        movies = [self._movie(name) for name in ("Alpha", "Beta", "Gamma")]
        self._folder_job()

        def stop(movie: Path) -> None:
            self.state.request_shutdown()
            raise Cancelled("stopped")

        self._watch_passes(lambda: self._run_next_job(stop))
        self._restart()
        scanned = self._watch_passes(
            lambda: self.assertEqual(self._watcher_jobs(), []),
            lambda: self._run_next_job(self._fail),
            lambda: None,
        )
        self.assertEqual(self._queued_files(), [str(movie) for movie in movies])
        self.assertEqual(scanned, [], "a file with a row was probed again")

    def test_the_files_of_a_job_that_waited_through_a_restart_are_queued(self) -> None:
        """A full disk ends the job, which had not started before the restart."""
        from shrinkray.tools.process import Cancelled

        movies = [self._movie(name) for name in ("Alpha", "Beta", "Gamma")]
        self._folder_job()
        self._watch_passes()
        self._restart()

        def decide(movie: Path) -> None:
            if movie == movies[1]:
                raise Cancelled("disk full")

        self._watch_passes(lambda: self._run_next_job(decide), lambda: None)
        self.assertEqual(self._queued_files(), [str(movie) for movie in movies[1:]])

    def test_a_folder_job_that_fails_before_the_watcher_starts_hands_over_its_files(self) -> None:
        """The worker starts first, and a watcher can be started again later:
        each one is told, and a file that got its job is not queued again."""
        movies = [self._movie(name) for name in ("Alpha", "Beta")]
        self._folder_job()
        self._watch_passes()
        self._restart()
        self._run_next_job(self._fail)
        self._watch_passes(lambda: None)
        self._watch_passes(lambda: None)
        self.assertEqual(self._queued_files(), [str(movie) for movie in movies])
        self._run_next_job(self._fail)  # a file's own job is not repeated
        self._run_next_job(self._fail)
        self._watch_passes(lambda: None)
        self.assertEqual(self._watcher_jobs(), [])

    def test_an_incomplete_file_a_failed_job_left_is_reported_once(self) -> None:
        self._movie("Alpha")
        self._folder_job()
        self._watch_passes()
        self._restart()
        self._run_next_job(self._fail)
        sparse = watch_mod.Stability(young_for=0.0, incomplete="sparse")
        with mock.patch.object(watch_mod, "check_stability", return_value=sparse) as check:
            self._watch_passes(lambda: None, lambda: None)
        self.assertEqual(check.call_count, 1)

    def test_a_folder_job_that_fails_before_it_listed_hands_over_its_files(self) -> None:
        movie = self._movie("Alpha")
        self._folder_job()
        self._watch_passes()
        self._restart()
        with mock.patch.object(jobs_mod, "resolve_movies", side_effect=ValueError("no list")):
            self._run_next_job(lambda movie: None)
        self._watch_passes(lambda: None)
        self.assertEqual(self._queued_files(), [str(movie)])

    def test_a_failed_folder_job_hands_over_no_file_an_earlier_run_decided(self) -> None:
        """A backlog goes through the whole library at every start. A file
        that was replaced since its last outcome is a new question, also when
        the replacement has an old mtime."""
        for name, decided in (
            ("Alpha", "+1 hour"),
            ("Beta", "+1 hour"),
            ("Gamma", "+1 hour"),
            ("Kappa", "+1 hour"),  # discarded: nothing stands for it
            ("Omega", "-30 minutes"),  # replaced since, by a file an hour old
        ):
            movie = self._movie(name)
            stat = movie.stat()
            connection = self.state.connection
            file_id = db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie,
                    mtime=stat.st_mtime,
                    size=stat.st_size,
                    name=name,
                    category=name,
                    codec="h264",
                    duration="00:01:00",
                    duration_raw=60.0,
                ),
            )
            row = db.add_skip(connection, file_id, "no size gain")
            connection.execute(
                "UPDATE encodes SET encoded_at = datetime('now', ?) WHERE id = ?", (decided, row)
            )
            if name == "Gamma":  # encoded into an output folder
                db.complete_encode(connection, row, str(self.root.parent / "out.mkv"))
            if name == "Kappa":
                db.set_encode_output(connection, row, None, "changed")
            connection.commit()
        for ends_at in ("Alpha", "Beta"):
            with self.subTest(ends_at=ends_at):
                self._folder_job()
                target = self.root / ends_at / "movie.mkv"

                def decide(movie: Path, end: Path = target) -> None:
                    if movie == end:
                        raise ValueError("unexpected")

                self._watch_passes(lambda run=decide: self._run_next_job(run))
                self.assertEqual(
                    self._queued_files(),
                    [str(self.root / name / "movie.mkv") for name in (ends_at, "Kappa", "Omega")],
                )
                for job in self._watcher_jobs():
                    self.state.queue.finish(self.state.queue.take_next() or job, {})

    def test_a_job_that_fails_after_a_restart_queues_no_swapped_in_file(self) -> None:
        self._movie("Alpha")
        self._folder_job()
        self._encode_next_job(lambda movie, output: output.write_bytes(b"y" * 50))
        beta = self._movie("Beta")
        self._folder_job()
        self._watch_passes()
        self._restart()
        with mock.patch.object(jobs_mod, "_hold_while_paused", side_effect=ValueError("early")):
            self._run_next_job(lambda movie: None)
        self._watch_passes(lambda: None)
        self.assertEqual(self._queued_files(), [str(beta)])

    def test_no_job_follows_a_folder_job_that_decided_its_files(self) -> None:
        self._movie("Alpha")
        self._movie("Beta")
        self._folder_job()
        self._watch_passes(lambda: self._run_next_job(lambda movie: None), lambda: None)
        self.assertEqual(self._watcher_jobs(), [])

    def test_the_watcher_does_not_resume_a_folder_job_the_operator_cancelled(self) -> None:
        """An operator cancel is never resumed: not of a queued job, and not
        of a running one with files left."""
        self._movie("Alpha")
        self._movie("Beta")
        queued = self._folder_job()
        assert queued.id is not None
        queued_id = queued.id
        self._watch_passes(lambda: self.assertTrue(self.state.queue.cancel(queued_id)))
        self.assertEqual(self._watcher_jobs(), [])

        running = self._folder_job()
        assert running.id is not None
        running_id = running.id
        with mock.patch.object(watch_mod, "_known_identities_from_db", return_value=set()):
            self._watch_passes(
                lambda: self._run_next_job(
                    lambda movie: self.assertTrue(self.state.queue.cancel(running_id))
                )
            )
        job = self.state.queue.get(running_id)
        assert job is not None
        self.assertEqual(job.state, jobs_mod.JobState.CANCELLED)
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_file_that_changes_after_its_folder_job_was_cancelled_is_queued(self) -> None:
        movie = self._movie("Alpha")
        folder = self._folder_job()
        assert folder.id is not None
        folder_id = folder.id

        def change() -> None:
            movie.write_bytes(b"y" * 140)
            old = time.time() - 3600
            os.utime(movie, (old, old))

        self._watch_passes(lambda: self.assertTrue(self.state.queue.cancel(folder_id)), change)
        self.assertEqual(self._queued_files(), [str(movie)])

    def _first_pass(self) -> None:
        """The first pass of a watcher that has not seen any file yet."""
        with mock.patch.object(watch_mod, "_known_identities_from_db", return_value=set()):
            self._watch_pass(self._watch_submit())

    def test_a_cancel_before_the_watcher_saw_the_files_is_not_resumed(self) -> None:
        """The watcher can be far behind the cancel: its first pass probes the
        whole library, and it holds back while paused. What arrives or changes
        after the cancel is a new question."""
        self._movie("Alpha")
        changed = self._movie("Beta")
        folder = self._folder_job()
        assert folder.id is not None
        self.assertTrue(self.state.queue.cancel(folder.id))
        self.assertEqual(self.state.queue.encodes_over(changed), [])
        self._write(changed, b"y" * 140)
        arrived = self._movie("Gamma")
        self._first_pass()
        self.assertEqual(self._queued_files(), [str(changed), str(arrived)])

    def test_a_cancel_of_a_running_job_the_watcher_never_saw_is_not_resumed(self) -> None:
        """The file the job is at and the ones ahead; the poller asks for the
        cancel again until the job ends, and only the first time counts."""
        from shrinkray.tools.process import Cancelled

        self._movie("Alpha")
        changed = self._movie("Beta")
        self._movie("Gamma")
        folder = self._folder_job()
        assert folder.id is not None
        folder_id = folder.id

        def decide(movie: Path) -> None:
            self.assertTrue(self.state.queue.cancel(folder_id))
            self._write(changed, b"y" * 140)
            self.assertTrue(self.state.queue.cancel(folder_id))
            raise Cancelled("stopped")

        self._run_next_job(decide)
        self._first_pass()
        self.assertEqual(self._queued_files(), [str(changed)])

    def test_a_cancel_while_the_job_lists_its_files_is_not_resumed(self) -> None:
        from shrinkray.engine import scan as scan_mod

        self._movie("Alpha")
        folder = self._folder_job()
        assert folder.id is not None
        folder_id = folder.id
        real = scan_mod.find_movies
        cancelled: list[bool] = []

        def listing(*args, **kwargs):
            files = real(*args, **kwargs)
            if not cancelled:
                cancelled.append(True)
                self.assertTrue(self.state.queue.cancel(folder_id))
            return files

        with mock.patch.object(scan_mod, "find_movies", side_effect=listing):
            self._run_next_job(lambda movie: self.fail("the job was cancelled"))
        self._first_pass()
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_cancelled_job_covers_its_files_until_they_are_listed(self) -> None:
        """The walk of a large library takes a while, and the job may end
        before it does: the watcher queues nothing in between."""
        from shrinkray.engine import scan as scan_mod

        movie = self._movie("Alpha")
        queue = self.state.queue
        real = scan_mod.find_movies
        for running in (False, True):
            with self.subTest(running=running):
                folder = self._folder_job()
                assert folder.id is not None
                if running:
                    self.assertIs(queue.take_next(), folder)
                    queue.register_cancel_event(folder.id, threading.Event())
                submit = self._watch_submit()

                def listing(*args, job=folder, ended=running, ask=submit, **kwargs):
                    if ended:
                        queue.mark_cancelled(job)
                    self.assertFalse(ask(movie))
                    return real(*args, **kwargs)

                with mock.patch.object(scan_mod, "find_movies", side_effect=listing):
                    self.assertTrue(queue.cancel(folder.id))
                self.assertEqual(queue.encodes_over(movie), [])
                self.assertTrue(submit(movie))
                self.assertEqual(self._watcher_jobs(), [])

    def test_a_cancelled_jobs_files_that_cannot_be_listed_are_queued(self) -> None:
        """The cancel itself stands, the error is logged, and nothing stays
        covered by a job that is gone."""
        movie = self._movie("Alpha")
        folder = self._folder_job()
        assert folder.id is not None
        with (
            mock.patch("shrinkray.engine.scan.find_movies", side_effect=OSError("gone")),
            mock.patch.object(jobs_mod, "log_error") as logged,
        ):
            self.assertTrue(self.state.queue.cancel(folder.id))
        self.assertIn("gone", logged.call_args.args[0])
        self._first_pass()
        self.assertEqual(self._queued_files(), [str(movie)])

    def test_a_cancelled_job_that_would_refuse_every_file_declines_none(self) -> None:
        """It was queued for an output folder this start does not use, so it
        covered nothing and its cancel says nothing about the files."""
        movie = self._movie("Alpha")
        folder = self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(self.root)], "output_dir": str(self.root.parent / "old")},
            )
        )
        assert folder.id is not None
        self.assertTrue(self.state.queue.cancel(folder.id))
        self._first_pass()
        self.assertEqual(self._queued_files(), [str(movie)])

    def test_a_cancelled_job_with_an_output_folder_declines_no_outside_target(self) -> None:
        inside = self._movie("Alpha")
        link = self._symlink_movie_outside_the_root()
        out = Path(self.tmp.name).resolve() / "out"
        out.mkdir()
        self.state.queue.output_folder = out
        folder = self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(self.root)], "output_dir": str(out)},
            )
        )
        assert folder.id is not None
        self.assertTrue(self.state.queue.cancel(folder.id))
        submit = self._watch_submit(out)
        self.assertTrue(submit(inside))
        self.assertTrue(submit(link))
        self.assertEqual(self._queued_files(), [str(link)])

    def test_a_later_job_over_cancelled_files_takes_them_up_again(self) -> None:
        """A new job over the folder outdates the cancel: what it leaves
        undecided when it fails is queued."""
        alpha = self._movie("Alpha")
        folder = self._folder_job()
        assert folder.id is not None
        self.assertTrue(self.state.queue.cancel(folder.id))
        self._folder_job()

        def decide(movie: Path) -> None:
            raise ValueError("unexpected")

        self._run_next_job(decide)
        self._first_pass()
        self.assertEqual(self._queued_files(), [str(alpha)])

    def test_an_encoded_file_replaced_before_its_turn_is_decided(self) -> None:
        """An encode of an earlier run says nothing about the release that
        took the file's place while the job was at another one."""
        from shrinkray import service

        alpha, beta, gamma = self._movie("Alpha"), self._movie("Beta"), self._movie("Gamma")
        for movie in (beta, gamma):
            db.add_encode(
                self.state.connection,
                service.ensure_file_row(self.state.connection, movie),
                "VMAF>96",
                "svt_av1",
                200,
                movie.stat().st_size,
                50.0,
                output_file=str(movie),
            )
        self._folder_job()
        decided: list[Path] = []

        def decide(movie: Path) -> None:
            decided.append(movie)
            if movie == alpha:
                self._write(beta, b"y" * 140)

        with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True):
            self._run_next_job(decide)
        self.assertEqual(decided, [alpha, beta])
        self._first_pass()
        self.assertEqual(self._watcher_jobs(), [])

    def _encode_next_job(self, encode) -> dict:
        """Runs the next queued job on the worker with every file worth an
        encode; `encode(movie, output)` stands in for it. The swap is real."""
        from tests.test_jobs import _eligible_decision, _prediction
        from tests.test_watch import _watch_scan_data

        def fake_encode(movie, output, **kwargs):
            encode(movie, output)
            stat = movie.stat()
            return QualityResult(
                input=movie,
                output=output,
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.5,
                input_size=stat.st_size,
                input_mtime=stat.st_mtime,
                output_size=output.stat().st_size,
            )

        taken = self.state.queue.take_next()
        assert taken is not None and taken.id is not None
        with (
            mock.patch("shrinkray.engine.plan.decide_quality", side_effect=_eligible_decision),
            mock.patch(
                "shrinkray.engine.plan.search_quality",
                side_effect=lambda movie, *args, **kwargs: _prediction(movie),
            ),
            mock.patch("shrinkray.engine.pipeline.encode_with_quality", fake_encode),
            mock.patch(
                "shrinkray.engine.scan.get_data",
                side_effect=lambda path, config: _watch_scan_data(path, path.parent.parent),
            ),
            mock.patch("shrinkray.engine.scan.has_black_bars", return_value=False),
        ):
            self.state.worker._execute(taken)
        ended = self.state.queue.get(taken.id)
        assert ended is not None and ended.result is not None
        return ended.result

    def test_a_file_whose_folder_another_encoder_holds_gets_one_job_of_its_own(self) -> None:
        """The folder job skips it, so the watcher queues it. Its own job may
        find the folder still held: that must not become a loop."""
        from shrinkray.engine.lock import guard_encodes

        movie = self._movie("Alpha")
        self._folder_job()
        errors: list[str] = []
        queued: list[list[str]] = []

        def run() -> None:
            result = self._encode_next_job(lambda movie, output: self.fail("the folder is held"))
            errors.append(result["outcomes"][0]["error"])

        with guard_encodes(movie.parent, holder="another"):
            self._watch_passes(
                run,
                lambda: queued.append(self._queued_files()),
                run,
                lambda: queued.append(self._queued_files()),
                lambda: queued.append(self._queued_files()),
            )
        self.assertEqual(len(errors), 2)
        for error in errors:
            self.assertIn("another encoder is already using", error)
        self.assertEqual(queued, [[str(movie)], [], []])

    def test_a_busy_file_known_from_before_a_restart_gets_one_job_of_its_own(self) -> None:
        from shrinkray.engine.lock import guard_encodes

        movie = self._movie("Alpha")
        self._folder_job()
        self._watch_passes()
        self._restart()

        def encode(movie: Path, output: Path) -> None:
            raise AssertionError("the folder is held")

        def run() -> None:
            with guard_encodes(movie.parent, holder="other"):
                self._encode_next_job(encode)

        self._watch_passes(
            run, lambda: self.assertEqual(self._queued_files(), [str(movie)]), run, lambda: None
        )
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_file_whose_folder_cannot_be_locked_is_a_recorded_failure(self) -> None:
        """Nobody holds the folder, so a second job would fail the same way:
        the file is on the failure list instead."""
        from shrinkray.engine.lock import EncodeSlotUnavailableError

        movie = self._movie("Alpha")
        self._folder_job()
        with mock.patch(
            "shrinkray.engine.lock.guard_encodes",
            side_effect=EncodeSlotUnavailableError("read-only"),
        ):
            self._encode_next_job(lambda movie, output: self.fail("no slot"))
        self._first_pass()
        self.assertEqual(self._watcher_jobs(), [])
        failures = self.state.connection.execute("SELECT path, error FROM failures").fetchall()
        self.assertEqual([tuple(row) for row in failures], [(str(movie), "read-only")])

    def test_a_swap_during_a_pass_is_no_new_arrival(self) -> None:
        """The pass has listed the original and is still probing another file
        when the folder job swaps the output in."""
        from tests.test_watch import _watch_scan_data

        alpha, beta = self._movie("Alpha"), self._movie("Beta")
        self._folder_job()
        scanned: list[Path] = []

        def fake_scan(filename, root, config, **kwargs):
            if not scanned:
                self._encode_next_job(lambda movie, output: output.write_bytes(b"y" * 50))
            scanned.append(filename)
            return _watch_scan_data(filename, root), None

        stack = ExitStack()
        with (
            stack,
            mock.patch.object(watch_mod, "process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=None),
            # the output is older than the quiet window by then
            mock.patch.object(watch_mod, "STABLE_MIN_AGE", 0.0),
        ):
            _isolated_lock(stack, self.tmp.name)
            watch_mod.watch(
                [self.root],
                None,
                once=True,
                db_file=self.state.db_file,
                submit=self._watch_submit(),
            )
        self.assertEqual((alpha.read_bytes(), beta.read_bytes()), (b"y" * 50, b"y" * 50))
        self.assertEqual(sorted(scanned), [alpha, beta])
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_job_over_two_folders_covers_the_second_while_it_probes_the_first(self) -> None:
        """Probing the first folder can take hours; the job's list holds the
        files of both before it starts."""
        self._movie("Alpha")
        second = self._movie("Beta")
        self._folder_job(self.root / "Alpha", self.root / "Beta")
        listed: list[bool] = []
        from shrinkray.engine import scan as scan_mod

        real_scan = scan_mod.scan_movies

        def probing(path, *args, **kwargs):
            running = self.state.queue.queued_jobs()[0]
            listed.append(self.state.queue._taken_on[0] == running.id)
            listed.append(
                app_module._covering_encode_job(
                    self.state.queue, second, watch_mod._identity(second)
                )
                == running.id
            )
            arrived = self._movie(f"Beta/{path.name}-arrived")
            listed.append(
                app_module._covering_encode_job(
                    self.state.queue, arrived, watch_mod._identity(arrived)
                )
                is None
            )
            return real_scan(path, *args, **kwargs)

        with mock.patch.object(scan_mod, "scan_movies", side_effect=probing):
            self._run_next_job(lambda movie: None)
        self.assertEqual(listed, [True] * 6)

    def test_a_job_that_is_still_listing_covers_what_its_paths_hold(self) -> None:
        """The walk of a large library takes a while, and until it ends the
        job has no list; the watcher waits for it instead of queuing."""
        self._movie("Alpha")
        self._folder_job()
        self.assertIsNotNone(self.state.queue.take_next())
        self._watch_pass(self._watch_submit())
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_queued_encode_over_the_folder_covers_a_nested_file(self) -> None:
        """The folder job's `paths` key names its root; a file below that root
        is covered."""
        self._movie("Alpha")
        self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(self.root)], "quality": True},
            )
        )
        self._watch_pass(self._watch_submit())
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_queued_encode_naming_the_file_covers_it(self) -> None:
        movie = self._movie("Alpha")
        self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(movie)], "quality": True},
            )
        )
        self._watch_pass(self._watch_submit())
        self.assertEqual(self._watcher_jobs(), [])

    def test_a_queued_encode_over_another_folder_does_not_cover_the_file(self) -> None:
        movie = self._movie("Alpha")
        other = Path(self.tmp.name).resolve() / "other"
        other.mkdir()
        self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(other)], "quality": True},
            )
        )
        self._watch_pass(self._watch_submit())
        self.assertEqual([job.payload["paths"] for job in self._watcher_jobs()], [[str(movie)]])

    def test_a_queued_scan_does_not_stand_in_for_the_encode(self) -> None:
        """A scan (or plan) over the root catalogs the file but encodes
        nothing, so the watcher still queues its encode."""
        movie = self._movie("Alpha")
        self.state.queue.enqueue(
            jobs_mod.Job(kind=jobs_mod.JobKind.SCAN, payload={"paths": [str(self.root)]})
        )
        self._watch_pass(self._watch_submit())
        self.assertEqual([job.payload["paths"] for job in self._watcher_jobs()], [[str(movie)]])

    def test_a_symlinked_movie_whose_target_is_outside_the_root_is_covered(self) -> None:
        """Issue #780 round 1: the queued folder job's scan resolves a library
        symlink to its target, so the file is the job's - even when the target
        lies outside every watched root."""
        self._movie("Alpha")
        elsewhere = Path(self.tmp.name).resolve() / "elsewhere"
        elsewhere.mkdir()
        target = elsewhere / "movie.mkv"
        target.write_bytes(b"x" * 100)
        old = time.time() - 3600
        os.utime(target, (old, old))
        link = self.root / "link.mkv"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")
        self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(self.root)], "quality": True},
            )
        )
        self._watch_pass(self._watch_submit())
        self.assertEqual(self._watcher_jobs(), [])

    def _symlink_movie_outside_the_root(self) -> Path:
        elsewhere = Path(self.tmp.name).resolve() / "elsewhere"
        elsewhere.mkdir()
        target = elsewhere / "movie.mkv"
        target.write_bytes(b"x" * 100)
        old = time.time() - 3600
        os.utime(target, (old, old))
        link = self.root / "link.mkv"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")
        return link

    def test_a_symlink_is_not_covered_by_a_queued_job_writing_to_an_output_folder(self) -> None:
        """Issue #780 round 2: with an output folder the folder job's scan
        resolves a library symlink to its target outside the library root,
        which the mirrored layout refuses - the folder job skips that file,
        so the watcher's own per-file job must be queued for it."""
        link = self._symlink_movie_outside_the_root()
        out = Path(self.tmp.name).resolve() / "out"
        out.mkdir()
        self.state.queue.output_folder = out
        self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={
                    "paths": [str(self.root)],
                    "quality": True,
                    "output_dir": str(out),
                },
            )
        )
        self._watch_pass(self._watch_submit(out), out)
        watcher_jobs = self._watcher_jobs()
        self.assertEqual([job.payload["paths"] for job in watcher_jobs], [[str(link)]])
        self.assertEqual(watcher_jobs[0].payload.get("output_dir"), str(out))

    def test_a_job_with_a_stale_output_folder_covers_nothing(self) -> None:
        """Issue #780 round 2: a restored queued encode keeps the output
        folder it was queued with, and a start whose folder differs refuses
        it (`_stale_output_folder`) - the job skips every file, so the
        watcher still queues the file with this start's setting."""
        movie = self._movie("Alpha")
        old_out = Path(self.tmp.name).resolve() / "oldout"
        new_out = Path(self.tmp.name).resolve() / "newout"
        old_out.mkdir()
        new_out.mkdir()
        self.state.queue.output_folder = new_out
        self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={
                    "paths": [str(self.root)],
                    "quality": True,
                    "output_dir": str(old_out),
                },
            )
        )
        self._watch_pass(self._watch_submit(new_out), new_out)
        watcher_jobs = self._watcher_jobs()
        self.assertEqual([job.payload["paths"] for job in watcher_jobs], [[str(movie)]])
        self.assertEqual(watcher_jobs[0].payload.get("output_dir"), str(new_out))

    def test_an_in_place_job_queued_before_the_output_folder_was_set_covers_nothing(self) -> None:
        """Issue #780 round 2: an in-place job is refused when this start
        writes to an output folder ("a writable library would otherwise be
        swapped although the operator asked to leave it alone") - it covers
        nothing, and the watcher queues the file with the output folder."""
        movie = self._movie("Alpha")
        out = Path(self.tmp.name).resolve() / "out"
        out.mkdir()
        self.state.queue.output_folder = out
        self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={"paths": [str(self.root)], "quality": True},
            )
        )
        self._watch_pass(self._watch_submit(out), out)
        watcher_jobs = self._watcher_jobs()
        self.assertEqual([job.payload["paths"] for job in watcher_jobs], [[str(movie)]])
        self.assertEqual(watcher_jobs[0].payload.get("output_dir"), str(out))

    def test_a_queued_job_path_that_cannot_be_resolved_is_skipped(self) -> None:
        """Issue #780 round 3: a payload path whose resolve() raises (a
        symlink loop before Python 3.13) is skipped, not crashing the pass."""
        self._movie("Alpha")
        real = Path.resolve

        def resolve(path, strict=False):
            if path.name == "looped":
                raise RuntimeError("Symlink loop from 'looped'")
            return real(path, strict=strict)

        with mock.patch.object(Path, "resolve", resolve):
            self.state.queue.enqueue(
                jobs_mod.Job(
                    kind=jobs_mod.JobKind.ENCODE,
                    payload={
                        "paths": [str(self.root / "looped"), str(self.root)],
                        "quality": True,
                    },
                )
            )
            self._watch_pass(self._watch_submit())
        self.assertEqual(self._watcher_jobs(), [])

    def test_the_watchers_roots_key_does_not_cover_the_whole_folder(self) -> None:
        """A queued one-file job carries the watched roots in `roots` (issue
        #775); reading that key would hold back every new file forever."""
        first = self._movie("Alpha")
        second = self._movie("Beta")
        seeded = self.state.queue.enqueue(
            jobs_mod.Job(
                kind=jobs_mod.JobKind.ENCODE,
                payload={
                    "paths": [str(first)],
                    "quality": True,
                    "watcher": True,
                    "roots": [str(self.root)],
                },
            )
        )
        self._watch_pass(self._watch_submit())
        new = [job for job in self._watcher_jobs() if job.id != seeded.id]
        self.assertEqual([job.payload["paths"] for job in new], [[str(second)]])


class TestARunningWatcherSeesASwappedFilesNewIdentity(unittest.TestCase):
    """Acceptance (2): the watcher's `known` set is seeded from the files
    table once at start; a swap writes the output's identity into that table,
    and the running watcher sees it on its next pass as a union - never a
    replacement, the set also holds identities that never reach the table."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "library"
        self.root.mkdir()
        self.db_file = Path(self.tmp.name).resolve() / "metadata.db"
        self.connection = db.connect(self.db_file)
        self.addCleanup(self.connection.close)

    def test_no_job_follows_a_swap_the_watcher_lived_through(self) -> None:
        from shrinkray import service
        from tests.test_watch import _watch_scan_data

        movie = self.root / "Filme" / "movie.mkv"
        movie.parent.mkdir()
        movie.write_bytes(b"x" * 200)
        old = time.time() - 3600
        os.utime(movie, (old, old))
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name="movie",
                category="Filme",
                codec="h264",
                duration="00:01:00",
                duration_raw=60.0,
            ),
        )
        submitted: list = []
        stop = threading.Event()
        waits: list = []

        def between_passes(seconds, stop_event, waiter=None):
            waits.append(seconds)
            if len(waits) == 1:
                # the swap lands while the watcher sleeps between two passes
                encoded = Path(self.tmp.name).resolve() / "encoded.mkv"
                encoded.write_bytes(b"y" * 50)
                outcome = service.swap_encode_into_place(self.connection, movie, encoded)
                self.assertTrue(outcome.replaced)
            else:
                (stop_event or stop).set()

        def fake_scan(filename, root, config, **kwargs):
            return _watch_scan_data(filename, root), None

        stack = ExitStack()
        with (
            stack,
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=None),
            mock.patch.object(watch_mod, "STABLE_MIN_AGE", 0.0),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
            mock.patch(
                "shrinkray.engine.scan.get_data",
                side_effect=lambda path, config: _watch_scan_data(path, path.parent.parent),
            ),
            mock.patch("shrinkray.engine.scan.has_black_bars", return_value=False),
        ):
            _isolated_lock(stack, self.tmp.name)
            watch_mod.watch(
                [self.root],
                None,
                once=False,
                poll_interval=0.0,
                stop_event=stop,
                db_file=self.db_file,
                submit=lambda candidate: (submitted.append(candidate), True)[1],
            )
        self.assertEqual(len(waits), 2, waits)
        self.assertEqual(submitted, [], "a swap's output was queued again")

    def test_a_file_another_run_scanned_is_still_queued(self) -> None:
        """A scan is no decision: a `plan --db` or `encode --db` run catalogs
        a file while the watcher holds back (paused, or outside the encode
        window). The log says "Files stay eligible", so the next pass queues
        the file - only a swap's own output is known from its row."""
        from tests.test_watch import _watch_scan_data

        movie = self.root / "Filme" / "arrival.mkv"
        movie.parent.mkdir()
        submitted: list = []
        stop = threading.Event()
        waits: list = []

        def between_passes(seconds, stop_event, waiter=None):
            waits.append(seconds)
            if len(waits) == 1:
                movie.write_bytes(b"x" * 100)
                old = time.time() - 3600
                os.utime(movie, (old, old))
                db.upsert_file(
                    self.connection,
                    db.MovieRecord(
                        path=movie,
                        mtime=movie.stat().st_mtime,
                        size=movie.stat().st_size,
                        name="arrival",
                        category="Filme",
                        codec="h264",
                        duration="00:01:00",
                        duration_raw=60.0,
                    ),
                )
            else:
                (stop_event or stop).set()

        def fake_scan(filename, root, config, **kwargs):
            return _watch_scan_data(filename, root), None

        stack = ExitStack()
        with (
            stack,
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=None),
        ):
            _isolated_lock(stack, self.tmp.name)
            watch_mod.watch(
                [self.root],
                None,
                once=False,
                poll_interval=0.0,
                stop_event=stop,
                db_file=self.db_file,
                submit=lambda candidate: (submitted.append(candidate), True)[1],
            )
        self.assertEqual(submitted, [movie], "a scanned file was taken for a decided one")

    def test_a_stat_only_row_does_not_hide_the_file_once_it_settles(self) -> None:
        """Issue #780 round 1: pass 1 sees the file young (the witness keeps it
        out of `known`); a connection-backed scan writes the #738 stat-only
        row meanwhile; once the file settles, pass 2 must decide it - the row
        is no decision and must not enter `known`."""
        from tests.test_watch import _watch_scan_data

        movie = self.root / "Filme" / "young.mkv"
        movie.parent.mkdir()
        movie.write_bytes(b"x" * 100)
        submitted: list = []
        stop = threading.Event()
        waits: list = []

        def between_passes(seconds, stop_event, waiter=None):
            waits.append(seconds)
            if len(waits) == 1:
                db.upsert_file(
                    self.connection,
                    db.MovieRecord(
                        path=movie,
                        mtime=movie.stat().st_mtime,
                        size=movie.stat().st_size,
                        name="young",
                        category="Filme",
                    ),
                )
                # the clock moves on: the same mtime+size now count as settled
                watch_mod.STABLE_MIN_AGE = 0.0
            else:
                (stop_event or stop).set()

        def fake_scan(filename, root, config, **kwargs):
            return _watch_scan_data(filename, root), None

        stack = ExitStack()
        with (
            stack,
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "process_movie", side_effect=fake_scan),
            mock.patch.object(watch_mod, "probe_duration_seconds", return_value=None),
            mock.patch.object(watch_mod, "STABLE_MIN_AGE", 60.0),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
        ):
            _isolated_lock(stack, self.tmp.name)
            watch_mod.watch(
                [self.root],
                None,
                once=False,
                poll_interval=0.0,
                stop_event=stop,
                db_file=self.db_file,
                submit=lambda candidate: (submitted.append(candidate), True)[1],
            )
        self.assertEqual(len(waits), 2, waits)
        self.assertEqual(
            submitted, [movie], "a stat-only row hid the settled file from the watcher"
        )

    def test_a_file_the_database_never_saw_stays_known_across_passes(self) -> None:
        """The per-pass refresh is a UNION, never a replacement: a file
        decide() skipped (or a stalled download) never reaches the files
        table, and a replacement would re-decide and re-log it every pass."""
        movie = self.root / "Filme" / "short.mkv"
        movie.parent.mkdir()
        movie.write_bytes(b"x" * 20)
        old = time.time() - 3600
        os.utime(movie, (old, old))
        decided: list = []
        stop = threading.Event()
        waits: list = []

        def between_passes(seconds, stop_event, waiter=None):
            waits.append(seconds)
            if len(waits) == 2:
                (stop_event or stop).set()

        def fake_decide(candidate, target_vmaf, encoder):
            decided.append(candidate)
            return "too short"

        stack = ExitStack()
        with (
            stack,
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "decide", side_effect=fake_decide),
            mock.patch.object(watch_mod, "STABLE_MIN_AGE", 0.0),
            mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
        ):
            _isolated_lock(stack, self.tmp.name)
            watch_mod.watch(
                [self.root],
                None,
                once=False,
                poll_interval=0.0,
                stop_event=stop,
                db_file=self.db_file,
                submit=lambda candidate: True,
            )
        self.assertEqual(len(waits), 2, waits)
        self.assertEqual(decided, [movie], "a skipped file the database never saw was re-decided")


if __name__ == "__main__":
    unittest.main()
