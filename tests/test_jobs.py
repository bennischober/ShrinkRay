"""Job queue and API path validation tests. Split from tests/test_shrinkray.py (2026-10-23)."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from shrinkray import db
from shrinkray.engine import pause
from shrinkray.engine import search as engine_search
from shrinkray.server import jobs


def _eligible_decision(movie, **_kwargs):
    """A passing eligibility decision for the stage seams (issue #602)."""
    from types import SimpleNamespace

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


def _prediction(movie, **_kwargs):
    """A passing CRF-search prediction for the stage seams (issue #602)."""
    from types import SimpleNamespace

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
        crf_source="probe",
        encode_seconds=None,
        probe_seconds=None,
        input_width=None,
        input_height=None,
        input_codec=None,
        input_duration=None,
        input_bitrate=None,
        output_bitrate=None,
        input_bit_depth=None,
        tool_versions=None,
    )


class _FlakyCommitOnce:
    """The #660 fault seam: the next gated commit raises once.

    The proxy delegates everything else to the real connection, so the real
    terminal-write ordering runs. The first commit raises before the real commit
    can end the transaction, leaving the terminal UPDATE pending exactly like the
    observed ``SystemError`` (issues #649/#681).
    """

    def __init__(self, real):
        self._real = real
        self._failed = False
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql, *args, **kwargs):
        self.statements.append((sql, args))
        return self._real.execute(sql, *args, **kwargs)

    def commit(self):
        if not self._failed:
            self._failed = True
            raise RuntimeError("the db blinked")
        return self._real.commit()

    def __getattr__(self, name):
        return getattr(self._real, name)


