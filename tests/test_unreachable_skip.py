"""Issue #820: a "target unreachable" skip reports only measured facts.

The maintainer's 2026-12-29 decision keeps the default required VMAF at 96 and
asks a `target unreachable` skip to carry the best probe's VMAF and CRF
(`best_probe_vmaf`, `best_probe_crf`) built from the probes list, rendered in
the CLI and the dashboard. The lower-target suggestion is offered only
above the refusal floor of 80, and the path never fabricates a saving: no
percentage and no size factor, because no size was measured at the chosen CRF.
"""

import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shrinkray.engine import pipeline as engine_pipeline
from shrinkray.engine import plan as engine_plan
from shrinkray.engine import search as engine_search
from shrinkray.engine.plan import QualityResult
from shrinkray.engine.search import SampleProbe, SkipEncode
from shrinkray.tools import ffprobe as tools_ffprobe

FLOOR = engine_search.DEFAULT_CRF_RANGE[0]


def _whole_file_streams(path: Path, **_kwargs: object) -> tools_ffprobe.StreamSizeBreakdown:
    """The old whole-file split for tests that fake the search without audio."""
    return tools_ffprobe.StreamSizeBreakdown(video_bytes=path.stat().st_size, copied_bytes=0)


class TestBestProbeAndSkipText(unittest.TestCase):
    """The structured facts come from the probes list, never from a guess."""

    def test_best_probe_is_the_highest_measured_vmaf(self) -> None:
        probes = [
            (14, 95.5),
            (22, 95.87),
            (30, 90.0),
        ]
        self.assertEqual(engine_search.best_probe(probes), (22, 95.87))

    def test_best_probe_ties_go_to_the_lower_crf(self) -> None:
        self.assertEqual(engine_search.best_probe([(20, 95.0), (14, 95.0)]), (14, 95.0))

    def test_best_probe_of_an_empty_list_is_none(self) -> None:
        self.assertIsNone(engine_search.best_probe([]))

    def test_the_skip_sentence_reports_only_measured_facts(self) -> None:
        text = engine_search.unreachable_skip_text(96.0, 14, 95.87)
        self.assertEqual(
            text,
            "target VMAF 96.0 unreachable. Best probe VMAF 95.87 at CRF 14. "
            "No size was measured at CRF 14. Set Required VMAF in shrinkray setup "
            "(or pass --target-vmaf) below 95.87 (for example 95.8), then run shrinkray "
            "plan or encode again to let ShrinkRay measure whether the file can be encoded.",
        )
        for fabricated in ("%", "saved", "factor", "0.42"):
            self.assertNotIn(fabricated, text.lower(), "the skip text fabricated a saving")

    def test_the_suggestion_is_omitted_at_or_below_the_80_floor(self) -> None:
        for best in (80.0, 79.99, 80.004, 50.0):
            with self.subTest(best=best):
                text = engine_search.unreachable_skip_text(96.0, FLOOR, best)
                self.assertIn("No size was measured at CRF", text)
                self.assertNotIn("Set Required VMAF", text)
                self.assertNotIn("for example", text)

    def test_the_suggestion_is_offered_just_above_the_80_floor(self) -> None:
        text = engine_search.unreachable_skip_text(96.0, FLOOR, 80.01)
        self.assertIn(
            "Set Required VMAF in shrinkray setup (or pass --target-vmaf) below 80.01 "
            "(for example 80.0)",
            text,
        )

    def test_the_example_target_is_below_the_best_score_and_above_the_floor(self) -> None:
        self.assertEqual(engine_search.unreachable_example_target(95.87), 95.8)
        self.assertEqual(engine_search.unreachable_example_target(95.8), 95.7)
        self.assertEqual(engine_search.unreachable_example_target(80.01), 80.0)
        self.assertIsNone(engine_search.unreachable_example_target(80.004))
        self.assertIsNone(engine_search.unreachable_example_target(80.001))
        self.assertIsNone(engine_search.unreachable_example_target(80.0))


