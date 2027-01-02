"""A job row persisted before #159 still runs its stored target_vmaf through
the shared target rules (issue #1022).

The removed control route wrote ``payload["target_vmaf"]`` when queueing a
plan or encode job; #159 stopped writing it but the executors kept reading
``payload.get("target_vmaf", config.target_vmaf)``. A legacy row saved with
40 therefore bypassed the 80 floor #785 put in every other entry point.
These tests drive both executors with that stored payload: an out-of-bounds
value refuses the job at start with the shared rule sentence before any file
work; a value in the 80-92.9 band warns once; a valid stored value is kept;
and a payload without the key still uses the refreshed config target.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from shrinkray import db
from shrinkray.config import TargetVmafError, reset_config
from shrinkray.server import jobs

BELOW_80 = (
    "target_vmaf 40 is below the minimum 80: values this low are refused "
    "because they visibly degrade the library (default 96)."
)


class TestLegacyJobTargetVmaf(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        self.config.write_text('{"quality": {"target_vmaf": 96}}', encoding="utf-8")
        env = mock.patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(self.config)})
        env.start()
        self.addCleanup(env.stop)
        reset_config()
        self.addCleanup(reset_config)
        self.connection = db.connect(self.root / "test.db")
        self.addCleanup(self.connection.close)
        self.movie = self.root / "Legacy Film.mkv"
        self.movie.write_bytes(b"x" * 16)
        os.utime(self.movie, (0, 0))
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie,
                mtime=self.movie.stat().st_mtime,
                size=self.movie.stat().st_size,
                name=self.movie.name,
                category="Cat",
            ),
        )
        self.connection.commit()

    def _plan_result(self) -> SimpleNamespace:
        return SimpleNamespace(
            skipped_reason=None,
            chosen_crf=21,
            achieved_vmaf=95.4,
            success=True,
            output_size=8,
            tested_size=None,
            saved_percent=50.0,
        )

    def _encode_result(self, movie: Path, output: Path, target: Any) -> SimpleNamespace:
        return SimpleNamespace(
            success=False,
            skipped_reason="too short",
            input=movie,
            output=output,
            input_size=movie.stat().st_size,
            output_size=movie.stat().st_size // 2,
            saved_percent=50.0,
            crop=None,
            hdr=False,
            error="too short",
            chosen_crf=None,
            achieved_vmaf=None,
            target_vmaf=target,
        )

    def test_a_below_80_stored_target_refuses_the_plan_job(self) -> None:
        job = jobs.Job(
            kind=jobs.JobKind.PLAN,
            payload={"paths": [str(self.movie)], "target_vmaf": 40},
        )
        with (
            mock.patch("shrinkray.engine.plan.plan_quality") as plan_quality,
            mock.patch("shrinkray.service.record_plan") as record_plan,
            self.assertRaises(TargetVmafError) as ctx,
        ):
            jobs.execute_plan(job, self.connection, threading.Event())
        self.assertEqual(str(ctx.exception), BELOW_80)
        plan_quality.assert_not_called()
        record_plan.assert_not_called()
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 0)

    def test_a_below_80_stored_target_refuses_the_encode_job(self) -> None:
        job = jobs.Job(
            kind=jobs.JobKind.ENCODE,
            payload={"paths": [str(self.movie)], "quality": True, "target_vmaf": 40},
        )
        with (
            mock.patch("shrinkray.server.jobs._encode_measured") as measured,
            mock.patch("shrinkray.engine.pipeline.encode_with_quality") as encode,
            self.assertRaises(TargetVmafError) as ctx,
        ):
            jobs.execute_encode(job, self.connection, threading.Event())
        self.assertEqual(str(ctx.exception), BELOW_80)
        measured.assert_not_called()
        encode.assert_not_called()
        self.assertEqual(
            [path.name for path in self.root.iterdir() if path.name.startswith(".shrinkray-")],
            [],
            "the refused encode job must not create a staging directory",
        )

    def test_a_valid_stored_target_is_honored_by_the_plan_job(self) -> None:
        job = jobs.Job(
            kind=jobs.JobKind.PLAN,
            payload={"paths": [str(self.movie)], "target_vmaf": 95},
        )
        seen: list[float] = []

        def fake_plan_quality(movie: Path, **kwargs: Any) -> SimpleNamespace:
            seen.append(kwargs["target_vmaf"])
            return self._plan_result()

        with (
            mock.patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan_quality),
            mock.patch("shrinkray.service.record_plan", return_value=None),
        ):
            result = jobs.execute_plan(job, self.connection, threading.Event())
        self.assertEqual(seen, [95.0])
        self.assertEqual(result["plans"][0]["state"], "encode")

    def test_a_stored_target_in_the_warning_band_warns_once(self) -> None:
        job = jobs.Job(
            kind=jobs.JobKind.PLAN,
            payload={"paths": [str(self.movie)], "target_vmaf": 85},
        )
        seen: list[float] = []

        def fake_plan_quality(movie: Path, **kwargs: Any) -> SimpleNamespace:
            seen.append(kwargs["target_vmaf"])
            return self._plan_result()

        with (
            mock.patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan_quality),
            mock.patch("shrinkray.service.record_plan", return_value=None),
            mock.patch("shrinkray.server.jobs.log_warning") as warn,
        ):
            jobs.execute_plan(job, self.connection, threading.Event())
        self.assertEqual(seen, [85.0])
        self.assertEqual(warn.call_count, 1)
        self.assertIn("target_vmaf 85 is below 93", warn.call_args.args[0])

    def test_a_valid_stored_target_is_honored_by_the_encode_job(self) -> None:
        job = jobs.Job(
            kind=jobs.JobKind.ENCODE,
            payload={"paths": [str(self.movie)], "quality": True, "target_vmaf": 95},
        )
        seen: list[float] = []

        def fake_encode(movie: Path, output: Path, **kwargs: Any) -> SimpleNamespace:
            seen.append(kwargs["target_vmaf"])
            return self._encode_result(movie, output, kwargs["target_vmaf"])

        with (
            mock.patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_encode),
            mock.patch(
                "shrinkray.service.record_quality_results",
                return_value=SimpleNamespace(encoded=False, skipped=True),
            ),
        ):
            result = jobs.execute_encode(job, self.connection, threading.Event())
        self.assertEqual(seen, [95.0])
        self.assertEqual(result["outcomes"][0]["state"], "skipped")
        self.assertEqual(result["outcomes"][0]["error"], "too short")

    def test_a_payload_without_the_key_uses_the_configured_target(self) -> None:
        job = jobs.Job(
            kind=jobs.JobKind.PLAN,
            payload={"paths": [str(self.movie)]},
        )
        seen: list[float] = []

        def fake_plan_quality(movie: Path, **kwargs: Any) -> SimpleNamespace:
            seen.append(kwargs["target_vmaf"])
            return self._plan_result()

        with (
            mock.patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan_quality),
            mock.patch("shrinkray.service.record_plan", return_value=None),
        ):
            jobs.execute_plan(job, self.connection, threading.Event())
        self.assertEqual(seen, [96.0])

    def test_the_worker_records_the_refused_job_with_the_shared_rule(self) -> None:
        queue = jobs.JobQueue(self.connection)
        job = queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.PLAN,
                payload={"paths": [str(self.movie)], "target_vmaf": 40},
            )
        )
        worker = jobs.JobWorker(self.connection, queue)
        worker._execute(job)
        stored = queue.get(job.id)
        self.assertEqual(stored.state, jobs.JobState.FAILED)
        self.assertIn(f"TargetVmafError: {BELOW_80}", stored.error or "")
        self.assertEqual(
            self.connection.execute("SELECT COUNT(*) FROM failures").fetchone()[0],
            0,
            "a job refused before its loop is not a failure of the movie",
        )


if __name__ == "__main__":
    unittest.main()
