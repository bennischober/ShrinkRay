"""Tests for the open failures (issue #799).

The dashboard lists every file whose last failure nothing has settled. The job
history cannot say it: it is pruned, and it names files without their folder.
So the server records a failure per file, every decision about the file clears
it, whoever made it, and a scan drops it with the file.
"""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from shrinkray import db, service
from shrinkray.config import load_config
from shrinkray.engine.lock import EncodeBusyError
from shrinkray.server import app as app_module
from shrinkray.server import jobs
from tests.test_watch_output import _eligible_decision, _encoded, _prediction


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
        total, rows = db.open_failures(self.connection, 100)
        self.assertEqual(total, len(rows))
        return [(Path(row["path"]).relative_to(self.root).as_posix(), row["error"]) for row in rows]


class TestTheRecord(FailuresCase):
    def test_a_new_failure_replaces_the_files_earlier_one(self) -> None:
        for movie, error in ((self.movie, "one"), (self.twin, "two"), (self.movie, "three")):
            db.record_failure(self.connection, movie, "encode", error)
        self.assertEqual(self._open(), [("A/S01E01.mkv", "three"), ("B/S01E01.mkv", "two")])
        # with an id of its own, so a dismissed one shows up again, also when
        # the newest one was cleared
        self.assertEqual([row["id"] for row in db.open_failures(self.connection, 9)[1]], [3, 2])
        db.clear_failure(self.connection, self.movie)
        db.record_failure(self.connection, self.movie, "encode", "four")
        self.assertEqual([row["id"] for row in db.open_failures(self.connection, 9)[1]], [4, 2])

    def test_the_limit_returns_the_newest_and_counts_all(self) -> None:
        for error in ("one", "two"):
            db.record_failure(self.connection, self.movie, "encode", error)
        db.record_failure(self.connection, self.twin, "encode", "three")
        total, rows = db.open_failures(self.connection, 1)
        self.assertEqual((total, [row["error"] for row in rows]), (2, ["three"]))

    def test_what_is_recorded_about_a_file_clears_its_failure(self) -> None:
        """By the server or by a run on the command line: both record through
        these functions. A plan says nothing about an encode that failed."""

        def encode() -> None:
            service.save_encode(self.connection, self.movie, "VMAF>96", "svt_av1", 16, 8)

        def skip() -> None:
            service.save_skip(self.connection, self.movie, "already efficient")

        def plan() -> None:
            service.record_plan(self.connection, self.movie, _prediction(self.movie), load_config())

        for scanned in (False, True):
            for stage, decide, cleared in (
                ("encode", encode, True),
                ("encode", skip, True),
                ("encode", plan, False),
                ("crf-search", encode, True),
                ("crf-search", plan, True),
            ):
                with self.subTest(scanned=scanned, stage=stage, decide=decide.__name__):
                    self.connection.execute("DELETE FROM encodes")
                    self.connection.execute("DELETE FROM plans")
                    self.connection.execute("DELETE FROM files")
                    if scanned:
                        service.ensure_file_row(self.connection, self.movie)
                    db.record_failure(self.connection, self.twin, stage, "the other file")
                    db.record_failure(self.connection, self.movie, stage, "bad")
                    decide()
                    still_open = [] if cleared else [("A/S01E01.mkv", "bad")]
                    self.assertEqual(
                        self._open(), [*still_open, ("B/S01E01.mkv", "the other file")]
                    )

    def test_a_scan_drops_the_failure_with_the_file(self) -> None:
        """A file the library lists keeps it through the grace period; one that
        was never listed, because it could not be read, goes at once."""
        service.ensure_file_row(self.connection, self.movie)
        for movie in (self.movie, self.twin):
            db.record_failure(self.connection, movie, "decision", "bad")
        both = [("B/S01E01.mkv", "bad"), ("A/S01E01.mkv", "bad")]
        there = {str(self.movie), str(self.twin)}
        root = str(self.root)
        # a scan that saw the files, and scans that did not look at them
        db.prune_missing(self.connection, there, scope=root)
        db.prune_missing(self.connection, set(), scope=str(self.root / "C"))
        db.prune_missing(self.connection, set(), only={str(self.root / "C" / "x.mkv")})
        db.prune_missing(self.connection, set(), scope=root, except_paths=[root])
        self.assertEqual(self._open(), both)
        for scan in range(1, db.MISSING_GRACE + 1):
            db.prune_missing(self.connection, set(), scope=root)
            self.assertEqual(self._open(), both[1:] if scan < db.MISSING_GRACE else [])
        db.record_failure(self.connection, self.twin, "decision", "bad")
        db.prune_missing(self.connection, set(), only={str(self.twin)})
        self.assertEqual(self._open(), [])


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
                "no space left",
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

    def test_a_declined_swap_is_a_failure(self) -> None:
        """The encode's record clears the file, and the swap behind it fails."""
        from shrinkray import replace

        replace.retained_path_for(self.movie).write_bytes(b"older")
        self._run(jobs.JobKind.ENCODE, [self.movie])
        ((path, error),) = self._open()
        self.assertEqual(path, "A/S01E01.mkv")
        self.assertIn("the swap was declined", error)

    def test_an_output_name_that_was_taken_is_no_failure(self) -> None:
        """The file at the output path is kept, and the encode discarded: no
        original waits for anything."""
        out = Path(self.tmp.name) / "out"

        def taken(movie, output, *args, **kwargs):
            (out / "A" / "S01E01.mkv").write_bytes(b"theirs")
            return _encoded(movie, output)

        self._run(jobs.JobKind.ENCODE, [self.movie], output_dir=out, encode_with_quality=taken)
        (outcome,) = self.queue.all_jobs()[-1].result["outcomes"]
        self.assertIn("a file appeared at the output path", outcome["error"])
        self.assertEqual(self._open(), [])

    def test_a_file_already_encoded_has_no_open_failure(self) -> None:
        """The run leaves it out without a new record, so nothing else would
        settle a failure that is older than its encode."""
        for movie in (self.movie, self.twin):
            db.record_failure(self.connection, movie, "encode", "bad")
        finished = {"shrinkray.service.finished_movies": lambda *a: {str(self.movie)}}
        self._run(jobs.JobKind.ENCODE, [self.movie], **finished)
        self.assertEqual(self._open(), [("B/S01E01.mkv", "bad")])
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0], 0)

    def test_every_stage_of_a_plan_run_records_its_failure(self) -> None:
        bad = RuntimeError("ffprobe could not read the file")

        def ineligible(movie, *args, **kwargs):
            decision = _eligible_decision(movie)
            decision.eligible, decision.skipped_reason = False, "too short"
            return decision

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
            ("record of a skip", {"decide_quality": ineligible, record: record_fails}, str(bad)),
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

    def test_a_cancelled_encode_is_no_failure(self) -> None:
        def cancelled(movie, output, *args, **kwargs):
            raise jobs.Cancelled()

        self._run(jobs.JobKind.ENCODE, [self.movie], encode_with_quality=cancelled)
        self.assertEqual(self._open(), [])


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

    def test_the_open_failures_come_with_the_jobs(self) -> None:
        """And again when only they have changed: a run on the command line can
        settle one without a job."""

        def poll(etag: str = "") -> dict:
            return self.client.get("/api/snapshot", headers={"If-None-Match": etag}).json()

        body = poll()
        self.assertEqual(body["failures"], {"total": 0, "newest": []})
        with patch.object(app_module, "LISTED_FAILURES", 1):
            for number, movie in enumerate((self.twin, self.movie, self.movie), start=1):
                db.record_failure(self.connection, movie, "encode", f"bad {number}")
                body = poll(body["jobs_etag"])
                self.assertEqual(body["jobs"], [])
                self.assertEqual(
                    body["failures"],
                    {
                        "total": min(number, 2),
                        "newest": [{"id": number, "path": str(movie), "error": f"bad {number}"}],
                    },
                )
            db.clear_failure(self.connection, self.twin)
            body = poll(body["jobs_etag"])
            self.assertEqual(body["failures"]["total"], 1)
        body = poll(body["jobs_etag"])
        self.assertEqual((body["jobs"], body["failures"]), (None, None))