class TestUnreachableSkipResults(unittest.TestCase):
    """The plan and encode paths carry the fields and the sentence."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.movie = root / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)
        self.sample = root / "sample.mkv"
        self.sample.write_bytes(b"y" * 100)
        # the best probe is not the floor probe: the fields come from the
        # probes list, not from chosen_crf/achieved_vmaf
        self.probes = [
            SampleProbe(crf=FLOOR, vmaf=95.5),
            SampleProbe(crf=22, vmaf=95.87),
        ]
        self.expected_text = (
            "target VMAF 96.0 unreachable. Best probe VMAF 95.87 at CRF 22. "
            "No size was measured at CRF 22. Set Required VMAF in shrinkray setup "
            "(or pass --target-vmaf) below 95.87 (for example 95.8), then run shrinkray "
            "plan or encode again to let ShrinkRay measure whether the file can be encoded."
        )

    def _plan(self, probes: list[SampleProbe], *, target: float = 96.0) -> QualityResult:
        expected = engine_search.best_probe((p.crf, p.vmaf) for p in probes) if probes else None
        achieved = next((p.vmaf for p in probes if p.crf == FLOOR), 95.5)
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("probe_duration_seconds", 240.0),
                ("_source_dimensions", {"width": 1920, "height": 1080}),
                ("source_codec", "h264"),
                ("source_bit_depth", None),
                ("find_handbrake", "hb"),
                ("detect_crop_summary_cached", None),
                ("detect_crop_rect", None),
                ("extract_samples", [(self.sample, 10.0)]),
            ):
                stack.enter_context(patch.object(engine_plan, name, return_value=value))
            stack.enter_context(
                patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams)
            )
            stack.enter_context(
                patch.object(
                    engine_plan,
                    "find_optimal_crf_and_skip",
                    return_value=(FLOOR, achieved, probes, True, 0.42),
                )
            )
            result = engine_plan.plan_quality(
                self.movie, target_vmaf=target, min_saving_percent=15, db_file=None
            )
        if expected is not None:
            self.assertEqual(result.best_probe_crf, expected[0])
            self.assertEqual(result.best_probe_vmaf, expected[1])
        else:
            self.assertIsNone(result.best_probe_crf)
            self.assertIsNone(result.best_probe_vmaf)
        return result

    def test_plan_reports_the_best_probe_from_the_probes_list(self) -> None:
        result = self._plan(self.probes)
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertEqual(result.chosen_crf, FLOOR)
        self.assertEqual(result.achieved_vmaf, 95.5)
        self.assertEqual((result.best_probe_crf, result.best_probe_vmaf), (22, 95.87))
        self.assertEqual(result.error, f"skipped: {self.expected_text}")
        # measured-only: no saving percentage and no size factor on this path
        self.assertEqual(result.output_size, result.input_size)
        self.assertEqual(result.saved_percent, 0.0)
        for fabricated in ("%", "saved", "factor", "0.42"):
            self.assertNotIn(fabricated, result.error.lower())

    def test_plan_omits_the_suggestion_below_the_floor(self) -> None:
        result = self._plan([SampleProbe(crf=FLOOR, vmaf=79.5)], target=81.0)
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertEqual((result.best_probe_crf, result.best_probe_vmaf), (FLOOR, 79.5))
        self.assertIn("Best probe VMAF 79.50 at CRF", result.error)
        self.assertNotIn("Set Required VMAF", result.error)

    def _probe_movie(self, probes: list[SampleProbe]):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(engine_pipeline, "find_handbrake", return_value="hb"))
            for name in ("detect_crop_summary_cached", "detect_crop_rect"):
                stack.enter_context(patch.object(engine_pipeline, name, return_value=None))
            stack.enter_context(
                patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams)
            )
            stack.enter_context(
                patch.object(
                    engine_pipeline,
                    "find_optimal_crf_and_skip",
                    return_value=(FLOOR, 95.5, probes, True, 0.42),
                )
            )
            return engine_pipeline._probe_movie(
                self.movie,
                96.0,
                15,
                engine_search.DEFAULT_CRF_RANGE,
                1,
                10.0,
                "svt_av1",
                "5",
                cancel=None,
                db_file=None,
                encoder_threads=None,
                progress=None,
                use_probe_cache=False,
                crop_sample_count=3,
                source_width=1920,
                source_height=1080,
                source_bit_depth=None,
            )

    def test_probe_movie_raises_skip_with_the_best_probe_fields(self) -> None:
        with self.assertRaises(SkipEncode) as ctx:
            self._probe_movie(self.probes)
        error = ctx.exception
        self.assertEqual(str(error), self.expected_text)
        self.assertEqual((error.best_probe_crf, error.best_probe_vmaf), (22, 95.87))
        self.assertEqual([(p.crf, p.vmaf) for p in error.probes], [(FLOOR, 95.5), (22, 95.87)])
        self.assertIsNone(error.crop)
        expected_recipe = engine_search.vmaf_recipe(
            crop=None, width=1920, height=1080, bit_depth=None
        ).fingerprint()
        self.assertEqual(error.vmaf_recipe, expected_recipe)

    def test_an_encode_only_target_unreachable_skip_records_a_plan_with_its_probes(self) -> None:
        """Issue #820: a one-shot encode with a database records the skip's
        plan (and its probes), so `/api/movie` can show the best probe facts
        and a later run reuses the verdict."""
        from shrinkray import db, service
        from shrinkray.config import load_config

        connection = db.connect(Path(self.tmp.name) / "metadata.db")
        self.addCleanup(connection.close)
        mtime = self.movie.stat().st_mtime
        db.upsert_file(
            connection,
            db.MovieRecord(
                path=self.movie,
                mtime=mtime,
                size=1000,
                name=self.movie.stem,
                category="Cat",
                codec="h264",
            ),
        )
        result = QualityResult(
            input=self.movie,
            output=self.movie,
            success=False,
            target_vmaf=96.0,
            min_saving_percent=15,
            chosen_crf=FLOOR,
            achieved_vmaf=95.5,
            probes=list(self.probes),
            input_size=1000,
            output_size=1000,
            error=f"skipped: {self.expected_text}",
            skipped_reason="target unreachable",
            best_probe_crf=22,
            best_probe_vmaf=95.87,
            input_mtime=mtime,
            encoder_preset="10",
            probe_encoder_preset="5",
            crop=(138, 138, 0, 0),
            crf_range=engine_search.DEFAULT_CRF_RANGE,
            sample_count=1,
            sample_seconds=10.0,
            vmaf_recipe="rcp-test",
            crf_source="probe",
            encoder="svt_av1",
        )
        outcome = service.record_quality_results(connection, self.movie, result, load_config())
        self.assertTrue(outcome.skipped)
        plan = connection.execute(
            "SELECT skipped_reason, probes FROM plans WHERE file_id = (SELECT id FROM files)"
        ).fetchone()
        self.assertIsNotNone(plan)
        self.assertEqual(plan["skipped_reason"], "target unreachable")
        self.assertIn("95.87", plan["probes"])
        self.assertIsNotNone(db.recorded_skip(connection, self.movie))

    def test_a_search_shaped_skip_does_not_rewrite_the_plan_the_job_recorded(self) -> None:
        """Round 2: the resident encode job records its search prediction
        before `record_quality_results`; a search result carries no
        `crf_source == 'probe'` (only `encode_with_quality` sets it), so the
        service write must not run a second time."""
        from shrinkray import db, service
        from shrinkray.config import load_config

        connection = db.connect(Path(self.tmp.name) / "metadata.db")
        self.addCleanup(connection.close)
        mtime = self.movie.stat().st_mtime
        db.upsert_file(
            connection,
            db.MovieRecord(
                path=self.movie,
                mtime=mtime,
                size=1000,
                name=self.movie.stem,
                category="Cat",
                codec="h264",
            ),
        )
        result = QualityResult(
            input=self.movie,
            output=self.movie,
            success=False,
            target_vmaf=96.0,
            min_saving_percent=15,
            chosen_crf=FLOOR,
            achieved_vmaf=95.5,
            probes=list(self.probes),
            input_size=1000,
            output_size=1000,
            error=f"skipped: {self.expected_text}",
            skipped_reason="target unreachable",
            best_probe_crf=22,
            best_probe_vmaf=95.87,
            input_mtime=mtime,
            encoder_preset="10",
            probe_encoder_preset="5",
            crop=(138, 138, 0, 0),
            crf_range=engine_search.DEFAULT_CRF_RANGE,
            sample_count=1,
            sample_seconds=10.0,
            vmaf_recipe="rcp-test",
            crf_source=None,
            encoder="svt_av1",
        )
        service.record_plan(connection, self.movie, result, load_config())
        with patch.object(service, "record_plan", wraps=service.record_plan) as record:
            outcome = service.record_quality_results(connection, self.movie, result, load_config())
        self.assertTrue(outcome.skipped)
        self.assertEqual(record.call_count, 0, "the skip rewrote its already stored plan")
        plan = connection.execute(
            "SELECT skipped_reason, probes FROM plans WHERE file_id = (SELECT id FROM files)"
        ).fetchone()
        self.assertEqual(plan["skipped_reason"], "target unreachable")
        self.assertIn("95.87", plan["probes"])
        self.assertIsNotNone(db.recorded_skip(connection, self.movie))

    def test_encode_result_carries_the_best_probe_fields(self) -> None:
        out = Path(self.tmp.name) / "out.mkv"
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(
                    engine_pipeline,
                    "_source_snapshot",
                    return_value={
                        "width": 1920,
                        "height": 1080,
                        "codec": "h264",
                        "duration": 100.0,
                        "bitrate": None,
                        "bit_depth": 8,
                    },
                ),
                patch.object(engine_pipeline, "source_bit_depth", return_value=8),
                patch.object(engine_pipeline, "source_codec", return_value="h264"),
                patch("shrinkray.engine.plan.is_hdr_file", return_value=False),
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0),
                patch.object(engine_pipeline, "check_disk_space", return_value=(True, "", None)),
                patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
            ):
                stack.enter_context(patcher)
            stack.enter_context(
                patch.object(
                    engine_pipeline,
                    "_probe_movie",
                    side_effect=SkipEncode(
                        self.expected_text,
                        chosen_crf=FLOOR,
                        achieved_vmaf=95.5,
                        probe_count=2,
                        best_probe_vmaf=95.87,
                        best_probe_crf=22,
                        probes=self.probes,
                        crop=(138, 138, 0, 0),
                        vmaf_recipe="rcp-test",
                    ),
                )
            )
            result = engine_pipeline.encode_with_quality(
                self.movie, out, target_vmaf=96.0, db_file=None
            )
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertEqual((result.best_probe_crf, result.best_probe_vmaf), (22, 95.87))
        self.assertEqual([(p.crf, p.vmaf) for p in result.probes], [(FLOOR, 95.5), (22, 95.87)])
        self.assertEqual(result.crop, (138, 138, 0, 0))
        self.assertEqual(result.vmaf_recipe, "rcp-test")
        self.assertEqual(result.error, f"skipped: {self.expected_text}")
        self.assertEqual(result.output_size, result.input_size)
        self.assertEqual(result.saved_percent, 0.0)
        for fabricated in ("%", "saved", "factor"):
            self.assertNotIn(fabricated, result.error.lower())

    def test_a_reused_stored_plan_carries_the_best_probe_fields(self) -> None:
        out = Path(self.tmp.name) / "out.mkv"
        plan_row = {
            "chosen_crf": FLOOR,
            "achieved_vmaf": 95.5,
            "skipped_reason": "target unreachable",
            "probes": json.dumps(
                [
                    (FLOOR, 95.5, None, False),
                    (22, 95.87, None, False),
                ]
            ),
            "estimated_size": None,
            "created_at": "2026-12-29 12:00:00",
            "encoder_preset": "5",
        }
        with contextlib.ExitStack() as stack:
            for patcher in (
                patch.object(engine_pipeline, "_lookup_plan", return_value=plan_row),
                patch.object(
                    engine_pipeline,
                    "_source_snapshot",
                    return_value={
                        "width": 1920,
                        "height": 1080,
                        "codec": "h264",
                        "duration": 100.0,
                        "bitrate": None,
                        "bit_depth": 8,
                    },
                ),
                patch.object(engine_pipeline, "source_bit_depth", return_value=8),
                patch.object(engine_pipeline, "source_codec", return_value="h264"),
                patch("shrinkray.engine.plan.is_hdr_file", return_value=False),
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0),
                patch.object(engine_pipeline, "check_disk_space", return_value=(True, "", None)),
            ):
                stack.enter_context(patcher)
            result = engine_pipeline.encode_with_quality(
                self.movie,
                out,
                target_vmaf=96.0,
                db_file=Path(self.tmp.name) / "metadata.db",
            )
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertEqual((result.best_probe_crf, result.best_probe_vmaf), (22, 95.87))
        self.assertEqual(result.error, f"skipped: {self.expected_text}")
        self.assertNotIn("%", result.error)


if __name__ == "__main__":
    unittest.main()