class TestJobs(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.connection = db.connect(Path(self.tmp.name) / "test.db")
        self.queue = jobs.JobQueue(self.connection)

    def tearDown(self):
        self.connection.close()
        self.tmp.cleanup()

    def test_cancel_terminates_running_subprocess(self):
        """The cancel event terminates an in-flight subprocess (regression:
        cancel was only checked between movies, so a long probe or encode
        ran to completion despite the user cancelling)."""
        from shrinkray.tools.process import _run

        cancel = threading.Event()
        # a process that runs until killed (long enough to cancel mid-flight)
        command = ["ping", "-n", "30", "127.0.0.1"] if os.name == "nt" else ["sleep", "30"]
        result: list = []

        def runner():
            result.append(_run(command, cancel=cancel))

        thread = threading.Thread(target=runner)
        thread.start()
        threading.Event().wait(0)  # yield
        import time as _time

        _time.sleep(0.5)  # let the process start
        cancel.set()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "_run did not return after cancel")
        code, err = result[0]
        self.assertEqual(code, -1)
        self.assertIn("cancelled", err)

    def test_check_cancel_raises(self):
        """_check_cancel raises Cancelled when the event is set."""
        from shrinkray.engine.pipeline import _check_cancel
        from shrinkray.tools.process import Cancelled

        _check_cancel(None)  # disabled check never raises
        event = threading.Event()
        _check_cancel(event)  # not set: fine
        event.set()
        with self.assertRaises(Cancelled):
            _check_cancel(event)

    def test_quality_final_encode_always_streams(self):
        """Quality mode's final encode goes through the streamed loop even
        with progress=None (watch mode) - that loop is the disk watchdog;
        a blocking subprocess.run would encode unwatched. A watchdog
        cancellation surfaces as Cancelled with the engine's reason and the
        partial output already removed."""
        import tempfile

        from shrinkray.engine.pipeline import encode_with_quality
        from shrinkray.tools.process import Cancelled

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "in.mkv"
            out = root / "enc" / "in.mkv"
            (root / "enc").mkdir()
            src.write_bytes(b"x" * 8)
            stub = root / "hb_stub.cmd" if os.name == "nt" else root / "hb_stub.sh"
            if os.name == "nt":
                stub.write_bytes(b"@echo off\r\necho Encoding: task 1 of 1, 42.31 %%\r\nexit 0\r\n")
            else:
                stub.write_bytes(b'#!/bin/sh\necho "Encoding: task 1 of 1, 42.31 %"\nexit 0\n')
                stub.chmod(0o755)

            def fake_probe(*args, **kwargs):
                return 20, 95.2, [], None

            with (
                mock.patch("shrinkray.engine.pipeline._probe_movie", side_effect=fake_probe),
                mock.patch("shrinkray.engine.pipeline.find_handbrake", return_value=str(stub)),
                mock.patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=1_000_000),
                self.assertRaises(Cancelled) as ctx,
            ):
                encode_with_quality(src, out, progress=None)
            self.assertIn("disk space", str(ctx.exception))
            # the streamed engine removed the partial output itself
            self.assertFalse(out.exists())

    def test_plan_job_records_plans(self):
        """execute_plan persists each plan decision (the quicksave write
        path): a later encode of the same movie with the same settings
        finds a valid plan and skips probing."""
        from pathlib import Path as _Path
        from types import SimpleNamespace
        from unittest.mock import patch

        movie = _Path(self.tmp.name) / "Some Movie_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)]}))
        fake_result = SimpleNamespace(
            input=movie,
            output=movie,
            success=True,
            target_vmaf=95.0,
            min_saving_percent=15,
            chosen_crf=21,
            achieved_vmaf=95.47,
            probes=[],
            input_size=16,
            output_size=8,
            saved_percent=50.0,
            error=None,
            skipped_reason=None,
            encoder_preset="3",
            probe_encoder_preset="5",
            crop=None,
            crf_range=engine_search.DEFAULT_CRF_RANGE,
            sample_count=3,
            sample_seconds=10.0,
            crop_sample_count=10,
            vmaf_statistic="mean",
            vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
            hdr=False,
            encoder="svt_av1",
            input_mtime=None,  # a duck-typed result without the #436 field
        )
        with (
            patch("shrinkray.engine.plan.decide_quality", return_value=_eligible_decision(movie)),
            patch("shrinkray.engine.plan.search_quality", return_value=fake_result),
            patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            result = jobs.execute_plan(job, self.connection, threading.Event())
        self.assertEqual(result["plans"][0]["state"], "encode")
        row = self.connection.execute(
            "SELECT p.chosen_crf, f.path FROM plans p JOIN files f ON f.id = p.file_id"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["chosen_crf"], 21)
        self.assertEqual(row["path"], str(movie))

    def test_backlog_jobs_ask_the_witness(self):
        """Issue #586: the boot backlog's plan and encode jobs must not
        decide on a file that is not complete. A young file and a stalled
        sparse download - both catalogued by the boot scan - are skipped
        with the witness's reason, neither probed nor encoded, and stay
        eligible: only the settled file reaches the engine."""
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        if sys.platform == "win32":
            # the same guards the witness's own tests use
            # (tests/test_file_stability.py, #586's review)
            self.skipTest("Windows reports no st_blocks")
        root = Path(self.tmp.name)
        young = root / "young.mkv"
        young.write_bytes(b"x" * 64)  # fresh mtime: the witness must hold it back
        sparse = root / "sparse.mkv"
        sparse.write_bytes(b"x" * 4096)
        os.truncate(sparse, 4 * 1024 * 1024)
        os.utime(sparse, (0, 0))
        if sparse.stat().st_blocks * 512 >= sparse.stat().st_size:
            self.skipTest("this filesystem does not create sparse files")
        settled = root / "settled.mkv"
        settled.write_bytes(b"x" * 64)
        os.utime(settled, (0, 0))
        for movie in (young, sparse, settled):
            db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=movie,
                    mtime=movie.stat().st_mtime,
                    size=movie.stat().st_size,
                    name=movie.name,
                    category="Cat",
                ),
            )
        self.connection.commit()
        paths = [str(young), str(sparse), str(settled)]

        # the plan job: the engine sees only the settled file, no plan row
        # is stored for the unsettled ones, and each skip carries the reason
        fake_result = _NS(
            input=settled,
            output=settled,
            success=True,
            target_vmaf=95.0,
            min_saving_percent=15,
            chosen_crf=21,
            achieved_vmaf=95.47,
            probes=[],
            input_size=64,
            output_size=32,
            saved_percent=50.0,
            error=None,
            skipped_reason=None,
            encoder_preset="3",
            probe_encoder_preset="5",
            crop=None,
            crf_range=engine_search.DEFAULT_CRF_RANGE,
            sample_count=3,
            sample_seconds=10.0,
            crop_sample_count=10,
            vmaf_statistic="mean",
            vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
            hdr=False,
            encoder="svt_av1",
            input_mtime=None,  # a duck-typed result without the #436 field
        )
        planned: list[str] = []
        plan_job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": paths}))

        def fake_plan_quality(movie, **kwargs):
            planned.append(movie.name)
            return fake_result

        with (
            _patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan_quality),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
            # the young file reads as young by the frozen clock, not by
            # wall-clock luck (the independent review's closing note): the
            # same freeze the witness's own suite applies around a real
            # mtime (tests/test_file_stability.py) - a loaded CI runner may
            # sit between the fixture write and the job's stat() for more
            # than STABLE_MIN_AGE
            _patch(
                "shrinkray.engine.watch.time.time",
                return_value=young.stat().st_mtime + 5.0,
            ),
        ):
            result = jobs.execute_plan(plan_job, self.connection, threading.Event())
        by_movie = {entry["movie"]: entry for entry in result["plans"]}
        self.assertEqual(planned, ["settled.mkv"], "an unsettled file was probed")
        # "skip", not "skipped": the dashboard matches only "skip" for plan
        # entries (#586's review) - anything else renders as the red failed
        # chip on the Overview and reads as planned on the detail page
        self.assertEqual(by_movie["young.mkv"]["state"], "skip")
        self.assertIn("not complete:", by_movie["young.mkv"]["reason"])
        self.assertIn("last write", by_movie["young.mkv"]["reason"])
        self.assertEqual(by_movie["sparse.mkv"]["state"], "skip")
        self.assertIn("appears incomplete", by_movie["sparse.mkv"]["reason"])
        # neither skip is a decision, and the entries say so (issue #799)
        undecided = {name for name, entry in by_movie.items() if entry.get("undecided")}
        self.assertEqual(undecided, {"young.mkv", "sparse.mkv"})
        self.assertEqual(by_movie["settled.mkv"]["state"], "encode")
        unsettled_rows = self.connection.execute(
            "SELECT COUNT(*) FROM plans p JOIN files f ON f.id = p.file_id WHERE f.path IN (?, ?)",
            (str(young), str(sparse)),
        ).fetchone()[0]
        self.assertEqual(unsettled_rows, 0, "a plan row was recorded for an unsettled file")

        # the encode job: the same witness, ahead of any probe or encode
        encoded: list[str] = []
        encode_job = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": paths, "quality": True})
        )

        def fake_encode_with_quality(movie, *_args, **_kwargs):
            encoded.append(movie.name)
            if movie.name != "settled.mkv":
                raise AssertionError("the mocked engine must not run for an unsettled file")
            from types import SimpleNamespace as _NS

            return _NS(
                success=False,
                skipped_reason="too short",
                input=movie,
                output=movie,
                input_size=movie.stat().st_size,
                output_size=movie.stat().st_size // 2,
                saved_percent=50.0,
                crop=None,
                hdr=False,
                error=None,
                chosen_crf=None,
                achieved_vmaf=None,
            )

        with (
            _patch(
                "shrinkray.engine.pipeline.encode_with_quality",
                side_effect=fake_encode_with_quality,
            ),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
            # the same frozen clock as the plan job above: the witness
            # must still hold the young file back
            _patch(
                "shrinkray.engine.watch.time.time",
                return_value=young.stat().st_mtime + 5.0,
            ),
            _patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: _NS(encoded=False, skipped=True),
            ),
        ):
            result = jobs.execute_encode(encode_job, self.connection, threading.Event())
        outcomes = {entry["movie"]: entry for entry in result["outcomes"]}
        self.assertEqual(encoded, ["settled.mkv"], "an unsettled file was probed or encoded")
        # the text rides "error" like every other skipped outcome of the
        # encode loop, so the movie detail page's hover shows it
        self.assertEqual(outcomes["young.mkv"]["state"], "skipped")
        self.assertIn("not complete:", outcomes["young.mkv"]["error"])
        self.assertEqual(outcomes["sparse.mkv"]["state"], "skipped")
        self.assertIn("appears incomplete", outcomes["sparse.mkv"]["error"])

    def test_a_directory_payloads_unsettled_file_is_never_probed(self):
        """#738's boot-backlog shape end to end: the payload is a DIRECTORY
        (auto_backlog enqueues the root), so resolve_movies runs the real
        scan - and the scan itself must not ffprobe the unsettled file
        either. The catalogue row is stat-only, the job's witness reports the
        wait, and both probe seams (the scan's get_data and the engine's
        plan_quality) see only the settled file."""
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        from shrinkray.engine import search as engine_search

        root = Path(self.tmp.name) / "library"
        root.mkdir()
        young = root / "young.mkv"
        young.write_bytes(b"x" * 64)
        settled = root / "settled.mkv"
        settled.write_bytes(b"x" * 64)
        os.utime(settled, (0, 0))
        scan_probes: list[str] = []
        planned: list[str] = []
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(root)]}))
        fake_result = _NS(
            input=settled,
            output=settled,
            success=True,
            target_vmaf=95.0,
            min_saving_percent=15,
            chosen_crf=21,
            achieved_vmaf=95.47,
            probes=[],
            input_size=64,
            output_size=32,
            saved_percent=50.0,
            error=None,
            skipped_reason=None,
            encoder_preset="3",
            probe_encoder_preset="5",
            crop=None,
            crf_range=engine_search.DEFAULT_CRF_RANGE,
            sample_count=3,
            sample_seconds=10.0,
            crop_sample_count=10,
            vmaf_statistic="mean",
            vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
            hdr=False,
            encoder="svt_av1",
            input_mtime=None,
        )

        def fake_get_data(path, config):
            scan_probes.append(path.name)
            return {
                "codec": "h264",
                "other_codecs": [],
                "bitrate": 12345,
                "duration": "00:00:10",
                "duration_raw": 10.0,
                "fps": 25,
                "aspect_ratio": "16x9",
                "dimensions": {"width": 1920, "height": 1080},
                "audio_languages": "",
                "hdr": 0,
                "bit_depth": 8,
            }

        def fake_plan_quality(movie, **kwargs):
            planned.append(movie.name)
            return fake_result

        with (
            _patch("shrinkray.engine.scan.get_data", side_effect=fake_get_data),
            _patch("shrinkray.engine.scan.has_black_bars", return_value=None),
            _patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan_quality),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
            _patch(
                "shrinkray.engine.watch.time.time",
                return_value=young.stat().st_mtime + 5.0,
            ),
        ):
            result = jobs.execute_plan(job, self.connection, threading.Event())
        self.assertEqual(scan_probes, ["settled.mkv"], "the scan ffprobed the unsettled file")
        self.assertEqual(planned, ["settled.mkv"], "the engine saw an unsettled file")
        by_movie = {entry["movie"]: entry for entry in result["plans"]}
        self.assertEqual(by_movie["young.mkv"]["state"], "skip")
        self.assertIn("not complete:", by_movie["young.mkv"]["reason"])
        row = self.connection.execute(
            "SELECT f.duration_raw FROM files f WHERE f.path = ?", (str(young),)
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["duration_raw"], "the stat-only row was not kept")

    def test_a_plan_job_records_the_per_file_stages(self):
        """Issue #602: a file's pipeline is its own job rows - the decision
        (the gates) and the CRF search - each with its own state and outcome,
        so the Jobs page can follow a file stage by stage."""
        from pathlib import Path as _Path
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Staged Movie_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)]}))
        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch(
                "shrinkray.engine.plan.search_quality",
                return_value=_prediction(movie),
            ),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_plan(job, self.connection, threading.Event(), queue=self.queue)
        rows = self.connection.execute(
            "SELECT kind, state, result FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        self.assertEqual([row["kind"] for row in rows], ["decision", "crf-search"])
        self.assertEqual([row["state"] for row in rows], ["done", "done"])
        self.assertIn('"eligible": true', rows[0]["result"])
        self.assertIn('"crf": 21', rows[1]["result"])

    def test_a_rejected_file_records_no_search_row(self):
        """Issue #602: a decision that rejects the file is the whole pipeline
        for it - the decision row is done with its reason and no search row
        exists (nothing measured, nothing spent)."""
        from pathlib import Path as _Path
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Rejected Movie_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)]}))
        rejected = _NS(
            input=movie,
            eligible=False,
            skipped_reason="too short",
            error="duration 12s is below the 90s minimum",
            identity=_NS(size=16, mtime=None),
            hdr=False,
            encoder="svt_av1",
            crf_range=engine_search.DEFAULT_CRF_RANGE,
            sample_count=3,
            sample_seconds=10.0,
            duration=12.0,
        )
        with (
            _patch("shrinkray.engine.plan.decide_quality", return_value=rejected),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_plan(job, self.connection, threading.Event(), queue=self.queue)
        rows = self.connection.execute(
            "SELECT kind, state, result FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        self.assertEqual([row["kind"] for row in rows], ["decision"])
        self.assertIn('"reason": "too short"', rows[0]["result"])
        # the rejection's plans row is written for real (issue #602): a later
        # encode reuses the verdict instead of re-probing the file
        plan = self.connection.execute(
            "SELECT skipped_reason FROM plans p JOIN files f ON f.id = p.file_id"
        ).fetchone()
        self.assertIsNotNone(plan)
        self.assertEqual(plan["skipped_reason"], "too short")

    def test_a_failed_plan_write_still_encodes(self):
        """Issue #602 review: a plan write that fails must never skip the
        encode - the encode boundary re-plans when nothing is stored."""
        from pathlib import Path as _Path
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Plan Write_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        out_dir = _Path(self.tmp.name) / "out"
        self.queue.output_folder = out_dir  # the folder this start validated
        out_dir.mkdir()
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "paths": [str(movie)],
                    "output_dir": str(out_dir),
                    "quality": True,
                },
            )
        )

        def fake_encode(movie, output, *args, **kwargs):
            output.write_bytes(b"y" * 8)
            return _NS(
                input_size=16,
                output_size=8,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error=None,
                input_mtime=None,
            )

        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch(
                "shrinkray.engine.plan.search_quality",
                return_value=_prediction(movie),
            ),
            _patch(
                "shrinkray.service.record_plan",
                side_effect=RuntimeError("database is locked"),
            ),
            _patch(
                "shrinkray.engine.pipeline.encode_with_quality",
                side_effect=fake_encode,
            ) as engine,
            _patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: _NS(encoded=True, skipped=False, error=None),
            ),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_encode(job, self.connection, threading.Event(), queue=self.queue)
        engine.assert_called_once()
        rows = self.connection.execute(
            "SELECT kind, state FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        self.assertEqual(
            [(row["kind"], row["state"]) for row in rows],
            [("decision", "done"), ("crf-search", "done"), ("encode", "done")],
        )

    def test_a_search_stage_failure_skips_the_file(self):
        """Issue #602 review: a search-stage RuntimeError is a per-file skip -
        the row fails, the folder job continues, and no encode runs."""
        from pathlib import Path as _Path
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Broken Probe_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        out_dir = _Path(self.tmp.name) / "out"
        self.queue.output_folder = out_dir  # the folder this start validated
        out_dir.mkdir()
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "paths": [str(movie)],
                    "output_dir": str(out_dir),
                    "quality": True,
                },
            )
        )
        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch(
                "shrinkray.engine.plan.stored_plan_row",
                return_value=None,
            ),
            _patch(
                "shrinkray.engine.plan.search_quality",
                side_effect=RuntimeError("ffprobe could not read the sample"),
            ),
            _patch(
                "shrinkray.engine.pipeline.encode_with_quality",
                side_effect=AssertionError("a search failure must not encode"),
            ) as engine,
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            result = jobs.execute_encode(job, self.connection, threading.Event(), queue=self.queue)
        engine.assert_not_called()
        rows = self.connection.execute(
            "SELECT kind, state FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        self.assertEqual(
            [(row["kind"], row["state"]) for row in rows],
            [("decision", "done"), ("crf-search", "failed")],
        )
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertIn("ffprobe could not read", result["outcomes"][0]["error"])

    def test_the_real_stored_plan_lookup_matches_a_recorded_plan(self):
        """Issue #602 review: the real `stored_plan_row` must find the plan
        `record_plan` stored - the encode job's reuse depends on it, and a
        patched lookup would hide a fingerprint drift."""
        from pathlib import Path as _Path

        from shrinkray.engine.identity import capture_run_identity
        from shrinkray.engine.plan import Decision, QualityResult, stored_plan_row
        from shrinkray.engine.search import DEFAULT_CRF_RANGE
        from shrinkray.service import record_plan
        from shrinkray.tools.vmaf import vmaf_recipe

        movie = _Path(self.tmp.name) / "Real Plan_t00.mkv"
        movie.write_bytes(b"x" * 16)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        recipe = vmaf_recipe(crop=None, width=1920, height=1080, bit_depth=10)
        stored = QualityResult(
            input=movie,
            output=movie,
            success=True,
            target_vmaf=95.0,
            min_saving_percent=15,
            chosen_crf=21,
            achieved_vmaf=95.4,
            input_size=16,
            output_size=8,
            encoder="svt_av1",
            probe_encoder_preset="5",
            encoder_preset="3",
            crop=None,
            crf_range=DEFAULT_CRF_RANGE,
            sample_count=3,
            sample_seconds=10.0,
            crop_sample_count=10,
            vmaf_recipe=recipe.fingerprint(),
            hdr=False,
            input_mtime=None,
        )
        from shrinkray.config import load_config

        record_plan(self.connection, movie, stored, load_config())
        decision = Decision(
            input=movie,
            eligible=True,
            identity=capture_run_identity(movie),
            hdr=False,
            encoder="svt_av1",
            duration=7200.0,
            width=1920,
            height=1080,
            crf_range=DEFAULT_CRF_RANGE,
            sample_count=3,
            sample_seconds=10.0,
            bit_depth=10,
        )
        self.assertIsNotNone(
            stored_plan_row(
                movie,
                decision,
                target_vmaf=95.0,
                min_saving_percent=15,
                probe_encoder_preset="5",
                crop_sample_count=10,
                db_file=Path(self.tmp.name) / "test.db",
            )
        )

    def test_the_encode_stage_row_reports_the_live_progress(self):
        """Issue #639: the stage rows show the folder job's live progress -
        a row with no events reads "starting..." for the whole stage."""
        from pathlib import Path as _Path
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Live Progress_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        out_dir = _Path(self.tmp.name) / "out"
        out_dir.mkdir()
        bus = jobs.ProgressBus()
        queue = jobs.JobQueue(self.connection, bus)
        queue.output_folder = out_dir  # the folder this start validated
        job = queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "paths": [str(movie)],
                    "output_dir": str(out_dir),
                    "quality": True,
                },
            )
        )

        seen: dict[int, dict] = {}
        folder_events: list[dict] = []

        def fake_search(decision, *args, **kwargs):
            kwargs["progress"](
                {
                    "v": 1,
                    "stage": "crf-search",
                    "file": {
                        "movie": decision.input.name,
                        "path": str(decision.input),
                        "stage": "crf-search",
                        "step": 4,
                        "steps": 7,
                    },
                    "probe": {
                        "index": 1,
                        "count": 3,
                        "crf": 30,
                        "vmaf": 96.1,
                        "predicted_bytes": None,
                        "passed": True,
                    },
                }
            )
            seen.update(bus.latest())
            return _prediction(movie)

        def fake_encode(movie, output, *args, **kwargs):
            kwargs["progress"](
                {
                    "v": 1,
                    "stage": "encode",
                    "file": {
                        "movie": movie.name,
                        "path": str(movie),
                        "stage": "encode",
                        "step": 5,
                        "steps": 7,
                    },
                    "encode": {"percent": 42.5, "fps": 12.3, "avg_fps": 12.1, "eta_seconds": 60},
                }
            )
            # the seed cache drops a row's progress when it finishes, so the
            # event is captured while the encode is still running
            seen.update(bus.latest())
            output.write_bytes(b"y" * 8)
            return _NS(
                input_size=16,
                output_size=8,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error=None,
                input_mtime=None,
            )

        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch(
                "shrinkray.engine.plan.stored_plan_row",
                return_value=None,
            ),
            _patch("shrinkray.engine.plan.search_quality", side_effect=fake_search),
            _patch("shrinkray.service.record_plan", lambda *a, **k: None),
            _patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_encode),
            _patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: _NS(encoded=True, skipped=False, error=None),
            ),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_encode(
                job, self.connection, threading.Event(), progress=folder_events.append, queue=queue
            )
        rows = self.connection.execute(
            "SELECT id, kind, state FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        search_row = next(row for row in rows if row["kind"] == "crf-search")
        encode_row = next(row for row in rows if row["kind"] == "encode")
        # both stage rows receive the engine's events...
        self.assertIn(search_row["id"], seen)
        self.assertEqual(seen[search_row["id"]]["probe"]["vmaf"], 96.1)
        self.assertEqual(seen[search_row["id"]]["stage_job_id"], search_row["id"])
        self.assertIn(encode_row["id"], seen)
        self.assertEqual(seen[encode_row["id"]]["encode"]["percent"], 42.5)
        self.assertEqual(seen[encode_row["id"]]["encode"]["fps"], 12.3)
        self.assertEqual(seen[encode_row["id"]]["stage_job_id"], encode_row["id"])
        # ...and the folder job keeps receiving them too, carrying the stage
        # row's id so the browser model can follow one file (issue #631)
        folder_percents = [event.get("encode", {}).get("percent") for event in folder_events]
        self.assertIn(42.5, folder_percents)
        folder_probes = [event.get("probe") for event in folder_events]
        self.assertTrue(any(p and p.get("vmaf") == 96.1 for p in folder_probes))
        probe_events = [e for e in folder_events if e.get("probe")]
        self.assertEqual(probe_events[0]["stage_job_id"], search_row["id"])
        encode_events = [e for e in folder_events if e.get("encode")]
        self.assertEqual(encode_events[0]["stage_job_id"], encode_row["id"])

    def test_the_plan_path_search_row_reports_the_live_progress(self):
        """Issue #639: the plan job's crf-search row shows the search's live
        progress too - it is usually the longest stage of a plan run."""
        from pathlib import Path as _Path
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Plan Progress_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        bus = jobs.ProgressBus()
        queue = jobs.JobQueue(self.connection, bus)
        job = queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)]}))
        seen: dict[int, dict] = {}

        def fake_search(decision, *args, **kwargs):
            kwargs["progress"](
                {
                    "v": 1,
                    "stage": "crf-search",
                    "file": {
                        "movie": decision.input.name,
                        "path": str(decision.input),
                        "stage": "crf-search",
                        "step": 4,
                        "steps": 7,
                    },
                    "probe": {
                        "index": 1,
                        "count": 3,
                        "crf": 30,
                        "vmaf": 96.1,
                        "predicted_bytes": None,
                        "passed": True,
                    },
                }
            )
            seen.update(bus.latest())
            return _prediction(movie)

        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch("shrinkray.engine.plan.search_quality", side_effect=fake_search),
            _patch("shrinkray.service.record_plan", lambda *a, **k: None),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_plan(job, self.connection, threading.Event(), queue=queue)
        row = self.connection.execute(
            "SELECT id, kind FROM jobs WHERE id > ? AND kind = 'crf-search'", (job.id,)
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn(row["id"], seen)
        self.assertEqual(seen[row["id"]]["probe"]["vmaf"], 96.1)
        self.assertEqual(seen[row["id"]]["stage_job_id"], row["id"])

    def test_a_stored_plan_skips_the_queue_path_search(self):
        """Issue #602: a valid stored plan means the search already ran for
        these bytes, so the encode job must not measure again - the search row
        reports the reuse and the search is never called."""
        from pathlib import Path as _Path
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Reused Plan_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        out_dir = _Path(self.tmp.name) / "out"
        self.queue.output_folder = out_dir  # the folder this start validated
        out_dir.mkdir()
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "paths": [str(movie)],
                    "output_dir": str(out_dir),
                    "quality": True,
                },
            )
        )

        def fake_encode(movie, output, *args, **kwargs):
            output.write_bytes(b"y" * 8)
            return _NS(
                input_size=16,
                output_size=8,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error=None,
                input_mtime=None,
            )

        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch(
                "shrinkray.engine.plan.stored_plan_row",
                return_value={"chosen_crf": 21, "achieved_vmaf": 95.4, "skipped_reason": None},
            ),
            _patch(
                "shrinkray.engine.plan.search_quality",
                side_effect=AssertionError("the search must not run for a stored plan"),
            ) as search,
            _patch(
                "shrinkray.engine.pipeline.encode_with_quality",
                side_effect=fake_encode,
            ),
            _patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: _NS(encoded=True, skipped=False, error=None),
            ),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_encode(job, self.connection, threading.Event(), queue=self.queue)
        search.assert_not_called()
        rows = self.connection.execute(
            "SELECT kind, state, result FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        self.assertEqual(
            [(row["kind"], row["state"]) for row in rows],
            [("decision", "done"), ("crf-search", "done"), ("encode", "done")],
        )
        self.assertIn('"source": "plan"', rows[1]["result"])
        self.assertIn('"measured_at"', rows[1]["result"])

    def test_a_cancel_during_the_encode_marks_its_stage_row_cancelled(self):
        """Issue #602 review: the encode stage row must read cancelled on a
        graceful stop, not failed - the worker marks the folder job cancelled."""
        from pathlib import Path as _Path
        from unittest.mock import patch as _patch

        from shrinkray.tools.process import Cancelled

        movie = _Path(self.tmp.name) / "Cancelled Encode_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        out_dir = _Path(self.tmp.name) / "out"
        self.queue.output_folder = out_dir  # the folder this start validated
        out_dir.mkdir()
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "paths": [str(movie)],
                    "output_dir": str(out_dir),
                    "quality": True,
                },
            )
        )
        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch(
                "shrinkray.engine.plan.search_quality",
                return_value=_prediction(movie),
            ),
            _patch("shrinkray.service.record_plan", lambda *a, **k: None),
            _patch(
                "shrinkray.engine.pipeline.encode_with_quality",
                side_effect=Cancelled("cancelled during the encode"),
            ),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
            self.assertRaises(Cancelled),
        ):
            jobs.execute_encode(job, self.connection, threading.Event(), queue=self.queue)
        rows = self.connection.execute(
            "SELECT kind, state FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        self.assertEqual(
            [(row["kind"], row["state"]) for row in rows],
            [("decision", "done"), ("crf-search", "done"), ("encode", "cancelled")],
        )

    def test_an_encode_job_records_the_three_stages(self):
        """Issue #602: the encode pipeline is three consecutive rows - the
        decision, the CRF search and the encode - so the Jobs page shows each
        stage with its own state and outcome."""
        from pathlib import Path as _Path
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Three Stages_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        out_dir = _Path(self.tmp.name) / "out"
        self.queue.output_folder = out_dir  # the folder this start validated
        out_dir.mkdir()
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "paths": [str(movie)],
                    "output_dir": str(out_dir),
                    "quality": True,
                },
            )
        )

        def fake_encode(movie, output, *args, **kwargs):
            output.write_bytes(b"y" * 8)
            return _NS(
                input_size=16,
                output_size=8,
                chosen_crf=21,
                achieved_vmaf=95.4,
                error=None,
                input_mtime=None,
            )

        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch(
                "shrinkray.engine.plan.search_quality",
                return_value=_prediction(movie),
            ),
            _patch("shrinkray.engine.pipeline.encode_with_quality", fake_encode),
            _patch("shrinkray.service.record_plan", lambda *a, **k: None),
            _patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: _NS(encoded=True, skipped=False, error=None),
            ),
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_encode(job, self.connection, threading.Event(), queue=self.queue)
        rows = self.connection.execute(
            "SELECT kind, state FROM jobs WHERE id > ? ORDER BY id", (job.id,)
        ).fetchall()
        self.assertEqual([row["kind"] for row in rows], ["decision", "crf-search", "encode"])
        self.assertEqual([row["state"] for row in rows], ["done", "done", "done"])

    def test_plan_job_passes_encoder_preset(self):
        """The plan job threads the preset: a payload override wins, the
        config value is the fallback (issue #31: the preset was a constant
        no entry point could override)."""
        from pathlib import Path as _Path
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        movie = _Path(self.tmp.name) / "Preset Movie_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        fake_result = _NS(
            input=movie,
            output=movie,
            success=True,
            target_vmaf=95.0,
            min_saving_percent=15,
            chosen_crf=21,
            achieved_vmaf=95.47,
            probes=[],
            input_size=16,
            output_size=8,
            saved_percent=50.0,
            error=None,
            skipped_reason=None,
            encoder_preset="3",
            probe_encoder_preset="5",
            crop=None,
            crf_range=(14, 32),
            sample_count=3,
            sample_seconds=10.0,
            crop_sample_count=10,
            vmaf_statistic="mean",
            vmaf_recipe="vmaf=2;fmt=yuv420p;hdr=no",
            hdr=False,
            encoder="svt_av1",
        )
        # a payload override reaches the engine...
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.PLAN,
                payload={"paths": [str(movie)], "encoder_preset": "8"},
            )
        )
        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch("shrinkray.engine.plan.search_quality", return_value=fake_result) as fake_plan,
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_plan(job, self.connection, threading.Event())
        self.assertEqual(fake_plan.call_args.kwargs.get("encoder_preset"), "8")
        # ...and without one, the config value does
        job2 = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)]}))
        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch("shrinkray.engine.plan.search_quality", return_value=fake_result) as fake_plan2,
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_plan(job2, self.connection, threading.Event())
        self.assertEqual(fake_plan2.call_args.kwargs.get("encoder_preset"), "5")
        # the probe preset is a separate payload key (issue #22)
        job3 = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.PLAN,
                payload={"paths": [str(movie)], "probe_encoder_preset": "6"},
            )
        )
        with (
            _patch(
                "shrinkray.engine.plan.decide_quality",
                return_value=_eligible_decision(movie),
            ),
            _patch("shrinkray.engine.plan.search_quality", return_value=fake_result) as fake_plan3,
            _patch("shrinkray.server.jobs.cap_threads", return_value=1),
        ):
            jobs.execute_plan(job3, self.connection, threading.Event())
        self.assertEqual(fake_plan3.call_args.kwargs.get("probe_encoder_preset"), "6")

    def test_encode_single_file_payload(self):
        """A per-movie encode payload (a FILE path, as the UI's detail page
        sends) resolves to exactly one movie — regression: execute_encode
        scanned the file as a directory and reported done with 0 outcomes."""
        from pathlib import Path as _Path

        movie = _Path(self.tmp.name) / "Some Movie_t00.mkv"
        movie.write_bytes(b"x" * 16)  # content irrelevant; resolution is mocked
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "paths": [str(movie)],
                    "output_dir": str(_Path(self.tmp.name) / "out"),
                    "quality": True,
                },
            )
        )
        outcomes: list = []

        def fake_encode_with_quality(movie, *args, **kwargs):
            outcomes.append({"movie": movie.name, "state": "encoded"})
            args[0].write_bytes(b"x")  # the engine writes the path it is handed
            from types import SimpleNamespace

            return SimpleNamespace(
                input_size=1, output_size=1, chosen_crf=20, achieved_vmaf=95.0, error=None
            )

        from types import SimpleNamespace
        from unittest.mock import patch

        with (
            patch("shrinkray.engine.plan.decide_quality", side_effect=_eligible_decision),
            patch(
                "shrinkray.engine.plan.search_quality",
                side_effect=lambda movie, *a, **k: _prediction(movie),
            ),
            patch("shrinkray.engine.pipeline.encode_with_quality", fake_encode_with_quality),
            patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: SimpleNamespace(encoded=True, skipped=False),
            ),
        ):
            result = jobs.execute_encode(job, self.connection, threading.Event())
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["movie"], "Some Movie_t00.mkv")
        # the job's recorded outcomes carry the movie through (not empty)
        self.assertEqual(result["outcomes"][0]["movie"], "Some Movie_t00.mkv")

    def test_the_encode_job_resolves_the_probe_windows(self) -> None:
        """The resident ENCODE job resolves the probe windows with the one
        precedence (issue #526): density by default, a configured count when
        set (the reviewer's mutation: reverting this left the file green)."""
        from pathlib import Path as _Path
        from types import SimpleNamespace as _NS
        from unittest.mock import patch as _patch

        from shrinkray.config import Conf

        movie = _Path(self.tmp.name) / "Probe Movie_t00.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=movie.stat().st_size,
                name=movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()
        captured: dict = {}

        def fake_encode(movie_in, output_file, **kwargs):
            captured["sample_every"] = kwargs.get("sample_every")
            captured["sample_count"] = kwargs.get("sample_count")
            output_file.write_bytes(b"x")  # the engine writes the path it is handed
            return _NS(input_size=1, output_size=1, chosen_crf=20, achieved_vmaf=95.0, error=None)

        def run(config):
            # each run encodes afresh: the previous run's output (the
            # recording is faked, so it is no recorded output) is cleared
            for previous in (_Path(self.tmp.name) / "out").rglob("*.mkv"):
                previous.unlink()
            job = self.queue.enqueue(
                jobs.Job(
                    kind=jobs.JobKind.ENCODE,
                    payload={
                        "paths": [str(movie)],
                        "output_dir": str(_Path(self.tmp.name) / "out"),
                        "quality": True,
                    },
                )
            )
            with (
                _patch("shrinkray.engine.plan.decide_quality", side_effect=_eligible_decision),
                _patch(
                    "shrinkray.engine.plan.search_quality",
                    side_effect=lambda movie, *a, **k: _prediction(movie),
                ),
                _patch("shrinkray.engine.pipeline.encode_with_quality", fake_encode),
                _patch(
                    "shrinkray.service.record_quality_results",
                    lambda *a, **k: _NS(encoded=True, skipped=False),
                ),
                _patch("shrinkray.config.load_config", return_value=config),
                _patch("shrinkray.config.refresh_config", return_value=config),
            ):
                jobs.execute_encode(job, self.connection, threading.Event())

        run(Conf())
        self.assertEqual(captured["sample_every"], 240.0)
        self.assertIsNone(captured["sample_count"])
        run(Conf({"quality": {"sample_count": 5}}))
        self.assertEqual(captured["sample_count"], 5)

    def test_an_in_place_job_never_swaps_an_encode_with_a_track_finding(self):
        """Review of #287: the job worker called swap_encode_into_place without
        the encode's verification finding, so a track-losing encode replaced
        the library file. In place (no output_dir), the REAL swap runs here."""
        from pathlib import Path as _Path
        from types import SimpleNamespace
        from unittest.mock import patch

        from shrinkray.engine.plan import QualityResult

        library = _Path(self.tmp.name).resolve() / "lib"
        library.mkdir()
        movie = library / "Some Movie.mkv"
        movie.write_bytes(b"ORIGINAL" * 100)
        job = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": [str(movie)], "quality": True})
        )

        def fake_encode_with_quality(movie, output, *args, **kwargs):
            output.write_bytes(b"NEW")  # smaller: only the finding may decline
            return QualityResult(
                input=movie,
                output=output,
                success=True,
                chosen_crf=20,
                achieved_vmaf=95.0,
                input_size=800,
                output_size=3,
                error="output lost 1 audio track(s)",
            )

        with (
            patch("shrinkray.engine.plan.decide_quality", side_effect=_eligible_decision),
            patch(
                "shrinkray.engine.plan.search_quality",
                side_effect=lambda movie, *a, **k: _prediction(movie),
            ),
            patch("shrinkray.engine.pipeline.encode_with_quality", fake_encode_with_quality),
            patch(
                "shrinkray.service.record_quality_results",
                lambda *a, **k: SimpleNamespace(encoded=True, skipped=False, encode_id=None),
            ),
        ):
            result = jobs.execute_encode(job, self.connection, threading.Event())
        self.assertEqual(movie.read_bytes(), b"ORIGINAL" * 100)
        self.assertEqual(list(library.glob("*.shrinkray-original")), [])
        self.assertEqual(result["outcomes"][0]["state"], "skipped")

    def test_legacy_job_kind_reads_as_legacy(self):
        """A stored row of a removed kind does not crash the history.

        Removing a JobKind member must not make existing databases
        unreadable (issue #37): a user's jobs table keeps 'dedupe' rows
        written by an older build.
        """
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state) VALUES ('dedupe', '{}', 'done')"
        )
        self.connection.commit()
        listed = self.queue.all_jobs()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].kind, jobs.JobKind.LEGACY)
        self.assertEqual(listed[0].kind.value, "legacy")

    def test_queued_legacy_job_is_retired_not_executed(self):
        """A queued row of a removed kind fails at startup instead of hanging.

        The worker loads queued rows when it boots; an unknown kind must
        not raise there (which would stop the app from starting) and must
        not be executed either.
        """
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state) VALUES ('dedupe', '{}', 'queued')"
        )
        self.connection.commit()
        fresh = jobs.JobQueue(self.connection)
        self.assertEqual(fresh.all_jobs()[0].state, jobs.JobState.FAILED)
        self.assertIn("removed in this version", fresh.all_jobs()[0].error or "")
        self.assertIsNone(fresh.take_next())

    def test_enqueue_and_persist(self):
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"path": "D:/Movies"}))
        self.assertIsNotNone(job.id)
        self.assertEqual(job.state, jobs.JobState.QUEUED)
        # persisted => a fresh queue loads it as pending
        fresh = jobs.JobQueue(self.connection)
        self.assertEqual(len(fresh.all_jobs()), 1)
        loaded = fresh.take_next()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.kind, jobs.JobKind.SCAN)
        self.assertEqual(loaded.payload["path"], "D:/Movies")

    def test_take_next_marks_running_and_finish_stores_result(self):
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={}))
        taken = self.queue.take_next()
        self.assertEqual(taken.state, jobs.JobState.RUNNING)
        self.queue.finish(taken, {"plans": []})
        reloaded = self.queue.get(taken.id)
        self.assertEqual(reloaded.state, jobs.JobState.DONE)
        self.assertEqual(reloaded.result, {"plans": []})

    def test_queued_jobs_reads_queued_and_running_rows_from_the_database(self):
        """`queued_jobs()` is the read the #626 boot dedupe keys on: it must
        return the queued rows AND the taken (running) row, with kind and
        payload read back from the database rather than the pending list."""
        scan = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"paths": ["/media/a"]}))
        plan = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": ["/media/a"], "quality": True})
        )
        taken = self.queue.take_next()
        self.assertEqual(taken.id, scan.id)
        pending = self.queue.queued_jobs()
        self.assertEqual(
            [(job.id, job.kind, job.state) for job in pending],
            [
                (scan.id, jobs.JobKind.SCAN, jobs.JobState.RUNNING),
                (plan.id, jobs.JobKind.PLAN, jobs.JobState.QUEUED),
            ],
        )
        self.assertEqual(pending[0].payload, {"paths": ["/media/a"]})
        self.assertEqual(pending[1].payload, {"paths": ["/media/a"], "quality": True})

    def test_queued_jobs_lists_a_stage_row_as_running(self):
        """A per-file stage row is written RUNNING directly (issue #602), so
        the boot dedupe's read must see it as pending work."""
        stage = self.queue.stage(jobs.JobKind.CRF_SEARCH, {"input": "/media/a.mkv"})
        pending = self.queue.queued_jobs()
        self.assertEqual(
            [(job.id, job.kind, job.state) for job in pending],
            [(stage.id, jobs.JobKind.CRF_SEARCH, jobs.JobState.RUNNING)],
        )
        self.assertEqual(pending[0].payload, {"input": "/media/a.mkv"})

    def test_queued_jobs_excludes_cancelled_and_finished_rows(self):
        """Only queued and running rows are pending; a cancelled or finished
        row is history and must not make the boot dedupe keep a stale
        backlog."""
        cancelled = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        self.queue.cancel(cancelled.id)
        finished = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={}))
        taken = self.queue.take_next()
        self.queue.finish(taken, {"plans": []})
        # both rows are still in the database; only their state excludes them
        self.assertEqual(self.queue.get(cancelled.id).state, jobs.JobState.CANCELLED)
        self.assertEqual(self.queue.get(finished.id).state, jobs.JobState.DONE)
        self.assertEqual(self.queue.queued_jobs(), [])

    def test_fail_stores_error(self):
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={}))
        taken = self.queue.take_next()
        self.queue.fail(taken, "boom")
        reloaded = self.queue.get(taken.id)
        self.assertEqual(reloaded.state, jobs.JobState.FAILED)
        self.assertEqual(reloaded.error, "boom")

    def test_progress_never_persists_and_fans_out(self):
        """report_progress publishes to the bus only (regression for the
        DB-as-bus era: the running row's result column stays NULL — the
        database stores no live state — while the seed cache carries the
        latest event for SSE subscribers)."""
        bus = jobs.ProgressBus()
        q = jobs.JobQueue(self.connection, bus=bus)
        q.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={}))
        taken = q.take_next()
        q.report_progress(taken, {"stage": "encode", "percent": 40})
        reloaded = q.get(taken.id)
        self.assertIsNone(reloaded.result)  # nothing persisted
        self.assertEqual(bus.latest().get(taken.id), {"stage": "encode", "percent": 40})
        # a subscriber present BEFORE the publish receives the event
        sid, box, seed = bus.subscribe()
        self.assertEqual(seed, [(taken.id, {"stage": "encode", "percent": 40})])
        q.report_progress(taken, {"stage": "encode", "percent": 60})
        self.assertEqual(box.get_nowait(), (taken.id, {"stage": "encode", "percent": 60}))
        bus.unsubscribe(sid)

    def test_bus_seed_cache_and_late_subscriber(self):
        """The bus seeds late subscribers with the latest event per job and
        forgets jobs on terminal writes (the cache must not grow forever)."""
        bus = jobs.ProgressBus()
        q = jobs.JobQueue(self.connection, bus=bus)
        q.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = q.take_next()
        q.report_progress(taken, {"run": {"done": 2, "total": 7}})
        q.report_progress(taken, {"stage": "encode", "encode": {"percent": 20}})
        sid, _box, seed = bus.subscribe()  # late subscriber
        # the hello seed is the MERGED latest state: the percent tick did not
        # erase the folder counter (issue #631)
        self.assertEqual(
            seed,
            [
                (
                    taken.id,
                    {
                        "run": {"done": 2, "total": 7},
                        "stage": "encode",
                        "encode": {"percent": 20},
                    },
                )
            ],
        )
        # terminal write drops the job from the seed cache
        q.finish(taken, {"movies": 1})
        self.assertEqual(bus.latest(), {})
        bus.unsubscribe(sid)

    def test_bus_mailbox_bounded_drop_oldest(self):
        """A slow consumer's mailbox drops the oldest event instead of
        growing or stalling the producer (progress is replaceable)."""
        bus = jobs.ProgressBus()
        sid, box, _ = bus.subscribe()
        self.addCleanup(bus.unsubscribe, sid)
        for p in range(100):
            bus.publish(1, {"percent": p})
        events = []
        while not box.empty():
            events.append(box.get_nowait())
        self.assertEqual(len(events), jobs.MAILBOX_SIZE)
        # the surviving events are the NEWEST ones
        self.assertEqual(events[-1], (1, {"percent": 99}))
        self.assertEqual(events[0], (1, {"percent": 100 - jobs.MAILBOX_SIZE}))

    def test_cancelled_job_keeps_partial_result(self):
        """A graceful cancel carries the engine's partial result — the UI
        renders outcomes on cancelled encode rows (App.svelte reads
        outcomes from done OR cancelled rows)."""
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={}))
        taken = self.queue.take_next()
        self.queue.mark_cancelled(taken, {"outcomes": [{"movie": "a.mkv", "state": "encoded"}]})
        reloaded = self.queue.get(taken.id)
        self.assertEqual(reloaded.result["outcomes"][0]["movie"], "a.mkv")

    def test_history_pruned_to_retention_cap(self):
        """Terminal writes keep the newest JOB_RETENTION terminated rows and
        hard-delete older ones (the jobs table never had any retention —
        the library side did via prune_missing, this side grew forever).
        Queued/running rows are never touched."""
        from shrinkray.server.jobs import JOB_RETENTION

        total = JOB_RETENTION + 10
        for i in range(total):
            self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": i}))
            taken = self.queue.take_next()
            self.queue.finish(taken, {"n": i})
        # one more, left queued: live rows never prune
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": "keep"}))
        count = self.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        self.assertEqual(count, JOB_RETENTION + 1)
        # the OLDEST terminated rows went: survivors are the newest ids
        oldest = self.connection.execute(
            "SELECT MIN(id) FROM jobs WHERE state = 'done'"
        ).fetchone()[0]
        self.assertEqual(oldest, total - JOB_RETENTION + 1)

    def _write_stage_rows(self, count: int) -> None:
        """Writes ``count`` terminated per-file stage rows the way a folder
        job does (issue #602): through stage() and finish_stage(), one commit
        each, so the retention and window code sees its real input."""
        for i in range(count):
            row = self.queue.stage(
                jobs.JobKind.CRF_SEARCH, {"paths": [f"/m/file-{i}.mkv"], "pipeline": "encode"}
            )
            self.queue.finish_stage(row, {"n": i})

    def test_stage_rows_carry_the_discriminator_and_real_jobs_do_not(self):
        """Issue #799: the stage rows get a real column, not only the payload
        marker the UI and the resume path read — the retention cap and the
        history window must be able to tell the two apart in SQL."""
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": 1}))
        row = self.queue.stage(jobs.JobKind.DECISION, {"paths": ["/m/a.mkv"], "pipeline": "plan"})
        stages = {
            row["id"]: row["stage"]
            for row in self.connection.execute("SELECT id, stage FROM jobs").fetchall()
        }
        self.assertEqual(stages[job.id], 0)
        self.assertEqual(stages[row.id], 1)

    def test_stage_rows_do_not_push_live_rows_out_of_the_window(self):
        """Issue #799, the snapshot's idle mechanism: 300 terminated stage
        rows newer than the running folder job must not push it (or a queued
        job behind them) out of the history window — every running and queued
        row rides along whatever the LIMIT holds, and the newest stage rows
        are still served, within a limit of their own."""
        folder = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": ["/media"]})
        )
        running = self.queue.take_next()
        self.assertEqual(running.id, folder.id)
        self._write_stage_rows(300)
        listed = self.queue.all_jobs(limit=100)
        ids = [j.id for j in listed]
        self.assertIn(folder.id, ids)
        # a queued row behind the stage rows is live work, never history
        queued = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": "next"}))
        ids = [j.id for j in self.queue.all_jobs(limit=100)]
        self.assertIn(queued.id, ids)
        # the stage rows are still served, the newest ones up to the limit:
        # served without a bound, the payload grew with the library (one pass
        # over 5000 files made every snapshot carry 5000 rows)
        stage_rows = [j for j in self.queue.all_jobs(limit=100) if j.payload.get("pipeline")]
        newest = [
            row["id"]
            for row in self.connection.execute(
                "SELECT id FROM jobs WHERE stage = 1 ORDER BY id DESC LIMIT 100"
            )
        ]
        self.assertEqual([j.id for j in stage_rows], newest)

    def test_a_deep_queue_does_not_push_finished_jobs_out_of_the_window(self):
        """Issue #799: queued rows are returned on top of the window, so they
        must not use up its limit - a finished run behind 120 queued jobs
        would vanish with the failure it reports."""
        folder = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": ["/media"]})
        )
        self.queue.take_next()
        for i in range(120):
            self.queue.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={"n": i}))
        self.queue.finish(folder, {"outcomes": [{"movie": "a.mkv", "state": "failed"}]})
        listed = {j.id: j for j in self.queue.all_jobs(limit=100)}
        self.assertEqual(len(listed), 121)
        self.assertEqual(listed[folder.id].result["outcomes"][0]["state"], "failed")

    def test_the_watchers_one_file_jobs_do_not_push_a_folder_run_out(self):
        """Issue #799: on a first start the watcher queues one job per file
        behind the boot backlog's folder run (#780). A hundred of them must
        not delete the only record of what the folder run did."""
        folder = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": ["/media"]})
        )
        files = [
            self.queue.enqueue(
                jobs.Job(
                    kind=jobs.JobKind.ENCODE,
                    payload={"paths": [f"/media/{i}.mkv"], "watcher": True},
                )
            )
            for i in range(150)
        ]
        outcomes = {"outcomes": [{"movie": "a.mkv", "state": "failed"}]}
        for job, result in [(folder, outcomes), *((job, {}) for job in files)]:
            self.assertEqual(self.queue.take_next().id, job.id)
            self.queue.finish(job, result)
        listed = {job.id: job for job in self.queue.all_jobs(limit=100)}
        self.assertEqual(listed[folder.id].result, outcomes)
        # the one-file jobs keep a limit of their own: the newest hundred
        self.assertEqual(sorted(listed)[1:], [job.id for job in files[50:]])
        stored = self.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        self.assertEqual(stored, 101)

    def test_a_file_that_failed_outlasts_the_watchers_jobs_that_worked(self):
        """Issue #799: a failed encode ends its one-file job as done, and so
        does its stage row. That job is the only record of the failure, so a
        hundred new files that worked must not delete it."""

        def outcome(state, error=None):
            return {"outcomes": [{"movie": "a.mkv", "state": state, "error": error}]}

        def one_file(result):
            job = self.queue.enqueue(
                jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": ["/m/a"], "watcher": True})
            )
            self.assertEqual(self.queue.take_next().id, job.id)
            if result is None:
                self.queue.fail(job, "OSError: the mount went away")
            else:
                self.queue.finish(job, result)
            return job.id

        with mock.patch.object(jobs, "JOB_RETENTION", 3):
            # the failures do not push a run out either
            run = self._finished(jobs.JobKind.ENCODE, outcome("encoded"), paths=["/m"])
            failures = [
                one_file(outcome("failed", "HandBrakeCLI exited with 3")),
                one_file(outcome("skipped", "the swap was declined: the source changed")),
                one_file(None),
            ]
            worked = [
                one_file(result)
                for result in (
                    *(outcome("encoded") for _ in range(4)),
                    outcome("skipped", "already efficient"),
                    {},
                )
            ]
            expected = [run, *failures, *worked[-3:]]
            self.assertEqual(sorted(job.id for job in self.queue.all_jobs(limit=3)), expected)
            stored = [row["id"] for row in self.connection.execute("SELECT id FROM jobs")]
            self.assertEqual(sorted(stored), expected)
            # they have a limit too, and a newer failure leaves the others alone
            newest = one_file(outcome("failed", "HandBrakeCLI exited with 3"))
            expected = [run, *failures[1:], *worked[-3:], newest]
            self.assertEqual(sorted(job.id for job in self.queue.all_jobs(limit=3)), expected)
            stored = [row["id"] for row in self.connection.execute("SELECT id FROM jobs")]
            self.assertEqual(sorted(stored), expected)

    def _insert(self, state: str, count: int = 1, *, stage: int = 0, hours: int = 0) -> list[int]:
        """Writes rows that ended `hours` ago and returns their ids."""
        added = [
            self.connection.execute(
                "INSERT INTO jobs (kind, payload, state, stage, finished_at) "
                "VALUES ('encode', '{}', ?, ?, datetime('now', ?))",
                (state, stage, f"-{hours} hours"),
            ).lastrowid
            for _ in range(count)
        ]
        self.connection.commit()
        return [row_id for row_id in added if row_id is not None]

    def test_each_limit_counts_its_own_rows_only(self):
        """Issue #799: the runs, the failed stage rows and the other stage rows
        each have the limit for themselves, however many of the others are
        newer, and whichever way a row ended."""
        ends = ("done", "cancelled", "interrupted")
        with mock.patch.object(jobs, "JOB_RETENTION", 2):
            for state in ends:
                with self.subTest(state=state):
                    self.connection.execute("DELETE FROM jobs")
                    run = self._insert(state)
                    young = self._insert(state, stage=1, hours=23)
                    failed = self._insert("failed", 3, stage=1)
                    live = self._insert("running", 3, stage=1)
                    expected = {*run, *young, *failed[1:], *live}
                    self.assertEqual({job.id for job in self.queue.all_jobs(limit=2)}, expected)
                    runs = self._insert("failed", 2)
                    expected = {*runs, *young, *failed[1:], *live}
                    self.assertEqual({job.id for job in self.queue.all_jobs(limit=2)}, expected)
                    self.queue._prune_history()
                    kept = {row["id"] for row in self.connection.execute("SELECT id FROM jobs")}
                    self.assertEqual(kept, expected)
            self.connection.execute("DELETE FROM jobs")
            self._insert("failed")
            runs = self._insert("done", 2)
            self.queue._prune_history()
            kept = [row["id"] for row in self.connection.execute("SELECT id FROM jobs")]
            self.assertEqual(kept, runs)

    def test_a_stage_row_never_takes_the_results_of_a_run(self):
        """The stage rows are newer than the run they belong to, and a run
        without results has none to leave out."""
        run = self._finished(jobs.JobKind.ENCODE, {"outcomes": ["x" * 400]}, n=0)
        cancelled = self._insert("cancelled")
        stage = self.queue.stage(jobs.JobKind.ENCODE, {"paths": ["/m/a.mkv"], "pipeline": "encode"})
        self.queue.finish_stage(stage, {"encoded": True})
        with mock.patch.object(jobs, "SERVED_RESULT_BYTES", 0):
            self.assertFalse(self.queue.all_jobs()[-2].result_omitted)
        with mock.patch.object(jobs, "SERVED_RESULT_BYTES", 1):
            listed = {job.id: job for job in self.queue.all_jobs()}
        self.assertEqual(sorted(listed), [run, *cancelled, stage.id])
        self.assertEqual(listed[run].result, {"outcomes": ["x" * 400]})

    def _finished(self, kind: jobs.JobKind, result: dict, **payload) -> int:
        """Runs one job to its end and returns its id."""
        run = self.queue.enqueue(jobs.Job(kind=kind, payload=payload))
        self.queue.take_next()
        self.queue.finish(run, result)
        return run.id

    def test_every_run_is_listed_and_only_the_newest_results_of_a_kind_are_sent(self):
        """Issue #799: a run over a large library stores an entry per file. A
        hundred kept runs would put tens of megabytes into every snapshot, so
        an older run comes without them and says so."""
        big = ["x" * 400]
        scan = self._finished(jobs.JobKind.SCAN, {"movies": 1}, n=0)
        plans = [self._finished(jobs.JobKind.PLAN, {"plans": big}, n=n) for n in range(4)]
        encodes = [self._finished(jobs.JobKind.ENCODE, {"outcomes": big}, n=n) for n in range(4)]
        one_file = self._finished(jobs.JobKind.ENCODE, {"outcomes": []}, watcher=True)
        failed = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={"n": 9}))
        self.queue.take_next()
        self.queue.fail(failed, "the mount went away")
        runs = [scan, *plans, *encodes, one_file, failed.id]
        for budget, sent in ((10_000, 4), (600, 2), (1, 1)):
            with (
                self.subTest(budget=budget),
                mock.patch.object(jobs, "SERVED_RESULT_BYTES", budget),
            ):
                listed = {job.id: job for job in self.queue.all_jobs()}
                self.assertEqual(sorted(listed), runs)
                omitted = [i for i, job in listed.items() if job.to_dict()["result_omitted"]]
                self.assertEqual(sorted(omitted), [*plans[: 4 - sent], *encodes[: 4 - sent]])
                for run in runs:
                    stored = self.queue.get(run)
                    self.assertFalse(stored.result_omitted)
                    self.assertEqual(listed[run].result, None if run in omitted else stored.result)

    def test_a_stopped_run_never_takes_the_results_of_the_last_finished_one(self):
        """A stopped run stores a "cancelled" entry for every file it did not
        reach, and keeps them when it is resumed. The overview reads the last
        finished run, so its results stay in the list."""
        done = self._finished(jobs.JobKind.ENCODE, {"outcomes": [{"state": "failed"}]}, n=0)
        unreached = json.dumps({"outcomes": ["x" * 400]})
        with mock.patch.object(jobs, "SERVED_RESULT_BYTES", 1):
            for state in ("cancelled", "interrupted", "queued", "running"):
                with self.subTest(state=state):
                    self.connection.execute(
                        "INSERT INTO jobs (kind, payload, state, result) VALUES ('encode', '{}', ?, ?)",
                        (state, unreached),
                    )
                    self.connection.commit()
                    listed = {job.id: job for job in self.queue.all_jobs()}
                    self.assertFalse(listed[done].result_omitted)
                    self.assertEqual(listed[done].result, {"outcomes": [{"state": "failed"}]})

    def test_the_queue_carries_no_results(self):
        """A resumed run still holds an entry per file from before the stop.
        The queue is sent with every poll, also when nothing has changed."""
        fresh = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": 1}))
        self.connection.execute(
            "INSERT INTO jobs (kind, payload, state, result) VALUES ('encode', '{}', 'running', ?)",
            (json.dumps({"outcomes": ["x" * 400]}),),
        )
        self.connection.commit()
        waiting, resumed = self.queue.queued_jobs()
        self.assertEqual((waiting.id, waiting.result_omitted), (fresh.id, False))
        self.assertEqual((resumed.result, resumed.result_omitted), (None, True))
        self.assertEqual(self.queue.get(resumed.id).result, {"outcomes": ["x" * 400]})

    def test_a_stage_row_past_the_age_window_is_not_served(self):
        """The window ends at the same age as the retention, also when no
        terminal write has pruned the row yet."""
        row = self.queue.stage(jobs.JobKind.ENCODE, {"paths": ["/m/a.mkv"], "pipeline": "encode"})
        self.queue.finish_stage(row, {"encoded": True})
        self.assertEqual([job.id for job in self.queue.all_jobs()], [row.id])
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 25 * 3600))
        self.connection.execute("UPDATE jobs SET finished_at = ? WHERE id = ?", (old, row.id))
        self.connection.commit()
        self.assertEqual(self.queue.all_jobs(), [])

    def test_a_limit_below_one_returns_live_rows_only(self):
        """SQLite reads a negative LIMIT as none, so -1 returned the table."""
        self._write_stage_rows(3)
        done = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": 1}))
        self.queue.take_next()
        self.queue.finish(done, {})
        live = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": 2}))
        for limit in (0, -1):
            with self.subTest(limit=limit):
                self.assertEqual([j.id for j in self.queue.all_jobs(limit=limit)], [live.id])

    def test_a_stage_row_that_ran_past_the_age_window_keeps_its_outcome(self):
        """The age counts from the end: a stage that ran for 25 hours must not
        be deleted by the very write that records what it did."""
        row = self.queue.stage(jobs.JobKind.ENCODE, {"paths": ["/m/a.mkv"], "pipeline": "encode"})
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 25 * 3600))
        self.connection.execute(
            "UPDATE jobs SET created_at = ?, started_at = ? WHERE id = ?", (old, old, row.id)
        )
        self.connection.commit()
        self.queue.finish_stage(row, {"encoded": True})
        self.assertEqual([j.id for j in self.queue.all_jobs()], [row.id])
        self.assertEqual(self.queue.get(row.id).result, {"encoded": True})

    def test_retention_cap_ignores_stage_rows_and_prunes_them_by_age(self):
        """Issue #799: the 100-row retention cap counts real jobs only — a
        finished folder job's row (the only place its per-file outcomes live)
        survives its own 300 stage rows — while the stage rows are pruned by
        age instead: once finished more than 24 h ago they go, younger ones
        remain. The clock is the rows' own finished_at, seeded 25 h back;
        nothing sleeps."""
        for i in range(150):
            self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": i}))
            taken = self.queue.take_next()
            self.queue.finish(taken, {"n": i})
        folder = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": ["/media"]})
        )
        taken = self.queue.take_next()
        self._write_stage_rows(300)
        self.queue.finish(taken, {"movies": 300})

        def real_terminated() -> int:
            return self.connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE stage = 0 AND state = 'done'"
            ).fetchone()[0]

        # the newest 100 REAL terminated rows survive, the folder job among
        # them: its row is newer than every scan and older than its stages
        self.assertEqual(real_terminated(), 100)
        stored = self.queue.get(folder.id)
        self.assertEqual((stored.state.value, stored.result), ("done", {"movies": 300}))
        # every stage row is younger than the age window and still there
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM jobs WHERE stage = 1").fetchone()[0],
            300,
        )

        # 25 hours ago, seeded on the rows themselves: the next terminal
        # write prunes them by age, the 1 h young ones stay
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 25 * 3600))
        self.connection.execute(
            "UPDATE jobs SET finished_at = ? WHERE stage = 1 AND id <= ?",
            (old, folder.id + 50),
        )
        # however they ended, apart from a failure
        for remainder, state in enumerate(("cancelled", "interrupted")):
            self.connection.execute(
                "UPDATE jobs SET state = ? WHERE stage = 1 AND id % 3 = ?", (state, remainder)
            )
        self.connection.commit()
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"n": "tail"}))
        taken = self.queue.take_next()
        self.queue.finish(taken, {"n": "tail"})
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM jobs WHERE stage = 1").fetchone()[0],
            250,
        )
        # the age prune never touches the real rows' cap
        self.assertEqual(real_terminated(), 100)

    def test_a_failed_stage_row_outlives_the_age_window(self):
        """Issue #799: the run calls a file whose decision or search raised
        skipped, so only the stage row says that it failed. It must not go
        with its age, nor with the rows of the files behind it."""
        failed = []
        for i in range(105):
            row = self.queue.stage(
                jobs.JobKind.DECISION, {"paths": [f"/m/bad-{i}.mkv"], "pipeline": "encode"}
            )
            self.queue.fail_stage(row, "ffprobe could not read the file")
            failed.append(row.id)
        self.connection.execute("UPDATE jobs SET finished_at = datetime('now', '-25 hours')")
        self.connection.commit()
        self._write_stage_rows(120)
        # as many as the runs, so a library that cannot be read stays bounded
        newest = failed[-jobs.JOB_RETENTION :]
        stored = self.connection.execute("SELECT id FROM jobs WHERE state = 'failed' ORDER BY id")
        self.assertEqual([row["id"] for row in stored], newest)
        listed = self.queue.all_jobs(limit=100)
        self.assertEqual([j.id for j in listed if j.state.value == "failed"], newest[::-1])
        self.assertEqual(len(listed), 200)

    def test_cancel_queued_job(self):
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        self.assertTrue(self.queue.cancel(job.id))
        reloaded = self.queue.get(job.id)
        self.assertEqual(reloaded.state, jobs.JobState.CANCELLED)
        # the queue no longer hands it out
        self.assertIsNone(self.queue.take_next())

    def test_cancel_running_job_signals_event(self):
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        event = threading.Event()
        self.queue.register_cancel_event(taken.id, event)
        self.assertTrue(self.queue.cancel(taken.id))
        self.assertTrue(event.is_set())
        self.queue.unregister_cancel_event(taken.id)

    def test_a_cancel_request_cancels_a_queued_job_from_the_poller_thread(self):
        """Issue #621: the poller thread reads the terminal UI's request file,
        cancels the queued row and removes the file once the row is terminal."""
        state = Path(self.tmp.name)
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        request = pause.write_cancel_request(state, job.id)
        worker = jobs.JobWorker(self.connection, self.queue, state_dir=state)
        worker._start_cancel_poller()
        try:
            self.assertTrue(worker._cancel_poll_done.wait(5.0), "the poller never ran")
            self.assertEqual(self.queue.get(job.id).state, jobs.JobState.CANCELLED)
            # accepted requests stay for the next poll, which sees the terminal row
            self.assertTrue(request.exists())
            worker._poll_cancel_requests()
            self.assertFalse(request.exists())
        finally:
            worker.stop()

    def test_a_running_cancel_marks_the_job_cancelled_with_its_partial_result(self):
        """Issue #621: a request accepted on a running job sets the engine's
        cancel event; the worker writes the engine's partial result on the row."""
        state = Path(self.tmp.name)
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        worker = jobs.JobWorker(self.connection, self.queue, state_dir=state)
        started = threading.Event()

        def fake_scan(job, connection, cancel, progress=None):
            started.set()
            self.assertTrue(cancel.wait(5.0), "the cancel event was never set")
            return {"cancelled": True, "movies": 0}

        with mock.patch.object(jobs, "execute_scan", side_effect=fake_scan):
            runner = threading.Thread(target=worker._execute, args=(taken,))
            runner.start()
            self.assertTrue(started.wait(5.0), "the job never started")
            request = pause.write_cancel_request(state, taken.id)
            worker._poll_cancel_requests()
            runner.join(timeout=10.0)
        self.assertFalse(runner.is_alive())
        reloaded = self.queue.get(taken.id)
        self.assertEqual(reloaded.state, jobs.JobState.CANCELLED)
        self.assertEqual(reloaded.result, {"cancelled": True, "movies": 0})
        self.assertTrue(request.exists(), "the request stays until the next poll")
        worker._poll_cancel_requests()
        self.assertFalse(request.exists())

    def test_a_take_window_request_is_retained_until_the_job_is_cancellable(self):
        """Issue #621: Queue.cancel returns False in the take window; the
        request must stay on disk and apply when the job is cancellable."""
        state = Path(self.tmp.name)
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        request = pause.write_cancel_request(state, job.id)
        worker = jobs.JobWorker(self.connection, self.queue, state_dir=state)
        # the take window: the in-memory job is RUNNING while the row is QUEUED
        job.state = jobs.JobState.RUNNING
        worker._poll_cancel_requests()
        self.assertTrue(request.exists(), "a take-window request must be retained")
        self.assertEqual(self.queue.get(job.id).state, jobs.JobState.QUEUED)
        job.state = jobs.JobState.QUEUED
        worker._poll_cancel_requests()
        self.assertEqual(self.queue.get(job.id).state, jobs.JobState.CANCELLED)
        self.assertTrue(request.exists(), "the accepted request stays for the next poll")
        worker._poll_cancel_requests()
        self.assertFalse(request.exists())

    def test_a_request_accepted_on_a_running_job_stays_during_the_unwind(self):
        """Issue #621: a kill during the unwind must not lose the operator's
        intent - the request stays while the row is still RUNNING."""
        state = Path(self.tmp.name)
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        event = threading.Event()
        self.queue.register_cancel_event(taken.id, event)
        try:
            worker = jobs.JobWorker(self.connection, self.queue, state_dir=state)
            request = pause.write_cancel_request(state, taken.id)
            worker._poll_cancel_requests()
            self.assertTrue(event.is_set())
            self.assertEqual(self.queue.get(taken.id).state, jobs.JobState.RUNNING)
            self.assertTrue(request.exists(), "the request was lost during the unwind")
        finally:
            self.queue.unregister_cancel_event(taken.id)

    def test_stale_cancel_requests_are_ignored_or_removed(self):
        """Issue #621: a non-integer filename is ignored without raising; a
        request for a finished job is removed."""
        state = Path(self.tmp.name)
        finished = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        self.queue.finish(taken, {"plans": []})
        folder = state / pause.CANCEL_REQUESTS
        request = pause.write_cancel_request(state, finished.id)
        stray = folder / "not-an-id"
        stray.write_text("junk")
        worker = jobs.JobWorker(self.connection, self.queue, state_dir=state)
        worker._poll_cancel_requests()
        self.assertFalse(request.exists())
        self.assertTrue(stray.exists(), "an invalid filename is ignored, not removed")

    def test_the_poller_survives_a_commit_failure_and_keeps_consuming(self):
        """Issue #621: a dead poller silently ends the cancel surface, so one
        failed request is logged and the next request is still consumed."""
        state = Path(self.tmp.name)
        first = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        second = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        pause.write_cancel_request(state, first.id)
        pause.write_cancel_request(state, second.id)
        worker = jobs.JobWorker(self.connection, self.queue, state_dir=state)

        class _FlakyCommit:
            def __init__(self, real):
                self._real = real
                self._failed = False

            def execute(self, *args, **kwargs):
                return self._real.execute(*args, **kwargs)

            def commit(self):
                if not self._failed:
                    self._failed = True
                    raise RuntimeError("the db blinked")
                return self._real.commit()

            def __getattr__(self, name):
                return getattr(self._real, name)

        with (
            mock.patch.object(self.queue, "_connection", _FlakyCommit(self.queue._connection)),
            mock.patch.object(jobs, "log_error") as log_error,
        ):
            worker._start_cancel_poller()
            try:
                self.assertTrue(worker._cancel_poll_done.wait(5.0), "the poller never ran")
            finally:
                worker.stop()
        self.assertEqual(self.queue.get(first.id).state, jobs.JobState.QUEUED)
        self.assertEqual(self.queue.get(second.id).state, jobs.JobState.CANCELLED)
        self.assertTrue(log_error.called, "the failed request was not logged")
        self.assertIsNotNone(worker._cancel_thread)
        self.assertFalse(worker._cancel_thread.is_alive())

    def test_stop_joins_the_cancel_poller_before_the_database_closes(self):
        """Issue #621: the poller is joined before the caller closes the
        database, so a late cancel write cannot race the close."""
        from shrinkray.server import app as app_module

        root = Path(self.tmp.name)
        real_connection = db.connect(root / "metadata.db")
        probe: dict = {}

        class _CloseProbe:
            def __init__(self, real):
                self._real = real

            def close(self):
                probe["poller_alive"] = (
                    state.worker._cancel_thread.is_alive()
                    if state.worker._cancel_thread is not None
                    else None
                )
                self._real.close()

            def __getattr__(self, name):
                return getattr(self._real, name)

        proxy = _CloseProbe(real_connection)
        with mock.patch.object(app_module.db, "connect", return_value=proxy):
            state = app_module.AppState(root / "metadata.db")
        # the worker must not take the seeded job: the poller is the subject
        state.queue.take_next = mock.Mock(return_value=None)
        job = state.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        pause.write_cancel_request(root, job.id)
        state.worker.start()
        self.assertTrue(state.worker._cancel_poll_done.wait(5.0), "the poller never ran")
        state.shutdown()
        self.assertIsNotNone(state.worker._cancel_thread)
        self.assertFalse(state.worker._cancel_thread.is_alive())
        self.assertIs(probe.get("poller_alive"), False, "the poller was alive at the close")

    def test_worker_executes_job(self):
        payload = {"path": str(Path(self.tmp.name) / "movies")}
        (Path(self.tmp.name) / "movies").mkdir()
        # a junk file: the scan handles it as an error, but the job succeeds
        # (aged, or the witness holds it back before the probe can error -
        # issue #738's scan change)
        junk = Path(self.tmp.name) / "movies" / "x.mkv"
        junk.write_bytes(b"junk")
        os.utime(junk, (0, 0))
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload=payload))
        worker = jobs.JobWorker(self.connection, self.queue)
        worker._execute(job)  # direct execution => deterministic, no thread wait
        reloaded = self.queue.get(job.id)
        self.assertEqual(reloaded.state, jobs.JobState.DONE)
        self.assertEqual(reloaded.result["movies"], 1)
        self.assertGreaterEqual(len(reloaded.result["errors"]), 1)

    def test_worker_records_terminal_state_for_missing_path(self):
        # a nonexistent path inside a real temp dir: the scan finds nothing,
        # so posix completes with zero outcomes (windows may raise while
        # scanning instead) - the worker must reach a terminal state either
        # way. Real paths only: a drive-letter literal ('Z:/out') is absolute
        # on windows but RELATIVE on posix, where the job engine created a
        # literal 'Z:' directory in the caller's working tree (issue #38)
        root = Path(self.tmp.name)
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "path": str(root / "nowhere"),
                    "output_dir": str(root / "out"),
                    "quality": True,
                },
            )
        )
        worker = jobs.JobWorker(self.connection, self.queue)
        worker._execute(job)
        reloaded = self.queue.get(job.id)
        self.assertIn(reloaded.state, (jobs.JobState.FAILED, jobs.JobState.DONE))
        if reloaded.state == jobs.JobState.FAILED:
            self.assertIn("FileNotFoundError", reloaded.error)

    def test_worker_captures_engine_crash_as_failure(self):
        # deterministic crash: an engine exception must be caught by the
        # worker and recorded as a terminal FAILED state (never propagated,
        # never left RUNNING). On posix the missing-path case above completes
        # cleanly, so this is the only test of the crash path on every platform
        root = Path(self.tmp.name)
        self.queue.output_folder = root / "out"  # the folder this start validated
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "path": str(root / "movies"),
                    "output_dir": str(root / "out"),
                    "quality": True,
                },
            )
        )
        worker = jobs.JobWorker(self.connection, self.queue)
        with mock.patch(
            "shrinkray.server.jobs.resolve_movies", side_effect=RuntimeError("engine exploded")
        ):
            worker._execute(job)  # must not raise
        reloaded = self.queue.get(job.id)
        self.assertEqual(reloaded.state, jobs.JobState.FAILED)
        self.assertIn("RuntimeError: engine exploded", reloaded.error)

    def test_repeated_failures_end_the_worker_loudly(self):
        """Issue #649's AC: a worker that cannot recover ends itself after
        WORKER_MAX_CONSECUTIVE_FAILURES consecutive failures, with the
        reason on fatal_error - the server keeps serving and /api/status
        says the worker is dead and why."""
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        worker = jobs.JobWorker(self.connection, queue)

        with (
            mock.patch.object(
                queue,
                "take_next",
                side_effect=RuntimeError("the db is gone"),
            ),
            mock.patch.object(queue, "wait_for_work", side_effect=lambda timeout: False),
        ):
            worker.start()
            # the give-up is the signal: a bounded join, no poll fragments
            worker._thread.join(timeout=10.0)
            self.assertFalse(worker._thread.is_alive(), "the worker never gave up")
            self.assertIsNotNone(worker.fatal_error)
            self.assertIn("5 consecutive", worker.fatal_error or "")
            self.assertIn("the db is gone", worker.fatal_error or "")
        # a restarted worker must not report running with the stale error
        # (issue #660 round 9, finding 3 / round 10, finding 2): the restart
        # runs OUTSIDE the failing patch - a restarted worker with the same
        # failing take_next would give up again and re-set the error, racing
        # the assert (observed on CI's 3.10 leg)
        worker.start()
        try:
            self.assertIsNone(worker.fatal_error)
            self.assertTrue(worker._thread.is_alive())
        finally:
            worker.stop()

    def test_a_giving_up_worker_retires_its_cancel_poller(self):
        """Issue #773 review, finding 1: the give-up branch ends the loop but
        not the cancel poller (its own loop reads _stop) - the poller must be
        retired with the worker, or every later restart orphans one more
        1-second poller thread."""
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        worker = jobs.JobWorker(self.connection, queue, state_dir=Path(self.tmp.name))
        with (
            mock.patch.object(queue, "take_next", side_effect=RuntimeError("the db is gone")),
            mock.patch.object(queue, "wait_for_work", side_effect=lambda timeout: False),
        ):
            worker.start()
            worker._thread.join(timeout=10.0)
            self.assertFalse(worker._thread.is_alive(), "the worker never gave up")
            poller = worker._cancel_thread
            assert poller is not None
            poller.join(timeout=10.0)
            self.assertFalse(poller.is_alive(), "the cancel poller outlived the give-up")

    def test_a_restart_never_revives_a_poller_still_inside_its_poll(self):
        """Issue #773 round 5, finding 4: the give-up sets the stop flag while
        the cancel poller is inside a slow poll (a data-folder scan on a NAS);
        a restart before it re-checks must not hand it a cleared flag, or it
        runs on beside the new poller and every cancel is applied twice."""
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        worker = jobs.JobWorker(self.connection, queue, state_dir=Path(self.tmp.name))
        inside, release = threading.Event(), threading.Event()
        first_poller: list[threading.Thread] = []

        def slow_first_poll() -> None:
            if not first_poller:
                first_poller.append(threading.current_thread())
                inside.set()
                release.wait(10.0)

        failing = [True]

        def take_next() -> None:
            # the first worker gives up; the restarted one idles, so nothing
            # but the restart itself could stop the old poller. It fails only
            # once the poller is inside its first poll: otherwise the five
            # failures can land before the poller thread is scheduled, and it
            # sees the stop flag and never polls (issue #846)
            if failing[0]:
                inside.wait(10.0)
                raise RuntimeError("the db is gone")

        with (
            mock.patch.object(worker, "_poll_cancel_requests", side_effect=slow_first_poll),
            mock.patch.object(queue, "take_next", side_effect=take_next),
            mock.patch.object(queue, "wait_for_work", side_effect=lambda timeout: False),
        ):
            worker.start()
            self.assertTrue(inside.wait(10.0), "the first poll never ran")
            worker._thread.join(timeout=10.0)
            self.assertFalse(worker._thread.is_alive(), "the worker never gave up")
            # the supervisor's restart lands while the old poller is mid-poll
            failing[0] = False
            worker.start()
            release.set()
            first_poller[0].join(timeout=10.0)
            self.assertFalse(first_poller[0].is_alive(), "the old poller was revived")
            worker.stop(join_timeout=10.0)

    def test_the_queue_takes_the_app_lock_around_its_connection_use(self):
        """Issue #660 round 1, finding 4: the root-cause fix - the queue's
        connection use must hold the SAME lock the routes hold (the app's
        db_lock). The pin: while another thread holds the lock, take_next
        blocks; after the release it completes. The count assert is the
        guard: it is the taker's own acquisition, and a gate that ignored
        the lock would never increment."""
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        payload_dir = Path(self.tmp.name) / "movies"
        payload_dir.mkdir()
        (payload_dir / "x.mkv").write_bytes(b"junk")
        queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"path": str(payload_dir)}))

        taken = []
        entered = threading.Event()

        class _CountingGate:
            # counts the ACQUISITION itself (issue #660 round 5, finding 5):
            # a gate that ignored the lock would never increment, so the
            # count check closes the timing hole the event alone had
            def __init__(self, real):
                self._real = real
                self.count = 0

            def acquire(self, *args, **kwargs):
                self.count += 1
                entered.set()
                return self._real.acquire(*args, **kwargs)

            def release(self):
                return self._real.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *args):
                self.release()
                return False

        counting = _CountingGate(gate)
        with counting:  # simulate a route holding the app's database lock
            taker = threading.Thread(target=lambda: taken.append(queue.take_next()))
            with mock.patch.object(queue, "_connection_lock", counting):
                # the test thread's own acquisition already set the event and
                # counted: reset BOTH, so the taker's acquisition is what the
                # asserts observe (issue #660 round 6, finding 1)
                counting.count = 0
                entered.clear()
                taker.start()
                # once acquired, the taker holds the gate and cannot complete
                # while this thread holds the real lock - state checks only
                self.assertTrue(entered.wait(5.0), "take_next never took the gate")
                self.assertEqual(counting.count, 1)
                self.assertEqual(taken, [], "take_next completed while the lock was held")
        taker.join(timeout=5.0)
        self.assertFalse(taker.is_alive(), "take_next stayed blocked after the release")
        self.assertIsNotNone(taken[0])

    def test_a_job_being_taken_is_not_cancelled_as_queued(self):
        """Issue #660 round 4, finding 1: take_next marks a job RUNNING
        under _lock and leaves it in _pending while its gated write runs; a
        cancel arriving in that window used to pop the job, write
        CANCELLED, and let the take's UPDATE write RUNNING over it - a row
        stranded running until the next start's recovery. cancel() now only
        takes QUEUED jobs."""
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        payload_dir = Path(self.tmp.name) / "movies"
        payload_dir.mkdir()
        (payload_dir / "x.mkv").write_bytes(b"junk")
        job = queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"path": str(payload_dir)}))

        # a job being taken (state RUNNING while still in _pending) is not
        # cancelled as queued
        job.state = jobs.JobState.RUNNING
        self.assertFalse(queue.cancel(job.id))
        self.assertIn(job, queue._pending)

    def test_a_failed_cancel_commit_keeps_the_job_takable(self):
        """Issue #660 round 9, finding 2: the cancel ordering's pin - a
        failing gated commit leaves the job in the in-memory queue, and the
        next take_next returns it (no stranded queued row)."""
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        payload_dir = Path(self.tmp.name) / "movies"
        payload_dir.mkdir()
        (payload_dir / "x.mkv").write_bytes(b"junk")
        job = queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"path": str(payload_dir)}))

        class _FlakyCancelCommit:
            def __init__(self, real):
                self._real = real
                self._failed = False

            def execute(self, *args, **kwargs):
                return self._real.execute(*args, **kwargs)

            def commit(self):
                if not self._failed:
                    self._failed = True
                    raise RuntimeError("the db blinked")
                return self._real.commit()

            def __getattr__(self, name):
                return getattr(self._real, name)

        # the commit failure raises through cancel (the caller sees the
        # real cause); the failed commit RESTORES QUEUED, so the job is
        # takable again (issue #660 round 11, finding 1)
        with (
            mock.patch.object(queue, "_connection", _FlakyCancelCommit(queue._connection)),
            self.assertRaises(RuntimeError),
        ):
            queue.cancel(job.id)
        # the failed commit's CANCELLED UPDATE must not linger: the rollback
        # ended the transaction (issue #660 round 18, finding 1)
        self.assertFalse(queue._connection.in_transaction)
        self.assertIn(job, queue._pending)
        self.assertEqual(job.state, jobs.JobState.QUEUED)
        # a job whose cancel never committed is effectively not cancelled:
        # the next take still returns it
        taken = queue.take_next()
        self.assertIsNotNone(taken, "the job was stranded by the failed cancel")
        self.assertEqual(taken.id, job.id)

    def test_a_failed_gated_commit_keeps_the_job_takable(self):
        """Issue #660 round 2, finding 1: the observed SystemError is raised
        by take_next's commit - the job must stay in the in-memory queue
        when that write fails, so the next take_next still returns it and
        nothing is stranded as a queued row nothing runs."""
        payload_dir = Path(self.tmp.name) / "movies"
        payload_dir.mkdir()
        (payload_dir / "x.mkv").write_bytes(b"junk")
        job = jobs.Job(kind=jobs.JobKind.SCAN, payload={"path": str(payload_dir)})

        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        queue.enqueue(job)

        # sqlite3.Connection.commit is read-only: the gated write fails via a
        # delegating proxy, so the REAL take_next ordering is what runs
        class _FlakyCommit:
            def __init__(self, real):
                self._real = real
                self._failed = False

            def execute(self, *args, **kwargs):
                return self._real.execute(*args, **kwargs)

            def commit(self):
                if not self._failed:
                    self._failed = True
                    raise RuntimeError("the db blinked")
                return self._real.commit()

            def __getattr__(self, name):
                return getattr(self._real, name)

        # the gated commit raises (the observed SystemError's site): the
        # job must still be in _pending, so the NEXT take still returns
        # it - take_next either returns a job or raises, never strands
        with (
            mock.patch.object(queue, "_connection", _FlakyCommit(queue._connection)),
            self.assertRaises(RuntimeError),
        ):
            queue.take_next()
        # the failed commit's UPDATE must not linger on the shared
        # connection: the rollback ended the transaction (issue #660 round
        # 18, finding 1 - deleting the rollback fails this)
        self.assertFalse(queue._connection.in_transaction)
        second = queue.take_next()
        self.assertIsNotNone(second, "the job was stranded by the failed commit")
        self.assertEqual(second.id, job.id)

    def test_a_failed_finish_commit_keeps_the_finished_job_retryable(self):
        """Issue #681: a finished encode's row is bookkeeping, the artifact is
        the truth. The worker's finish commit runs BEFORE the in-memory DONE; a
        failed commit rolls back, restores RUNNING (still re-transitionable) and
        propagates, and is never re-recorded as a job failure."""
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={"quality": True}))
        taken = self.queue.take_next()
        worker = jobs.JobWorker(self.connection, self.queue)
        result = {"outcomes": [{"movie": "a.mkv", "state": "encoded"}]}
        flaky = _FlakyCommitOnce(self.connection)
        with (
            mock.patch.object(jobs, "execute_encode", return_value=result),
            mock.patch.object(self.queue, "_connection", flaky),
            self.assertRaises(RuntimeError),
        ):
            worker._execute(taken)
        # the DONE UPDATE ran; the commit after it is what failed
        updates = [(sql, args) for sql, args in flaky.statements if "UPDATE jobs SET state" in sql]
        self.assertTrue(updates, "finish never ran its terminal UPDATE")
        self.assertEqual(updates[0][1][0][0], jobs.JobState.DONE.value)
        # the rollback ended the transaction: the DONE UPDATE cannot linger
        self.assertFalse(self.connection.in_transaction)
        # the in-memory state is the pre-transition RUNNING, not DONE
        self.assertEqual(taken.state, jobs.JobState.RUNNING)
        self.assertIsNone(taken.result)
        # the row stayed retryable, not FAILED-with-NULL-result
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.RUNNING)
        self.assertIsNone(row.result)
        # the same job can be transitioned again with the fault removed
        self.queue.finish(taken, result)
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.DONE)
        self.assertEqual(row.result, result)
        self.assertEqual(taken.state, jobs.JobState.DONE)
        self.assertEqual(taken.result, result)

    def test_a_failed_fail_commit_keeps_the_failed_job_retryable(self):
        """Issue #681: a failed job's error text is written only after the
        commit. A failed commit rolls back and restores the pre-transition
        RUNNING state, and the error propagates; the row is retryable."""
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        flaky = _FlakyCommitOnce(self.connection)
        with (
            mock.patch.object(self.queue, "_connection", flaky),
            self.assertRaises(RuntimeError),
        ):
            self.queue.fail(taken, "RuntimeError: engine exploded")
        updates = [(sql, args) for sql, args in flaky.statements if "UPDATE jobs SET state" in sql]
        self.assertTrue(updates, "fail never ran its terminal UPDATE")
        self.assertEqual(updates[0][1][0][0], jobs.JobState.FAILED.value)
        self.assertFalse(self.connection.in_transaction)
        self.assertEqual(taken.state, jobs.JobState.RUNNING)
        self.assertIsNone(taken.error)
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.RUNNING)
        self.assertIsNone(row.error)
        # the same job can be transitioned again with the fault removed
        self.queue.fail(taken, "RuntimeError: engine exploded")
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.FAILED)
        self.assertEqual(row.error, "RuntimeError: engine exploded")
        self.assertIsNone(row.result)
        self.assertEqual(taken.state, jobs.JobState.FAILED)
        self.assertEqual(taken.error, "RuntimeError: engine exploded")

    def test_a_failed_cancel_commit_keeps_the_cancelled_job_retryable(self):
        """Issue #681: a cancel's partial result is written only after the
        commit. A failed commit rolls back and restores RUNNING; the retried
        write stores the cancellation, never a row stuck RUNNING."""
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.ENCODE, payload={}))
        taken = self.queue.take_next()
        partial = {"outcomes": [{"movie": "a.mkv", "state": "encoded"}]}
        flaky = _FlakyCommitOnce(self.connection)
        with (
            mock.patch.object(self.queue, "_connection", flaky),
            self.assertRaises(RuntimeError),
        ):
            self.queue.mark_cancelled(taken, partial)
        updates = [(sql, args) for sql, args in flaky.statements if "UPDATE jobs SET state" in sql]
        self.assertTrue(updates, "mark_cancelled never ran its terminal UPDATE")
        self.assertEqual(updates[0][1][0][0], jobs.JobState.CANCELLED.value)
        self.assertFalse(self.connection.in_transaction)
        self.assertEqual(taken.state, jobs.JobState.RUNNING)
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.RUNNING)
        self.assertIsNone(row.result)
        # the same job can be transitioned again with the fault removed
        self.queue.mark_cancelled(taken, partial)
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.CANCELLED)
        self.assertEqual(row.result, partial)
        self.assertEqual(taken.state, jobs.JobState.CANCELLED)

    def test_a_failed_interrupted_commit_keeps_the_interrupted_job_retryable(self):
        """Issue #681: the shutdown's interrupted write merges its resume
        ledger only after the commit. A failed commit rolls back, restores the
        pre-transition RUNNING state, and leaves the row's ledger intact; the
        retried write merges the partial result."""
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        self.connection.execute(
            "UPDATE jobs SET result = ? WHERE id = ?",
            ('{"resume_count": 2}', taken.id),
        )
        self.connection.commit()
        flaky = _FlakyCommitOnce(self.connection)
        with (
            mock.patch.object(self.queue, "_connection", flaky),
            self.assertRaises(RuntimeError),
        ):
            self.queue.mark_interrupted(taken, {"movies": 3})
        updates = [(sql, args) for sql, args in flaky.statements if "UPDATE jobs SET state" in sql]
        self.assertTrue(updates, "mark_interrupted never ran its terminal UPDATE")
        self.assertEqual(updates[0][1][0][0], jobs.JobState.INTERRUPTED.value)
        self.assertFalse(self.connection.in_transaction)
        self.assertEqual(taken.state, jobs.JobState.RUNNING)
        self.assertIsNone(taken.result)
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.RUNNING)
        self.assertEqual(row.result, {"resume_count": 2})
        # the same job can be transitioned again with the fault removed
        self.queue.mark_interrupted(taken, {"movies": 3})
        row = self.queue.get(taken.id)
        self.assertEqual(row.state, jobs.JobState.INTERRUPTED)
        self.assertEqual(row.result["resume_count"], 2)
        self.assertEqual(row.result["movies"], 3)
        self.assertEqual(row.result["interrupted_reason"], "app shutdown")
        self.assertEqual(taken.state, jobs.JobState.INTERRUPTED)
        self.assertEqual(taken.result, row.result)

    def test_a_start_after_a_graceful_stop_actually_runs(self):
        """Issue #660 round 14, finding 4: start() clears _stop, so a worker
        restarted after a graceful stop() runs instead of exiting at once
        (a stopped-with-no-reason worker). The deliberately-negative probe:
        the buggy code exits in microseconds, so a short bound never
        misclassifies it as alive."""
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        worker = jobs.JobWorker(self.connection, queue)
        worker.start()
        worker.stop()
        worker.start()
        try:
            worker._thread.join(timeout=0.2)
            self.assertTrue(worker._thread.is_alive(), "a restarted worker exited at once")
        finally:
            worker.stop()

    def test_a_failed_take_next_does_not_kill_the_worker(self):
        """Issue #649: one failed iteration - ANY exception from take_next -
        is logged and survived: the worker keeps running and executes the
        next job. On main the exception kills the thread and nothing says
        the worker is gone."""
        payload_dir = Path(self.tmp.name) / "movies"
        payload_dir.mkdir()
        (payload_dir / "x.mkv").write_bytes(b"junk")
        # ONE queue for the job, the worker and the test's reads: the worker
        # must consume the queue the job was enqueued into (issue #660
        # round 3, finding 6), and the shared lock is the same lock the
        # worker writes under (round 1, finding 5)
        gate = threading.RLock()
        queue = jobs.JobQueue(self.connection, connection_lock=gate)
        job = queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"path": str(payload_dir)}))

        real_take_next = queue.take_next
        calls = {"n": 0}

        def flaky(only_kinds=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("the db blinked")
            return real_take_next(only_kinds)

        # the shared lock: the test thread reads the queue (get) while the
        # worker writes it - exactly the unsynchronized shape the root cause
        # blames, so the test's own reads must hold the same lock (issue
        # #660 round 1, finding 5)
        worker = jobs.JobWorker(self.connection, queue)
        finished = threading.Event()
        real_finish = queue.finish

        def signalling_finish(job, result):
            real_finish(job, result)
            finished.set()

        with (
            mock.patch.object(queue, "take_next", side_effect=flaky),
            mock.patch.object(queue, "finish", side_effect=signalling_finish),
            # the failure branch's back-off must not burn a real second per
            # failure in a test (the file's own stop_after_first_wait
            # pattern)
            mock.patch.object(queue, "wait_for_work", side_effect=lambda timeout: False),
        ):
            worker.start()
            try:
                # the exact signal: the worker's finish() sets the event - no
                # row polling, no 50 ms fragments (issue #660 round 1,
                # finding 9)
                self.assertTrue(
                    finished.wait(10.0), "the worker never ran the job after the failure"
                )
                self.assertTrue(worker._thread.is_alive())
                reloaded = queue.get(job.id)
                self.assertEqual(reloaded.state, jobs.JobState.DONE)
            finally:
                worker.stop()

    def test_worker_stop_terminates_the_running_job_s_child(self):
        """Issue #431 (review round 2, finding 1): the measurement children run
        with the stall watchdog opted out, so a shutdown must set the running
        job's cancel event - the only kill path they have. stop() sets it
        while the job is executing, and _execute clears it in its finally.
        Issue #622: the stop is a shutdown, not an operator cancel, so the row
        reads interrupted and the next boot can resume it."""
        root = Path(self.tmp.name)
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "path": str(root / "movies"),
                    "output_dir": str(root / "out"),
                    "quality": True,
                },
            )
        )
        from shrinkray.tools.process import Cancelled

        worker = jobs.JobWorker(self.connection, self.queue)
        worker._thread = threading.Thread(target=worker._run, name="job-worker", daemon=True)
        take_gate = threading.Event()
        release_gate = threading.Event()
        started = threading.Event()
        observed: dict = {}

        real_take_next = self.queue.take_next

        def gated_take_next():
            # hold the worker BEFORE it takes the job: stop() lands here
            take_gate.set()
            release_gate.wait(timeout=5.0)
            return real_take_next()

        def slow_encode(job, connection, cancel, progress=None, queue=None):
            started.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    observed["cancel_reached_job"] = True
                    raise Cancelled("cancelled by stop")
                time.sleep(0.05)
            observed["cancel_reached_job"] = False
            return {"cancelled": False}

        with (
            mock.patch("shrinkray.server.jobs.execute_encode", side_effect=slow_encode),
            mock.patch.object(self.queue, "take_next", side_effect=gated_take_next),
        ):
            worker._thread.start()
            self.assertTrue(take_gate.wait(timeout=5.0), "the worker never reached the take")
            # stop() lands BEFORE the job is taken: the event must already
            # exist and be set, so the job the worker then takes observes it
            # (the pre-round-3 code created the event inside _execute, after
            # take_next - this stop would have set nothing and the job ran
            # to completion)
            worker.stop(join_timeout=10.0)
            release_gate.set()
            self.assertTrue(started.wait(timeout=5.0), "the job never started")
            worker._thread.join(timeout=15.0)
        self.assertTrue(
            observed.get("cancel_reached_job"), "stop() did not reach the taken job's cancel event"
        )
        self.assertIsNone(worker._running_cancel, "the finally must clear the running event")
        reloaded = self.queue.get(job.id)
        self.assertEqual(reloaded.state, jobs.JobState.INTERRUPTED)

    def test_worker_request_stop_is_non_blocking_and_reaches_the_child(self):
        """Issue #431 (review round 6, finding 2): the server's exit hook runs
        inside a signal handler, so it must arm the shutdown without joining -
        request_stop sets the flags and returns; the worker ends itself and the
        running job's child terminates on its cancel event. The row reads
        interrupted (issue #622), not cancelled."""
        root = Path(self.tmp.name)
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={
                    "path": str(root / "movies"),
                    "output_dir": str(root / "out"),
                    "quality": True,
                },
            )
        )
        from shrinkray.tools.process import Cancelled

        worker = jobs.JobWorker(self.connection, self.queue)
        worker._thread = threading.Thread(target=worker._run, name="job-worker", daemon=True)
        started = threading.Event()
        observed: dict = {}

        def slow_encode(job, connection, cancel, progress=None, queue=None):
            started.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if cancel is not None and cancel.is_set():
                    observed["cancel_reached_job"] = True
                    raise Cancelled("cancelled by request_stop")
                time.sleep(0.05)
            observed["cancel_reached_job"] = False
            return {"cancelled": False}

        with mock.patch("shrinkray.server.jobs.execute_encode", side_effect=slow_encode):
            worker._thread.start()
            self.assertTrue(started.wait(timeout=5.0), "the job never started")
            t0 = time.monotonic()
            worker.request_stop()
            self.assertLess(time.monotonic() - t0, 2.0, "request_stop must not join")
            worker._thread.join(timeout=15.0)
        self.assertTrue(
            observed.get("cancel_reached_job"), "the cancel event did not reach the child"
        )
        self.assertFalse(worker._thread.is_alive(), "the worker did not end itself")
        self.assertIsNone(worker._running_cancel, "the finally must clear the running event")
        reloaded = self.queue.get(job.id)
        self.assertEqual(reloaded.state, jobs.JobState.INTERRUPTED)

    def test_an_operator_cancel_whose_unwind_outlives_a_shutdown_stays_cancelled(self):
        """Issue #622: the operator mark is read BEFORE the shutdown flag. A
        cancel request accepted on the running job, then a shutdown while the
        engine still unwinds, is still the operator's cancel - never an
        interruption that the next boot would resume."""
        from shrinkray.tools.process import Cancelled

        state = Path(self.tmp.name)
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        worker = jobs.JobWorker(self.connection, self.queue, state_dir=state)
        started = threading.Event()
        release = threading.Event()

        def slow_scan(job, connection, cancel, progress=None):
            started.set()
            self.assertTrue(cancel.wait(5.0), "the cancel event was never set")
            release.wait(5.0)
            raise Cancelled("operator cancel, then shutdown")

        with mock.patch.object(jobs, "execute_scan", side_effect=slow_scan):
            runner = threading.Thread(target=worker._execute, args=(taken,))
            runner.start()
            self.assertTrue(started.wait(5.0), "the job never started")
            pause.write_cancel_request(state, taken.id)
            worker._poll_cancel_requests()
            # the operator cancel is accepted while the unwind is still
            # running; the shutdown then lands before the engine raises
            worker.request_stop()
            release.set()
            runner.join(timeout=10.0)
        self.assertFalse(runner.is_alive())
        reloaded = self.queue.get(job.id)
        self.assertEqual(reloaded.state, jobs.JobState.CANCELLED)

    def test_the_end_line_says_interrupted_for_a_shutdown_cancelled_job(self):
        """Issue #622: docker logs must tell a shutdown from an operator
        cancel, so the end line names the interruption."""
        from loguru import logger

        from shrinkray.tools.process import Cancelled

        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        worker = jobs.JobWorker(self.connection, self.queue)
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            worker._stop.set()  # the flag worker.stop()/request_stop() sets
            with mock.patch.object(jobs, "execute_scan", side_effect=Cancelled("stop")):
                worker._execute(taken)
        finally:
            logger.remove(sink_id)
            worker._stop.clear()
        text = "".join(captured)
        self.assertIn(f"Job #{job.id} (scan) interrupted in", text, text)
        self.assertNotIn("finished", text, text)
        self.assertNotIn("cancelled", text, text)
        self.assertEqual(self.queue.get(job.id).state, jobs.JobState.INTERRUPTED)

    def test_the_end_line_says_interrupted_with_a_partial_result_and_no_cancelled_item(self):
        """Issue #622 review: a shutdown-interrupted scan's partial result has
        counts but no cancelled item; the end line must still name the
        interruption instead of reading like a normal completion."""
        from loguru import logger

        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={}))
        taken = self.queue.take_next()
        worker = jobs.JobWorker(self.connection, self.queue)
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            worker._stop.set()  # the flag worker.stop()/request_stop() sets
            with mock.patch.object(
                jobs,
                "execute_scan",
                return_value={
                    "movies": 3,
                    "categories": 1,
                    "errors": [],
                    "cancelled": True,
                },
            ):
                worker._execute(taken)
        finally:
            logger.remove(sink_id)
            worker._stop.clear()
        text = "".join(captured)
        self.assertIn(f"Job #{job.id} (scan) interrupted in", text, text)
        self.assertIn("3 scanned, 0 errors", text, text)
        self.assertNotIn("finished", text, text)
        self.assertNotIn("cancelled", text, text)
        self.assertEqual(self.queue.get(job.id).state, jobs.JobState.INTERRUPTED)

    def test_next_poll_interval_helper_exists(self):
        # guard the cross-module dependency used by watch mode
        self.assertTrue(callable(jobs.JobQueue.wait_for_work))


