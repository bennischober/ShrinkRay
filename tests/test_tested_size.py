"""The tested size of a film left alone after a test (issue #946).

A search that ends in "leave alone" keeps no size today: its result carries the
source's size as ``output_size`` and ``record_plan`` stores ``estimated_size``
only on success.  The plan row keeps the tested size instead; a gate skip, an
unreachable search and an older record stay unknown (NULL).
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import db
from shrinkray.engine import pipeline as engine_pipeline
from shrinkray.engine import plan as engine_plan
from shrinkray.engine.plan import QualityResult
from shrinkray.engine.search import SkipEncode
from shrinkray.server import jobs
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app


class TestTheSearchReportsATestedSize(unittest.TestCase):
    """The engine result carries the tested size separately from the source
    size it reports as ``output_size`` on a skip."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)

    def _plan(
        self,
        min_saving_percent: int,
        factor: float,
        *,
        achieved: float = 96.0,
        crf: int = 22,
        skip: bool = False,
    ) -> QualityResult:
        with (
            patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
            patch.object(
                engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 1080}
            ),
            patch.object(engine_plan, "source_codec", return_value="h264"),
            patch.object(engine_plan, "source_bit_depth", return_value=None),
            patch.object(engine_plan, "find_handbrake", return_value="hb"),
            patch.object(engine_plan, "detect_crop_summary_cached", return_value=None),
            patch.object(engine_plan, "detect_crop_rect", return_value=None),
            patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
            patch.object(
                engine_plan,
                "find_optimal_crf_and_skip",
                return_value=(crf, achieved, [], skip, factor),
            ),
        ):
            return engine_plan.plan_quality(
                self.movie, target_vmaf=95.0, min_saving_percent=min_saving_percent, db_file=None
            )

    def test_saving_below_minimum_keeps_the_tested_size(self) -> None:
        result = self._plan(15, 0.92)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "saving below minimum")
        # the source size stays output_size (a skip writes no file)
        self.assertEqual(result.output_size, self.movie.stat().st_size)
        self.assertEqual(result.tested_size, int(self.movie.stat().st_size * 0.92))

    def test_a_growth_at_a_quality_passing_crf_keeps_the_tested_size(self) -> None:
        result = self._plan(15, 1.2, achieved=96.4, crf=30, skip=True)
        self.assertEqual(result.skipped_reason, "no size gain")
        self.assertEqual(result.tested_size, int(self.movie.stat().st_size * 1.2))

    def test_an_unreachable_search_has_no_tested_size(self) -> None:
        result = self._plan(15, 0.9, achieved=92.77, crf=14, skip=True)
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertIsNone(result.tested_size)

    def test_a_bound_growth_probe_has_no_quality_passing_size(self) -> None:
        result = self._plan(15, 1.2, achieved=0.0, crf=42, skip=True)
        self.assertEqual(result.skipped_reason, "no size gain")
        self.assertIsNone(result.tested_size)


