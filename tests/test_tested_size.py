"""The tested size and tested bars of a plan (issue #946).

A search that ends in "leave alone" stores the tested output size at the
chosen quality-passing CRF in ``plans.tested_size``. ``plans.estimated_size``
stays the conversion prediction only and is NULL on every skip. The plan
payloads send the tested size and the crop the test measured (under
``tested_black_bars``, a would-crop result, never an encode result); unknown
values stay null (a gate skip, an unreachable search, an older record).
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
from shrinkray.engine import plan as engine_plan
from shrinkray.engine.plan import QualityResult
from shrinkray.server import jobs
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app
from shrinkray.tools import ffprobe as tools_ffprobe


def _whole_file_streams(path: Path, **_kwargs: object) -> tools_ffprobe.StreamSizeBreakdown:
    """The old whole-file split for tests that fake the search without audio."""
    return tools_ffprobe.StreamSizeBreakdown(video_bytes=path.stat().st_size, copied_bytes=0)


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
            patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams),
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


class TestTheServerStoresAndSendsTheTestedSize(unittest.TestCase):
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

    def _plan_job(self, movie: Path, *, success: bool = False, **fields: Any) -> dict:
        size = movie.stat().st_size
        values: dict[str, Any] = {
            "chosen_crf": 24,
            "achieved_vmaf": 96.4,
            "input_mtime": movie.stat().st_mtime,
            "target_vmaf": 96.0,
            "min_saving_percent": 15,
            "output_size": size,
        }
        if success:
            values["output_size"] = fields.pop("output_size", size // 2)
        values.update(fields)
        result = QualityResult(
            input=movie,
            output=movie,
            success=success,
            input_size=size,
            **values,
        )
        job = jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)], "quality": True})
        with patch("shrinkray.engine.plan.plan_quality", return_value=result):
            return jobs.execute_plan(job, self.connection, threading.Event())

    def _plan_row(self, movie: Path) -> Any:
        return self.connection.execute(
            "SELECT p.estimated_size, p.tested_size, p.crop FROM plans p "
            "JOIN files f ON f.id = p.file_id WHERE f.path = ?",
            (str(movie),),
        ).fetchone()

    def _routes(self, movie: Path) -> tuple[dict, dict, dict]:
        detail = self.client.get("/api/movie", params={"path": str(movie)}).json()
        snapshot = self.client.get("/api/snapshot").json()
        row = next(row for row in snapshot["library"] if row["path"] == str(movie))
        library = self.client.get("/api/library").json()
        listed = next(row for row in library if row["path"] == str(movie))
        return detail["plan"], row["plan"], listed["plan"]

    def test_a_search_skip_stores_tested_size_and_keeps_estimated_size_null(self) -> None:
        movie = self._movie("left-alone.mkv")
        result = self._plan_job(movie, skipped_reason="saving below minimum", tested_size=920)
        self.assertNotIn("error", {entry["state"] for entry in result["plans"]})
        # the plan job's result table predicts a conversion: a skip has no
        # estimate there, its measured size rides in tested_size (issue #946)
        self.assertIsNone(result["plans"][0]["estimated_size"])
        self.assertEqual(result["plans"][0]["tested_size"], 920)

        row = self._plan_row(movie)
        self.assertIsNone(row["estimated_size"])
        self.assertEqual(row["tested_size"], 920)

        for plan in self._routes(movie):
            self.assertEqual(plan["skipped_reason"], "saving below minimum")
            self.assertIsNone(plan["estimated_size"])
            self.assertEqual(plan["tested_size"], 920)
            self.assertIsNone(plan["tested_black_bars"])
            self.assertEqual(plan["min_saving_percent"], 15)

    def test_the_plan_payload_names_the_threshold_it_was_decided_under(self) -> None:
        movie = self._movie("stricter.mkv")
        self._plan_job(
            movie,
            skipped_reason="saving below minimum",
            tested_size=920,
            min_saving_percent=20,
        )
        for plan in self._routes(movie):
            self.assertEqual(plan["min_saving_percent"], 20)

    def test_a_plan_that_encodes_carries_only_a_prediction(self) -> None:
        movie = self._movie("to-encode.mkv")
        result = self._plan_job(movie, success=True, output_size=700)
        self.assertEqual(result["plans"][0]["estimated_size"], 700)
        self.assertIsNone(result["plans"][0]["tested_size"])

        row = self._plan_row(movie)
        self.assertEqual(row["estimated_size"], 700)
        self.assertIsNone(row["tested_size"])

        for plan in self._routes(movie):
            self.assertIsNone(plan["skipped_reason"])
            self.assertEqual(plan["estimated_size"], 700)
            self.assertIsNone(plan["tested_size"])

    def test_the_measured_bars_ride_as_tested_black_bars(self) -> None:
        movie = self._movie("bars.mkv")
        self._plan_job(
            movie,
            skipped_reason="saving below minimum",
            tested_size=920,
            crop=(140, 140, 0, 0),
        )
        self.assertEqual(self._plan_row(movie)["crop"], "140,140,0,0")
        for plan in self._routes(movie):
            # a tested/would-crop result, not a record of what an encode did
            self.assertEqual(plan["tested_black_bars"], [140, 140, 0, 0])

    def test_a_damaged_crop_reads_as_unknown_not_a_500(self) -> None:
        movie = self._movie("damaged-crop.mkv")
        self._plan_job(
            movie,
            skipped_reason="saving below minimum",
            tested_size=920,
            crop=(140, 140, 0, 0),
        )
        for damaged in ("", "broken", "140,140,0", "1,2,3,4,5", "140,x,0,0"):
            with self.subTest(crop=damaged):
                self.connection.execute(
                    "UPDATE plans SET crop = ? WHERE file_id = "
                    "(SELECT id FROM files WHERE path = ?)",
                    (damaged, str(movie)),
                )
                self.connection.commit()
                for route in ("/api/snapshot", "/api/library"):
                    answer = self.client.get(route)
                    self.assertEqual(answer.status_code, 200, route)
                detail = self.client.get("/api/movie", params={"path": str(movie)})
                self.assertEqual(detail.status_code, 200)
                self.assertIsNone(detail.json()["plan"]["tested_black_bars"])

    def test_a_gate_skip_stays_unknown(self) -> None:
        movie = self._movie("gate-skip.mkv")
        result = self._plan_job(
            movie, skipped_reason="hdr not supported", chosen_crf=None, achieved_vmaf=None
        )
        self.assertIsNone(result["plans"][0]["estimated_size"])
        self.assertIsNone(result["plans"][0]["tested_size"])

        row = self._plan_row(movie)
        self.assertIsNone(row["estimated_size"])
        self.assertIsNone(row["tested_size"])
        for plan in self._routes(movie):
            self.assertEqual(plan["skipped_reason"], "hdr not supported")
            self.assertIsNone(plan["estimated_size"])
            self.assertIsNone(plan["tested_size"])
            self.assertIsNone(plan["tested_black_bars"])

    def test_a_target_unreachable_skip_stays_unknown(self) -> None:
        movie = self._movie("unreachable.mkv")
        self._plan_job(
            movie,
            skipped_reason="target unreachable",
            chosen_crf=14,
            achieved_vmaf=92.77,
        )

        for plan in self._routes(movie):
            self.assertEqual(plan["skipped_reason"], "target unreachable")
            self.assertIsNone(plan["estimated_size"])
            self.assertIsNone(plan["tested_size"])

    def test_an_older_record_without_a_tested_size_stays_unknown(self) -> None:
        movie = self._movie("old-record.mkv")
        result = self._plan_job(movie, skipped_reason="saving below minimum")
        self.assertIsNone(result["plans"][0]["tested_size"])

        for plan in self._routes(movie):
            self.assertEqual(plan["skipped_reason"], "saving below minimum")
            self.assertIsNone(plan["estimated_size"])
            self.assertIsNone(plan["tested_size"])
            self.assertIsNone(plan["tested_black_bars"])

    def test_a_file_shrinkray_made_sends_neither_as_a_test_result(self) -> None:
        movie = self._movie("output.mkv")
        file_id = self.connection.execute(
            "SELECT id FROM files WHERE path = ?", (str(movie),)
        ).fetchone()["id"]
        self.connection.execute(
            "INSERT INTO encodes (file_id, preset, encoder, input_size, output_size, saved_percent, "
            "chosen_crf, achieved_vmaf, output_file, source_file, outcome, encoded_at) "
            "VALUES (?, 'VMAF>96.0', 'svt_av1', 2000, 1000, 50.0, 24, 96.4, ?, ?, 'applied', "
            "'2026-12-25 10:00:00')",
            (file_id, str(movie), str(movie)),
        )
        self.connection.commit()

        detail = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertIsNone(detail["plan"]["estimated_size"])
        self.assertIsNone(detail["plan"]["tested_size"])
        self.assertIsNone(detail["plan"]["tested_black_bars"])
        # the encode record does not keep the saving limit its search used
        self.assertIsNone(detail["plan"]["min_saving_percent"])


if __name__ == "__main__":
    unittest.main()