class TestApiPathValidation(unittest.TestCase):
    """Tests for the path allowlist of the resident app API."""

    def setUp(self):
        import tempfile

        from shrinkray.server import app as app_module

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        app_module.allow_roots([self.root])

    def tearDown(self):
        from shrinkray.server import app as app_module

        app_module._allowed_roots = []
        self.tmp.cleanup()

    def test_validate_path_accepts_inside_root(self):
        from shrinkray.server.app import validate_path

        path = validate_path(str(self.root / "movies"))
        self.assertEqual(path, self.root / "movies")

    def test_validate_path_accepts_root_itself(self):
        from shrinkray.server.app import validate_path

        self.assertEqual(validate_path(str(self.root)), self.root)

    def test_validate_path_rejects_outside_root(self):
        from fastapi import HTTPException

        from shrinkray.server.app import validate_path

        # a real directory outside the allowed root (the system temp dir that
        # holds it): a drive-letter literal is relative on posix and would
        # reject for the wrong reason - containment, not relativity
        with self.assertRaises(HTTPException) as ctx:
            validate_path(str(self.root.parent))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_validate_path_rejects_escape_via_dotdot(self):
        from fastapi import HTTPException

        from shrinkray.server.app import validate_path

        # .. inside the root resolves outside => must be rejected
        with self.assertRaises(HTTPException) as ctx:
            validate_path(str(self.root / ".." / "elsewhere"))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_validate_path_rejects_symlink_escape(self):
        """A symlink INSIDE an allowed root pointing OUTSIDE it must be
        rejected: realpath resolves the link first, so the containment check
        sees the real target (the case a real attacker would use)."""
        from fastapi import HTTPException

        from shrinkray.server.app import validate_path

        if not hasattr(os, "symlink"):
            self.skipTest("symlinks unavailable on this platform")
        target_dir = Path(self.root.parent) / "outside-target"
        target_dir.mkdir(exist_ok=True)
        secret = target_dir / "secret.txt"
        secret.write_bytes(b"x")
        link = self.root / "innocent.txt"
        try:
            link.symlink_to(secret)
        except OSError:  # e.g. no symlink privilege on windows CI
            self.skipTest("cannot create symlinks on this platform")
        with self.assertRaises(HTTPException) as ctx:
            validate_path(str(link))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_validate_path_rejects_empty(self):
        from fastapi import HTTPException

        from shrinkray.server.app import validate_path

        with self.assertRaises(HTTPException) as ctx:
            validate_path("   ")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_validate_path_rejects_relative(self):
        from fastapi import HTTPException

        from shrinkray.server.app import validate_path

        # relative paths resolve against the CWD, which is not an allowed root
        with self.assertRaises(HTTPException) as ctx:
            validate_path("movies")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_validate_path_accepts_root_itself_and_children(self):
        import tempfile

        from shrinkray.server.app import allow_roots, validate_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            allow_roots([root])
            # the root itself and direct children are allowed
            self.assertEqual(validate_path(str(root)), root)
            self.assertEqual(validate_path(str(root / "sub")), root / "sub")
            # '..' escaping the root is rejected
            from fastapi import HTTPException

            with self.assertRaises(HTTPException) as ctx:
                validate_path(str(root / ".." / "elsewhere"))
            self.assertEqual(ctx.exception.status_code, 403)

    def test_ui_asset_containment(self):
        import tempfile

        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        with tempfile.TemporaryDirectory() as tmp:
            app_module.state = AppState(Path(tmp) / "test.db")
            try:
                client = TestClient(fast_app)
                # traversal attempts are rejected with 404 (not served)
                response = client.get("/assets/../metadata.db")
                self.assertEqual(response.status_code, 404)
                response = client.get("/assets/..%2F..%2Fpyproject.toml")
                self.assertEqual(response.status_code, 404)
                # a real asset inside dist is served (if the UI is built)
                dist = Path(__file__).parent.parent / "ui" / "dist" / "assets"
                if dist.is_dir() and any(dist.iterdir()):
                    asset_name = next(dist.iterdir()).name
                    ok = client.get(f"/assets/{asset_name}")
                    self.assertEqual(ok.status_code, 200)
                    # hashed assets are immutable: the browser never needs to
                    # revalidate them (the entry page is the freshness point)
                    self.assertEqual(
                        ok.headers.get("cache-control"),
                        "public, max-age=31536000, immutable",
                    )
            finally:
                app_module.state.shutdown()
                app_module.state = None

    def test_index_no_cache(self):
        """The entry page revalidates on every load (no-cache): a rebuilt UI
        must reach an open tab with a plain reload — a resident app's UI
        updates underneath the tab, and a hard-refresh ritual is a bug."""
        from fastapi.testclient import TestClient

        import shrinkray.server.app as app_module
        from shrinkray.server.app import AppState
        from shrinkray.server.app import app as fast_app

        dist = Path(__file__).parent.parent / "ui" / "dist"
        if not (dist / "index.html").is_file():
            self.skipTest("UI not built")
        app_module.state = AppState(Path(tempfile.gettempdir()) / "shrinkray-test-cache.db")
        try:
            client = TestClient(fast_app)
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get("cache-control"), "no-cache")
        finally:
            app_module.state.shutdown()
            app_module.state = None