class TestTheEncodePathReportsATestedSize(unittest.TestCase):
    """The encode path's own search reports the same tested size on a skip."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)

    def _encode(self, skip: SkipEncode) -> QualityResult:
        with (
            patch.object(engine_pipeline, "capture_run_identity") as ident,
            patch.object(engine_pipeline, "_source_snapshot", return_value={}),
            patch.object(engine_pipeline, "_probe_movie", side_effect=skip),
            patch.object(engine_pipeline, "check_disk_space", return_value=(True, "", None)),
        ):
            ident.return_value.size = self.movie.stat().st_size
            ident.return_value.mtime = self.movie.stat().st_mtime
            return engine_pipeline.encode_with_quality(
                self.movie, self.movie.with_suffix(".enc.mkv"), db_file=None
            )

    def test_saving_below_minimum_carries_the_tested_size(self) -> None:
        result = self._encode(
            SkipEncode(
                "predicted saving 8.0% < required 15%",
                chosen_crf=24,
                achieved_vmaf=96.4,
                probe_count=3,
                size_factor=0.92,
            )
        )
        self.assertEqual(result.skipped_reason, "saving below minimum")
        self.assertEqual(result.tested_size, int(self.movie.stat().st_size * 0.92))

    def test_an_unreachable_search_carries_no_tested_size(self) -> None:
        result = self._encode(
            SkipEncode(
                "target VMAF 96.0 unreachable",
                chosen_crf=14,
                achieved_vmaf=92.7,
                probe_count=3,
                size_factor=0.9,
            )
        )
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertIsNone(result.tested_size)


class TestTheServerSendsTheTestedSize(unittest.TestCase):
    """Through the server's plan job and the routes it feeds."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = Path(self.tmp.name).resolve() / "media"
        self.media.mkdir()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        self.addCleanup(self._drop_state)
        roots = patch.object(app_module, "_allowed_roots", [self.media])
        roots.start()
        self.addCleanup(roots.stop)
        self.connection = app_module.state.connection
        self.client = TestClient(fast_app)

    def _drop_state(self) -> None:
        app_module.state.shutdown()
        app_module.state = None

    def _movie(self, name: str, *, size: int = 1000) -> Path:
        movie = self.media / name
        movie.write_bytes(b"x" * size)
        os.utime(movie, (1_000, 1_000))
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=size,
                name=movie.stem,
                category="media",
            ),
        )
        self.connection.commit()
        return movie

    def _plan_job(self, movie: Path, **fields: Any) -> dict:
        size = movie.stat().st_size
        values: dict[str, Any] = {
            "chosen_crf": 24,
            "achieved_vmaf": 96.4,
            "input_mtime": movie.stat().st_mtime,
            "target_vmaf": 96.0,
            "min_saving_percent": 15,
        }
        values.update(fields)
        result = QualityResult(
            input=movie,
            output=movie,
            success=False,
            input_size=size,
            output_size=size,
            **values,
        )
        job = jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)], "quality": True})
        with patch("shrinkray.engine.plan.plan_quality", return_value=result):
            return jobs.execute_plan(job, self.connection, threading.Event())

    def test_a_search_skip_stores_and_sends_the_tested_size(self) -> None:
        movie = self._movie("left-alone.mkv")
        result = self._plan_job(movie, skipped_reason="saving below minimum", tested_size=920)
        self.assertNotIn("error", {entry["state"] for entry in result["plans"]})
        self.assertEqual(result["plans"][0]["estimated_size"], 920)

        detail = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertEqual(detail["plan"]["skipped_reason"], "saving below minimum")
        self.assertEqual(detail["plan"]["estimated_size"], 920)
        snapshot = self.client.get("/api/snapshot").json()
        row = next(row for row in snapshot["library"] if row["path"] == str(movie))
        self.assertEqual(row["plan"]["estimated_size"], 920)
        library = self.client.get("/api/library").json()
        row = next(row for row in library if row["path"] == str(movie))
        self.assertEqual(row["plan"]["estimated_size"], 920)

    def test_a_gate_skip_stays_unknown(self) -> None:
        movie = self._movie("gate-skip.mkv")
        result = self._plan_job(
            movie, skipped_reason="hdr not supported", chosen_crf=None, achieved_vmaf=None
        )
        self.assertIsNone(result["plans"][0]["estimated_size"])

        detail = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertEqual(detail["plan"]["skipped_reason"], "hdr not supported")
        self.assertIsNone(detail["plan"]["estimated_size"])

    def test_a_target_unreachable_skip_stays_unknown(self) -> None:
        movie = self._movie("unreachable.mkv")
        self._plan_job(
            movie,
            skipped_reason="target unreachable",
            chosen_crf=14,
            achieved_vmaf=92.77,
        )

        detail = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertEqual(detail["plan"]["skipped_reason"], "target unreachable")
        self.assertIsNone(detail["plan"]["estimated_size"])

    def test_an_older_record_without_a_tested_size_stays_unknown(self) -> None:
        movie = self._movie("old-record.mkv")
        self._plan_job(movie, skipped_reason="saving below minimum")

        detail = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertEqual(detail["plan"]["skipped_reason"], "saving below minimum")
        self.assertIsNone(detail["plan"]["estimated_size"])


if __name__ == "__main__":
    unittest.main()
