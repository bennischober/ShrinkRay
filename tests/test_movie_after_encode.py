"""What `/api/movie` tells about a file ShrinkRay converted (issue #804).

After the swap the file at the path is the output. The route described it as a
new source: generation 2 after one conversion, the codec rule's "already AV1"
as its decision, and nothing of the search that led to the conversion.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from shrinkray import db
from shrinkray.engine import pipeline
from shrinkray.engine.plan import QualityResult
from shrinkray.engine.search import SampleProbe
from shrinkray.server import app as app_module
from shrinkray.server import jobs
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app

AV1_REASON = "already AV1 (the output format)"


class TestTheMovieAfterItsConversion(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.media = base / "media"
        self.media.mkdir()
        app_module.state = AppState(base / "test.db")
        self.addCleanup(self._drop_state)
        roots = patch.object(app_module, "_allowed_roots", [self.media])
        roots.start()
        self.addCleanup(roots.stop)
        self.state = app_module.state
        self.connection = self.state.connection
        self.movie = self.media / "film.mkv"
        self.movie.write_bytes(b"x" * 64)
        os.utime(self.movie, (0, 0))  # settled: long quiet
        self._scan(self.movie, codec="h264", width=1920, height=1080)

    def _drop_state(self) -> None:
        self.state.shutdown()
        app_module.state = None

    def _scan(self, path: Path, **facts: Any) -> None:
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=path.stat().st_size,
                name=path.stem,
                category="media",
                duration="00:10:00",
                **facts,
            ),
        )

    def _result(self, **fields: Any) -> QualityResult:
        facts: dict[str, Any] = {
            "input": self.movie,
            "output": self.movie,
            "success": False,
            "target_vmaf": 96.0,
            "chosen_crf": 28,
            "achieved_vmaf": 96.4,
            "probes": [SampleProbe(crf=34, vmaf=94.1), SampleProbe(crf=28, vmaf=96.4)],
            "input_size": 64,
            "input_mtime": self.movie.stat().st_mtime,
        }
        return QualityResult(**{**facts, **fields})

    def _convert(self, crop: tuple[int, int, int, int] | None = (138, 138, 0, 0)) -> None:
        """One in-place encode through the job worker's own code."""

        def encode(movie: Path, output: Path, **_: Any) -> QualityResult:
            output.write_bytes(b"y" * 8)
            return self._result(
                output=output,
                success=True,
                output_size=8,
                crop=crop,
                input_width=1920,
                input_height=1080,
                input_codec="h264",
                input_bitrate=12.5,
                output_bitrate=3.5,
                input_duration=600.0,
            )

        job = self.state.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={"paths": [str(self.media)], "quality": True},
            )
        )
        decision = SimpleNamespace(eligible=True, skipped_reason=None, duration=600.0)
        with (
            patch("shrinkray.engine.plan.decide_quality", return_value=decision),
            patch("shrinkray.engine.plan.stored_plan_row", return_value=None),
            patch(
                "shrinkray.engine.plan.search_quality",
                side_effect=lambda decision, **_: self._result(),
            ),
            patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=encode),
            patch(
                "shrinkray.service._record_swapped_in_file",
                side_effect=lambda connection, source: self._record_output(source),
            ),
        ):
            result = jobs.execute_encode(
                job, self.connection, threading.Event(), queue=self.state.queue
            )
        self.assertEqual(result["outcomes"][0]["state"], "encoded", result)

    def _record_output(self, path: Path) -> None:
        os.utime(path, (0, 0))  # settled for the plan that follows
        self._scan(path, codec="av1", width=1920, height=804)

    def _look_at_the_output_again(self) -> None:
        """The next plan of the folder decides the AV1 file by the codec rule."""
        verdict = self._result(
            chosen_crf=None,
            achieved_vmaf=None,
            probes=[],
            input_size=8,
            skipped_reason=AV1_REASON,
        )
        job = jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(self.media)]})
        with patch("shrinkray.engine.plan.plan_quality", return_value=verdict):
            jobs.execute_plan(job, self.connection, threading.Event())
        stored = self.connection.execute("SELECT skipped_reason FROM plans").fetchall()
        self.assertEqual([row["skipped_reason"] for row in stored], [AV1_REASON])

    def _movie(self) -> dict:
        response = TestClient(fast_app).get("/api/movie", params={"path": str(self.movie)})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_one_conversion_is_generation_one(self) -> None:
        self.assertEqual(self._movie()["file"]["generation"], 0)
        self._convert()
        self.assertEqual(self._movie()["file"]["generation"], 1)

    def test_the_history_says_what_the_source_was(self) -> None:
        self._convert()
        (entry,) = self._movie()["history"]
        self.assertEqual(entry["source_codec"], "h264")
        self.assertEqual(entry["source_resolution"], [1920, 1080])
        self.assertEqual(entry["input_size"], 64)
        self.assertEqual(entry["input_bitrate"], 12.5)
        self.assertEqual(entry["output_size"], 8)
        self.assertEqual(entry["target_vmaf"], 96.0)
        self.assertEqual(entry["black_bars"], [138, 138, 0, 0])

    def test_a_conversion_without_bars_says_that_none_were_removed(self) -> None:
        self._convert(crop=None)
        (entry,) = self._movie()["history"]
        self.assertEqual(entry["black_bars"], [0, 0, 0, 0])

    def test_the_search_stays_after_the_output_is_looked_at_again(self) -> None:
        self._convert()
        self._look_at_the_output_again()
        plan = self._movie()["plan"]
        self.assertIsNone(plan["skipped_reason"])
        self.assertEqual((plan["crf"], plan["achieved_vmaf"]), (28, 96.4))
        self.assertEqual(plan["target_vmaf"], 96.0)
        self.assertEqual([(p["crf"], p["vmaf"]) for p in plan["probes"]], [(34, 94.1), (28, 96.4)])
        self.assertIsNone(plan["estimated_size"])
        self.assertFalse(plan["stale"])

    def test_a_search_without_a_time_of_its_own_stands_with_the_conversion(self) -> None:
        # the stubbed encode reused no stored plan, so no plan time is recorded
        self._convert()
        movie = self._movie()
        self.assertIsNotNone(movie["history"][0]["encoded_at"])
        self.assertEqual(movie["plan"]["created_at"], movie["history"][0]["encoded_at"])

    def test_an_unscanned_change_of_the_file_makes_the_search_stale(self) -> None:
        self._convert()
        self.movie.write_bytes(b"z" * 32)
        self.assertTrue(self._movie()["plan"]["stale"])
        self.movie.unlink()
        self.assertTrue(self._movie()["plan"]["stale"])

    def test_a_gates_verdict_on_the_output_is_not_an_event_of_the_conversion(self) -> None:
        # a skip recorded for the source, before the conversion, stays
        db.add_skip(self.connection, self._file_id(), "quality target unreachable")
        self._convert()
        # the codec rule, and the gates that run before it
        for reason in (AV1_REASON, "below min size", "resolution too low"):
            db.add_skip(self.connection, self._file_id(), reason)
        history = self._movie()["history"]
        self.assertEqual(
            [(entry["outcome"], entry["outcome_reason"]) for entry in history],
            [("skipped", "quality target unreachable"), ("applied", None)],
        )

    def test_a_record_from_before_the_search_was_kept_says_unknown(self) -> None:
        self._convert()
        self._look_at_the_output_again()
        self.connection.execute("UPDATE encodes SET probes = NULL, crop = NULL, target_vmaf = NULL")
        self.connection.commit()
        movie = self._movie()
        self.assertIsNone(movie["history"][0]["black_bars"])
        self.assertIsNone(movie["plan"]["skipped_reason"])
        self.assertIsNone(movie["plan"]["target_vmaf"])
        self.assertEqual(movie["plan"]["probes"], [])

    def test_another_av1_file_at_the_path_keeps_the_codec_rules_verdict(self) -> None:
        self._convert()
        self.movie.write_bytes(b"z" * 32)
        os.utime(self.movie, (0, 0))
        self._scan(self.movie, codec="av1", width=1920, height=1080)
        db.save_plan(
            self.connection,
            self._file_id(),
            None,
            None,
            None,
            [],
            AV1_REASON,
            None,
            0.0,
            32,
            "svt_av1",
            "5",
            96.0,
            1,
            63,
            3,
            20.0,
        )
        movie = self._movie()
        self.assertEqual(movie["file"]["generation"], 0)
        self.assertEqual(movie["plan"]["skipped_reason"], AV1_REASON)

    def _file_id(self) -> int:
        row = db.get_file_by_path(self.connection, self.movie)
        assert row is not None
        return int(row["id"])


class TestTheEncodeResultNamesTheBars(unittest.TestCase):
    def test_a_successful_encode_carries_the_bars_it_cut(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "film.mkv"
            source.write_bytes(b"x" * 64)

            def fake_encode(input_file: Path, output_file: Path, *_: Any, **__: Any) -> Any:
                output_file.write_bytes(b"x" * 32)
                return pipeline.EncodeResult(input=input_file, output=output_file, success=True)

            snapshot = {
                "width": 1920,
                "height": 1080,
                "codec": "h264",
                "duration": 6000.0,
                "bit_depth": 8,
                "bitrate": None,
            }
            probed = (20, 96.0, [], (138, 138, 0, 0))
            with (
                patch.object(pipeline, "_source_snapshot", return_value=snapshot),
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0),
                patch.object(pipeline, "source_codec", return_value="h264"),
                patch.object(pipeline, "_probe_movie", return_value=probed),
                patch.object(pipeline, "_encode_with_command", side_effect=fake_encode),
                patch.object(pipeline, "find_handbrake", return_value="hb"),
            ):
                result = pipeline.encode_with_quality(source, Path(tmp) / "out.mkv")
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.crop, (138, 138, 0, 0))


if __name__ == "__main__":
    unittest.main()