class TestPayloadPaths(unittest.TestCase):
    """payload_paths resolves a job's movie targets (issue #100 regression:
    the payload form the UI submits is path=<first target>,
    paths=<remaining targets>; a resolver that prefers 'paths' and drops
    'path' silently skips the FIRST target of every multi-target batch —
    in resolve_movies that meant plan/encode never saw folder one)."""

    def test_paths_and_path_are_unioned(self):
        resolved = jobs.payload_paths({"path": "/m/a", "paths": ["/m/b", "/m/c"]})
        self.assertEqual(sorted(resolved), [Path("/m/a"), Path("/m/b"), Path("/m/c")])

    def test_path_only_payload(self):
        resolved = jobs.payload_paths({"path": "/m/a"})
        self.assertEqual(resolved, [Path("/m/a")])

    def test_paths_only_payload(self):
        resolved = jobs.payload_paths({"paths": ["/m/b", "/m/c"]})
        self.assertEqual(resolved, [Path("/m/b"), Path("/m/c")])

    def test_empty_paths_falls_back_to_path(self):
        resolved = jobs.payload_paths({"path": "/m/a", "paths": []})
        self.assertEqual(resolved, [Path("/m/a")])

    def test_duplicate_targets_are_deduplicated(self):
        # a UI retry or double-submit can produce the same folder in both
        # keys; resolving it twice would scan/encode it twice
        resolved = jobs.payload_paths({"path": "/m/a", "paths": ["/m/a"]})
        self.assertEqual(resolved, [Path("/m/a")])


class TestTranscriptBoundaries(unittest.TestCase):
    """Issue #471: job start/finish lines with a measured duration, the
    plan's verdict line, and the [i/N] counter on a single-file payload."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.connection = db.connect(Path(self.tmp.name) / "test.db")
        self.queue = jobs.JobQueue(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_boundaries_verdict_and_counter(self) -> None:
        from loguru import logger

        movie = Path(self.tmp.name) / "movie.mkv"
        movie.write_bytes(b"x" * 64)
        os.utime(movie, (0, 0))  # old enough for the witness (#586)
        job = self.queue.enqueue(jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)]}))
        worker = jobs.JobWorker(self.connection, self.queue)
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            # the too-short gate fires on a mocked small duration: no probe
            # subprocess runs, the verdict line is the plan's own
            with mock.patch("shrinkray.engine.plan.probe_duration_seconds", return_value=10.0):
                worker._execute(job)
        finally:
            logger.remove(sink_id)
        text = "".join(captured)
        self.assertIn(f"Job #{job.id} (plan) started", text, text)
        # the plan's verdict line, counter-prefixed over the 1-movie payload
        self.assertIn("[1/1] Plan for 'movie.mkv': skip (too short)", text, text)
        self.assertIn(f"Job #{job.id} (plan) finished in", text, text)

    def test_the_end_line_counts_use_each_paths_own_words(self) -> None:
        """Issue #471 round 3, finding 2: the counts branch is pinned — a plan
        job's already-planned files read 'to encode', an encode job's read
        'encoded', and cancelled files get their own bucket."""
        counts = jobs.JobWorker._outcome_counts
        self.assertEqual(
            counts(
                {
                    "plans": [
                        {"state": "encode"},
                        {"state": "skip"},
                        {"state": "error"},
                        {"state": "cancelled"},
                    ]
                }
            ),
            "1 to encode, 1 skipped, 1 failed, 1 cancelled",
        )
        self.assertEqual(
            counts(
                {
                    "outcomes": [
                        {"state": "encoded"},
                        {"state": "already_encoded"},
                        {"state": "skipped"},
                        {"state": "cancelled"},
                        {"state": "cancelled"},
                    ]
                }
            ),
            "2 encoded, 1 skipped, 0 failed, 2 cancelled",
        )
        self.assertEqual(
            counts({"movies": 3, "errors": ["a", "b"]}),
            "3 scanned, 2 errors",
        )
        # issue #622: a shutdown-cancelled job's cancelled items read
        # interrupted, so docker logs tell the two outcomes apart
        self.assertEqual(
            counts(
                {
                    "outcomes": [
                        {"state": "encoded"},
                        {"state": "cancelled"},
                    ]
                },
                interrupted=True,
            ),
            "1 encoded, 0 skipped, 0 failed, 1 interrupted",
        )


class TestEncodeWindowGate(unittest.TestCase):
    """Issue #434: the worker holds plan/encode jobs while outside the
    window; scan jobs proceed; the queue's kind filter does the holding."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.connection = db.connect(Path(self.tmp.name) / "test.db")
        self.queue = jobs.JobQueue(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_the_kind_filter_holds_plan_and_encode(self) -> None:
        plan_job = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": ["D:/Movies"]})
        )
        self.queue.enqueue(jobs.Job(kind=jobs.JobKind.SCAN, payload={"path": "D:/Movies"}))
        # gated: only scan jobs are taken
        taken = self.queue.take_next(only_kinds={jobs.JobKind.SCAN})
        self.assertIsNotNone(taken)
        self.assertEqual(taken.kind, jobs.JobKind.SCAN)
        # the plan job is still queued
        self.assertEqual(self.queue.take_next(only_kinds={jobs.JobKind.SCAN}), None)
        # ungated: the plan job comes out
        taken = self.queue.take_next()
        self.assertEqual(taken.id, plan_job.id)

    def test_the_worker_holds_encode_jobs_outside_the_window(self) -> None:
        from unittest.mock import patch

        movie = Path(self.tmp.name) / "movie.mkv"
        movie.write_bytes(b"x" * 64)
        job = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": [str(movie)], "quality": True})
        )
        worker = jobs.JobWorker(self.connection, self.queue)

        def stop_after_first_wait(timeout: float) -> bool:
            worker.request_stop()
            return True

        # outside the window: the worker takes only scan jobs - the encode
        # job stays queued (issue #434)
        with (
            patch("shrinkray.server.jobs.encode_window_open", return_value=False),
            patch.object(self.queue, "wait_for_work", side_effect=stop_after_first_wait),
        ):
            worker._run()
        reloaded = self.queue.get(job.id)
        self.assertEqual(
            reloaded.state, jobs.JobState.QUEUED, "the encode job was taken outside the window"
        )

        # inside the window: the job is taken (its execution is patched out —
        # the assertion is the TAKE, not the toolchain's outcome). A fresh
        # worker: the first phase's request_stop latched its stop event
        worker = jobs.JobWorker(self.connection, self.queue)
        with (
            patch("shrinkray.server.jobs.encode_window_open", return_value=True),
            patch.object(self.queue, "wait_for_work", side_effect=stop_after_first_wait),
            patch.object(jobs.JobWorker, "_execute", lambda self, job, cancel=None: None),
        ):
            worker._run()
        reloaded = self.queue.get(job.id)
        self.assertEqual(
            reloaded.state,
            jobs.JobState.RUNNING,
            "the encode job was never taken inside the window",
        )


if __name__ == "__main__":
    unittest.main()
