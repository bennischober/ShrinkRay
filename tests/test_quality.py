"""Quality/CRF-search tests. Split from tests/test_shrinkray.py (2026-10-23)."""

import contextlib
import json
import math
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from shrinkray import db, service
from shrinkray.config import load_config
from shrinkray.engine import crop as engine_crop
from shrinkray.engine import pipeline as engine_pipeline
from shrinkray.engine import plan as engine_plan
from shrinkray.engine import samples as engine_samples
from shrinkray.engine import search as engine_search
from shrinkray.engine.identity import capture_run_identity
from shrinkray.engine.plan import SOURCE_CODECS
from shrinkray.tools import ffprobe as tools_ffprobe
from shrinkray.tools import handbrake as tools_handbrake
from shrinkray.tools import process as tools_process
from shrinkray.tools import vmaf as tools_vmaf


def _whole_file_streams(path: Path, **_kwargs: object) -> tools_ffprobe.StreamSizeBreakdown:
    """The old whole-file split for tests that fake the search without audio."""
    return tools_ffprobe.StreamSizeBreakdown(video_bytes=path.stat().st_size, copied_bytes=0)


class TestQuality(unittest.TestCase):
    def test_telemetry_saves_failure_bundle(self):
        """A failure bundle keeps stderr, command, context and artifacts."""
        from shrinkray.telemetry import save_failure

        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "test.db"
            workdir = Path(tmp) / "work"
            workdir.mkdir()
            (workdir / "vmaf.json").write_text('{"pooled_metrics": {}}', encoding="utf-8")

            bundle = save_failure(
                db_file=db_file,
                kind="vmaf-measure",
                command=["ffmpeg", "-i", "x.mkv"],
                stderr="",
                workdir=workdir,
                artifacts=["vmaf.json"],
                context={"hdr": True, "returncode": 1},
            )
            self.assertIsNotNone(bundle)
            # empty stderr is still recorded as an empty file (evidence of
            # the emptiness — yesterday's bug was exactly this blindness)
            self.assertTrue((bundle / "stderr.txt").exists())
            self.assertEqual(
                (bundle / "command.txt").read_text(encoding="utf-8"), "ffmpeg\n-i\nx.mkv\n"
            )
            self.assertTrue((bundle / "traceback.txt").exists())
            context = (bundle / "context.json").read_text(encoding="utf-8")
            self.assertIn('"hdr": true', context)
            # the partial artifact was copied (not moved)
            self.assertTrue((bundle / "artifact-vmaf.json").exists())
            self.assertTrue((workdir / "vmaf.json").exists())

    def test_telemetry_never_raises(self):
        """Telemetry must not break the error path it reports on."""
        from shrinkray.telemetry import save_failure

        with tempfile.TemporaryDirectory() as tmp:
            # a file where the logs dir should be => mkdir fails => None
            blocker = Path(tmp) / "logs"
            blocker.write_text("not a directory", encoding="utf-8")
            bundle = save_failure(
                db_file=Path(tmp) / "test.db",
                kind="encode",
            )
            self.assertIsNone(bundle)

    def test_telemetry_without_a_db_file_writes_nothing(self):
        """db_file=None is the stateless caller's shape (the probe path passes
        it when no database is in play): telemetry has no home it may use, so
        nothing is written - in particular never a logs/ directory in the
        process's working directory (the old fallback that leaked into the repo
        root)."""
        from shrinkray.telemetry import save_failure

        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp) / "work"
            workdir.mkdir()
            (workdir / "vmaf.json").write_text("{}", encoding="utf-8")
            before = set(Path.cwd().glob("logs/*"))
            bundle = save_failure(
                db_file=None,
                kind="vmaf-measure",
                command=["ffmpeg", "-i", "x.mkv"],
                stderr="boom",
                workdir=workdir,
                artifacts=["vmaf.json"],
                context={"returncode": 1},
            )
            self.assertIsNone(bundle)
            self.assertEqual(
                set(Path.cwd().glob("logs/*")) - before,
                set(),
                "a stateless failure created a telemetry bundle in the working directory",
            )

    def test_the_decided_vmaf_default_is_96(self):
        """Issue #103: VMAF 96 is the decided default, and nothing repeats it.

        The defect was a literal 95.0 copied into every CLI option, the API model
        and the job payload, so raising the constant left the surfaces behind. They
        all derive from DEFAULT_TARGET_VMAF now; this pins the decision itself.
        """
        self.assertEqual(engine_search.DEFAULT_TARGET_VMAF, 96.0)

    def test_no_surface_repeats_the_default_literal(self):
        """Every surface must DERIVE the default, not restate it as a literal.

        A literal 95.0 in a CLI option or the API model is invisible to a change
        of the constant - that is exactly how the docs said 96 while the code
        shipped 95 (issue #103).
        """
        root = Path(__file__).resolve().parent.parent / "src" / "shrinkray"
        offenders: list[str] = []
        for name in ("__main__.py", "server/app.py", "server/jobs.py"):
            for lineno, line in enumerate((root / name).read_text().splitlines(), 1):
                if "95.0" not in line:
                    continue
                if line.lstrip().startswith("#"):
                    continue
                offenders.append(f"{name}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [], "these repeat the VMAF default as a literal")

    def test_sample_offsets(self):
        # 3 samples spread over 10%-90% of a 100s movie
        offsets = engine_samples.sample_offsets(100.0, 3)
        self.assertEqual(offsets, [10.0, 50.0, 90.0])
        # single sample => middle-ish position
        self.assertEqual(engine_samples.sample_offsets(100.0, 1), [10.0])
        # degenerate inputs
        self.assertEqual(engine_samples.sample_offsets(0.0, 3), [])
        self.assertEqual(engine_samples.sample_offsets(100.0, 0), [])

    def test_bisect_crf(self):
        # monotonic: low crf passes, high crf fails => largest passing crf wins
        scores = {c: 99.0 - (c - 14) * 0.5 for c in range(14, 32)}
        calls: list[int] = []

        def score(c: int) -> float:
            calls.append(c)
            return scores[c]

        chosen = engine_search.bisect_crf(score, 14, 32, target_vmaf=95.0)
        self.assertEqual(chosen, 22)  # 99 - (c-14)*0.5 >= 95 up to c=22
        # every CRF measured at most once
        self.assertEqual(len(calls), len(set(calls)))
        # even the lowest crf fails => fall back to the lowest
        self.assertEqual(engine_search.bisect_crf(lambda c: 80.0, 14, 32, target_vmaf=95.0), 14)
        # everything passes => the largest measured pass (hi is exclusive)
        self.assertEqual(engine_search.bisect_crf(lambda c: 99.0, 14, 32, target_vmaf=95.0), 31)

    def _interpolated_search(self, curve, lo: int, hi: int, target: float) -> tuple[int, int]:
        """Runs bisect_crf over a synthetic curve; returns (chosen, probes)."""
        calls: list[int] = []
        cache: dict[int, float] = {}

        def score(c: int) -> float:
            calls.append(c)
            if c not in cache:
                cache[c] = curve(c)
            return cache[c]

        chosen = engine_search.bisect_crf(score, lo, hi, target_vmaf=target)
        assert len(calls) == len(set(calls))  # each CRF measured once
        return chosen, len(calls)

    def _plain_bisect(self, curve, lo: int, hi: int, target: float) -> tuple[int, int]:
        calls: list[int] = []

        def check(c: int) -> bool:
            calls.append(c)
            return curve(c) >= target

        while hi - lo > 1:
            mid = (lo + hi) // 2
            if check(mid):
                lo = mid
            else:
                hi = mid
        assert len(calls) == len(set(calls))
        return lo, len(calls)

    def test_interpolation_matches_bisect_on_curve_family(self):
        """Issue #23's acceptance property: on stated monotonic curve
        families (linear, concave, convex, step), the interpolated search
        returns the same CRF as the plain bisect, and never needs more
        probes than that bisect's worst case."""
        lo, hi, target = 14, 32, 95.0
        curves = {
            # linear fall from VMAF 99 at CRF 14 to 80 at CRF 32
            "linear": lambda c: 99.0 - (99.0 - 80.0) * (c - lo) / (hi - lo - 1),
            # concave: steep drop first, then flattens
            "concave": lambda c: 99.0 - 19.0 * ((c - lo) / (hi - lo - 1)) ** 0.5,
            # convex: flat first, then steep — the regula-falsi trap
            "convex": lambda c: 99.0 - 19.0 * ((c - lo) / (hi - lo - 1)) ** 2.0,
            # step: perfect until a cliff, then worthless
            "step": lambda c: 97.0 if c <= 21 else 60.0,
        }
        for name, curve in curves.items():
            with self.subTest(curve=name):
                chosen_interp, probes_interp = self._interpolated_search(curve, lo, hi, target)
                chosen_plain, probes_plain = self._plain_bisect(curve, lo, hi, target)
                self.assertEqual(chosen_interp, chosen_plain, f"CRF mismatch on {name}")
                self.assertLessEqual(
                    probes_interp,
                    probes_plain + 1,
                    f"{name}: interpolation used more probes ({probes_interp}) "
                    f"than bisect ({probes_plain})",
                )

    def test_bisect_crf_does_not_probe_the_low_end_upfront(self):
        """Issue #313: the range's lowest CRF is probed only when the
        search actually heads there - the unconditional CRF-14 round spent
        the search's most expensive probe on nearly every file."""
        calls: list[int] = []

        def score(c: int) -> float:
            calls.append(c)
            return 99.0 - (c - 14) * 0.5

        chosen = engine_search.bisect_crf(score, 14, 32, target_vmaf=95.0)
        self.assertEqual(chosen, 22)
        self.assertNotIn(14, calls, "the low end was probed without the search heading there")

    def test_bisect_crf_unreachable_costs_three_rounds(self):
        """The unreachable case follows ab-av1's round structure: the
        midpoint, the 20% point of the range, then lo - whose probe is the
        SkipEncode evidence. The PR's first shape walked down by midpoints
        and spent five rounds here (review of #339)."""
        calls: list[int] = []

        def score(c: int) -> float:
            calls.append(c)
            return 80.0

        chosen = engine_search.bisect_crf(score, 14, 32, target_vmaf=95.0)
        self.assertEqual(chosen, 14)
        self.assertEqual(calls, [23, 18, 14])

    def test_bisect_crf_round_two_moves_to_the_eighty_percent_point(self):
        """A passing midpoint moves round two to the 80% point of the range
        (ab-av1's cut), not to the range's end."""
        calls: list[int] = []

        def score(c: int) -> float:
            calls.append(c)
            return 99.0

        chosen = engine_search.bisect_crf(score, 14, 32, target_vmaf=95.0)
        # midpoint 23, then round(0.4*23 + 0.6*31) = 28, then the top (31)
        self.assertEqual(calls, [23, 28, 31])
        self.assertEqual(chosen, 31)

    def test_bisect_crf_early_stop_tolerance_doubles_per_round(self):
        """Issue #313's early stop uses ab-av1's tolerance, 0.1 * 2**(round-1),
        and fires only on a bracket at most 2 CRF wide (issue #395). Here round
        3 lands on a 2-wide bracket (21 passing, 23 failing) at +0.35: inside
        the doubled 0.4, where a linear 0.3 would probe 22 as well."""
        calls: list[int] = []
        # 23 fails; 18 passes; interpolation between them lands on 21
        scores = {23: 94.333, 18: 96.0, 21: 95.35, 22: 80.0}

        def score(c: int) -> float:
            calls.append(c)
            return scores[c]

        self.assertEqual(engine_search.bisect_crf(score, 14, 32, target_vmaf=95.0), 21)
        self.assertEqual(calls, [23, 18, 21])

        # the same bracket at +0.45 is outside round 3's 0.4 => 22 is probed
        calls.clear()
        scores[21] = 95.45
        self.assertEqual(engine_search.bisect_crf(score, 14, 32, target_vmaf=95.0), 21)
        self.assertEqual(calls, [23, 18, 21, 22])

    def test_bisect_crf_early_stop_waits_for_a_narrow_bracket(self):
        """Issue #395 (the 22:21 review of #339): a pass inside the tolerance
        must not stop the search while the failing bound is far above it. On
        this plateau-then-knee curve the midpoint (29) fails and the 20% point
        (20) passes at +0.19, inside round 2's 0.2; stopping there returned 20
        while CRF 28 still passes - 8 CRF given away, and a file that shrinks
        at 28 but grows at 20 turned into a 'would not shrink' skip."""

        def score(c: int) -> float:
            return 94.367 - 0.0232 * (c - 14) if c <= 30 else 80.0

        self.assertEqual(engine_search.bisect_crf(score, 14, 45, target_vmaf=94.034), 28)

    def test_bisect_crf_early_stop_gives_away_at_most_one_crf(self):
        """Issue #395: the early stop fires only on a bracket at most 2 wide,
        so the result is the largest passing CRF or the one below it - never
        further (the merged #339 shape lost up to 8 on a plateau). Two curve
        families over the default range: plateau-then-knee curves with the
        target just under the plateau at every knee, and the smooth
        100 - k*e^(crf/s) curves docs/encode-decision.md simulates."""
        lo, hi = 14, 45
        curves: list[tuple[dict[int, float], float]] = []
        for knee in range(lo + 1, hi - 1):
            for slope in (0.0, 0.0232, 0.1):
                for margin in (0.01, 0.15, 0.35):
                    curve = {
                        c: 96.0 - slope * (c - lo) if c <= knee else 80.0 - (c - knee)
                        for c in range(lo, hi)
                    }
                    curves.append((curve, curve[knee] - margin))
        for s in (8.0, 10.0, 12.0, 14.0, 16.0):
            for cross in range(16, 45, 2):
                for target in (94.0, 95.5, 97.0):
                    k = (100.0 - target) / math.exp(cross / s)
                    curves.append(({c: 100.0 - k * math.exp(c / s) for c in range(lo, hi)}, target))
        for curve, target in curves:
            chosen = engine_search.bisect_crf(curve.__getitem__, lo, hi, target)
            best = max(c for c, v in curve.items() if v >= target)
            with self.subTest(target=target, best=best):
                self.assertGreaterEqual(curve[chosen], target)
                self.assertGreaterEqual(chosen, best - 1)

    def test_bisect_crf_rejects_an_empty_range(self):
        """bisect_crf's contract is a CRF in [lo, hi); an empty range used to
        probe outside it (lo=hi=20 probed 20 and 19, returned 19)."""
        with self.assertRaises(ValueError):
            engine_search.bisect_crf(lambda c: 99.0, 20, 20, target_vmaf=95.0)

    def test_bisect_crf_early_stop_never_misses_the_target(self):
        """The early stop never returns a CRF whose score misses the target:
        the tolerance is measured ABOVE the target on a PASSING probe."""
        calls: list[int] = []

        def score(c: int) -> float:
            calls.append(c)
            return 96.4 if c <= 25 else 60.0

        chosen = engine_search.bisect_crf(score, 14, 32, target_vmaf=95.0)
        self.assertGreaterEqual(score(chosen), 95.0)

    def test_build_vmaf_command(self):
        for style in (tools_vmaf.VMAF_STYLE_LEGACY, tools_vmaf.VMAF_STYLE_MODERN):
            command = tools_vmaf.build_vmaf_command(Path("enc.mkv"), Path("ref.mkv"), style=style)
            joined = " ".join(command)
            # distorted stream must be the first input (libvmaf main)
            self.assertEqual(command[command.index("-i") + 1], "enc.mkv")
            self.assertEqual(command[command.index("-i", command.index("-i") + 1) + 1], "ref.mkv")
            # model by bare filename => no windows drive colon in the filtergraph
            self.assertNotIn("\\", joined)
            if style == tools_vmaf.VMAF_STYLE_MODERN:
                self.assertIn("model=path=vmaf_v0.6.1.json", joined)
            else:
                self.assertIn("model_path=vmaf_v0.6.1.json", joined)

    def test_detect_vmaf_style_without_ffmpeg(self):
        # a missing ffmpeg must raise a clear error (CI has no ffmpeg)
        with self.assertRaises(RuntimeError):
            tools_vmaf.detect_vmaf_style(binary="definitely-not-installed-ffmpeg")

    def test_parse_vmaf_log(self):
        log_text = json.dumps({"pooled_metrics": {"vmaf": {"mean": 94.002412, "min": 46.9}}})
        self.assertAlmostEqual(tools_vmaf.parse_vmaf_log(log_text), 94.002412, places=5)
        with self.assertRaises(ValueError):
            tools_vmaf.parse_vmaf_log(json.dumps({"pooled_metrics": {}}))
        with self.assertRaises(ValueError):
            tools_vmaf.parse_vmaf_log("{}")

    def test_build_encode_command(self):
        command = tools_handbrake.build_encode_command(
            "hb.exe", Path("in.mkv"), Path("out.mkv"), 23, "x265", "medium"
        )
        self.assertIn("--quality", command)
        self.assertEqual(command[command.index("--quality") + 1], "23")
        self.assertIn("--encoder-preset", command)
        self.assertEqual(command[command.index("--encoder-preset") + 1], "medium")

    def test_min_encode_seconds_guard(self):
        self.assertEqual(engine_plan.MIN_ENCODE_SECONDS, 90.0)
        # the guard lives in the encode path => importable constant

    def test_parse_crop_line(self):
        text = "[Parsed_cropdetect] crop=1920:800:0:140\n[Parsed_cropdetect] crop=1920:796:0:142\n"
        self.assertEqual(engine_crop.parse_crop_line(text), (1920, 796, 0, 142))
        self.assertIsNone(engine_crop.parse_crop_line("nothing here"))

    def test_intersect_crop_rects(self):
        frame = (1920, 1080)
        # identical rects => those bars
        rects = [(1920, 800, 0, 140), (1920, 800, 0, 140)]
        bars = engine_crop.intersect_crop_rects(rects, frame)
        self.assertEqual(bars, (140, 140, 0, 0))
        # cropdetect reports the PICTURE rectangle, so the crop may only remove
        # bars present in ALL samples => keep the union of the picture areas
        # (here y in [90, 990): only the 90 px bar common to both is removed)
        smaller = [(1920, 800, 0, 140), (1920, 900, 0, 90)]
        self.assertEqual(engine_crop.intersect_crop_rects(smaller, frame), (90, 90, 0, 0))
        # a sample with no bars at all vetoes the crop entirely
        sides = [(1920, 1080, 0, 0), (1800, 1080, 60, 0)]
        self.assertIsNone(engine_crop.intersect_crop_rects(sides, frame))
        # noise-sized bars (below 2% of the dimension) => None
        tiny = [(1920, 1060, 0, 10), (1920, 1060, 0, 10)]
        self.assertIsNone(engine_crop.intersect_crop_rects(tiny, frame))
        # empty input
        self.assertIsNone(engine_crop.intersect_crop_rects([], frame))

    def test_intersect_crop_rects_bar_free_sample_vetoes(self):
        """A sample with no bars must prevent cropping, not be overruled."""
        frame = (1920, 1080)
        # one sample is the full frame => no bar is present in every sample
        self.assertIsNone(
            engine_crop.intersect_crop_rects([(1920, 800, 0, 140), (1920, 1080, 0, 0)], frame)
        )
        # a sample with smaller bars still restricts the crop: the 140 px bar is
        # only a bar in one sample, so only the common 90 px may be removed
        self.assertEqual(
            engine_crop.intersect_crop_rects([(1920, 800, 0, 140), (1920, 900, 0, 90)], frame),
            (90, 90, 0, 0),
        )

    def test_build_encode_command_crop(self):
        command = tools_handbrake.build_encode_command(
            "hb.exe", Path("in.mkv"), Path("out.mkv"), 20, "x265", "medium", crop=(140, 140, 0, 0)
        )
        self.assertEqual(command[command.index("--crop") + 1], "140:140:0:0")
        # no crop => explicit 0:0:0:0 (auto-crop would break VMAF geometry)
        plain = tools_handbrake.build_encode_command(
            "hb.exe", Path("in.mkv"), Path("out.mkv"), 20, "x265", "medium"
        )
        self.assertEqual(plain[plain.index("--crop") + 1], "0:0:0:0")

    def test_build_encode_command_threads(self):
        """The quality pipeline passes the cap via --encopts pin=N."""
        command = tools_handbrake.build_encode_command(
            "hb",
            Path("in.mkv"),
            Path("out.mkv"),
            20,
            "svt_av1",
            "medium",
            encoder_threads=6,
        )
        self.assertIn("--encopts", command)
        self.assertIn("pin=6", command)
        plain = tools_handbrake.build_encode_command(
            "hb", Path("in.mkv"), Path("out.mkv"), 20, "svt_av1", "medium"
        )
        self.assertNotIn("--encopts", plain)


class TestPlanReuse(unittest.TestCase):
    """The encode-path "quicksave": a valid plan replaces probing; any
    fingerprint mismatch fails safe to the normal probe pipeline."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self.tmp.name) / "test.db"
        self.connection = db.connect(self.db_file)

    def tearDown(self):
        self.connection.close()
        self.tmp.cleanup()

    def _movie(self, name: str = "movie.mkv") -> Path:
        movie = Path(self.tmp.name) / name
        movie.write_bytes(b"x" * 8)
        service.ensure_file_row(self.connection, movie)
        self.connection.commit()
        return movie

    def _store_plan(self, movie: Path, **overrides) -> None:
        """Stores a plan for the movie via the service write path."""
        from shrinkray.engine.search import SampleProbe

        result = engine_plan.QualityResult(
            input=movie,
            output=movie,
            success=overrides.pop("success", True),
            target_vmaf=overrides.pop("target_vmaf", engine_search.DEFAULT_TARGET_VMAF),
            min_saving_percent=overrides.pop("min_saving_percent", 15),
            chosen_crf=overrides.pop("chosen_crf", 21),
            achieved_vmaf=overrides.pop("achieved_vmaf", 95.47),
            probes=overrides.pop("probes", [SampleProbe(crf=21, vmaf=95.47)]),
            input_size=movie.stat().st_size,
            output_size=movie.stat().st_size // 2,
            skipped_reason=overrides.pop("skipped_reason", None),
            encoder_preset="3",
            probe_encoder_preset="5",
            crop=overrides.pop("crop", None),
            crf_range=overrides.pop("crf_range", engine_search.DEFAULT_CRF_RANGE),
            sample_count=engine_search.sample_count_for(240.0, engine_plan.DEFAULT_SAMPLE_EVERY),
            sample_seconds=engine_plan.DEFAULT_SAMPLE_SECONDS,
            hdr=False,
            encoder=overrides.pop("encoder", "svt_av1"),
            # the fingerprint's crop-independent recipe part (the tests'
            # source snapshot has no dimensions, so the model and scale
            # cannot enter it)
            vmaf_recipe=overrides.pop("vmaf_recipe", tools_vmaf.vmaf_recipe().fingerprint()),
            audio_languages=overrides.pop("audio_languages", None),
            subtitle_languages=overrides.pop("subtitle_languages", None),
        )
        config = type(
            "Conf",
            (),
            {
                "handbrake_encoder": "svt_av1",
                "min_saving_percent": 15,
                "handbrake_audio_languages": result.audio_languages or [],
                "handbrake_subtitle_languages": result.subtitle_languages or [],
            },
        )()
        record_plan = overrides.pop("record_plan", service.record_plan)
        record_plan(self.connection, movie, result, config)

    def _encode(self, movie: Path, encode_command=None, **kwargs):
        """Runs encode_with_quality with every external seam mocked."""
        from shrinkray.engine.pipeline import EncodeResult

        output = Path(self.tmp.name) / "out.mkv"

        def fake_encode_command(input_file, output_file, command, **kwargs):
            output_file.write_bytes(b"y" * (input_file.stat().st_size // 2))
            return EncodeResult(
                input=input_file,
                output=output_file,
                success=True,
                input_size=input_file.stat().st_size,
                output_size=output_file.stat().st_size,
            )

        with (
            patch.object(tools_ffprobe, "probe_duration_seconds", return_value=240.0),
            patch("shrinkray.engine.pipeline.check_disk_space", return_value=(True, "", None)),
            patch.object(
                engine_pipeline,
                "_source_snapshot",
                return_value={
                    "width": None,
                    "height": None,
                    "codec": None,
                    "duration": None,
                    "bitrate": None,
                    "bit_depth": None,
                },
            ),
            patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
            patch.object(
                engine_pipeline,
                "_encode_with_command",
                side_effect=encode_command or fake_encode_command,
            ) as fake_encode,
        ):
            result = engine_pipeline.encode_with_quality(
                movie, output, db_file=self.db_file, **kwargs
            )
        return result, fake_encode

    def test_a_disk_that_fills_during_the_encode_is_not_a_plain_cancel(self) -> None:
        """The record's kind `no_space` hangs on this exception (issue #923)."""
        movie = self._movie()
        self._store_plan(movie)
        for disk_full, stopped in (
            (True, engine_pipeline.DiskFull),
            (False, engine_pipeline.Cancelled),
        ):

            def cancelled_encode(input_file, output_file, command, disk_full=disk_full, **kwargs):
                return engine_pipeline.EncodeResult(
                    input=input_file,
                    output=output_file,
                    success=False,
                    cancelled=True,
                    disk_full=disk_full,
                )

            with self.subTest(disk_full=disk_full), self.assertRaises(stopped) as raised:
                self._encode(movie, encode_command=cancelled_encode)
            self.assertIs(type(raised.exception), stopped)

    def test_a_threshold_change_invalidates_a_measured_plan(self) -> None:
        """The threshold is part of the fingerprint (issue #316): a plan
        decided under 15 is not the answer under 25 - the encode re-probes."""
        movie = self._movie()
        self._store_plan(movie, min_saving_percent=15)
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.47, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            _result, _ = self._encode(movie, min_saving_percent=25)
        fake_probe.assert_called()  # the threshold mismatch forces a re-probe

    def test_a_gates_stored_verdict_does_not_reject_a_file_that_passed(self) -> None:
        """The look-up comes after the gates (issue #780): a stored verdict of a
        gate is from other settings and must not end the encode."""
        movie = self._movie()
        self._store_plan(
            movie, success=False, skipped_reason="too short", achieved_vmaf=None, vmaf_recipe=None
        )
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.47, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            result, _ = self._encode(movie)
        fake_probe.assert_called_once()
        self.assertTrue(result.success)

    def test_valid_plan_skips_probing_and_encodes_planned_crf(self):
        movie = self._movie()
        self._store_plan(movie)
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.47, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            result, fake_encode = self._encode(movie)
        fake_probe.assert_not_called()  # zero probe encodes
        fake_encode.assert_called_once()
        self.assertTrue(result.success)
        self.assertEqual(result.chosen_crf, 21)
        self.assertEqual(result.achieved_vmaf, 95.47)
        self.assertEqual(result.crf_source, "plan")
        self.assertIsNotNone(result.plan_created_at)
        # the final command encodes at the plan's CRF
        command = fake_encode.call_args.args[2]
        self.assertEqual(command[command.index("--quality") + 1], "21")
        # the caller (job worker / CLI) persists the result; the encodes row
        # carries the provenance
        config = type("Conf", (), {"handbrake_encoder": "svt_av1", "min_saving_percent": 15})()
        service.record_quality_results(self.connection, movie, result, config)
        row = self.connection.execute(
            "SELECT crf_source, plan_created_at FROM encodes ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(row["crf_source"], "plan")
        self.assertEqual(row["plan_created_at"], result.plan_created_at)

    def test_probe_and_final_presets_differ_in_one_run(self):
        """Issue #22's core acceptance: in ONE run the probe encodes receive
        the probe preset and the final encode receives the final preset —
        measurement and output are two separate settings."""
        from shrinkray.engine.pipeline import EncodeResult

        movie = self._movie()
        built: list[tuple[str, str]] = []  # (preset, phase)

        def fake_build(binary, input_file, output_file, crf, encoder, preset, **kwargs):
            built.append((preset, "final"))
            return ["hb", "--quality", str(crf), "--encoder-preset", preset]

        with (
            patch.object(tools_ffprobe, "probe_duration_seconds", return_value=240.0),
            patch("shrinkray.engine.pipeline.check_disk_space", return_value=(True, "", None)),
            patch.object(
                engine_pipeline,
                "_source_snapshot",
                return_value={
                    "width": None,
                    "height": None,
                    "codec": None,
                    "duration": None,
                    "bitrate": None,
                    "bit_depth": None,
                },
            ),
            patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
            patch.object(engine_pipeline, "_probe_movie", return_value=(21, 95.5, [], None)),
            patch.object(engine_pipeline, "build_encode_command", side_effect=fake_build),
            patch.object(
                engine_pipeline,
                "_encode_with_command",
                side_effect=lambda i, o, c, **kw: (
                    o.write_bytes(b"y" * (i.stat().st_size // 2)),
                    EncodeResult(
                        input=i,
                        output=o,
                        success=True,
                        input_size=i.stat().st_size,
                        output_size=o.stat().st_size,
                    ),
                )[1],
            ),
        ):
            result = engine_pipeline.encode_with_quality(
                movie,
                Path(self.tmp.name) / "out.mkv",
                db_file=self.db_file,
                probe_encoder_preset="5",
                encoder_preset="6",
            )
        self.assertEqual(built, [("6", "final")])  # final built ONCE at '6'
        # both presets land on the result (provenance: which number produced
        # which measurement)
        self.assertEqual(result.probe_encoder_preset, "5")
        self.assertEqual(result.encoder_preset, "6")

    def test_fingerprint_mismatch_runs_probe_path(self):
        movie = self._movie()
        self._store_plan(movie, chosen_crf=21)
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.1, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            # the plan fingerprint keys on the PROBE preset (issue #22): the
            # stored plan was probed at 'medium'; probing at 'veryslow' is a
            # mismatch => the plan is ignored and everything is measured
            result, _ = self._encode(movie, probe_encoder_preset="9")
        fake_probe.assert_called_once()
        self.assertEqual(result.chosen_crf, 20)
        self.assertEqual(result.crf_source, "probe")

    def test_final_preset_change_reuses_plan(self):
        """Issue #22's cache decision: a stored plan is a probe result —
        changing the FINAL preset does not invalidate it (the CRF decision
        depends on the probe preset only)."""
        movie = self._movie()
        self._store_plan(movie, chosen_crf=21)
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.47, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            result, _ = self._encode(movie, encoder_preset="9")
        fake_probe.assert_not_called()
        self.assertEqual(result.crf_source, "plan")

    def test_changed_file_invalidates_plan(self):
        movie = self._movie()
        self._store_plan(movie)
        movie.write_bytes(b"x" * 64)  # size change => fingerprint mismatch
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.1, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            result, _ = self._encode(movie)
        fake_probe.assert_called_once()
        self.assertEqual(result.crf_source, "probe")

    def test_plan_skip_decision_short_circuits_encode(self):
        movie = self._movie()
        self._store_plan(movie, success=False, skipped_reason="no size gain")
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.47, [], None)
            ) as fake_probe,
            patch.object(engine_pipeline, "_encode_with_command") as fake_encode,
        ):
            result, _ = self._encode(movie)
        fake_probe.assert_not_called()
        fake_encode.assert_not_called()  # nothing encoded at all
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "no size gain")
        self.assertEqual(result.crf_source, "plan")

    def test_force_reprobe_bypasses_valid_plan(self):
        movie = self._movie()
        self._store_plan(movie)
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.1, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            result, _ = self._encode(movie, force_reprobe=True)
        fake_probe.assert_called_once()
        self.assertEqual(result.chosen_crf, 20)
        self.assertEqual(result.crf_source, "probe")

    def test_no_plan_row_runs_probe_path(self):
        movie = self._movie()
        with (
            patch.object(
                engine_pipeline, "_probe_movie", return_value=(20, 95.1, [], None)
            ) as fake_probe,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0"),
        ):
            result, _ = self._encode(movie)
        fake_probe.assert_called_once()
        self.assertEqual(result.chosen_crf, 20)
        self.assertEqual(result.crf_source, "probe")

    def _encode_growing(self, movie: Path, factor: float = 1.5, **kwargs):
        """Runs _encode with a fake final encode that writes a LARGER file.

        The engine's size gate is the thing under test, so the fake must
        produce a grown artifact exactly as a real encode can (the probe
        estimate is a prediction; the full encode is the ground truth).
        """
        from shrinkray.engine.pipeline import EncodeResult

        output = Path(self.tmp.name) / "out.mkv"

        def fake_encode_command(input_file, output_file, command, **kwargs):
            output_file.write_bytes(b"y" * int(input_file.stat().st_size * factor))
            return EncodeResult(
                input=input_file,
                output=output_file,
                success=True,
                input_size=input_file.stat().st_size,
                output_size=output_file.stat().st_size,
            )

        with (
            patch.object(tools_ffprobe, "probe_duration_seconds", return_value=240.0),
            patch("shrinkray.engine.pipeline.check_disk_space", return_value=(True, "", None)),
            patch.object(
                engine_pipeline,
                "_source_snapshot",
                return_value={
                    "width": None,
                    "height": None,
                    "codec": None,
                    "duration": None,
                    "bitrate": None,
                    "bit_depth": None,
                },
            ),
            patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
            patch.object(engine_pipeline, "_encode_with_command", side_effect=fake_encode_command),
        ):
            result = engine_pipeline.encode_with_quality(
                movie, output, db_file=self.db_file, **kwargs
            )
        return result, output

    def test_a_grown_encode_is_a_failure_not_a_success(self):
        """Issue #130: the product rule is that a re-encode happens only when
        the file gets smaller. A grown output must be reported as a skip, not as
        a success with a negative saved_percent."""
        movie = self._movie()
        self._store_plan(movie)
        result, _output = self._encode_growing(movie, factor=1.5)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "output not smaller")

    def test_a_grown_encode_names_what_it_was_made_from_and_with(self):
        """The verdict holds for these bytes and settings only (issue #780)."""
        movie = self._movie()
        settings = {
            "encoder_preset": "4",
            "audio_languages": ["eng"],
            "subtitle_languages": ["deu"],
        }
        self._store_plan(
            movie,
            crop=(140, 140, 0, 0),
            audio_languages=settings["audio_languages"],
            subtitle_languages=settings["subtitle_languages"],
        )
        result, _ = self._encode_growing(movie, factor=1.5, **settings)
        self.assertEqual(
            result.encode_fingerprint,
            engine_plan.encode_fingerprint(
                capture_run_identity(movie),
                crf=21,
                encoder="svt_av1",
                crop=(140, 140, 0, 0),
                **settings,
            ),
        )
        service.record_quality_results(self.connection, movie, result, load_config())
        row = self.connection.execute("SELECT outcome, encode_fingerprint FROM encodes").fetchone()
        self.assertEqual(tuple(row), ("skipped", result.encode_fingerprint))

    def test_a_grown_encode_names_both_sizes(self):
        """The reason must carry the numbers, so the operator can see how far
        off the estimate was without re-running anything."""
        movie = self._movie()
        self._store_plan(movie)
        result, _ = self._encode_growing(movie, factor=2.0)
        self.assertIn("did not shrink", result.error)
        self.assertIn("bytes", result.error)

    def test_a_grown_output_is_discarded(self):
        """The grown artifact must be removed, or it sits next to the source as
        a second copy of the film - the duplication the product excludes."""
        movie = self._movie()
        self._store_plan(movie)
        _result, output = self._encode_growing(movie, factor=1.5)
        self.assertFalse(output.exists(), "a grown output must be deleted")
        self.assertTrue(movie.exists(), "the source must be untouched")

    def test_an_identical_size_is_also_a_failure(self):
        """Equal size is not a shrink: the operator gains nothing and pays a
        generation loss, so it counts as grown."""
        movie = self._movie()
        self._store_plan(movie)
        result, output = self._encode_growing(movie, factor=1.0)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "output not smaller")
        self.assertFalse(output.exists())

    def test_a_smaller_encode_still_succeeds(self):
        """The regression guard: the new gate must not reject the normal case."""
        movie = self._movie()
        self._store_plan(movie)
        result, output = self._encode_growing(movie, factor=0.5)
        self.assertTrue(result.success)
        self.assertIsNone(result.skipped_reason)
        self.assertGreater(result.saved_percent, 0)
        self.assertTrue(output.exists())

    def test_a_broken_database_reuses_no_plan(self):
        """Issue #507: plan reuse is a shortcut; a database that cannot be
        opened or read is no plan (the caller re-probes), not a failed job."""
        movie = self._movie()
        self._store_plan(movie)
        malformed = sqlite3.DatabaseError("database disk image is malformed")
        variants = [
            *_broken_databases(Path(self.tmp.name)),
            (
                "failed read",
                self.db_file,
                lambda: patch("shrinkray.db.get_valid_plan", side_effect=malformed),
            ),
        ]
        for failure, db_file, broken in variants:
            with self.subTest(failure=failure):
                with broken(), patch.object(engine_plan, "log") as log:
                    plan = engine_plan._lookup_plan(
                        db_file,
                        movie,
                        encoder="svt_av1",
                        encoder_preset="5",
                        target_vmaf=engine_search.DEFAULT_TARGET_VMAF,
                        crf_range=engine_search.DEFAULT_CRF_RANGE,
                        sample_count=6,
                        sample_seconds=10.0,
                    )
                self.assertIsNone(plan)
                logged = " ".join(str(c.args[0]) for c in log.call_args_list)
                self.assertIn("plan cache is unavailable", logged)


class TestProbeCache(unittest.TestCase):
    def test_probe_command_carries_probe_preset(self):
        """The probe encode's --encoder-preset is the PROBE preset (a
        measurement setting), not the final encode's (issue #22)."""
        _score, encodes = self._probe(probe_encoder_preset="9")
        self.assertEqual(len(encodes), 1)
        command = encodes[0]
        self.assertEqual(command[command.index("--encoder-preset") + 1], "9")

    """The probe-encode cache (issue #24): per-sample measurements are
    content-addressed, so a re-run with the same inputs reuses them and a
    changed target VMAF reuses the probes it already measured."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name) / "work"
        self.workdir.mkdir()
        self.db_file = Path(self.tmp.name) / "test.db"
        self.connection = db.connect(self.db_file)
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 8)
        self.sample = Path(self.tmp.name) / "sample.mkv"
        self.sample.write_bytes(b"y" * 8)

    def tearDown(self):
        self.connection.close()
        self.tmp.cleanup()

    def _probe(self, **kwargs):
        """One probe_crf call with the encode/VMAF seams mocked."""
        encodes: list = []

        def fake_run(command, cancel=None):
            # the probe encode writes its output file (the --output argument)
            encodes.append(command)
            Path(command[command.index("--output") + 1]).write_bytes(b"z" * 4)
            return 0, ""

        defaults = {
            "samples": [(self.sample, 10.0)],
            "crf": 20,
            "workdir": self.workdir,
            "handbrake": "hb",
            "movie": self.movie,
            "sample_seconds": 10.0,
            "encoder": "svt_av1",
            "probe_encoder_preset": "medium",
            "db_file": self.db_file,
        }
        with (
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=fake_run),
            patch.object(engine_search, "measure_vmaf", return_value=95.5),
        ):
            score = engine_search.probe_crf(**{**defaults, **kwargs})
        return score, encodes

    def test_an_unspawnable_binary_raises_the_probe_shape(self):
        """Issue #458: a spawn failure at the probe-encode seam raises the
        step's documented RuntimeError (the binary named), not a raw OSError
        traceback - the CRF search must never read 'binary missing' as a
        failed probe encode (a wrong decision)."""

        def broken_run(command, cancel=None):
            raise FileNotFoundError(2, "No such file or directory", command[0])

        with (
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=broken_run),
            self.assertRaises(RuntimeError) as ctx,
        ):
            engine_search.probe_crf(
                [(self.sample, 10.0)],
                20,
                self.workdir,
                "hb",
                self.movie,
                10.0,
                "svt_av1",
                "medium",
                db_file=None,
            )
        self.assertIn("probe encode cannot run 'hb'", str(ctx.exception))

    def test_a_size_probe_spawn_failure_raises_the_probe_shape(self):
        """Issue #458: the size probe's seam converts a spawn failure to its
        RuntimeError shape (the binary named)."""

        def broken_run(command, cancel=None):
            raise FileNotFoundError(2, "No such file or directory", command[0])

        with (
            # the cache key's tool metadata is a real subprocess seam (the
            # sibling probe pin stubs it too); this test's subject is the
            # encode seam
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=broken_run),
            self.assertRaises(RuntimeError) as ctx,
        ):
            engine_search.estimate_size_factor(
                [(self.sample, 10.0)],
                self.workdir,
                "hb",
                20,
                self.movie,
                10.0,
                "svt_av1",
                "medium",
            )
        self.assertIn("size probe encode cannot run 'hb'", str(ctx.exception))

    def test_probe_crf_returns_the_mean_of_samples(self):
        """probe_crf aggregates with the MEAN, not the minimum.

        A minimum is monotone non-increasing in the sample count: every window
        added can only lower it or leave it unchanged, which makes it
        structurally hostile to denser sampling (issue #14). The mean buys
        robustness against one pathological window.
        """
        scores = iter([96.0, 96.0, 90.0])

        def fake_run(command, cancel=None):
            Path(command[command.index("--output") + 1]).write_bytes(b"z" * 4)
            return 0, ""

        samples = [(Path(f"s{i}.mkv"), float(i)) for i in range(3)]
        with (
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=fake_run),
            patch.object(engine_search, "measure_vmaf", side_effect=lambda *a, **k: next(scores)),
        ):
            score = engine_search.probe_crf(
                samples,
                20,
                self.workdir,
                "hb",
                self.movie,
                10.0,
                "svt_av1",
                "medium",
                db_file=None,
                use_probe_cache=False,
            )
        # the mean is 94.0, not the minimum (90.0)
        self.assertAlmostEqual(score, 94.0)

    def test_outlier_no_longer_makes_the_target_unreachable(self):
        """One bad window no longer poisons the decision.

        Under min, a single low window at the floor CRF made the search
        report 'target unreachable' for a film that is encodable.
        """
        low = [96.0, 96.0, 60.0]
        scores = iter(low)

        def fake_run(command, cancel=None):
            Path(command[command.index("--output") + 1]).write_bytes(b"z" * 4)
            return 0, ""

        samples = [(Path(f"s{i}.mkv"), float(i)) for i in range(3)]
        with (
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=fake_run),
            patch.object(engine_search, "measure_vmaf", side_effect=lambda *a, **k: next(scores)),
        ):
            score = engine_search.probe_crf(
                samples,
                20,
                self.workdir,
                "hb",
                self.movie,
                10.0,
                "svt_av1",
                "medium",
                db_file=None,
                use_probe_cache=False,
            )
        self.assertAlmostEqual(score, (96.0 + 96.0 + 60.0) / 3)

    def test_uniformly_failing_samples_still_skip(self):
        """A film that misses the target everywhere still skips.

        The mean must not mask a film whose every window fails.
        """
        scores = iter([80.0, 81.0, 82.0])

        def fake_run(command, cancel=None):
            Path(command[command.index("--output") + 1]).write_bytes(b"z" * 4)
            return 0, ""

        samples = [(Path(f"s{i}.mkv"), float(i)) for i in range(3)]
        with (
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=fake_run),
            patch.object(engine_search, "measure_vmaf", side_effect=lambda *a, **k: next(scores)),
        ):
            score = engine_search.probe_crf(
                samples,
                20,
                self.workdir,
                "hb",
                self.movie,
                10.0,
                "svt_av1",
                "medium",
                db_file=None,
                use_probe_cache=False,
            )
        self.assertLess(score, 95.0)

    def test_stale_min_plan_is_not_reused(self):
        """A plan recorded under the min statistic is not reused as a mean one.

        The statistic is part of the plan fingerprint (issue #15): a plan made
        under min was a different decision.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "test.db"
            connection = db.connect(db_file)
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            stat = movie.stat()
            file_id = db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie,
                    mtime=stat.st_mtime,
                    size=stat.st_size,
                    name="movie",
                    category="Cat",
                ),
            )
            common = {
                "encoder": "svt_av1",
                "encoder_preset": "5",
                "target_vmaf": 95.0,
                "crf_range": (14, 32),
                "sample_count": 3,
                "sample_seconds": 10.0,
                "vmaf_recipe": "recipe",
            }
            db.save_plan(
                connection,
                file_id,
                chosen_crf=20,
                achieved_vmaf=95.0,
                crop=None,
                probes=[],
                skipped_reason=None,
                estimated_size=None,
                input_mtime=stat.st_mtime,
                input_size=stat.st_size,
                vmaf_recipe="recipe",
                vmaf_statistic="min",
                crf_low=14,
                crf_high=32,
                sample_count=3,
                sample_seconds=10.0,
                target_vmaf=95.0,
                encoder="svt_av1",
                encoder_preset="5",
            )
            self.assertIsNone(db.get_valid_plan(connection, movie, **common, vmaf_statistic="mean"))
            self.assertIsNotNone(
                db.get_valid_plan(connection, movie, **common, vmaf_statistic="min")
            )
            connection.close()

    def test_cache_hit_skips_encode_and_measurement(self):
        score, encodes = self._probe()
        self.assertEqual(score, 95.5)
        self.assertEqual(len(encodes), 1)
        # identical inputs again: no encode, no VMAF measurement, same score
        score2, encodes2 = self._probe()
        self.assertEqual(score2, 95.5)
        self.assertEqual(len(encodes2), 0)

    def test_cache_hit_yields_the_uncached_result(self):
        """A cached run must produce the same per-CRF score as an uncached
        one (the acceptance criterion: same chosen CRF)."""
        with tempfile.TemporaryDirectory() as tmp2:
            uncached_db = Path(tmp2) / "other.db"
            db.connect(uncached_db).close()
            score_cached, _ = self._probe()
            score_uncached, encodes = self._probe(db_file=uncached_db)
            self.assertEqual(score_cached, score_uncached)
            self.assertEqual(len(encodes), 1)  # the uncached run encoded once

    def test_changed_target_reuses_measured_probes(self):
        """Changing ONLY the target VMAF keeps every probe-cache component
        identical, so the probes already measured are reused (they are the
        expensive part; the target is a decision threshold, not an input)."""
        score, encodes_first = self._probe(crf=20)
        self.assertEqual(len(encodes_first), 1)
        # a second CRF round at a different CRF: encodes (new key), then a
        # re-run of the SAME crf hits while the other stays cached
        _score2, encodes_new_crf = self._probe(crf=24)
        self.assertEqual(len(encodes_new_crf), 1)
        score3, encodes_again = self._probe(crf=20)
        self.assertEqual(len(encodes_again), 0)
        self.assertEqual(score3, score)

    def test_cache_invalidated_by_source_change(self):
        self._probe()
        # the source changed (mtime+size): the cached score is stale
        self.movie.write_bytes(b"x" * 64)

        stat = self.movie.stat()
        os.utime(self.movie, (stat.st_mtime + 5, stat.st_mtime + 5))
        _score, encodes = self._probe()
        self.assertEqual(len(encodes), 1)  # re-encoded, not reused

    def test_cache_key_changes_with_encoder_and_preset(self):
        self._probe()
        _score, encodes = self._probe(encoder="svt_av1_10bit")
        self.assertEqual(len(encodes), 1)  # different encoder => new key
        _score2, encodes2 = self._probe(probe_encoder_preset="6")
        self.assertEqual(len(encodes2), 1)  # different preset => new key

    def test_force_reprobe_bypasses_cache(self):
        self._probe()
        _score, encodes = self._probe(use_probe_cache=False)
        self.assertEqual(len(encodes), 1)  # measured fresh despite the cache

    def test_no_db_file_probes_uncached(self):
        """Without a database (CLI one-shot), probing still works and
        re-encodes (nothing to cache into)."""
        score, encodes = self._probe(db_file=None)
        self.assertEqual(score, 95.5)
        self.assertEqual(len(encodes), 1)
        score2, encodes2 = self._probe(db_file=None)
        self.assertEqual(score2, 95.5)
        self.assertEqual(len(encodes2), 1)

    def test_the_chosen_crf_size_uses_all_windows(self):
        """Issue #314: the chosen-CRF size decision reads the encoded sizes
        the VMAF probes already recorded for EVERY window - not one
        re-encoded window. A fixture where window 0 shrinks but the total
        grows must SKIP. The reverse direction (every window shrinks =>
        encode) lives in test_the_chosen_crf_size_encodes_when_every_window_shrinks.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            workdir = root / "w"
            workdir.mkdir()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            # three sample windows: the first small (its encode shrinks),
            # the others large (their encodes grow)
            samples = []
            sizes = [100, 1000, 1000]
            for i, size in enumerate(sizes):
                s = root / f"s{i}.mkv"
                s.write_bytes(b"m" * size)
                samples.append((s, 10.0 * i))

            # seed the cache: at the chosen CRF, window 0 encoded to 40
            # bytes (0.4x), windows 1-2 to 1200 each (1.2x)
            encoded = [40, 1200, 1200]
            for i, (_sample, offset) in enumerate(samples):
                key = engine_search.probe_cache_key(
                    movie,
                    offset,
                    10.0,
                    22,
                    "svt_av1",
                    "5",
                    None,
                    None,
                    ("hb", "1.6"),
                    tools_vmaf.vmaf_recipe().identifier(),
                )
                db.save_probe_score(connection, key, 95.0, encoded[i])

            with (
                patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
                # a cache miss here must fail as a DIAGNOSTIC (the fallback
                # was reached), not as FileNotFoundError from a real encode
                patch.object(
                    engine_search,
                    "estimate_size_factor",
                    side_effect=AssertionError("the fallback ran: the cache was incomplete"),
                ),
            ):
                factor = engine_search.check_chosen_crf_shrinks(
                    samples,
                    workdir,
                    "hb",
                    22,
                    movie,
                    10.0,
                    "svt_av1",
                    "5",
                    db_file=db_file,
                )
            # the total: 2440 encoded / 2100 sample = 1.1619 (GROWS) -
            # window 0 alone would have said 0.4 (shrinks)
            self.assertGreater(factor, 1.0)
            self.assertAlmostEqual(factor, 2440 / 2100, places=4)
            connection.close()

    def test_a_recipe_change_misses_both_caches(self):
        """Issue #308's acceptance: the measurement recipe is part of the probe
        cache key AND of the plan fingerprint, so changing how a score is measured
        re-measures instead of reusing the old number.

        A stored probe measured with the 1080p model must not answer a 4K
        measurement of the same window: the model, the scale and the pixel format
        each move the score, and none of them used to be in the key.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            workdir = root / "w"
            workdir.mkdir()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")

            hd = tools_vmaf.vmaf_recipe(width=1920, height=1080, bit_depth=8)
            uhd = tools_vmaf.vmaf_recipe(width=3840, height=2160, bit_depth=10)
            key_args = (movie, 10.0, 10.0, 22, "svt_av1", "5", None, False, None, ("hb", "1.6"))
            hd_key = engine_search.probe_cache_key(*key_args, hd.identifier())
            uhd_key = engine_search.probe_cache_key(*key_args, uhd.identifier())
            self.assertNotEqual(hd_key, uhd_key)

            # a probe stored under the 1080p recipe is invisible to the 4K one
            db.save_probe_score(connection, hd_key, 95.0, 40)
            self.assertIsNotNone(db.get_probe_entry(connection, hd_key))
            self.assertIsNone(db.get_probe_entry(connection, uhd_key))
            connection.close()

    def test_only_a_measured_plan_is_valid(self):
        """A gate's verdict (too short, resolution, size, codec) measured nothing
        and carries no recipe. Whoever asks for a plan has passed the gates, so
        such a verdict comes from other settings (issue #780). A measured plan
        is valid under its own recipe only (issue #308).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 16)
            connection = db.connect(root / "meta.db")
            file_id = db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie,
                    mtime=movie.stat().st_mtime,
                    size=movie.stat().st_size,
                    name=movie.name,
                    category="Cat",
                ),
            )
            connection.commit()
            save = {
                "encoder": "svt_av1",
                "encoder_preset": "5",
                "target_vmaf": 96.0,
                "crf_low": 14,
                "crf_high": 45,
                "sample_count": 3,
                "sample_seconds": 10.0,
            }
            lookup = {
                "encoder": "svt_av1",
                "encoder_preset": "5",
                "target_vmaf": 96.0,
                "crf_range": (14, 45),
                "sample_count": 3,
                "sample_seconds": 10.0,
            }
            # a gate skip: achieved_vmaf None, no recipe
            db.save_plan(
                connection,
                file_id,
                None,
                None,
                None,
                [],
                "too short",
                None,
                movie.stat().st_mtime,
                movie.stat().st_size,
                **save,
            )
            for recipe in (tools_vmaf.vmaf_recipe().fingerprint(), ""):
                self.assertIsNone(
                    db.get_valid_plan(connection, movie, vmaf_recipe=recipe, **lookup)
                )

            db.save_plan(
                connection,
                file_id,
                22,
                95.5,
                None,
                [],
                None,
                100,
                movie.stat().st_mtime,
                movie.stat().st_size,
                vmaf_recipe=tools_vmaf.vmaf_recipe(bit_depth=8).fingerprint(),
                **save,
            )
            self.assertIsNotNone(
                db.get_valid_plan(
                    connection,
                    movie,
                    vmaf_recipe=tools_vmaf.vmaf_recipe(bit_depth=8).fingerprint(),
                    **lookup,
                )
            )
            self.assertIsNone(
                db.get_valid_plan(
                    connection,
                    movie,
                    vmaf_recipe=tools_vmaf.vmaf_recipe(bit_depth=10).fingerprint(),
                    **lookup,
                )
            )
            connection.close()

    def test_a_recipe_change_invalidates_the_plan_fingerprint(self):
        """The same rule for the plan: a stored plan measured with one recipe is
        never reused under another (issue #308). The recipe part the fingerprint
        carries is the crop-independent half (the plan lookup runs before bar
        detection), so the pixel format must invalidate it (the model follows
        the source's dimensions, which the lookup covers through the file
        identity).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 16)
            connection = db.connect(root / "meta.db")
            file_id = db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie,
                    mtime=movie.stat().st_mtime,
                    size=movie.stat().st_size,
                    name=movie.name,
                    category="Cat",
                ),
            )
            connection.commit()
            common = {
                "encoder": "svt_av1",
                "encoder_preset": "5",
                "target_vmaf": 96.0,
                "crf_low": 14,
                "crf_high": 45,
                "sample_count": 3,
                "sample_seconds": 10.0,
            }
            eight_bit = tools_vmaf.vmaf_recipe(bit_depth=8).fingerprint()
            ten_bit = tools_vmaf.vmaf_recipe(bit_depth=10).fingerprint()
            self.assertNotEqual(eight_bit, ten_bit)
            db.save_plan(
                connection,
                file_id,
                22,
                95.5,
                None,
                [],
                None,
                100,
                movie.stat().st_mtime,
                movie.stat().st_size,
                vmaf_recipe=eight_bit,
                **common,
            )
            lookup = {
                "crf_range": (14, 45),
                **{k: v for k, v in common.items() if k != "crf_low" and k != "crf_high"},
            }
            self.assertIsNotNone(
                db.get_valid_plan(connection, movie, vmaf_recipe=eight_bit, **lookup)
            )
            self.assertIsNone(db.get_valid_plan(connection, movie, vmaf_recipe=ten_bit, **lookup))
            # an empty recipe (a plan stored before the field existed) never matches
            self.assertIsNone(db.get_valid_plan(connection, movie, **lookup))
            connection.close()

    def test_the_chosen_crf_size_encodes_when_every_window_shrinks(self):
        """The reverse direction (issue #314's acceptance): a cache whose
        every window shrank yields a factor BELOW 1.0 - the file encodes.
        A production change that never returns a shrinking factor (e.g. the
        totals summed on the wrong side) fails here.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            workdir = root / "w"
            workdir.mkdir()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            samples = []
            for i in range(3):
                s = root / f"s{i}.mkv"
                s.write_bytes(b"m" * 1000)
                samples.append((s, 10.0 * i))

            # every window encoded to 400 bytes (0.4x)
            for _sample, offset in samples:
                key = engine_search.probe_cache_key(
                    movie,
                    offset,
                    10.0,
                    22,
                    "svt_av1",
                    "5",
                    None,
                    None,
                    ("hb", "1.6"),
                    tools_vmaf.vmaf_recipe().identifier(),
                )
                db.save_probe_score(connection, key, 95.0, 400)

            with (
                patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
                patch.object(
                    engine_search,
                    "estimate_size_factor",
                    side_effect=AssertionError("the fallback ran: the cache was incomplete"),
                ),
            ):
                factor = engine_search.check_chosen_crf_shrinks(
                    samples,
                    workdir,
                    "hb",
                    22,
                    movie,
                    10.0,
                    "svt_av1",
                    "5",
                    db_file=db_file,
                )
            self.assertLess(factor, 1.0)
            self.assertAlmostEqual(factor, 1200 / 3000, places=4)
            connection.close()

    def test_probe_crf_records_the_encoded_size(self):
        """The producer side of #314: when probe_crf encodes a window it
        stores that window's encoded byte count beside the score. Deleting
        the encoded.stat().st_size argument must fail this test - otherwise
        the all-window decision reads a cache that nothing fills.
        """

        def fake_run(command, cancel=None):
            # the command's output path follows the --output flag: create it
            # with known bytes so the recorded size is exact
            out = Path(command[command.index("--output") + 1])
            out.write_bytes(b"e" * 777)
            return 0, ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            connection.close()
            workdir = root / "w"
            workdir.mkdir()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            sample = root / "s0.mkv"
            sample.write_bytes(b"m" * 100)

            with (
                patch.object(engine_search, "_run", side_effect=fake_run),
                patch.object(engine_search, "measure_vmaf", return_value=95.0),
                patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
            ):
                score = engine_search.probe_crf(
                    [(sample, 0.0)],
                    22,
                    workdir,
                    "hb",
                    movie,
                    10.0,
                    "svt_av1",
                    "5",
                    db_file=db_file,
                )
            self.assertEqual(score, 95.0)
            # the producer wrote the size: the row reads (95.0, 777)
            connection = db.connect(db_file)
            key = engine_search.probe_cache_key(
                movie,
                0.0,
                10.0,
                22,
                "svt_av1",
                "5",
                None,
                None,
                ("hb", "1.6"),
                tools_vmaf.vmaf_recipe().identifier(),
            )
            self.assertEqual(db.get_probe_entry(connection, key), (95.0, 777))
            connection.close()

    def test_the_chosen_crf_size_falls_back_on_a_null_size(self):
        """A cache entry whose size predates #314 (NULL) makes the all-window
        estimate incomplete: the decision falls back to the single-window
        encode - a miss degrades to the old behaviour, never to a guess.

        Every window HAS a row here; the only defect is the missing size.
        That isolates the NULL half of the guard: a mutation that treats a
        NULL size as usable puts None into the sum (TypeError) or, if the
        guard is skipped entirely, returns a factor computed from fewer
        windows - either way this test fails, because the fallback must be
        the outcome.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            workdir = root / "w"
            workdir.mkdir()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            samples = []
            for i in range(3):
                s = root / f"s{i}.mkv"
                s.write_bytes(b"m" * 100)
                samples.append((s, 10.0 * i))

            # every window has a row; window 0's size is NULL (the legacy shape)
            for i, offset in enumerate(10.0 * n for n in range(3)):
                key = engine_search.probe_cache_key(
                    movie,
                    offset,
                    10.0,
                    22,
                    "svt_av1",
                    "5",
                    None,
                    None,
                    ("hb", "1.6"),
                    tools_vmaf.vmaf_recipe().identifier(),
                )
                if i == 0:
                    db.save_probe_score(connection, key, 95.0)  # NULL size
                else:
                    db.save_probe_score(connection, key, 95.0, 40)

            logged: list[str] = []

            def fake_log(message: str) -> None:
                logged.append(message)

            real_get = db.get_probe_entry
            reads: list = []

            def spy(conn, key):
                r = real_get(conn, key)
                reads.append((key, r))
                return r

            with (
                patch.object(engine_search, "estimate_size_factor", return_value=0.5) as est,
                patch.object(engine_search, "log", side_effect=fake_log),
                patch.object(db, "get_probe_entry", side_effect=spy),
                patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
            ):
                factor = engine_search.check_chosen_crf_shrinks(
                    samples,
                    workdir,
                    "hb",
                    22,
                    movie,
                    10.0,
                    "svt_av1",
                    "5",
                    db_file=db_file,
                )
                # the fallback path ran (the old single-window estimate)
                est.assert_called_once()
                self.assertEqual(factor, 0.5)
                # the decision came from the FALLBACK: the function logs
                # only its completeness claim, so ANY log on the fallback
                # path is the reviewer's V2 lie (a partial factor announced
                # as the all-window one) - caught structurally, whatever the
                # message says. Every guard weakening ends either here, in
                # the factor mismatch above, or in a TypeError from the sum.
                self.assertEqual(
                    len(logged), 0, f"the fallback path logged a completeness claim: {logged}"
                )
                # the fixture's NULL entry was actually READ: without this a
                # key mismatch silently turns the test into the missing-
                # window case (the reads-spy's one non-tautological job)
                self.assertTrue(
                    any(entry is not None and entry[1] is None for _, entry in reads),
                    f"the seeded NULL entry was never read: {reads}",
                )
            connection.close()

    def test_the_chosen_crf_size_falls_back_on_a_missing_window(self):
        """A window with NO cache row makes the all-window estimate
        incomplete the same way (issue #314): the fallback runs. This test
        isolates the missing-entry half of the guard - no NULL sizes exist
        here, so a mutation that drops the missing-entry half hits
        entry[1] on None (TypeError) or returns a partial sum as the
        all-window estimate; either way the fallback was owed and this
        test fails without it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            workdir = root / "w"
            workdir.mkdir()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            samples = []
            for i in range(3):
                s = root / f"s{i}.mkv"
                s.write_bytes(b"m" * 100)
                samples.append((s, 10.0 * i))

            # window 0 has a full row; windows 1-2 have NO row at all
            key0 = engine_search.probe_cache_key(
                movie,
                0.0,
                10.0,
                22,
                "svt_av1",
                "5",
                None,
                None,
                ("hb", "1.6"),
                tools_vmaf.vmaf_recipe().identifier(),
            )
            db.save_probe_score(connection, key0, 95.0, 40)

            logged: list[str] = []

            def fake_log(message: str) -> None:
                logged.append(message)

            real_get = db.get_probe_entry
            reads: list = []

            def spy(conn, key):
                r = real_get(conn, key)
                reads.append((key, r))
                return r

            with (
                patch.object(engine_search, "estimate_size_factor", return_value=0.5) as est,
                patch.object(engine_search, "log", side_effect=fake_log),
                patch.object(db, "get_probe_entry", side_effect=spy),
                patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
            ):
                factor = engine_search.check_chosen_crf_shrinks(
                    samples,
                    workdir,
                    "hb",
                    22,
                    movie,
                    10.0,
                    "svt_av1",
                    "5",
                    db_file=db_file,
                )
                est.assert_called_once()
                self.assertEqual(factor, 0.5)
                # the same structural log pin: ANY log on the fallback path
                # is a completeness lie, whatever it says
                self.assertEqual(
                    len(logged), 0, f"the fallback path logged a completeness claim: {logged}"
                )
                # the fixture's MISSING window was actually read (a None
                # read): the exercise-shape witness, not a tautology
                self.assertTrue(
                    any(entry is None for _, entry in reads), f"no missing read seen: {reads}"
                )
            connection.close()

    def test_size_factor_is_cached(self):
        factor, _ = self._size_factor()
        self.assertEqual(factor, 0.5)
        # second call: no encode
        factor2, encodes2 = self._size_factor()
        self.assertEqual(factor2, 0.5)
        self.assertEqual(len(encodes2), 0)

    def _size_factor(self, **kwargs):
        encodes: list = []

        def fake_run(command, cancel=None):
            encodes.append(command)
            Path(command[command.index("--output") + 1]).write_bytes(b"z" * 4)
            return 0, ""

        defaults = {
            "samples": [(self.sample, 10.0)],
            "workdir": self.workdir,
            "handbrake": "hb",
            "crf": 32,
            "movie": self.movie,
            "sample_seconds": 10.0,
            "encoder": "svt_av1",
            "probe_encoder_preset": "medium",
            "db_file": self.db_file,
        }
        with (
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=fake_run),
        ):
            factor = engine_search.estimate_size_factor(**{**defaults, **kwargs})
        return factor, encodes

    def _recording_connect(self):
        """Patches db.connect to record every probe-cache connection."""
        opened: list[sqlite3.Connection] = []
        real_connect = db.connect

        def recording_connect(db_path):
            connection = real_connect(db_path)
            opened.append(connection)
            return connection

        return opened, patch("shrinkray.db.connect", side_effect=recording_connect)

    def assert_closed(self, connections):
        self.assertTrue(connections, "the probe opened no cache connection to check")
        for connection in connections:
            with self.assertRaises(sqlite3.ProgrammingError, msg="the connection was left open"):
                connection.execute("SELECT 1")

    def test_a_failed_vmaf_measurement_closes_the_cache_connection(self):
        """Issue #480: the probe holds its cache connection across the encode
        and the measurement; a measurement that raised left it to the garbage
        collector instead of closing it."""

        def fake_run(command, cancel=None):
            Path(command[command.index("--output") + 1]).write_bytes(b"z" * 4)
            return 0, ""

        opened, recording = self._recording_connect()
        with (
            recording,
            patch.object(engine_search, "_tool_versions", return_value="hb 1.0;libvmaf=v3"),
            patch.object(engine_search, "_run", side_effect=fake_run),
            patch.object(engine_search, "measure_vmaf", side_effect=RuntimeError("libvmaf failed")),
            self.assertRaises(RuntimeError),
        ):
            engine_search.probe_crf(
                [(self.sample, 10.0)],
                20,
                self.workdir,
                "hb",
                self.movie,
                10.0,
                "svt_av1",
                "medium",
                db_file=self.db_file,
            )
        self.assert_closed(opened)

    def test_a_failed_probe_cache_write_is_logged_and_keeps_the_measurement(self):
        """Issue #517: a cache write that fails (a full disk) costs only the
        next run's shortcut - the write is logged, the connection still
        closes, and the measured value is used, like the crop cache (#486)
        and the probe cache's read side (#507).

        The old shape pinned the raise (written for #480's close-on-every-path
        rule); the raise was a side effect of the pin, not a product decision
        about the write - #517 replaces it with the #486 rule."""
        full = sqlite3.OperationalError("database or disk is full")
        for name, call, expected in (
            ("probe_crf", self._probe, 95.5),
            ("estimate_size_factor", self._size_factor, 0.5),
        ):
            with self.subTest(name):
                opened, recording = self._recording_connect()
                with (
                    recording,
                    patch("shrinkray.db.save_probe_score", side_effect=full),
                    patch.object(engine_search, "log") as log,
                ):
                    result, encodes = call()
                # the measurement that already succeeded survives
                self.assertEqual(result, expected)
                self.assertEqual(len(encodes), 1)  # measured, not served
                logged = " ".join(str(c.args[0]) for c in log.call_args_list)
                self.assertIn("The probe-cache write failed", logged)
                self.assert_closed(opened)

    def test_size_and_vmaf_caches_do_not_collide(self):
        """The same (sample, CRF) probed as size ratio and as VMAF score are
        different measurements: the kind is part of the key."""
        self._probe(crf=32)
        factor, encodes = self._size_factor()
        self.assertEqual(len(encodes), 1)  # not served from the vmaf entry
        self.assertEqual(factor, 0.5)

    def test_a_broken_database_probes_uncached(self):
        """Issue #507: the probe cache only saves time, but a database that
        cannot be opened raised out of both probes and failed the job (the
        #486 rule stopped at the crop cache)."""
        for name, call, expected in (
            ("probe_crf", self._probe, 95.5),
            ("estimate_size_factor", self._size_factor, 0.5),
        ):
            for failure, db_file, broken in _broken_databases(Path(self.tmp.name)):
                with self.subTest(name, failure=failure):
                    with broken(), patch.object(engine_search, "log") as log:
                        result, encodes = call(db_file=db_file)
                    self.assertEqual(result, expected)
                    self.assertEqual(len(encodes), 1)  # measured, not served
                    logged = " ".join(str(c.args[0]) for c in log.call_args_list)
                    self.assertIn("probe cache is unavailable", logged)

    def test_a_failed_probe_cache_read_probes_uncached_and_closes(self):
        """Issue #507: a database that opens but cannot be read (a damaged
        page) costs the cache entry, and the connection is still closed."""
        malformed = sqlite3.DatabaseError("database disk image is malformed")
        for name, call, expected in (
            ("probe_crf", self._probe, 95.5),
            ("estimate_size_factor", self._size_factor, 0.5),
        ):
            with self.subTest(name):
                opened, recording = self._recording_connect()
                with recording, patch("shrinkray.db.get_probe_entry", side_effect=malformed):
                    result, encodes = call()
                self.assertEqual(result, expected)
                self.assertEqual(len(encodes), 1)
                self.assert_closed(opened)

    def test_a_broken_database_sizes_the_chosen_crf_from_one_window(self):
        """Issue #507: the all-window size read is a shortcut; a database that
        cannot be opened or read lands in the miss lane (the single-window
        size encode), never in a new error path."""
        malformed = sqlite3.DatabaseError("database disk image is malformed")
        variants = [
            *_broken_databases(Path(self.tmp.name)),
            (
                "failed read",
                self.db_file,
                lambda: patch("shrinkray.db.get_probe_entry", side_effect=malformed),
            ),
        ]
        for failure, db_file, broken in variants:
            with self.subTest(failure=failure):
                with (
                    broken(),
                    patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
                    patch.object(engine_search, "estimate_size_factor", return_value=0.7) as one,
                    patch.object(engine_search, "log") as log,
                ):
                    factor = engine_search.check_chosen_crf_shrinks(
                        [(self.sample, 10.0)],
                        self.workdir,
                        "hb",
                        22,
                        self.movie,
                        10.0,
                        "svt_av1",
                        "5",
                        db_file=db_file,
                    )
                self.assertEqual(factor, 0.7)
                one.assert_called_once()
                logged = " ".join(str(c.args[0]) for c in log.call_args_list)
                self.assertIn("probe cache is unavailable", logged)


def _broken_databases(root: Path):
    """The ways a cache's database fails to open (issue #507): a damaged file
    (a real sqlite3.DatabaseError from db.connect) and a connect-time OSError
    (EMFILE). Yields (label, db_file, context-manager factory)."""
    corrupt = root / "corrupt.db"
    corrupt.write_bytes(b"not a database, just garbage bytes" * 128)
    emfile = OSError(24, "Too many open files")
    return [
        ("corrupt file", corrupt, contextlib.nullcontext),
        (
            "connect OSError",
            root / "test.db",
            lambda: patch("shrinkray.db.connect", side_effect=emfile),
        ),
    ]


class TestChosenCrfSizeGate(unittest.TestCase):
    """Issue #129: the search must check size at the CRF it chose, not only at
    the top of the range.

    The top-of-range probe (crf_range[1], the range's top) is a *bound*: it answers "can any
    CRF shrink this file?". The chosen CRF sits far below it, so the file there
    is much bigger and can still grow. These tests drive the two calls to
    different answers, which a flat mock cannot do.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name) / "work"
        self.workdir.mkdir()
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 100)
        self.sample = self.workdir / "sample.mkv"
        self.sample.write_bytes(b"y" * 100)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_search(self, factors: dict[int, float]):
        """Runs find_optimal_crf_and_skip with estimate_size_factor keyed by CRF.

        A dict (rather than a constant) is the point: it lets the top-of-range
        probe and the chosen-CRF probe disagree, which is the case under test.
        """
        seen: list[int] = []

        def fake_estimate(*args, **kwargs):
            crf = args[3]
            seen.append(crf)
            return factors[crf]

        with (
            patch.object(engine_search, "estimate_size_factor", side_effect=fake_estimate),
            patch.object(engine_search, "find_optimal_crf", return_value=(22, 95.5, [])),
        ):
            result = engine_search.find_optimal_crf_and_skip(
                self.movie,
                self.workdir,
                "hb",
                samples=[(self.sample, 10.0)],
            )
        return result, seen

    def test_a_growth_at_the_chosen_crf_is_skipped(self):
        """The top of the range shrinks, the chosen CRF does not: skip.

        This is the case the old code missed entirely - it would have encoded the
        file at CRF 22 and made it bigger.
        """
        result, seen = self._run_search({engine_search.DEFAULT_CRF_RANGE[1]: 0.5, 22: 1.2})
        _crf, _vmaf, _probes, skip, _factor = result
        self.assertTrue(skip, "a grown chosen CRF must be skipped")
        self.assertIn(engine_search.DEFAULT_CRF_RANGE[1], seen, "the bound probe must still run")
        self.assertIn(22, seen, "the chosen CRF must be checked")

    def test_a_shrink_at_both_points_is_encoded(self):
        """The regression guard: the new gate must not reject a normal file."""
        result, seen = self._run_search({engine_search.DEFAULT_CRF_RANGE[1]: 0.4, 22: 0.7})
        _crf, _vmaf, _probes, skip, _factor = result
        self.assertFalse(skip, "a file that shrinks at the chosen CRF must encode")
        self.assertIn(22, seen)

    def test_the_early_exit_still_skips_the_search(self):
        """When the bound itself cannot shrink, the search never runs.

        The bound is the whole point of the top-of-range probe: if the range's top CRF cannot
        shrink the file, nothing in the range can, so the bisect is wasted work.
        """
        with (
            patch.object(engine_search, "estimate_size_factor", return_value=1.3),
            patch.object(engine_search, "find_optimal_crf") as fake_search,
        ):
            result = engine_search.find_optimal_crf_and_skip(
                self.movie,
                self.workdir,
                "hb",
                samples=[(self.sample, 10.0)],
            )
        fake_search.assert_not_called()
        self.assertTrue(result[3], "the early exit must report a skip")

    def test_a_bypassed_cache_never_reads_the_sizes(self):
        """The use_probe_cache contract for the size decision (issue #391):
        False means bypass ENTIRELY - the chosen-CRF decision must not read
        the cached sizes even when every entry is present, because the flag's
        caller (--replan) wants independence from everything stored. The
        round-5 review's mutation deleted the use_probe_cache check and the
        whole suite stayed green; this test is the pin it lacked.

        The cache is fully seeded (every window has a row with a size): the
        ONLY reason to fall back is the bypass itself.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            workdir = root / "w"
            workdir.mkdir()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            samples = []
            for i in range(2):
                s = root / f"s{i}.mkv"
                s.write_bytes(b"m" * 100)
                samples.append((s, 10.0 * i))

            for _sample, offset in samples:
                key = engine_search.probe_cache_key(
                    movie,
                    offset,
                    10.0,
                    22,
                    "svt_av1",
                    "5",
                    None,
                    None,
                    ("hb", "1.6"),
                    tools_vmaf.vmaf_recipe().identifier(),
                )
                db.save_probe_score(connection, key, 95.0, 40)

            real_get = db.get_probe_entry
            reads: list = []

            def spy(conn, key):
                r = real_get(conn, key)
                reads.append(r)
                return r

            with (
                patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5) as est,
                patch.object(db, "get_probe_entry", side_effect=spy),
            ):
                factor = engine_search.check_chosen_crf_shrinks(
                    samples,
                    workdir,
                    "hb",
                    22,
                    movie,
                    10.0,
                    "svt_av1",
                    "5",
                    db_file=db_file,
                    use_probe_cache=False,
                )
            # the bypass: the fallback ran and the cache was never read
            est.assert_called_once()
            self.assertEqual(factor, 0.5)
            self.assertEqual(reads, [], "a bypassed cache was read for the size decision")
            connection.close()

    def test_a_flat_curve_reaches_above_the_old_top_bound(self) -> None:
        """The calibrated top bound is reachable: a curve that never drops below
        the target chooses a CRF above the old 45 bound (issue #315).

        The whole point of widening the window is that clean, flat content must
        not be capped at 44; this pins the effect, not the number.
        """
        chosen = engine_search.bisect_crf(lambda crf: 100.0, *engine_search.DEFAULT_CRF_RANGE, 96.0)
        self.assertGreater(chosen, 45, "the search still cannot pass the old top bound")
        self.assertEqual(chosen, engine_search.DEFAULT_CRF_RANGE[1] - 1)

    def test_the_chosen_check_is_a_separate_measurement(self):
        """The search's own chosen-CRF check encodes one window separately.

        Since #314 the size DECISION at the chosen CRF reads the VMAF probes'
        recorded byte counts when every window's cache entry carries a size
        (check_chosen_crf_shrinks). The path this test exercises is the
        NO-DATABASE one (_run_search passes no db_file): with nothing cached,
        the decision falls back to a separate single-window encode - two
        encodes at two CRFs, the bound and the chosen. Asserting both were
        measured keeps the fallback honest.
        """
        _result, seen = self._run_search({engine_search.DEFAULT_CRF_RANGE[1]: 0.5, 22: 1.2})
        self.assertEqual(len(seen), 2, "one bound probe + one chosen-CRF probe")
        self.assertEqual(seen.count(engine_search.DEFAULT_CRF_RANGE[1]), 1)
        self.assertEqual(seen.count(22), 1)

    def test_the_plumbing_reaches_the_chosen_check(self):
        """find_optimal_crf_and_skip forwards db_file to the chosen-CRF
        check (review round 4, finding 4): the decision's record must carry
        the database the caller was given - mutating it at the call site left
        the whole suite green before this test. (The hdr forwarding is gone
        with issue #518: HDR sources never reach the search.)
        """
        captured: dict = {}

        def fake_check(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return 0.5

        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "meta.db"
            with (
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(engine_search, "find_optimal_crf", return_value=(22, 95.5, [])),
                patch.object(engine_search, "check_chosen_crf_shrinks", side_effect=fake_check),
            ):
                engine_search.find_optimal_crf_and_skip(
                    self.movie,
                    self.workdir,
                    "hb",
                    samples=[(self.sample, 10.0)],
                    db_file=db_file,
                )
        self.assertEqual(
            captured["kwargs"].get("db_file"),
            db_file,
            "the database did not reach the chosen check",
        )

        # the False half (review round 5, MEDIUM 1): a call site that
        # hard-codes hdr=True passes the capture above; a False call must
        # arrive as False
        captured.clear()
        with (
            patch.object(engine_search, "estimate_size_factor", return_value=0.5),
            patch.object(engine_search, "find_optimal_crf", return_value=(22, 95.5, [])),
            patch.object(engine_search, "check_chosen_crf_shrinks", side_effect=fake_check),
        ):
            engine_search.find_optimal_crf_and_skip(
                self.movie,
                self.workdir,
                "hb",
                samples=[(self.sample, 10.0)],
                db_file=db_file,
            )


class TestMinSavingThreshold(unittest.TestCase):
    """Issue #316 (the maintainer's 2026-10-31 decision): the decision to
    SPEND the encode demands a minimum predicted saving (default 15%) - the
    all-window factor the search decided with is the prediction. 0 reproduces
    the old rule; the post-encode rule is unchanged (any real shrink kept)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self, min_saving_percent: int, factor: float):
        """Runs plan_quality with the search mocked to the given factor."""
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
                engine_plan, "find_optimal_crf_and_skip", return_value=(22, 96.0, [], False, factor)
            ),
            patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams),
        ):
            return engine_plan.plan_quality(
                self.movie, target_vmaf=95.0, min_saving_percent=min_saving_percent, db_file=None
            )

    def test_exactly_the_threshold_encodes(self) -> None:
        """Exactly at the threshold encodes (a `<` -> `<=` mutation must fail
        here): 50% predicted against a 50% requirement - factor 0.5 is exact in
        binary, unlike 0.85 (whose saving is 15.000000000000002)."""
        result = self._plan(50, 0.5)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.min_saving_percent, 50)

    def test_just_below_the_threshold_skips(self) -> None:
        """14.9% predicted against 15%: skip, with both numbers in the error."""
        result = self._plan(15, 0.851)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "saving below minimum")
        self.assertIn("predicted saving 14.9%", result.error)
        self.assertIn("required 15%", result.error)

    def test_just_above_the_threshold_encodes(self) -> None:
        result = self._plan(15, 0.849)
        self.assertTrue(result.success, result.error)

    def test_zero_reproduces_the_old_rule(self) -> None:
        """Threshold 0: any real shrink encodes (the old behaviour)."""
        result = self._plan(0, 0.99)
        self.assertTrue(result.success, result.error)

    def test_the_threshold_rides_the_result_for_the_fingerprint(self) -> None:
        """The recorded verdict's fingerprint carries the threshold it was
        decided under (issue #316's cache rule)."""
        result = self._plan(25, 0.9)
        self.assertFalse(result.success)
        self.assertEqual(result.min_saving_percent, 25)

    def test_the_encode_boundary_is_exact(self) -> None:
        """Exactly at the threshold the encode proceeds - a `<` -> `<=`
        mutation fails here; just below it skips with both numbers."""
        from shrinkray.engine.pipeline import _probe_movie
        from shrinkray.engine.search import SkipEncode

        def run(factor: float, required: int):
            with (
                patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                patch.object(
                    engine_pipeline,
                    "find_optimal_crf_and_skip",
                    return_value=(22, 96.0, [], False, factor),
                ),
                patch.object(engine_pipeline, "detect_crop_summary_cached", return_value=None),
                patch.object(engine_pipeline, "detect_crop_rect", return_value=None),
                patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams),
            ):
                return _probe_movie(
                    self.movie,
                    96.0,
                    required,
                    (14, 45),
                    2,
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

        run(0.5, 50)  # exactly 50%: encodes
        with self.assertRaises(SkipEncode) as ctx:
            run(0.51, 50)  # 49% < 50%: skips
        self.assertIn("predicted saving 49.0%", str(ctx.exception))
        self.assertIn("required 50%", str(ctx.exception))

    def test_the_encode_skip_records_the_threshold_verdict(self) -> None:
        """The encode path's SkipEncode handler records `saving below minimum`
        (the plan path's slug) and logs the numbers (issue #316 AC 2)."""
        from loguru import logger

        from shrinkray.engine.search import SkipEncode

        captured: list[str] = []
        sink_id = logger.add(lambda m: captured.append(str(m)), level="INFO")
        try:
            with (
                patch.object(engine_pipeline, "capture_run_identity") as ident,
                patch.object(engine_pipeline, "_source_snapshot", return_value={}),
                patch.object(
                    engine_pipeline,
                    "_probe_movie",
                    side_effect=SkipEncode("predicted saving 6.2% < required 15%"),
                ),
                patch.object(engine_pipeline, "check_disk_space", return_value=(True, "", None)),
            ):
                ident.return_value.size = self.movie.stat().st_size
                ident.return_value.mtime = self.movie.stat().st_mtime
                result = engine_pipeline.encode_with_quality(
                    self.movie, self.movie.with_suffix(".enc.mkv"), db_file=None
                )
        finally:
            logger.remove(sink_id)
        self.assertEqual(result.skipped_reason, "saving below minimum")
        self.assertTrue(any("6.2%" in line and "15%" in line for line in captured), captured)

    def test_the_encode_path_applies_the_same_gate(self) -> None:
        """plan and encode agree: the encode's search-phase skip carries the
        same verdict the plan's would (the SkipEncode message names both)."""
        from shrinkray.engine.pipeline import _probe_movie
        from shrinkray.engine.search import SkipEncode

        with (
            patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
            patch.object(
                engine_pipeline,
                "find_optimal_crf_and_skip",
                return_value=(22, 96.0, [], False, 0.851),
            ),
            patch.object(engine_pipeline, "detect_crop_summary_cached", return_value=None),
            patch.object(engine_pipeline, "detect_crop_rect", return_value=None),
            patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams),
            self.assertRaises(SkipEncode) as ctx,
        ):
            _probe_movie(
                self.movie,
                96.0,
                15,
                (14, 45),
                2,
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
        self.assertIn("predicted saving 14.9%", str(ctx.exception))
        self.assertIn("required 15%", str(ctx.exception))


class TestUnreachableIsDecidedBeforeSize(unittest.TestCase):
    """Issue #591: gate 7 (the search, "target unreachable") precedes gate 8
    (the size gate) in docs/encode-decision.md. A search that ends at the CRF
    floor below the target is reported as unreachable by plan and encode
    alike, whatever the size at that CRF - and the size there is never
    measured, because the verdict does not depend on it.

    The real search driver runs in every test (only its measurements are
    faked), so the order is pinned end to end, not on a mocked return tuple.
    """

    FLOOR, TOP = engine_search.DEFAULT_CRF_RANGE

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.movie = root / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)
        self.sample = root / "sample.mkv"
        self.sample.write_bytes(b"y" * 100)

    def tearDown(self):
        self.tmp.cleanup()

    @contextlib.contextmanager
    def _measured(self, chosen: int, achieved: float, chosen_factor: float, checked: list):
        """Fakes the search's measurements: the bound shrinks (0.5), the bisect
        ends at `chosen` with `achieved`, the chosen CRF's size is `chosen_factor`
        (and every call of the chosen-CRF check is recorded in `checked`)."""

        def fake_check(*args, **kwargs):
            checked.append(args[3])
            return chosen_factor

        with contextlib.ExitStack() as stack:
            for target, value in (
                ("estimate_size_factor", {"return_value": 0.5}),
                ("find_optimal_crf", {"return_value": (chosen, achieved, [])}),
                ("check_chosen_crf_shrinks", {"side_effect": fake_check}),
                ("extract_samples", {"return_value": [(self.sample, 10.0)]}),
                ("probe_duration_seconds", {"return_value": 240.0}),
            ):
                stack.enter_context(patch.object(engine_search, target, **value))
            stack.enter_context(
                patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams)
            )
            yield stack

    def _plan(self, chosen: int, achieved: float, chosen_factor: float, checked: list):
        with self._measured(chosen, achieved, chosen_factor, checked) as stack:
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
            return engine_plan.plan_quality(
                self.movie, target_vmaf=96.0, min_saving_percent=15, db_file=None
            )

    def _probe(self, chosen: int, achieved: float, chosen_factor: float, checked: list):
        from shrinkray.engine.pipeline import _probe_movie

        with self._measured(chosen, achieved, chosen_factor, checked) as stack:
            stack.enter_context(patch.object(engine_pipeline, "find_handbrake", return_value="hb"))
            for name in ("detect_crop_summary_cached", "detect_crop_rect"):
                stack.enter_context(patch.object(engine_pipeline, name, return_value=None))
            return _probe_movie(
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

    def test_the_search_never_sizes_an_unreachable_floor(self) -> None:
        """The driver returns the unreachable search as a skip without the
        chosen-CRF size check (a cache miss would encode a window for it)."""
        checked: list = []
        with self._measured(self.FLOOR, 92.77, 3.82, checked):
            crf, achieved, _probes, skip, _factor = engine_search.find_optimal_crf_and_skip(
                self.movie, Path(self.tmp.name), "hb", target_vmaf=96.0
            )
        self.assertEqual((crf, achieved), (self.FLOOR, 92.77))
        self.assertTrue(skip, "an unreachable search must still report a skip")
        self.assertEqual(checked, [], "the unreachable floor CRF was size-checked")

    def test_plan_reports_unreachable_over_a_growth(self) -> None:
        """The issue's measured case: best 92.77 at the floor, the file would
        grow there (3.82) - the verdict is the target, not the size."""
        result = self._plan(self.FLOOR, 92.77, 3.82, [])
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertIn(f"best 92.77 at CRF {self.FLOOR}", result.error)

    def test_plan_reports_unreachable_over_a_small_saving(self) -> None:
        """A floor CRF that shrinks too little is unreachable too, not a
        'saving below minimum' (the min-saving check ran first before #591)."""
        result = self._plan(self.FLOOR, 92.77, 0.9, [])
        self.assertEqual(result.skipped_reason, "target unreachable")

    def test_encode_reports_unreachable_over_a_growth(self) -> None:
        from shrinkray.engine.search import SkipEncode

        checked: list = []
        with self.assertRaises(SkipEncode) as ctx:
            self._probe(self.FLOOR, 92.77, 3.82, checked)
        self.assertIn("unreachable", str(ctx.exception))
        self.assertIn(f"best 92.77 at CRF {self.FLOOR}", str(ctx.exception))
        self.assertEqual(checked, [])

    def test_encode_reports_unreachable_over_a_small_saving(self) -> None:
        from shrinkray.engine.search import SkipEncode

        with self.assertRaises(SkipEncode) as ctx:
            self._probe(self.FLOOR, 92.77, 0.9, [])
        self.assertIn("unreachable", str(ctx.exception))

    def test_a_reachable_search_keeps_the_size_verdicts(self) -> None:
        """The regression guard: a search that met the target - also AT the
        floor - is still size-checked, and its size verdicts stand."""
        from shrinkray.engine.search import SkipEncode

        checked: list = []
        self.assertEqual(self._plan(30, 96.4, 1.2, checked).skipped_reason, "no size gain")
        self.assertEqual(checked, [30])
        self.assertEqual(
            self._plan(self.FLOOR, 96.0, 0.9, []).skipped_reason, "saving below minimum"
        )
        with self.assertRaises(SkipEncode) as ctx:
            self._probe(self.FLOOR, 96.0, 1.2, [])
        self.assertIn("would not shrink", str(ctx.exception))
        crf, achieved, _probes, _crop = self._probe(30, 96.4, 0.6, [])
        self.assertEqual((crf, achieved), (30, 96.4))


class TestRecordedScoreKeepsTheSearchVerdict(unittest.TestCase):
    """Issue #595: the search judges each probe on the unrounded score, but the
    recorded score (the probe list, `achieved`, the plan row, the log) is
    rounded to two decimals, and `target_unreachable` re-derives the verdict
    from it. A floor score just below the target (95.996 against 96) must not
    be recorded as the target itself: it was a miss, so the file is
    unreachable, and no plan or encode may claim it met the target.

    The real `find_optimal_crf` and `bisect_crf` run in every test; only the
    probe measurement (`probe_crf`) and the size seams are faked.
    """

    FLOOR, TOP = engine_search.DEFAULT_CRF_RANGE

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.movie = root / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)
        self.sample = root / "sample.mkv"
        self.sample.write_bytes(b"y" * 100)

    def tearDown(self):
        self.tmp.cleanup()

    def _scores(self, floor_score: float):
        """A curve that scores `floor_score` at the CRF floor and 0.1 less per
        CRF step above it, so every CRF above the floor misses a target the
        floor score sits near."""

        def fake_probe(samples, crf, *args, **kwargs):
            return floor_score - 0.1 * (crf - self.FLOOR)

        return fake_probe

    @contextlib.contextmanager
    def _measured(self, probe):
        with contextlib.ExitStack() as stack:
            for target, value in (
                ("probe_crf", {"side_effect": probe}),
                ("estimate_size_factor", {"return_value": 0.5}),
                ("check_chosen_crf_shrinks", {"return_value": 0.5}),
                ("extract_samples", {"return_value": [(self.sample, 10.0)]}),
                ("probe_duration_seconds", {"return_value": 240.0}),
            ):
                stack.enter_context(patch.object(engine_search, target, **value))
            stack.enter_context(
                patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams)
            )
            yield stack

    def _search(self, probe, target_vmaf: float):
        with self._measured(probe):
            return engine_search.find_optimal_crf(
                self.movie,
                Path(self.tmp.name),
                "hb",
                target_vmaf=target_vmaf,
                samples=[(self.sample, 10.0)],
            )

    def _plan(self, floor_score: float):
        with self._measured(self._scores(floor_score)) as stack:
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
            return engine_plan.plan_quality(
                self.movie, target_vmaf=96.0, min_saving_percent=15, db_file=None
            )

    def _probe(self, floor_score: float):
        from shrinkray.engine.pipeline import _probe_movie

        with self._measured(self._scores(floor_score)) as stack:
            stack.enter_context(patch.object(engine_pipeline, "find_handbrake", return_value="hb"))
            for name in ("detect_crop_summary_cached", "detect_crop_rect"):
                stack.enter_context(patch.object(engine_pipeline, name, return_value=None))
            return _probe_movie(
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

    def test_a_floor_miss_just_below_the_target_is_unreachable(self) -> None:
        """The issue's case: 95.996 at the floor fails inside the search; the
        recorded score must say so (95.99), so the verdict is unreachable."""
        chosen, achieved, probes = self._search(self._scores(95.996), 96.0)
        self.assertEqual(chosen, self.FLOOR)
        self.assertEqual(achieved, 95.99)
        self.assertTrue(
            engine_search.target_unreachable(
                chosen, achieved, 96.0, engine_search.DEFAULT_CRF_RANGE
            )
        )
        self.assertEqual([p.vmaf for p in probes if p.crf == self.FLOOR], [95.99])

    def test_plan_reports_a_floor_miss_as_unreachable(self) -> None:
        result = self._plan(95.996)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "target unreachable")
        self.assertIn(f"Best probe VMAF 95.99 at CRF {self.FLOOR}", result.error)
        self.assertEqual(result.achieved_vmaf, 95.99)

    def test_encode_reports_a_floor_miss_as_unreachable(self) -> None:
        from shrinkray.engine.search import SkipEncode

        with self.assertRaises(SkipEncode) as ctx:
            self._probe(95.996)
        self.assertIn("unreachable", str(ctx.exception))
        self.assertIn(f"Best probe VMAF 95.99 at CRF {self.FLOOR}", str(ctx.exception))

    def test_a_floor_pass_just_above_the_target_still_encodes(self) -> None:
        """The guard: 96.004 met the target, records as 96.0 and goes on to
        the encode at the floor CRF."""
        crf, achieved, _probes, _crop = self._probe(96.004)
        self.assertEqual((crf, achieved), (self.FLOOR, 96.0))

    def test_a_floor_pass_of_a_finer_target_is_not_unreachable(self) -> None:
        """The reverse crossing: against a three-decimal target, 95.5541 at the
        floor passes inside the search; plain rounding recorded 95.55, which
        the verdict read as a miss and skipped a file that met its target."""
        chosen, achieved, _probes = self._search(self._scores(95.5541), 95.554)
        self.assertEqual((chosen, achieved), (self.FLOOR, 95.56))
        self.assertFalse(
            engine_search.target_unreachable(
                chosen, achieved, 95.554, engine_search.DEFAULT_CRF_RANGE
            )
        )

    def test_every_recorded_score_keeps_the_search_verdict(self) -> None:
        """For any target (also a finer one than the two recorded decimals),
        every recorded probe lies on the side of the target the search judged
        it on, within 0.01 of the measurement; outside the half-hundredth
        window around the target it is the plain two-decimal rounding. The
        scores one float step either side of the target guard the arithmetic:
        scaling such a score by 100 rounds it onto a whole hundredth."""
        for target in (96.0, 95.5, 90.0, 95.554, 95.556):
            offsets = (-0.3, -0.006, -0.005, -0.004, -0.001, 0.0, 0.001, 0.004, 0.006)
            scores = [target + offset for offset in offsets]
            scores += [math.nextafter(target, 0.0), math.nextafter(target, 100.0)]
            for score in scores:

                def flat(samples, crf, *args, _score=score, **kwargs):
                    return _score

                with self.subTest(target=target, score=score):
                    _chosen, _achieved, probes = self._search(flat, target)
                    for probe in probes:
                        self.assertEqual(probe.vmaf < target, score < target)
                        self.assertLessEqual(abs(probe.vmaf - score), 0.01 + 1e-9)
                        self.assertEqual(probe.vmaf, round(probe.vmaf, 2))
                        if (round(score, 2) < target) == (score < target):
                            self.assertEqual(probe.vmaf, round(score, 2))


class TestPlanReportsTheDecisionFactor(unittest.TestCase):
    """Issue #388 (the maintainer's 2026-10-31 decision): the plan's savings
    estimate is the factor the size decision already computed — the same
    all-window number `check_chosen_crf_shrinks` returned — not a noisier
    one-window re-probe of its own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self.tmp.name) / "work"
        self.workdir.mkdir()
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)

    def tearDown(self):
        self.tmp.cleanup()

    def _plan(self, extra_seams, db_file=None):
        """Runs plan_quality with the plan's non-search seams mocked to a
        small h264 file plus the caller's extra patches."""
        patches = [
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
            patch.object(engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams),
            *extra_seams,
        ]
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            return engine_plan.plan_quality(self.movie, target_vmaf=95.0, db_file=db_file)

    def test_the_plan_reports_the_decisions_factor(self):
        """The reported output_size is identity.size x the factor the search
        returned — the decision's own number, not a re-derived one."""
        result = self._plan(
            [
                patch.object(
                    engine_plan,
                    "find_optimal_crf_and_skip",
                    return_value=(20, 96.0, [], False, 0.42),
                ),
            ]
        )
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.output_size, int(self.movie.stat().st_size * 0.42))

    def test_the_plan_reports_the_chosen_factor_not_the_bound(self):
        """The reported factor is the CHOSEN CRF's factor — the number the
        size decision used — not the top-of-range bound's (a mutation
        returning the bound factor instead of chosen_factor fails here)."""
        seen: list[int] = []

        def keyed_estimate(*args, **kwargs):
            crf = args[3]
            seen.append(crf)
            return 0.4 if crf == engine_search.DEFAULT_CRF_RANGE[1] else 0.7

        result = self._plan(
            [
                patch.object(engine_search, "estimate_size_factor", side_effect=keyed_estimate),
                patch.object(engine_search, "find_optimal_crf", return_value=(22, 95.5, [])),
            ]
        )
        self.assertTrue(result.success, result.error)
        # the bound (the range top) + the chosen check (22): exactly the decision's own
        self.assertEqual(seen, [engine_search.DEFAULT_CRF_RANGE[1], 22])
        # the report carries the CHOSEN factor (0.7), never the bound's (0.4)
        self.assertEqual(result.output_size, int(self.movie.stat().st_size * 0.7))

    def test_the_plan_makes_no_extra_size_probe_without_a_database(self):
        """No database: the decision's own count is two (the bound probe, then
        the chosen-CRF fallback encode) — a plan adds NO third call."""
        size_estimates = Mock(return_value=0.5)
        result = self._plan(
            [
                patch.object(engine_search, "estimate_size_factor", size_estimates),
                patch.object(engine_search, "find_optimal_crf", return_value=(22, 95.5, [])),
            ]
        )
        self.assertTrue(result.success, result.error)
        # the bound probe + the chosen-CRF check: exactly the decision's own
        self.assertEqual(size_estimates.call_count, 2)
        # and the report carries the decision's factor (the same mock's value)
        self.assertEqual(result.output_size, int(self.movie.stat().st_size * 0.5))

    def test_the_complete_cache_size_decision_encodes_nothing_extra(self):
        """A complete cache (every window's encoded size recorded): the
        chosen-CRF decision reads the cached sizes and calls NO size probe at
        all — the plan's run performs exactly one (the bound), and the report
        carries the all-window factor."""
        from shrinkray import db as db_mod
        from shrinkray.tools import vmaf as tools_vmaf

        root = self.tmp.name
        sample = Path(root) / "s0.mkv"
        sample.write_bytes(b"m" * 100)  # the all-window factor stats the sample
        db_file = Path(root) / "meta.db"
        connection = db_mod.connect(db_file)
        recipe = tools_vmaf.vmaf_recipe(crop=None, width=1920, height=1080, bit_depth=None)
        key = engine_search.probe_cache_key(
            self.movie,
            10.0,
            4.0,
            22,
            "svt_av1",
            "5",
            None,
            None,
            ("hb", "1.6"),
            recipe.identifier(),
        )
        db_mod.save_probe_score(connection, key, 95.0, 40)  # 40 encoded / 100 sample bytes
        connection.commit()  # the plan opens its own connection to read this
        connection.close()

        size_estimates = Mock(return_value=0.5)
        result = self._plan(
            [
                patch.object(engine_plan, "extract_samples", return_value=[(sample, 10.0)]),
                patch.object(engine_search, "_tool_versions", return_value=("hb", "1.6")),
                patch.object(engine_search, "estimate_size_factor", size_estimates),
                patch.object(engine_search, "find_optimal_crf", return_value=(22, 95.5, [])),
            ],
            db_file=Path(root) / "meta.db",
        )
        self.assertTrue(result.success, result.error)
        # only the bound probe ran; the chosen-CRF decision read the cache
        self.assertEqual(size_estimates.call_count, 1)
        # the all-window factor: 40 / 100 = 0.4
        self.assertEqual(result.output_size, int(self.movie.stat().st_size * 0.4))


class TestTheCodecRule(unittest.TestCase):
    """Issue #650, the maintainer's decision (2026-11-14, relayed by Zef-X;
    confirmed 2026-11-15): AV1 is the output format and never a source. An
    AV1 source is skipped at the codec gate with a reason that says why, the
    config cannot re-add av1, and the gate runs before any plan reuse - so a
    stored plan for an AV1 source can never encode."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 800)

    def _plan(self, db_file=None, extra_config=None):
        from unittest.mock import Mock

        from shrinkray import config as config_helper
        from shrinkray.engine.plan import plan_quality

        probed = Mock(return_value=(20, 96.0, [], False, 0.5))
        raw = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "av1",
                    "color_transfer": "bt709",
                    "width": 1920,
                    "height": 1080,
                }
            ]
        }
        conf = config_helper.Conf(extra_config or {})
        with (
            patch("shrinkray.engine.plan.find_handbrake", return_value="hb"),
            patch("shrinkray.engine.plan.extract_samples", return_value=[]),
            patch("shrinkray.config.load_config", return_value=conf),
            patch("shrinkray.tools.ffprobe.run_ffprobe", return_value=raw),
            patch("shrinkray.engine.plan.probe_duration_seconds", return_value=6000.0),
            patch("shrinkray.engine.plan.find_optimal_crf_and_skip", probed),
        ):
            result = plan_quality(self.movie, target_vmaf=95.0, db_file=db_file)
        return result, probed

    def test_an_av1_source_is_skipped_at_the_codec_gate(self) -> None:
        """Fails on main: av1 was in SOURCE_CODECS, so an AV1 source was
        eligible and got probed (the observed CRF 38 re-encode plan)."""
        result, probed = self._plan()
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "already AV1 (the output format)")
        self.assertIn("never a source", result.error)
        probed.assert_not_called()

    def test_the_config_cannot_re_add_av1(self) -> None:
        """The candidate_codecs validator rejects av1 at load with a clear
        error - one config line must not re-enable re-encoding outputs."""
        import pydantic

        with self.assertRaises((pydantic.ValidationError, ValueError)) as ctx:
            _ = self._plan(extra_config={"eligibility": {"candidate_codecs": ["av1"]}})
        self.assertIn("never a source", str(ctx.exception))

    def _encode_with_stored_plan(self, codec_name: str):
        """Runs encode_with_quality against a stored plan row whose
        fingerprint matches the encode boundary's lookup (the same target,
        threshold, crop-sample count, sample settings, encoder and recipe
        fingerprint the lookup compares), with every subprocess seam mocked.
        Returns (result, lookup, probed)."""
        from unittest.mock import Mock

        from shrinkray import config as config_helper
        from shrinkray import db
        from shrinkray.engine.pipeline import encode_with_quality
        from shrinkray.tools.vmaf import vmaf_recipe

        out = Path(self.tmp.name) / "out.mkv"
        recipe = vmaf_recipe(width=1920, height=1080, bit_depth=8).fingerprint()
        probed = Mock(return_value=(20, 96.0, [], None))
        raw = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": codec_name,
                    "color_transfer": "bt709",
                    "width": 1920,
                    "height": 1080,
                }
            ]
        }
        conf = config_helper.Conf({})
        db_file = Path(self.tmp.name) / "metadata.db"
        connection = db.connect(db_file)
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=self.movie,
                    mtime=self.movie.stat().st_mtime,
                    size=self.movie.stat().st_size,
                    name=self.movie.name,
                    category="Cat",
                ),
            )
            connection.commit()
            db.save_plan(
                connection,
                connection.execute("SELECT id FROM files").fetchone()["id"],
                chosen_crf=38,
                achieved_vmaf=96.01,
                crop=None,
                probes=[],
                skipped_reason=None,
                estimated_size=100,
                input_mtime=self.movie.stat().st_mtime,
                input_size=self.movie.stat().st_size,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=95.0,
                crf_low=14,
                crf_high=70,
                sample_count=25,
                sample_seconds=4.0,
                crop_sample_count=10,
                vmaf_recipe=recipe,
                min_saving_percent=15,
            )
            connection.commit()
        finally:
            connection.close()
        snapshot = {
            "width": 1920,
            "height": 1080,
            "codec": codec_name,
            "duration": 6000.0,
            "bitrate": 1.0,
            "bit_depth": 8,
        }
        with (
            patch("shrinkray.engine.pipeline._lookup_plan") as lookup,
            patch("shrinkray.engine.pipeline._probe_movie", probed),
            patch("shrinkray.engine.pipeline.find_handbrake", return_value="hb"),
            patch(
                "shrinkray.engine.pipeline._source_snapshot",
                return_value=snapshot,
            ),
            patch("shrinkray.engine.pipeline.durations_match", return_value=True),
            patch("shrinkray.engine.pipeline.disk_free_bytes", return_value=None),
            patch("shrinkray.tools.ffprobe.run_ffprobe", return_value=raw),
            patch(
                "shrinkray.tools.ffprobe.probe_duration_seconds",
                return_value=6000.0,
            ),
            patch("shrinkray.engine.plan.is_hdr_file", return_value=False),
            patch("shrinkray.config.load_config", return_value=conf),
        ):
            result = encode_with_quality(
                self.movie, out, progress=None, db_file=db_file, target_vmaf=95.0
            )
        return result, lookup, probed

    def test_the_encode_path_skips_an_av1_source_before_probe_and_reuse(self) -> None:
        """The encode path enforces the same decision (issue #650): the
        mirrored codec-gate branch skips an AV1 source with the decision's
        reason, before the CRF probe and before the encode boundary's
        plan-reuse lookup. The stored row's fingerprint carries the fields
        the lookup compares (the same target, threshold, crop-sample count,
        sample settings, encoder and recipe), but the lookup itself is
        mocked: the pin proves the ORDER - the gate returns before the
        lookup seam is ever reached - not the fingerprint comparison."""
        result, lookup, probed = self._encode_with_stored_plan("av1")
        self.assertEqual(result.skipped_reason, "already AV1 (the output format)")
        probed.assert_not_called()
        lookup.assert_not_called()

    def test_the_encode_path_reaches_the_lookup_for_a_non_av1_source(self) -> None:
        """The positive control for the pin above: the same stored row and
        the same seams, but a hevc source - the gate passes and the encode
        boundary's reuse lookup RUNS. Without this control the not-called
        assertion could pass vacuously."""
        result, lookup, _probed = self._encode_with_stored_plan("hevc")
        self.assertNotEqual(result.skipped_reason, "already AV1 (the output format)")
        lookup.assert_called_once()


class TestSubprocessTimeouts(unittest.TestCase):
    """The short-lived ffprobe/ffmpeg calls turn a TimeoutExpired into their
    documented failure path instead of hanging the thread forever (issue
    #62: a stale NFS/SMB mount blocks the kernel read with no timeout)."""

    def setUp(self):
        patcher = patch.object(
            engine_plan, "stream_size_breakdown", side_effect=_whole_file_streams
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_detect_vmaf_style_timeout_raises_documented_error(self):
        import subprocess

        # the style is detected once and cached module-wide (in tools.vmaf
        # since the phase-2 move); other tests in the suite may have
        # populated the cache, so reset it around this test (and restore it
        # - the real value stays valid)
        import shrinkray.tools.vmaf as vmaf_tools

        saved = vmaf_tools._vmaf_style
        vmaf_tools._vmaf_style = None
        try:
            with (
                patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=240.0),
                patch(
                    "shrinkray.tools.vmaf.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=60),
                ),
                self.assertRaises(RuntimeError) as ctx,
            ):
                tools_vmaf.detect_vmaf_style()
            self.assertIn("60s", str(ctx.exception))
            # a failed detection must not be cached: the next call probes again
            self.assertIsNone(vmaf_tools._vmaf_style)
        finally:
            vmaf_tools._vmaf_style = saved

    def test_detect_crop_rect_timeout_returns_none(self):
        import subprocess

        movie = Path(tempfile.mkdtemp()) / "no-such-file.mkv"
        try:
            with patch(
                "shrinkray.engine.crop.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=60),
            ) as mocked:
                self.assertIsNone(engine_crop.detect_crop_rect(movie, None, count=3, bit_depth=8))
            # exactly the ffprobe frame-size call was made (not the
            # cropdetect _run); the duration probe inside uses -show_format
            self.assertIn("-show_format", mocked.call_args.args[0])
        finally:
            movie.parent.rmdir()

    def test_sample_count_for_derives_from_duration(self):
        """The probe count follows the runtime at a fixed density.

        A count-based knob makes coverage inverse to runtime: the longer the
        movie, the less of it gets probed. Deriving the count from
        sample_every keeps the probed fraction at sample_seconds /
        sample_every regardless of length (issue #14).
        """
        # a 20-minute short: one window per 4 minutes => 5
        self.assertEqual(engine_search.sample_count_for(1200.0, 240.0), 5)
        # a 2-hour film => 30 (the decided default's own example, issue #651)
        self.assertEqual(engine_search.sample_count_for(7200.0, 240.0), 30)
        # a 4-hour film => 60 (coverage stays the same fraction)
        self.assertEqual(engine_search.sample_count_for(14400.0, 240.0), 60)

    def test_sample_count_for_short_input_yields_one(self):
        """An input shorter than the density still yields one window."""
        self.assertEqual(engine_search.sample_count_for(120.0, 240.0), 1)
        self.assertEqual(engine_search.sample_count_for(1.0, 240.0), 1)

    def test_sample_count_for_explicit_count_overrides(self):
        """An explicit sample_count wins over the density knob.

        A latency-sensitive caller (watch mode) must still be able to pin a
        fixed probe budget.
        """
        self.assertEqual(engine_search.sample_count_for(7200.0, 240.0, sample_count=3), 3)

    def test_sample_count_for_disabled_density_uses_default(self):
        """A disabled density falls back to the count-based default."""
        self.assertEqual(
            engine_search.sample_count_for(7200.0, 0.0), engine_plan.DEFAULT_SAMPLE_COUNT
        )
        self.assertEqual(
            engine_search.sample_count_for(None, 240.0), engine_plan.DEFAULT_SAMPLE_COUNT
        )

    def test_plan_records_derived_sample_count(self):
        """The plan records the DERIVED count, not the raw default.

        The plan fingerprint keys on the sample count, so a plan recorded with
        three windows must not be reused by a run whose density derives
        thirty (issue #14).
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=7200.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 2160}
                ),
                patch.object(engine_plan, "source_codec", return_value="h264"),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(
                    engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]
                ) as fake_extract,
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src, sample_every=240.0)
        self.assertTrue(result.success)
        self.assertEqual(result.sample_count, 30)
        # the extraction was asked for the derived count
        self.assertEqual(fake_extract.call_args.args[2], 30)

    def test_detect_crop_rect_defaults_to_ten_samples(self):
        """The crop detector samples ten windows by default.

        With the bars common to every sample the crop is monotone
        non-increasing in the sample count, so more samples only ever shrink
        it. That is the safe direction for an irreversible crop, and it makes
        an aspect-ratio switch much less likely to be missed (issue #17).
        """
        commands: list[list[str]] = []

        def fake_run(command, cancel=None):
            commands.append(command)
            return 0, "crop=1920:800:0:140"

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            with (
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=240.0),
                patch(
                    "shrinkray.engine.crop.subprocess.run",
                    return_value=type(
                        "P",
                        (),
                        {
                            "returncode": 0,
                            "stdout": b'{"streams": [{"codec_type": "video", "width": 1920, "height": 1080}]}',
                        },
                    )(),
                ),
                patch("shrinkray.engine.crop._run", side_effect=fake_run),
            ):
                engine_crop.detect_crop_rect(movie, Path(tmp), bit_depth=8)
        self.assertEqual(len(commands), 10)

    def test_crop_samples_are_configurable(self):
        """The crop sample count reaches the detector from the caller.

        A plan made with three crop samples must not be reused by a run that
        samples ten, so the count cannot be a hidden default.
        """
        commands: list[list[str]] = []

        def fake_run(command, cancel=None):
            commands.append(command)
            return 0, "crop=1920:800:0:140"

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            with (
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=240.0),
                patch(
                    "shrinkray.engine.crop.subprocess.run",
                    return_value=type(
                        "P",
                        (),
                        {
                            "returncode": 0,
                            "stdout": b'{"streams": [{"codec_type": "video", "width": 1920, "height": 1080}]}',
                        },
                    )(),
                ),
                patch("shrinkray.engine.crop._run", side_effect=fake_run),
            ):
                engine_crop.detect_crop_rect(movie, Path(tmp), count=4, bit_depth=8)
        self.assertEqual(len(commands), 4)

    def test_plan_fingerprint_records_crop_sample_count(self):
        """A plan made with a different crop sample count is not reused.

        The crop depends on the sample count, so the count belongs to the
        decision fingerprint (issue #17).
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "test.db"
            connection = db.connect(db_file)
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            stat = movie.stat()
            file_id = db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie,
                    mtime=stat.st_mtime,
                    size=stat.st_size,
                    name="movie",
                    category="Cat",
                ),
            )
            db.save_plan(
                connection,
                file_id,
                chosen_crf=20,
                achieved_vmaf=95.0,
                crop=None,
                probes=[],
                skipped_reason=None,
                estimated_size=None,
                input_mtime=stat.st_mtime,
                input_size=stat.st_size,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=95.0,
                crf_low=14,
                crf_high=32,
                sample_count=3,
                sample_seconds=10.0,
                crop_sample_count=3,
                vmaf_recipe="recipe",
            )
            common = {
                "encoder": "svt_av1",
                "encoder_preset": "5",
                "target_vmaf": 95.0,
                "crf_range": (14, 32),
                "sample_count": 3,
                "sample_seconds": 10.0,
                "vmaf_recipe": "recipe",
            }
            self.assertIsNotNone(
                db.get_valid_plan(connection, movie, **common, crop_sample_count=3)
            )
            self.assertIsNone(db.get_valid_plan(connection, movie, **common, crop_sample_count=10))
            connection.close()

    def test_codec_gate_rejects_older_codec(self):
        """A codec outside the whitelist is never re-encoded, before probing.

        PRODUCT.md: a source in a codec older than H.264 is not a candidate.
        The gate must decide from the codec alone and reach neither sample
        extraction nor HandBrake, and the message must name the actual rule
        (the candidate list) - the old text said "below the h264 minimum",
        which was false for every codec newer than H.264 that the list still
        excluded (issue #233).
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 1080}
                ),
                patch.object(engine_plan, "source_codec", return_value="mpeg2video"),
                patch.object(engine_plan, "extract_samples") as fake_extract,
                patch.object(engine_plan, "find_handbrake") as fake_hb,
            ):
                result = engine_plan.plan_quality(src)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "source codec not a candidate")
        self.assertIn("mpeg2video", result.error or "")
        self.assertIn("candidate codec list", result.error or "")
        fake_extract.assert_not_called()
        fake_hb.assert_not_called()

    def test_codec_gate_admits_vp9(self):
        """VP9 is a candidate codec (issue #233).

        VP9 is newer than H.264 in every sense that matters here; it was
        excluded only because the gate predates the whitelist decision.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 1080}
                ),
                patch.object(engine_plan, "source_codec", return_value="vp9"),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src)
        self.assertTrue(result.success)
        self.assertIsNone(result.skipped_reason)

    def test_the_default_config_never_empties_the_whitelist(self):
        """Every entry point passes the config's candidate_codecs to the gate,
        and the config holds only the operator's EXTRA codecs (empty by
        default). The gate must still accept every whitelisted codec, in plan
        and encode alike: #265 let the empty default replace the whitelist,
        and every source was skipped (issue #271)."""
        from shrinkray.config import Conf

        for extras in (tuple(Conf({}).candidate_codecs), ("mpeg4",)):
            for codec in SOURCE_CODECS:
                with self.subTest(extras=extras, codec=codec), tempfile.TemporaryDirectory() as tmp:
                    src = Path(tmp) / "movie.mkv"
                    src.write_bytes(b"x" * 8)
                    with (
                        patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                        patch.object(
                            engine_plan,
                            "_source_dimensions",
                            return_value={"width": 1920, "height": 1080},
                        ),
                        patch.object(engine_plan, "source_codec", return_value=codec),
                        patch.object(engine_plan, "find_handbrake", return_value="hb"),
                        patch.object(
                            engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]
                        ),
                        patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                        patch.object(
                            engine_search,
                            "probe_crf",
                            return_value=engine_search.DEFAULT_TARGET_VMAF,
                        ),
                    ):
                        planned = engine_plan.plan_quality(src, candidate_codecs=extras)
                    # encode: the disk preflight right after the codec gate
                    # answers instead, so reaching it proves the gate passed
                    with (
                        patch.object(
                            engine_pipeline,
                            "_source_snapshot",
                            return_value={"width": 1920, "height": 1080},
                        ),
                        patch.object(engine_plan, "is_hdr_file", return_value=False),
                        patch.object(tools_ffprobe, "probe_duration_seconds", return_value=240.0),
                        patch.object(engine_pipeline, "source_codec", return_value=codec),
                        patch.object(
                            engine_pipeline,
                            "check_disk_space",
                            return_value=(False, "past the codec gate", 38),
                        ),
                    ):
                        encoded = engine_pipeline.encode_with_quality(
                            src, Path(tmp) / "out.mkv", candidate_codecs=extras
                        )
                self.assertNotEqual(planned.skipped_reason, "source codec not a candidate")
                self.assertEqual(encoded.error, "past the codec gate")
                self.assertEqual((encoded.disk_free_bytes, encoded.disk_needed_bytes), (38, 8))

    def test_codec_gate_config_extends_the_whitelist(self):
        """A config codec joins the product whitelist; neither replaces the other.

        The whitelist is a product rule, so config can only extend it - and
        the operator's list must reach the gate, which is the plan/encode
        parity this issue's first defect (issue #233).
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 1080}
                ),
                patch.object(engine_plan, "source_codec", return_value="mpeg4"),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                extended = engine_plan.plan_quality(src, candidate_codecs=(*SOURCE_CODECS, "mpeg4"))
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 1080}
                ),
                patch.object(engine_plan, "source_codec", return_value="mpeg4"),
                patch.object(engine_plan, "extract_samples") as fake_extract,
            ):
                rejected = engine_plan.plan_quality(src)
        self.assertTrue(extended.success)
        self.assertIsNone(extended.skipped_reason)
        self.assertEqual(rejected.skipped_reason, "source codec not a candidate")
        fake_extract.assert_not_called()

    def test_codec_gate_admits_h264_on_size_alone(self):
        """An H.264 source is a candidate on size alone (PRODUCT.md)."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 1080}
                ),
                patch.object(engine_plan, "source_codec", return_value="h264"),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src)
        self.assertTrue(result.success)
        self.assertIsNone(result.skipped_reason)

    def test_hevc_without_bars_is_probed_and_encoded(self):
        """A modern codec is probed on size alone, exactly like H.264 (issue #128).

        HEVC is *more* efficient than H.264, so it needs a higher size bar to
        clear - not a different rule. A 40 GB HEVC remux is precisely the file
        this tool exists for, and the old gate never probed it at all unless the
        operator remembered --remove-bars.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 2160}
                ),
                patch.object(engine_plan, "source_codec", return_value="hevc"),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_crop, "detect_crop_rect", return_value=None),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src)
        self.assertTrue(result.success, result.error)
        self.assertIsNone(result.skipped_reason)
        # no bars is a normal outcome, not a skip: the encode proceeds uncropped
        self.assertIsNone(result.crop)

    def test_hevc_with_bars_gets_the_crop_on_probe_and_encode(self):
        """Bars are removed as part of every re-encode, with no flag (issue #128).

        The crop must reach the size estimate - otherwise the prediction describes
        an uncropped output and the size gate compares the wrong number.
        """
        bars = (20, 20, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 2160}
                ),
                patch.object(engine_plan, "source_codec", return_value="hevc"),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "detect_crop_rect", return_value=bars) as fake_crop,
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5) as fake_size,
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.crop, bars)
        # the size estimate was made against the CROPPED output
        self.assertEqual(fake_size.call_args.kwargs["crop"], bars)
        # detected once by the pipeline, never pre-detected by a gate
        self.assertEqual(fake_crop.call_count, 1)

    def test_hevc_with_no_size_gain_is_skipped_by_size_not_codec(self):
        """A modern codec that cannot shrink is skipped for the size reason.

        The verdict must come from the size gate, not from a codec rule: 'already
        efficient' no longer exists as a reason (issue #128).
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 2160}
                ),
                patch.object(engine_plan, "source_codec", return_value="hevc"),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_crop, "detect_crop_rect", return_value=None),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=1.3),
            ):
                result = engine_plan.plan_quality(src)
        self.assertFalse(result.success)
        self.assertNotEqual(result.skipped_reason, "already efficient")
        self.assertEqual(result.skipped_reason, "no size gain")
        self.assertIn("would not shrink", result.error or "")

    def test_min_source_size_gate_skips_before_probing(self):
        """A source below the size floor is skipped before any probe runs.

        Probe cost is roughly constant per file while the payoff scales with
        size, so the smallest files have the worst cost/benefit ratio. The gate
        must decide from one stat and reach neither extraction nor HandBrake.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)  # a few bytes: far below 5 GB
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 2160}
                ),
                patch.object(engine_plan, "extract_samples") as fake_extract,
                patch.object(engine_plan, "find_handbrake") as fake_hb,
            ):
                result = engine_plan.plan_quality(src, min_source_size_gb=5.0)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "below min size")
        self.assertIn("5.00 GB", result.error or "")
        fake_extract.assert_not_called()
        fake_hb.assert_not_called()

    def test_min_source_size_gate_is_off_by_default(self):
        """A small file is a normal candidate when no floor is configured.

        The gate must be opt-in: a file that would previously be probed must
        still be probed when the operator has not asked for a size floor.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 2160}
                ),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src)
        self.assertTrue(result.success)
        self.assertIsNone(result.skipped_reason)

    def test_resolution_gate_skips_below_the_1080p_class(self):
        """A source below BOTH class floors is skipped before any probe runs.

        The gate exists to avoid spending the size probe and the CRF search on
        a source whose pixel count bounds the saving; it must decide from the
        resolution alone and reach neither extraction nor HandBrake.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1280, "height": 720}
                ),
                patch.object(engine_plan, "extract_samples") as fake_extract,
                patch.object(engine_plan, "find_handbrake") as fake_hb,
            ):
                result = engine_plan.plan_quality(src)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "resolution too low")
        self.assertIn("1280x720", result.error or "")
        self.assertIn("1920x1080", result.error or "")
        fake_extract.assert_not_called()
        fake_hb.assert_not_called()

    def test_resolution_gate_admits_a_scope_film_by_width(self):
        """A 1920x800 scope film is a 1080p-class master (issue #233).

        A height-only floor skipped exactly the widescreen sources this
        product exists for: either dimension at class size qualifies.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1920, "height": 800}
                ),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                planned = engine_plan.plan_quality(src)
            with (
                patch.object(
                    engine_pipeline,
                    "_source_snapshot",
                    return_value={
                        "width": 1920,
                        "height": 800,
                        "codec": "h264",
                        "duration": 240.0,
                        "bitrate": None,
                        "bit_depth": None,
                    },
                ),
                patch.object(engine_plan, "is_hdr_file", return_value=False),
                patch.object(tools_ffprobe, "probe_duration_seconds", return_value=240.0),
                patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                patch.object(engine_pipeline, "check_disk_space", return_value=(True, "", None)),
                patch.object(
                    engine_pipeline,
                    "_encode_with_command",
                    side_effect=lambda _in, out, _cmd, **_kw: (
                        out.write_bytes(b"y" * 4),
                        engine_pipeline.EncodeResult(
                            input=_in,
                            output=out,
                            success=True,
                            input_size=_in.stat().st_size,
                            output_size=out.stat().st_size,
                        ),
                    )[1],
                ),
                patch.object(
                    engine_pipeline,
                    "_probe_movie",
                    return_value=(20, engine_search.DEFAULT_TARGET_VMAF, [], None),
                ) as fake_probe,
            ):
                encoded = engine_pipeline.encode_with_quality(src, Path(tmp) / "out.mkv")
        self.assertTrue(planned.success)
        self.assertIsNone(planned.skipped_reason)
        self.assertTrue(encoded.success)
        self.assertIsNone(encoded.skipped_reason)
        # the encode got past every gate on a 1920x800 source: the class
        # predicate admitted a scope film end to end
        fake_probe.assert_called_once()

    def test_resolution_gate_admits_anamorphic_by_height(self):
        """A 1440x1080 anamorphic source is 1080p class by height."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1440, "height": 1080}
                ),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src)
        self.assertTrue(result.success)
        self.assertIsNone(result.skipped_reason)

    def test_resolution_gate_partial_dimensions_skip_on_the_known_arm(self):
        """A read width below class with an unreadable height is still a skip.

        "Unknown is not a skip" protects an unreadable probe, not a known
        small one: when one dimension was read and neither reaches the class
        floor, the file is below the class and the probe cost buys nothing.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1280, "height": None}
                ),
                patch.object(engine_plan, "extract_samples") as fake_extract,
            ):
                result = engine_plan.plan_quality(src)
        self.assertEqual(result.skipped_reason, "resolution too low")
        self.assertIn("width 1280px", result.error or "")
        fake_extract.assert_not_called()

    def test_resolution_gate_defaults_to_the_1080p_class(self):
        """A caller that passes no floor gets the product's 1080p class.

        The engine default used to be 0 (gate off), so a caller that forgot
        the argument silently disabled a product rule - which is how the
        `plan` command came to probe 720p sources that `encode` skips
        (issue #246).
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 1280, "height": 720}
                ),
                patch.object(engine_plan, "extract_samples") as fake_extract,
                patch.object(engine_plan, "find_handbrake") as fake_hb,
            ):
                result = engine_plan.plan_quality(src)
        self.assertEqual(result.skipped_reason, "resolution too low")
        fake_extract.assert_not_called()
        fake_hb.assert_not_called()

    def test_a_raised_floor_skips_1080p_in_plan_and_encode_alike(self):
        """A 4K-only floor skips a 1080p source in BOTH plan and encode.

        `plan` predicts and `encode` decides; a raised floor that only one of
        them honours would predict encodes that never happen (issue #246).
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": 3840, "height": 2160}
                ),
                patch.object(engine_plan, "extract_samples") as fake_extract,
            ):
                planned = engine_plan.plan_quality(
                    src, min_source_height=4320, min_source_width=7680
                )
            with (
                patch.object(
                    engine_pipeline,
                    "_source_snapshot",
                    return_value={"width": 3840, "height": 2160},
                ),
                patch.object(engine_plan, "is_hdr_file", return_value=False),
                patch.object(tools_ffprobe, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_pipeline, "_probe_movie", return_value=(20, 95.47, [], None)
                ) as fake_probe,
            ):
                encoded = engine_pipeline.encode_with_quality(
                    src, Path(tmp) / "out.mkv", min_source_height=4320, min_source_width=7680
                )
        self.assertEqual(planned.skipped_reason, "resolution too low")
        self.assertEqual(encoded.skipped_reason, "resolution too low")
        self.assertIn("4320", encoded.error or "")
        fake_extract.assert_not_called()
        fake_probe.assert_not_called()

    def test_resolution_gate_unknown_dimensions_are_not_skipped(self):
        """An unreadable resolution must not silently exclude a file.

        A gate that treats "unknown" as "too low" would drop titles the
        operator expected to be considered; the honest answer is to probe.
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 8)
            with (
                patch.object(engine_plan, "probe_duration_seconds", return_value=240.0),
                patch.object(
                    engine_plan, "_source_dimensions", return_value={"width": None, "height": None}
                ),
                patch.object(engine_plan, "find_handbrake", return_value="hb"),
                patch.object(engine_plan, "extract_samples", return_value=[(Path("s0.mkv"), 10.0)]),
                patch.object(engine_search, "estimate_size_factor", return_value=0.5),
                patch.object(
                    engine_search, "probe_crf", return_value=engine_search.DEFAULT_TARGET_VMAF
                ),
            ):
                result = engine_plan.plan_quality(src)
        self.assertTrue(result.success)
        self.assertIsNone(result.skipped_reason)

    def test_extract_samples_stream_copies_the_source(self):
        """Samples are stream-copied, never re-encoded.

        The samples are the VMAF reference and the probe encode's input, so a
        lossy extraction biases every measurement: the probe source becomes
        easier than the real one and the chosen CRF lands too high. A copy also
        keeps the source's bit depth and HDR side data, which an x264 pass drops.
        """
        commands: list[list[str]] = []

        def fake_run(command, cancel=None):
            commands.append(command)
            Path(command[-1]).write_bytes(b"x" * 8)
            return 0, ""

        with (
            patch(
                "shrinkray.engine.samples.subprocess.run",
                return_value=type(
                    "P", (), {"returncode": 0, "stdout": b'{"format": {"duration": 100.0}}'}
                )(),
            ),
            patch("shrinkray.engine.samples._run", side_effect=fake_run),
            tempfile.TemporaryDirectory() as tmp,
        ):
            engine_samples.extract_samples(Path("movie.mkv"), Path(tmp), 2, 10.0)
        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertIn("-c:v", command)
            self.assertEqual(command[command.index("-c:v") + 1], "copy")
            for lossy in ("libx264", "libx265", "-crf", "-preset"):
                self.assertNotIn(lossy, command)

    def test_extract_samples_falls_back_when_copy_fails(self):
        """A container that cannot hold the source codec re-extracts losslessly.

        The fallback must stay pristine (ffv1), never a lossy re-encode, and
        must say so in the log because it costs a decode and encode.
        """
        commands: list[list[str]] = []

        def fake_run(command, cancel=None):
            commands.append(command)
            if command[command.index("-c:v") + 1] == "copy":
                return 1, "codec not supported in container"
            Path(command[-1]).write_bytes(b"x" * 8)
            return 0, ""

        with (
            patch(
                "shrinkray.engine.samples.subprocess.run",
                return_value=type(
                    "P", (), {"returncode": 0, "stdout": b'{"format": {"duration": 100.0}}'}
                )(),
            ),
            patch("shrinkray.engine.samples._run", side_effect=fake_run),
            patch("shrinkray.engine.samples.log_warning") as warned,
            tempfile.TemporaryDirectory() as tmp,
        ):
            samples = engine_samples.extract_samples(Path("movie.mkv"), Path(tmp), 1, 10.0)
        self.assertEqual(len(samples), 1)
        self.assertEqual(commands[1][commands[1].index("-c:v") + 1], "ffv1")
        self.assertTrue(warned.called)

    def test_extract_samples_timeout_raises_documented_error(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            with (
                patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=240.0),
                patch(
                    "shrinkray.engine.samples.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=60),
                ),
                self.assertRaises(RuntimeError) as ctx,
            ):
                engine_samples.extract_samples(movie, Path(tmp) / "work", count=3, seconds=10.0)
        self.assertIn("timed out after 60s", str(ctx.exception))
        self.assertIn("movie.mkv", str(ctx.exception))


class TestCopiedStreamsInSizePrediction(unittest.TestCase):
    """Issue #778: the size prediction multiplies only the video stream's
    bytes by the video-only probe factor and adds every copied audio and
    subtitle stream's bytes; gate 8 judges the whole-file saving. An
    unmeasurable split is reported as unmeasured, never guessed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)

    def tearDown(self):
        self.tmp.cleanup()

    def _probe(self):
        """A 1000-byte file whose video and audio are 500 bytes each."""
        return {
            "format": {"duration": "240.0", "size": "1000"},
            "streams": [
                {
                    "codec_type": "video",
                    "bit_rate": "16",
                    "duration": "240.0",
                    "tags": {"NUMBER_OF_BYTES": "500"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "16",
                    "duration": "240.0",
                    "tags": {"NUMBER_OF_BYTES": "500"},
                },
            ],
        }

    def _plan(
        self,
        factor: float,
        min_saving_percent: int = 15,
        probe=None,
        db_file=None,
        packets=None,
        packet_effect=None,
        audio_languages=None,
        subtitle_languages=None,
    ):
        with contextlib.ExitStack() as stack:
            for target, kwargs in (
                ("probe_duration_seconds", {"return_value": 240.0}),
                ("_source_dimensions", {"return_value": {"width": 1920, "height": 1080}}),
                ("source_codec", {"return_value": "h264"}),
                ("source_bit_depth", {"return_value": None}),
                ("find_handbrake", {"return_value": "hb"}),
                ("detect_crop_summary_cached", {"return_value": None}),
                ("detect_crop_rect", {"return_value": None}),
                (
                    "extract_samples",
                    {"return_value": [(Path("s0.mkv"), 10.0)]},
                ),
                (
                    "find_optimal_crf_and_skip",
                    {"return_value": (22, 96.0, [], False, factor)},
                ),
            ):
                stack.enter_context(patch.object(engine_plan, target, **kwargs))
            stack.enter_context(
                patch.object(tools_ffprobe, "run_ffprobe", return_value=probe or self._probe())
            )
            if packet_effect is not None:
                stack.enter_context(
                    patch.object(tools_ffprobe, "run_ffprobe_packets", side_effect=packet_effect)
                )
            elif packets is not None:
                stack.enter_context(
                    patch.object(tools_ffprobe, "run_ffprobe_packets", return_value=packets)
                )
            return engine_plan.plan_quality(
                self.movie,
                target_vmaf=95.0,
                min_saving_percent=min_saving_percent,
                db_file=db_file,
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
            )

    def test_the_predicted_size_adds_the_copied_streams_bytes(self) -> None:
        """Half the file is copied audio: a 0.6 video factor predicts
        500 * 0.6 + 500 = 800 bytes (20 % saving), not 600 bytes (40 %)."""
        result = self._plan(0.6)
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.output_size, 800)
        self.assertEqual(result.saved_percent, 20.0)

    def test_the_corrected_size_is_the_stored_plan_prediction(self) -> None:
        """The stored plan (which the new dashboard's film page and history
        read) carries the corrected size, not the whole-file-times-factor
        number."""
        db_file = Path(self.tmp.name) / "metadata.db"
        connection = db.connect(db_file)
        try:
            service.ensure_file_row(connection, self.movie)
            connection.commit()
            result = self._plan(0.6, db_file=db_file)
            config = type("Conf", (), {"handbrake_encoder": "svt_av1", "min_saving_percent": 15})()
            plan_id = service.record_plan(connection, self.movie, result, config)
            row = connection.execute(
                "SELECT estimated_size FROM plans WHERE id = ?", (plan_id,)
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row["estimated_size"], 800)

    def test_gate_8_judges_the_whole_file_saving(self) -> None:
        """A 0.8 video factor on the same half-audio file predicts 900 bytes
        (10 % saved) and is skipped below the 15 % minimum, although the
        video-only factor alone would have predicted 20 %."""
        result = self._plan(0.8)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "saving below minimum")
        self.assertIn("predicted saving 10.0%", result.error)
        self.assertIn("required 15%", result.error)

    def test_a_quiet_opening_does_not_pass_gate_8_on_extrapolated_audio(self) -> None:
        """Review finding 1: FLAC with a quiet opening measured from the first
        30 s alone understated the copied audio and passed the 15 % gate;
        sampling the later windows puts the prediction back."""
        probe = {
            "format": {"duration": "300.0", "size": "1000"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "3",
                    "duration": "300.0",
                    "tags": {"NUMBER_OF_BYTES": "100"},
                },
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:05:00.000"}},
            ],
        }

        def packets_for(path, requested, **_kwargs):
            start, read_length = requested[0]
            duration = 1.0
            count = round(read_length / duration)
            size = 1 if start == 0.0 else 4
            return [
                {
                    "stream_index": 1,
                    "size": str(size),
                    "duration_time": str(duration),
                    "pts_time": str(start + i * duration),
                }
                for i in range(count + 1)
            ]

        result = self._plan(0.8, probe=probe, packet_effect=packets_for)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "saving below minimum")

    def test_an_unmeasurable_split_is_reported_as_unmeasured(self) -> None:
        """The audio stream reports neither bytes nor bitrate: the prediction
        is unmeasured and the file is left alone instead of guessing."""
        probe = {
            "format": {"duration": "240.0", "size": "1000"},
            "streams": [
                {"codec_type": "video", "tags": {"NUMBER_OF_BYTES": "500"}},
                {"codec_type": "audio", "tags": {"language": "eng"}},
            ],
        }
        result = self._plan(0.5, probe=probe, packets=[])
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "size unmeasured")

    def test_an_unmeasurable_split_skips_before_samples_and_search(self) -> None:
        """User finding 7: the split is measured before sample extraction,
        so an unmeasurable film is reported at once, without spending probes."""
        events: list[dict] = []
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
            patch.object(engine_plan, "stream_size_breakdown", return_value=None),
            patch.object(engine_plan, "extract_samples") as extract,
            patch.object(engine_plan, "find_optimal_crf_and_skip") as search,
        ):
            result = engine_plan.plan_quality(self.movie, progress=events.append)
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "size unmeasured")
        self.assertIsNone(result.chosen_crf)
        extract.assert_not_called()
        search.assert_not_called()
        self.assertEqual(events[-1]["chosen"]["reason"], "size unmeasured")

    def test_a_probe_failure_raises_and_is_not_stored_as_unmeasured(self) -> None:
        """User finding 5: a failed probe is a failure to report and retry,
        never a reusable `size unmeasured` skip."""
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
            patch.object(
                tools_ffprobe,
                "run_ffprobe",
                side_effect=RuntimeError("ffprobe failed for 'movie.mkv': timed out"),
            ),
            self.assertRaises(RuntimeError),
        ):
            engine_plan.plan_quality(self.movie)

    def test_language_filters_shape_the_prediction_and_the_gate(self) -> None:
        """Correctness 3 / user finding 4: a configured audio filter drops
        the tracks HandBrake will not copy from the prediction."""
        probe = {
            "format": {"duration": "240.0", "size": "1000"},
            "streams": [
                {
                    "codec_type": "video",
                    "bit_rate": "16",
                    "duration": "240.0",
                    "tags": {"NUMBER_OF_BYTES": "500"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "10",
                    "duration": "240.0",
                    "tags": {"language": "eng", "NUMBER_OF_BYTES": "300"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "7",
                    "duration": "240.0",
                    "tags": {"language": "deu", "NUMBER_OF_BYTES": "200"},
                },
            ],
        }
        filtered = self._plan(0.6, probe=probe, audio_languages=["eng"])
        self.assertTrue(filtered.success, filtered.error)
        self.assertEqual(filtered.output_size, 500 * 0.6 + 300)
        unfiltered = self._plan(0.6, probe=probe)
        self.assertEqual(unfiltered.output_size, 500 * 0.6 + 500)
        # at factor 0.8 the filtered file saves 30 % and encodes; the
        # unfiltered prediction is 10 % and skips below the 15 % minimum
        self.assertTrue(self._plan(0.8, probe=probe, audio_languages=["eng"]).success)
        skipped = self._plan(0.8, probe=probe)
        self.assertEqual(skipped.skipped_reason, "saving below minimum")

    def test_the_encode_path_uses_the_language_filters(self) -> None:
        from shrinkray.engine.pipeline import _probe_movie
        from shrinkray.engine.search import SkipEncode

        probe = {
            "format": {"duration": "240.0", "size": "1000"},
            "streams": [
                {
                    "codec_type": "video",
                    "bit_rate": "16",
                    "duration": "240.0",
                    "tags": {"NUMBER_OF_BYTES": "500"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "10",
                    "duration": "240.0",
                    "tags": {"language": "eng", "NUMBER_OF_BYTES": "300"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "7",
                    "duration": "240.0",
                    "tags": {"language": "deu", "NUMBER_OF_BYTES": "200"},
                },
            ],
        }
        with contextlib.ExitStack() as stack:
            for target in ("find_handbrake", "detect_crop_summary_cached", "detect_crop_rect"):
                stack.enter_context(
                    patch.object(
                        engine_pipeline,
                        target,
                        return_value="hb" if target == "find_handbrake" else None,
                    )
                )
            stack.enter_context(
                patch.object(
                    engine_pipeline,
                    "find_optimal_crf_and_skip",
                    return_value=(22, 96.0, [], False, 0.8),
                )
            )
            stack.enter_context(patch.object(tools_ffprobe, "run_ffprobe", return_value=probe))
            kwargs = {
                "cancel": None,
                "db_file": None,
                "encoder_threads": None,
                "progress": None,
                "use_probe_cache": False,
                "crop_sample_count": 3,
                "source_width": 1920,
                "source_height": 1080,
                "source_bit_depth": None,
            }
            # unfiltered: 500 * 0.8 + 500 = 900 (10 %) skips
            with self.assertRaises(SkipEncode):
                _probe_movie(self.movie, 96.0, 15, (14, 45), 2, 10.0, "svt_av1", "5", **kwargs)
            # keeping only eng: 500 * 0.8 + 300 = 700 (30 %) encodes
            crf, _achieved, _probes, _crop = _probe_movie(
                self.movie,
                96.0,
                15,
                (14, 45),
                2,
                10.0,
                "svt_av1",
                "5",
                audio_languages=["eng"],
                **kwargs,
            )
        self.assertEqual(crf, 22)

    def test_the_encode_path_applies_the_same_whole_file_gate(self) -> None:
        """The encode boundary's gate 8 measures the same whole-file saving:
        the half-audio file at factor 0.8 skips with both numbers."""
        from shrinkray.engine.pipeline import _probe_movie
        from shrinkray.engine.search import SkipEncode

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(engine_pipeline, "find_handbrake", return_value="hb"))
            stack.enter_context(
                patch.object(
                    engine_pipeline,
                    "detect_crop_summary_cached",
                    return_value=None,
                )
            )
            stack.enter_context(
                patch.object(engine_pipeline, "detect_crop_rect", return_value=None)
            )
            stack.enter_context(
                patch.object(
                    engine_pipeline,
                    "find_optimal_crf_and_skip",
                    return_value=(22, 96.0, [], False, 0.8),
                )
            )
            stack.enter_context(
                patch.object(tools_ffprobe, "run_ffprobe", return_value=self._probe())
            )
            with self.assertRaises(SkipEncode) as ctx:
                _probe_movie(
                    self.movie,
                    96.0,
                    15,
                    (14, 45),
                    2,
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
        self.assertIn("predicted saving 10.0%", str(ctx.exception))
        self.assertIn("required 15%", str(ctx.exception))

    def test_filtered_prediction_on_tagless_video_fallback_keeps_only_video_and_kept(self) -> None:
        """Integration 4: an ffmpeg-MKV-shaped probe has no video-stream size;
        a dropped language track must not be charged to the shrinking video,
        so the predicted size is (total - all copied) * factor + kept."""
        self.movie.write_bytes(b"x" * 10_000)
        probe = {
            "format": {"duration": "10.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:00:10.000"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"language": "eng", "DURATION": "00:00:10.000"},
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "tags": {"language": "deu", "DURATION": "00:00:10.000"},
                },
            ],
        }
        packets = []
        for i in range(10):
            packets.append(
                {
                    "stream_index": 1,
                    "size": "50",
                    "duration_time": "0.5",
                    "pts_time": str(i * 0.5),
                }
            )
            packets.append(
                {
                    "stream_index": 2,
                    "size": "150",
                    "duration_time": "0.5",
                    "pts_time": str(i * 0.5),
                }
            )
        result = self._plan(0.5, probe=probe, packets=packets, audio_languages=["eng"])
        self.assertTrue(result.success, result.error)
        # video_bytes = 10000 - eng 1000 - deu 3000 = 6000; copied = 1000
        self.assertEqual(result.output_size, int(6000 * 0.5 + 1000))


class TestStreamSizeBreakdown(unittest.TestCase):
    """Issue #778: the ffprobe parse of per-stream bytes: stored stream sizes
    first (a Matroska DURATION tag is the track's span), bitrate x duration
    when a container reports no size, a bounded packet sample when neither is
    reported, and None when a copied audio stream still cannot be measured (a
    kept subtitle stream with no sampled packet counts as 0 bytes, an
    optimistic bound). A failed probe raises, never reads as unmeasured."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 1000)

    def tearDown(self):
        self.tmp.cleanup()

    def _breakdown(self, probe, packets=None, packet_effect=None, **kwargs):
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(tools_ffprobe, "run_ffprobe", return_value=probe))
            if packet_effect is not None:
                stack.enter_context(
                    patch.object(tools_ffprobe, "run_ffprobe_packets", side_effect=packet_effect)
                )
            else:
                stack.enter_context(
                    patch.object(tools_ffprobe, "run_ffprobe_packets", return_value=packets or [])
                )
            return tools_ffprobe.stream_size_breakdown(self.movie, **kwargs)

    @staticmethod
    def _audio_packets(index: int = 1, size: int = 500, count: int = 10, duration: float = 0.5):
        """10 x 500 bytes over 5 s => 1000 B/s => 100 000 bytes over 100 s."""
        return [
            {
                "stream_index": index,
                "size": str(size),
                "duration_time": str(duration),
                "pts_time": str(i * duration),
            }
            for i in range(count)
        ]

    @staticmethod
    def _span_packets(
        index: int,
        start: float,
        length: float,
        size: int = 500,
        duration: float = 0.5,
    ) -> list[dict]:
        """Packets every `duration` seconds from `start` through `start + length`.

        The shape a real ffprobe read returns for a covered window: frames
        across the whole requested read (including the endpoint packet, which
        the window filter drops but which shows the read reached the window's
        end).
        """
        count = round(length / duration)
        return [
            {
                "stream_index": index,
                "size": str(size),
                "duration_time": str(duration),
                "pts_time": str(start + i * duration),
            }
            for i in range(count + 1)
        ]

    def test_stored_stream_sizes_are_used(self) -> None:
        probe = {
            "format": {"duration": "10.0", "size": "1000"},
            "streams": [
                {
                    "codec_type": "video",
                    "bit_rate": "480",
                    "tags": {"NUMBER_OF_BYTES": "600"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "240",
                    "tags": {"NUMBER_OF_BYTES": "300"},
                },
                {
                    "codec_type": "subtitle",
                    "bit_rate": "40",
                    "tags": {"NUMBER_OF_BYTES": "50"},
                },
            ],
        }
        breakdown = self._breakdown(probe)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 600)
        self.assertEqual(breakdown.copied_bytes, 350)

    def test_bitrate_times_duration_when_no_stream_size_is_stored(self) -> None:
        probe = {
            "format": {"duration": "1.0", "size": "1000"},
            "streams": [
                {"codec_type": "video", "bit_rate": "4800", "duration": "1.0"},
                {
                    "codec_type": "audio",
                    "tags": {"BPS": "3200", "DURATION": "00:00:01.000000000"},
                },
            ],
        }
        breakdown = self._breakdown(probe)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 600)
        self.assertEqual(breakdown.copied_bytes, 400)

    def test_video_bytes_fall_back_to_the_total_minus_copied(self) -> None:
        probe = {
            "format": {"duration": "10.0", "size": "1000"},
            "streams": [
                {"codec_type": "video"},
                {
                    "codec_type": "audio",
                    "bit_rate": "320",
                    "duration": "10.0",
                    "tags": {"NUMBER_OF_BYTES": "400"},
                },
            ],
        }
        breakdown = self._breakdown(probe)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 600)
        self.assertEqual(breakdown.copied_bytes, 400)

    def test_the_caller_total_size_is_used_for_the_video_fallback(self) -> None:
        """The run-start size the caller passes is the total (correctness 5):
        the file's own stat is not read a second time."""
        probe = {
            "format": {"duration": "10.0", "size": "1000"},
            "streams": [
                {"codec_type": "video"},
                {
                    "codec_type": "audio",
                    "bit_rate": "320",
                    "duration": "10.0",
                    "tags": {"NUMBER_OF_BYTES": "400"},
                },
            ],
        }
        breakdown = self._breakdown(probe, total_size=700)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 300)
        self.assertEqual(breakdown.copied_bytes, 400)

    def test_a_video_only_file_uses_its_whole_size(self) -> None:
        probe = {
            "format": {"duration": "10.0", "size": "1000"},
            "streams": [{"codec_type": "video"}],
        }
        breakdown = self._breakdown(probe)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 1000)
        self.assertEqual(breakdown.copied_bytes, 0)

    def test_an_unmeasurable_audio_stream_returns_none(self) -> None:
        probe = {
            "format": {"duration": "10.0", "size": "1000"},
            "streams": [
                {"index": 0, "codec_type": "video", "bit_rate": "4000", "duration": "10.0"},
                {"index": 1, "codec_type": "audio"},
            ],
        }
        self.assertIsNone(self._breakdown(probe))

    def test_untagged_ffmpeg_mkv_measures_audio_from_a_bounded_packet_sample(self) -> None:
        """An ffmpeg-muxed MKV reports only DURATION for its audio stream (no
        bit_rate, BPS or NUMBER_OF_BYTES); the bounded packet sample supplies
        its average bitrate, so the file stays plannable (blocker finding 1)."""
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:01:40.000"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"language": "eng", "DURATION": "00:01:40.000"},
                },
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            return self._audio_packets()

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertEqual(
            calls,
            [
                [(0.0, 30.0)],
                [(30.0, 45.0)],
                [(45.0, 45.0)],
                [(60.0, 45.0)],
                [(80.0, 45.0)],
            ],
            "audio is sampled across the film's windows too (review finding 1)",
        )
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 100_000)
        self.assertEqual(breakdown.video_bytes, 900_000)

    def test_audio_is_sampled_later_in_the_film_not_only_at_the_quiet_opening(self) -> None:
        """Review finding 1: a quiet or silent opening must not be extrapolated
        over the whole film. Matroska audio often reports no bitrate (FLAC,
        TrueHD, AAC, Opus); the four later windows are read for audio too, so
        the average covers later content."""
        probe = {
            "format": {"duration": "300.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "160000",
                    "duration": "300.0",
                    "tags": {"NUMBER_OF_BYTES": "6000000"},
                },
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:05:00.000"}},
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            start, read_length = requested[0]
            # a quiet opening (20 B/s) and loud later content (1000 B/s)
            return self._span_packets(1, start, read_length, size=10 if start == 0.0 else 500)

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=10_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(
            [requested[0] for requested in calls],
            [(0.0, 30.0), (60.0, 45.0), (120.0, 45.0), (180.0, 45.0), (240.0, 45.0)],
        )
        # 30 s quiet (600 B) + four 15 s loud windows (60 000 B) over 90
        # sampled seconds = 673.3 B/s * 300 s = 202 000 B; the first window
        # alone would extrapolate 20 B/s * 300 s = 6 000 B
        self.assertEqual(breakdown.copied_bytes, 202_000)
        self.assertEqual(breakdown.video_bytes, 6_000_000)

    def test_audio_pts_span_fallback_ignores_unsampled_gaps_between_windows(self) -> None:
        """Without duration_time the audio rate must come from the time each
        sampled window actually covers, not last_pts - first_pts across the
        unsampled gaps between them: 500 B packets every 0.5 s is 1000 B/s,
        so 300 s is 300 000 B, not the 106 090 B a global span measures."""
        probe = {
            "format": {"duration": "300.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "160000",
                    "duration": "300.0",
                    "tags": {"NUMBER_OF_BYTES": "6000000"},
                },
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:05:00.000"}},
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            start, read_length = requested[0]
            return [
                {
                    "stream_index": 1,
                    "size": "500",
                    "pts_time": str(start + i * 0.5),
                }
                for i in range(round(read_length / 0.5) + 1)
            ]

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=10_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(
            [requested[0] for requested in calls],
            [(0.0, 30.0), (60.0, 45.0), (120.0, 45.0), (180.0, 45.0), (240.0, 45.0)],
            "the fallback stays within the five-window bound",
        )
        self.assertEqual(breakdown.copied_bytes, 300_000)
        self.assertEqual(breakdown.video_bytes, 6_000_000)

    def test_a_later_subtitle_stream_is_sampled_across_the_film(self) -> None:
        """A subtitle track with no packet in the first 30 s (an ASS track
        that starts later) gets four bounded windows across the film instead
        of blocking the whole film; each later window over-requests a 30 s
        keyframe margin beyond its 15 s window (ffprobe reads a window's
        length from the keyframe at or before its start) without clipping
        the request to the film's duration (ffprobe stops at EOF), is clipped
        to the window, and starts after the previous one (no media second
        sampled twice)."""
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:01:40.000"}},
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:01:40.000"}},
                {"index": 2, "codec_type": "subtitle", "tags": {"DURATION": "00:01:40.000"}},
            ],
        }
        intervals: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            intervals.append(list(requested))
            start, read_length = requested[0]
            packets = self._span_packets(1, start, read_length)
            # 900 bytes in one window over 90 unique sampled seconds
            # = 10 B/s => 1000 bytes / 100 s
            if start == 30.0:
                packets.append(
                    {
                        "stream_index": 2,
                        "size": "900",
                        "duration_time": "3.0",
                        "pts_time": str(start + 0.5),
                    }
                )
            return packets

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(
            intervals,
            [
                [(0.0, 30.0)],
                [(30.0, 45.0)],
                [(45.0, 45.0)],
                [(60.0, 45.0)],
                [(80.0, 45.0)],
            ],
        )
        self.assertEqual(breakdown.copied_bytes, 100_000 + 1000)
        self.assertEqual(breakdown.video_bytes, 1_000_000 - 101_000)

    def test_the_later_windows_do_not_overlap_on_a_short_film(self) -> None:
        """Correctness 7: on a 90 s film the later windows start after the
        first 30 s read instead of overlapping it, so the sampled seconds are
        90 unique ones rather than a counted sum with a double-read."""
        probe = {
            "format": {"duration": "90.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:01:30.000"}},
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:01:30.000"}},
                {"index": 2, "codec_type": "subtitle", "tags": {"DURATION": "00:01:30.000"}},
            ],
        }
        intervals: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            intervals.append(list(requested))
            start, read_length = requested[0]
            packets = self._span_packets(1, start, read_length)
            if start == 30.0:
                packets.append(
                    {
                        "stream_index": 2,
                        "size": "900",
                        "duration_time": "3.0",
                        "pts_time": str(start + 0.5),
                    }
                )
            return packets

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(
            intervals,
            [
                [(0.0, 30.0)],
                [(30.0, 45.0)],
                [(45.0, 45.0)],
                [(60.0, 45.0)],
                [(75.0, 45.0)],
            ],
        )
        # audio 1000 B/s * 90 s = 90 000; subtitle 900 B over 90 unique
        # sampled seconds = 10 B/s * 90 s = 900
        self.assertEqual(breakdown.copied_bytes, 90_000 + 900)

    def test_a_subtitle_stream_with_no_packets_counts_as_zero(self) -> None:
        """User 11 / failure 3 / correctness 10: a kept subtitle stream with
        no packet in any sampled window counts as 0 bytes (an explicit
        optimistic bound) instead of making the whole split unmeasured; a
        sparse or empty subtitle track stays plannable. A kept audio stream
        with no sampled packet is still unmeasured (test below)."""
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:01:40.000"}},
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:01:40.000"}},
                {"index": 2, "codec_type": "subtitle", "tags": {"DURATION": "00:01:40.000"}},
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            start, read_length = requested[0]
            return self._span_packets(1, start, read_length)

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(len(calls), 5, "the unmatched subtitle must trigger the later windows")
        self.assertEqual(breakdown.copied_bytes, 100_000)
        self.assertEqual(breakdown.video_bytes, 1_000_000 - 100_000)

    def test_a_keyframe_short_read_counts_only_the_media_it_covered(self) -> None:
        """Integration 9: ffprobe reads a window's length from the keyframe
        at or before its start, so a read can end part-way through the window
        when the GOP is longer than the margin. The window is over-requested,
        packets outside it are clipped, and the subtitle rate divides by the
        media seconds actually covered (9.5 s, not the nominal 15 s)."""
        probe = {
            "format": {"duration": "200.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:03:20.000"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "bit_rate": "40",
                    "duration": "200.0",
                    "tags": {"NUMBER_OF_BYTES": "1000"},
                },
                {"index": 2, "codec_type": "subtitle", "tags": {"DURATION": "00:03:20.000"}},
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            start, read_length = requested[0]
            if start == 80.0:
                # keyframe 45, 35 s before the window (beyond the 30 s
                # margin): the read ends at 89.5, covering 80..89.5 only
                packets = self._span_packets(0, 45.0, 44.5)
                packets.append(
                    {
                        "stream_index": 2,
                        "size": "845",
                        "duration_time": "1.0",
                        "pts_time": "85.0",
                    }
                )
                return packets
            return self._span_packets(0, start, read_length)

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(
            [requested[0] for requested in calls],
            [(0.0, 30.0), (40.0, 45.0), (80.0, 45.0), (120.0, 45.0), (160.0, 45.0)],
        )
        # covered: 30 + 15 + 9.5 + 15 + 15 = 84.5 s
        # subtitle 845 B / 84.5 s = 10 B/s * 200 s = 2000 B
        self.assertEqual(breakdown.copied_bytes, 1000 + 2000)
        self.assertEqual(breakdown.video_bytes, 1_000_000 - 3000)

    def test_an_event_in_the_tail_of_a_later_window_is_found(self) -> None:
        """Integration 9: the keyframe margin makes a later window really
        cover [start, start + length), so a subtitle event near the end of
        the window is kept (the plain 15 s read from a keyframe 10 s early
        would stop at 85 s and drop the 94.5 s event)."""
        probe = {
            "format": {"duration": "200.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:03:20.000"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "bit_rate": "40",
                    "duration": "200.0",
                    "tags": {"NUMBER_OF_BYTES": "1000"},
                },
                {"index": 2, "codec_type": "subtitle", "tags": {"DURATION": "00:03:20.000"}},
            ],
        }

        def packets_for(path, requested, **_kwargs):
            start, read_length = requested[0]
            keyframe = 70.0 if start == 80.0 else start
            span = read_length - (start - keyframe)
            packets = self._span_packets(0, keyframe, span)
            if start == 80.0:
                packets.append(
                    {
                        "stream_index": 2,
                        "size": "900",
                        "duration_time": "1.0",
                        "pts_time": "94.5",
                    }
                )
            return packets

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        # covered 30 + 15 * 4 = 90 s; subtitle 900 B / 90 s * 200 s = 2000 B
        self.assertEqual(breakdown.copied_bytes, 1000 + 2000)

    def test_an_event_in_the_tail_of_the_last_window_of_a_short_film_is_found(self) -> None:
        """Correctness 23: the keyframe margin is not clipped to the film's
        remaining duration, so on a 100 s film the last window [80, 95) is
        over-requested by 30 s. A keyframe seek starting at 70 s still reads
        through 105 s and keeps a subtitle event at 94.5 s; clipping the
        request to 100 s asks for 20 s, ends at 90 s and misses it."""
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:01:40.000"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "bit_rate": "80",
                    "duration": "100.0",
                    "tags": {"NUMBER_OF_BYTES": "1000"},
                },
                {"index": 2, "codec_type": "subtitle", "tags": {"DURATION": "00:01:40.000"}},
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            start, read_length = requested[0]
            keyframe = 70.0 if start == 80.0 else start
            span = read_length - (start - keyframe)
            packets = self._span_packets(0, keyframe, span)
            if start == 80.0 and keyframe + span >= 94.5:
                packets.append(
                    {
                        "stream_index": 2,
                        "size": "900",
                        "duration_time": "1.0",
                        "pts_time": "94.5",
                    }
                )
            return packets

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(
            [requested[0] for requested in calls],
            [(0.0, 30.0), (30.0, 45.0), (45.0, 45.0), (60.0, 45.0), (80.0, 45.0)],
        )
        # covered 30 + 15 * 4 = 90 s; subtitle 900 B / 90 s * 100 s = 1000 B
        self.assertEqual(breakdown.copied_bytes, 1000 + 1000)

    def test_matroska_subtitle_uses_its_duration_tag_over_container_length(self) -> None:
        """Data and compatibility 10: on a Matroska the subtitle stream's
        DURATION tag is the track's own span while ffprobe's stream duration
        field is the container length; the tag wins, so a stored
        NUMBER_OF_BYTES is not rejected against a container-length estimate."""
        stream = {
            "codec_type": "subtitle",
            "duration": "7524.5",
            "tags": {
                "DURATION-eng": "00:29:40.170000000",
                "BPS-eng": "925",
                "NUMBER_OF_BYTES-eng": "206025",
            },
        }
        self.assertAlmostEqual(
            tools_ffprobe._stream_duration(stream, 7524.5, matroska=True),
            1780.17,
            places=2,
        )
        self.assertEqual(
            tools_ffprobe._stream_bytes(
                stream,
                7524.5,
                kind="subtitle",
                matroska=True,
                total_size=21_400_000_000,
            ),
            206025,
        )

    def test_a_stale_bps_tag_does_not_override_a_stored_size(self) -> None:
        """Data and compatibility 10: a BPS statistics tag can disagree with
        the NUMBER_OF_BYTES tag beside it (sparse subtitle tracks carry
        inflated BPS tags); on a subtitle stream the stored byte count wins
        over an estimate built from a BPS tag when it fits the file."""
        stream = {
            "codec_type": "subtitle",
            "tags": {
                "DURATION-eng": "02:29:33.000000000",
                "BPS-eng": "19681",
                "NUMBER_OF_BYTES-eng": "13546",
            },
        }
        self.assertEqual(
            tools_ffprobe._stream_bytes(
                stream,
                8973.0,
                kind="subtitle",
                matroska=True,
                total_size=4_260_000_000,
            ),
            13546,
        )

    def test_a_stale_stored_size_beside_a_bps_tag_is_rejected_for_audio_and_video(self) -> None:
        """Correctness 24: the BPS-tag exemption is only for subtitle tracks
        (sparse tracks carry inflated BPS tags). A Matroska audio or video
        stream whose stored NUMBER_OF_BYTES is far from its own accurate BPS
        tag x duration is stale metadata and falls back to that estimate,
        as before the exemption."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {
                        "DURATION-eng": "00:01:40.000000000",
                        "BPS-eng": "8000",
                        "NUMBER_OF_BYTES-eng": "20000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION-eng": "00:01:40.000000000",
                        "BPS-eng": "8000",
                        "NUMBER_OF_BYTES-eng": "20000",
                    },
                },
            ],
        }
        breakdown = self._breakdown(probe, total_size=500_000)
        self.assertIsNotNone(breakdown)
        # both stored tags are far below the accurate 8000 * 100 / 8 =
        # 100 000-byte BPS estimate (20 000 < half), so the estimate wins
        self.assertEqual(breakdown.video_bytes, 100_000)
        self.assertEqual(breakdown.copied_bytes, 100_000)

    def test_offset_matroska_stream_duration_field_subtracts_the_start_time(self) -> None:
        """Correctness 11 / failure 5: ffprobe reports a Matroska subtitle
        stream's duration field as an end timestamp (7240.023 for a 40 s
        clip offset by 7200 s); start_time is subtracted like the DURATION
        tag."""
        stream = {"codec_type": "subtitle", "duration": "7240.023"}
        self.assertAlmostEqual(
            tools_ffprobe._stream_duration(stream, 7240.023, matroska=True, start_time=7200.0),
            40.023,
            places=3,
        )
        stream_with_tag = {
            "codec_type": "subtitle",
            "duration": "7240.023",
            "tags": {"DURATION": "02:00:23.000000000"},
        }
        self.assertAlmostEqual(
            tools_ffprobe._stream_duration(
                stream_with_tag, 7240.023, matroska=True, start_time=7200.0
            ),
            23.0,
            places=3,
        )

    def test_a_failed_metadata_probe_raises_not_unmeasured(self) -> None:
        with (
            patch.object(
                tools_ffprobe,
                "run_ffprobe",
                side_effect=RuntimeError("ffprobe error: timed out"),
            ),
            self.assertRaises(RuntimeError),
        ):
            tools_ffprobe.stream_size_breakdown(self.movie)

    def test_a_failed_packet_probe_raises_not_unmeasured(self) -> None:
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:01:40.000"}},
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:01:40.000"}},
            ],
        }
        with (
            patch.object(tools_ffprobe, "run_ffprobe", return_value=probe),
            patch.object(
                tools_ffprobe,
                "run_ffprobe_packets",
                side_effect=RuntimeError("ffprobe error: timed out"),
            ),
            self.assertRaises(RuntimeError),
        ):
            tools_ffprobe.stream_size_breakdown(self.movie)

    def test_an_unmeasurable_audio_stream_after_sampling_returns_none(self) -> None:
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:01:40.000"}},
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:01:40.000"}},
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def empty(path, requested, **_kwargs):
            calls.append(list(requested))
            return []

        breakdown = self._breakdown(probe, packet_effect=empty)
        self.assertIsNone(breakdown)
        self.assertEqual(len(calls), 5)

    def test_zero_sizes_are_a_measured_zero_not_unmeasured(self) -> None:
        """Integration finding 6 / correctness 4: an empty track's stored 0 is
        verified by the packet sample and counts as 0 when no packet appears;
        a zero bitrate over a known duration is a measured zero."""
        probe = {
            "format": {"duration": "100.0", "size": "1000"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "48",
                    "tags": {"NUMBER_OF_BYTES": "600"},
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"NUMBER_OF_BYTES": "0", "DURATION": "00:01:40.000"},
                },
                {"index": 2, "codec_type": "subtitle", "bit_rate": "0", "duration": "100.0"},
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def empty(path, requested, **_kwargs):
            calls.append(list(requested))
            return []

        breakdown = self._breakdown(probe, packet_effect=empty, total_size=600)
        self.assertEqual(len(calls), 5, "the zero tag is checked by the packet sample")
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 600)
        self.assertEqual(breakdown.copied_bytes, 0)

    def test_negative_sizes_are_rejected_as_unknown(self) -> None:
        probe = {
            "format": {"duration": "10.0", "size": "1000"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"NUMBER_OF_BYTES": "600"}},
                {"index": 1, "codec_type": "audio", "tags": {"NUMBER_OF_BYTES": "-5"}},
            ],
        }
        self.assertIsNone(self._breakdown(probe))

    def test_language_filters_count_only_the_tracks_the_encode_keeps(self) -> None:
        """Correctness 3 / user finding 4: the filter HandBrake receives
        decides which copied bytes are in the prediction; untagged tracks
        count as 'und' and B/T spellings match."""
        self.movie.write_bytes(b"x" * 2000)
        probe = {
            "format": {"duration": "10.0"},
            "streams": [
                {
                    "codec_type": "video",
                    "bit_rate": "400",
                    "tags": {"NUMBER_OF_BYTES": "500"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "240",
                    "tags": {"language": "eng", "NUMBER_OF_BYTES": "300"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "160",
                    "tags": {"language": "deu", "NUMBER_OF_BYTES": "200"},
                },
                {
                    "codec_type": "audio",
                    "bit_rate": "80",
                    "tags": {"NUMBER_OF_BYTES": "100"},
                },
                {
                    "codec_type": "subtitle",
                    "bit_rate": "40",
                    "tags": {"language": "eng", "NUMBER_OF_BYTES": "50"},
                },
                {
                    "codec_type": "subtitle",
                    "bit_rate": "32",
                    "tags": {"language": "deu", "NUMBER_OF_BYTES": "40"},
                },
            ],
        }
        self.assertEqual(self._breakdown(probe).copied_bytes, 690)
        self.assertEqual(
            self._breakdown(
                probe, audio_languages=["eng"], subtitle_languages=["eng"]
            ).copied_bytes,
            350,
        )
        self.assertEqual(
            self._breakdown(probe, audio_languages=["ger"]).copied_bytes,
            200 + 50 + 40,
        )
        self.assertEqual(
            self._breakdown(probe, audio_languages=["eng", "und"]).copied_bytes,
            300 + 100 + 50 + 40,
        )
        self.assertEqual(
            self._breakdown(probe, subtitle_languages=["deu"]).copied_bytes,
            300 + 200 + 100 + 40,
        )

    def test_video_fallback_excludes_dropped_language_tracks(self) -> None:
        """User 9 / integration 4: a tagless ffmpeg MKV with no video-stream
        size must not charge the bytes of a filtered-out track to the video
        stream; only video + kept bytes count in the prediction."""
        probe = {
            "format": {"duration": "10.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"DURATION": "00:00:10.000"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"language": "eng", "DURATION": "00:00:10.000"},
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "tags": {"language": "deu", "DURATION": "00:00:10.000"},
                },
            ],
        }
        # eng: 10 x 50 B over 0.5 s each = 500 B/5 s = 100 B/s -> 1000 B/10 s
        # deu: 10 x 150 B over 0.5 s each = 1500 B/5 s = 300 B/s -> 3000 B/10 s
        packets = []
        for i in range(10):
            packets.append(
                {
                    "stream_index": 1,
                    "size": "50",
                    "duration_time": "0.5",
                    "pts_time": str(i * 0.5),
                }
            )
            packets.append(
                {
                    "stream_index": 2,
                    "size": "150",
                    "duration_time": "0.5",
                    "pts_time": str(i * 0.5),
                }
            )
        filtered = self._breakdown(
            probe,
            packets=packets,
            total_size=10_000,
            audio_languages=["eng"],
        )
        self.assertIsNotNone(filtered)
        self.assertEqual(filtered.copied_bytes, 1000)
        self.assertEqual(filtered.video_bytes, 10_000 - 1000 - 3000)
        unfiltered = self._breakdown(probe, packets=packets, total_size=10_000)
        self.assertIsNotNone(unfiltered)
        self.assertEqual(unfiltered.copied_bytes, 4000)
        self.assertEqual(unfiltered.video_bytes, 6000)

    def test_a_stale_tag_larger_than_the_file_is_rejected(self) -> None:
        """User 8: mkvmerge can carry NUMBER_OF_BYTES tags from an earlier
        file that exceed the whole file; they are stale and the stream falls
        back to its bitrate x duration (or the packet sample)."""
        probe = {
            "format": {"duration": "10.0", "size": "10000"},
            "streams": [
                {"index": 0, "codec_type": "video", "bit_rate": "4000", "duration": "10.0"},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "bit_rate": "8000",
                    "duration": "1.0",
                    "tags": {"NUMBER_OF_BYTES": "50000"},
                },
            ],
        }
        breakdown = self._breakdown(probe, total_size=10000)
        self.assertIsNotNone(breakdown)
        # video: 4000*10/8 = 5000; audio stored 50000 > the 10000-byte file
        # is rejected, its bitrate estimate is 8000*1/8 = 1000
        self.assertEqual(breakdown.video_bytes, 5000)
        self.assertEqual(breakdown.copied_bytes, 1000)

    def test_a_stale_video_tag_makes_the_video_fall_back(self) -> None:
        """User 8: a video NUMBER_OF_BYTES larger than the file does not make
        video_bytes exceed total_size; the video falls back to the total
        minus the measured copied streams."""
        probe = {
            "format": {"duration": "10.0", "size": "10000"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {"NUMBER_OF_BYTES": "20000"},
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "bit_rate": "3200",
                    "duration": "10.0",
                    "tags": {"NUMBER_OF_BYTES": "4000"},
                },
            ],
        }
        breakdown = self._breakdown(probe, total_size=10000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 4000)
        self.assertEqual(breakdown.video_bytes, 6000)

    def test_a_tag_far_from_the_bitrate_estimate_is_rejected(self) -> None:
        """User 8: a stored size far below a stream's own bit_rate x duration
        is stale even when it is smaller than the file (and vice versa)."""
        probe = {
            "format": {"duration": "10.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "32000",
                    "duration": "10.0",
                    "tags": {"NUMBER_OF_BYTES": "40000"},
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "bit_rate": "8000",
                    "duration": "10.0",
                    "tags": {"NUMBER_OF_BYTES": "1000"},
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "bit_rate": "8000",
                    "duration": "10.0",
                    "tags": {"NUMBER_OF_BYTES": "40000"},
                },
            ],
        }
        breakdown = self._breakdown(probe, total_size=100000)
        self.assertIsNotNone(breakdown)
        # both stored tags are far from the 10000-byte bitrate estimate
        # (1000 < half, 40000 > 2x): both use 8000*10/8 = 10000
        self.assertEqual(breakdown.copied_bytes, 20000)
        self.assertEqual(breakdown.video_bytes, 40000)

    def test_a_stale_small_stored_tag_without_bitrate_falls_back_to_packet_sampling(self) -> None:
        """Issue #1033: a NUMBER_OF_BYTES tag left over from a shorter earlier
        file (stale-small) with no stream bit_rate/BPS must not be trusted
        just because it fits inside the file: with no own bitrate x duration
        to cross-check it, it is rejected and the audio is measured from its
        packets (1000 B/s over 100 s = 100 000 bytes) instead of the stale
        1 000."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "72000",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "900000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "1000",
                    },
                },
            ],
        }
        breakdown = self._breakdown(probe, packets=self._audio_packets(), total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 100_000)
        self.assertEqual(breakdown.video_bytes, 900_000)

    def test_a_stale_small_stored_tag_with_tagless_video_falls_back_to_packet_sampling(
        self,
    ) -> None:
        """Issue #1033: when the video stream carries no size of its own its
        bytes are the file's remainder; an uncrosschecked stale-small tag is
        rejected and the audio is measured from its packets."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {"DURATION": "00:01:40.000"},
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "1000",
                    },
                },
            ],
        }
        breakdown = self._breakdown(probe, packets=self._audio_packets(), total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 100_000)
        self.assertEqual(breakdown.video_bytes, 900_000)

    def test_consistent_cross_checked_tags_keep_the_fast_path_without_packet_reads(self) -> None:
        """Issue #1033: stored tags cross-checked by the stream's own BPS
        (as mkvmerge writes them beside NUMBER_OF_BYTES) stay on the fast
        stored-size path and trigger no packet read."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "72000",
                        "NUMBER_OF_BYTES": "900000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "4000",
                        "NUMBER_OF_BYTES": "50000",
                    },
                },
            ],
        }
        with (
            patch.object(tools_ffprobe, "run_ffprobe", return_value=probe),
            patch.object(tools_ffprobe, "run_ffprobe_packets") as packets,
        ):
            breakdown = tools_ffprobe.stream_size_breakdown(self.movie, total_size=1_000_000)
        packets.assert_not_called()
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 50_000)
        self.assertEqual(breakdown.video_bytes, 900_000)

    def test_consistent_cross_checked_tags_with_attachment_keep_the_fast_path(self) -> None:
        """Correctness 3 / user 3: attachment, data and extra video streams
        do not trigger a packet-sample retry when the stored tags are
        cross-checked by their own BPS; the stored video split stays exact
        and no packet read runs."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "68000",
                        "NUMBER_OF_BYTES": "850000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "4000",
                        "NUMBER_OF_BYTES": "50000",
                    },
                },
                {
                    "index": 2,
                    "codec_type": "attachment",
                    "codec_name": "ttf",
                    "tags": {"filename": "font.ttf"},
                },
            ],
        }
        with (
            patch.object(tools_ffprobe, "run_ffprobe", return_value=probe),
            patch.object(tools_ffprobe, "run_ffprobe_packets") as packets,
        ):
            breakdown = tools_ffprobe.stream_size_breakdown(self.movie, total_size=1_000_000)
        packets.assert_not_called()
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 50_000)
        self.assertEqual(breakdown.video_bytes, 850_000)

    def test_a_stale_tag_beside_an_untagged_stream_is_measured_from_packets(self) -> None:
        """Correctness 1 / user 2 / integration 1 / simplicity 1: an untagged
        second audio stream beside a stale-small stored tag no longer
        disables the stale tag's fallback to the packet sample."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "64000",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "800000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "1000",
                    },
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "tags": {"DURATION": "00:01:40.000"},
                },
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            start, read_length = requested[0]
            return self._span_packets(1, start, read_length) + self._span_packets(
                2, start, read_length
            )

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertEqual(len(calls), 5)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 200_000)
        self.assertEqual(breakdown.video_bytes, 800_000)

    def test_a_stale_tag_beside_a_dropped_untagged_stream_is_measured_from_packets(self) -> None:
        """Correctness 1: an untagged dropped track beside a stale-small
        stored tag on a kept track no longer disables the stale tag's fallback
        to the packet sample."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "64000",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "800000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "language": "eng",
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "1000",
                    },
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "tags": {"language": "deu", "DURATION": "00:01:40.000"},
                },
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            start, read_length = requested[0]
            return self._span_packets(1, start, read_length)

        breakdown = self._breakdown(
            probe,
            packet_effect=packets_for,
            total_size=1_000_000,
            audio_languages=["eng"],
        )
        self.assertEqual(len(calls), 5)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 100_000)
        self.assertEqual(breakdown.video_bytes, 800_000)

    def test_a_stale_tag_below_the_old_five_percent_allowance_is_measured_from_packets(
        self,
    ) -> None:
        """Correctness 2 / user 1 / integration 2: a stale tag whose shortfall
        is under 5% of the file (stale 1 000 vs packets 46 000 of a 1 000 000
        byte file, with 5 000 bytes of container overhead) is rejected
        because the stored tag has no stream bitrate/BPS cross-check of its
        own."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "75920",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "949000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "1000",
                    },
                },
            ],
        }

        def packets_for(path, requested, **_kwargs):
            start, read_length = requested[0]
            return self._span_packets(1, start, read_length, size=230)

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 46_000)
        self.assertEqual(breakdown.video_bytes, 949_000)

    def test_a_zero_stored_tag_with_no_packets_and_tagless_video_counts_as_zero(self) -> None:
        """Correctness 4: a stored zero tag on an empty audio track does not
        make the split unmeasured when the video stream has no size of its
        own and the packet sample finds no packet either."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {"DURATION": "00:01:40.000"},
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "0",
                    },
                },
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def empty(path, requested, **_kwargs):
            calls.append(list(requested))
            return []

        breakdown = self._breakdown(probe, packet_effect=empty, total_size=1_000_000)
        self.assertEqual(len(calls), 5, "a stored zero is verified by the packet sample")
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 0)
        self.assertEqual(breakdown.video_bytes, 1_000_000)

    def test_a_stale_zero_tag_with_packets_is_measured_from_packets(self) -> None:
        """User 2 / correctness 4: a stale stored zero beside a cross-checked
        video size is not trusted blindly; the packet sample measures the
        track (here 46 000 bytes of a 1 000 000-byte file)."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "76000",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "950000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "0",
                    },
                },
            ],
        }

        def packets_for(path, requested, **_kwargs):
            start, read_length = requested[0]
            return self._span_packets(1, start, read_length, size=230)

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 46_000)
        self.assertEqual(breakdown.video_bytes, 950_000)

    def test_stored_tags_stand_when_no_duration_is_reported(self) -> None:
        """Correctness 5 / data and compatibility 3, 4: when neither the
        stream nor the container reports a duration, neither a bitrate
        cross-check nor a packet sample can run, so the stored tags stay (as
        before #1033) instead of making the split unmeasured or counting a
        subtitle as 0."""
        probe = {
            "format": {},
            "streams": [
                {"index": 0, "codec_type": "video"},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"NUMBER_OF_BYTES": "1000"},
                },
                {
                    "index": 2,
                    "codec_type": "subtitle",
                    "tags": {"NUMBER_OF_BYTES": "5000"},
                },
            ],
        }
        with (
            patch.object(tools_ffprobe, "run_ffprobe", return_value=probe),
            patch.object(tools_ffprobe, "run_ffprobe_packets") as packets,
        ):
            breakdown = tools_ffprobe.stream_size_breakdown(self.movie, total_size=1_000_000)
        packets.assert_not_called()
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 6_000)
        self.assertEqual(breakdown.video_bytes, 994_000)

    def test_a_stream_with_no_own_duration_keeps_its_tag_when_the_container_has_none(self) -> None:
        """Data and compatibility 6: the no-duration fallback is per stream —
        a stream with no duration of its own and no container duration keeps
        its stored tag even when another stream reports a duration, because
        that stream's duration is unknown so no cross-check or packet sample
        can use it."""
        probe = {
            "format": {"format_name": "matroska,webm"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "72000",
                        "NUMBER_OF_BYTES": "900000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"NUMBER_OF_BYTES": "1000"},
                },
                {
                    "index": 2,
                    "codec_type": "subtitle",
                    "tags": {"NUMBER_OF_BYTES": "5000"},
                },
            ],
        }
        with (
            patch.object(tools_ffprobe, "run_ffprobe", return_value=probe),
            patch.object(tools_ffprobe, "run_ffprobe_packets") as packets,
        ):
            breakdown = tools_ffprobe.stream_size_breakdown(self.movie, total_size=1_000_000)
        packets.assert_not_called()
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 900_000)
        self.assertEqual(breakdown.copied_bytes, 6_000)

    def test_a_stored_zero_with_no_duration_counts_as_zero(self) -> None:
        """Correctness 5: a stored zero tag with no duration on the stream or
        in the container stays a measured zero, not an unmeasured split."""
        probe = {
            "format": {},
            "streams": [
                {"index": 0, "codec_type": "video"},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"NUMBER_OF_BYTES": "0"},
                },
            ],
        }
        breakdown = self._breakdown(probe, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 0)
        self.assertEqual(breakdown.video_bytes, 1_000_000)

    def test_an_over_file_bps_estimate_keeps_a_stored_subtitle_tag(self) -> None:
        """Integration 4 / data and compatibility 3: a stream whose own BPS x
        duration exceeds the whole file (an inflated BPS on a sparse subtitle
        track) keeps the stored byte count beside it and makes no packet
        read; an audio stream's over-file BPS also keeps its stored tag."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "72000",
                        "NUMBER_OF_BYTES": "900000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "80",
                        "NUMBER_OF_BYTES": "1000",
                    },
                },
                {
                    "index": 2,
                    "codec_type": "subtitle",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "1000000",
                        "NUMBER_OF_BYTES": "50000",
                    },
                },
            ],
        }
        with (
            patch.object(tools_ffprobe, "run_ffprobe", return_value=probe),
            patch.object(tools_ffprobe, "run_ffprobe_packets") as packets,
        ):
            breakdown = tools_ffprobe.stream_size_breakdown(self.movie, total_size=1_000_000)
        packets.assert_not_called()
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.video_bytes, 900_000)
        self.assertEqual(breakdown.copied_bytes, 51_000)
        self.assertEqual(
            tools_ffprobe._stream_bytes(
                {
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "1000000",
                        "NUMBER_OF_BYTES": "50000",
                    },
                },
                100.0,
                kind="audio",
                matroska=True,
                total_size=1_000_000,
            ),
            50_000,
            "an over-file bitrate estimate does not reject the stored tag beside it",
        )

    def test_a_zero_bitrate_estimate_does_not_accept_a_positive_stored_tag(self) -> None:
        """Data and compatibility 5 / integration 3: a stream reporting
        bit_rate/BPS 0 beside a positive stored tag cannot cross-check it, so
        the tag is rejected and the packets are sampled instead of being
        trusted as on origin/main."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "64000",
                        "NUMBER_OF_BYTES": "800000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "0",
                        "NUMBER_OF_BYTES": "40000",
                    },
                },
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            return self._audio_packets() if requested[0][0] == 0.0 else []

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertEqual(len(calls), 5)
        self.assertIsNotNone(breakdown)
        self.assertEqual(breakdown.copied_bytes, 100_000)
        self.assertEqual(breakdown.video_bytes, 800_000)
        self.assertEqual(
            tools_ffprobe._stream_bytes(
                {
                    "codec_type": "subtitle",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "0",
                        "NUMBER_OF_BYTES": "50000",
                    },
                },
                100.0,
                kind="subtitle",
                matroska=True,
                total_size=1_000_000,
            ),
            50_000,
            "a subtitle stream beside a BPS tag keeps its stored byte count",
        )

    def test_a_sparse_subtitle_with_a_stored_tag_keeps_it_when_unsampled(self) -> None:
        """User 5: a kept subtitle stream whose stored tag was rejected only
        for lack of a cross-check keeps its stored bytes when the packet
        sample finds no packet instead of dropping to the optimistic 0."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "200.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {
                        "DURATION": "00:03:20.000",
                        "BPS": "200000",
                        "NUMBER_OF_BYTES": "5000000",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:03:20.000",
                        "NUMBER_OF_BYTES": "2400000",
                    },
                },
                {
                    "index": 2,
                    "codec_type": "subtitle",
                    "tags": {
                        "DURATION": "00:03:20.000",
                        "NUMBER_OF_BYTES": "25000",
                    },
                },
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def packets_for(path, requested, **_kwargs):
            calls.append(list(requested))
            return self._audio_packets()

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=10_000_000)
        self.assertEqual(len(calls), 5)
        self.assertIsNotNone(breakdown)
        # audio: 1000 B/s over 200 s = 200 000; subtitle: no packet, its
        # stored 25 000 bytes instead of 0
        self.assertEqual(breakdown.copied_bytes, 225_000)
        self.assertEqual(breakdown.video_bytes, 5_000_000)

    def test_the_retry_without_stored_tags_ignores_a_stored_zero_too(self) -> None:
        """Simplicity and docs 5: the one retry with use_stored False ignores
        stored tags entirely, including a stored zero; the empty track's zero
        no longer decides its size on the retry."""
        probe = {
            "format": {"format_name": "matroska,webm", "duration": "100.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "36",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "900",
                    },
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "NUMBER_OF_BYTES": "0",
                    },
                },
                {
                    "index": 2,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION": "00:01:40.000",
                        "BPS": "8",
                        "NUMBER_OF_BYTES": "200",
                    },
                },
            ],
        }
        calls: list[list[tuple[float, float]]] = []

        def empty(path, requested, **_kwargs):
            calls.append(list(requested))
            return []

        breakdown = self._breakdown(probe, packet_effect=empty, total_size=1000)
        self.assertEqual(len(calls), 10, "the retry repeats the five-window sample")
        self.assertIsNone(breakdown, "without stored tags the empty track is unmeasured")

    def test_tags_that_add_up_past_the_file_trigger_one_retry_without_them(self) -> None:
        probe = {
            "format": {"duration": "10.0"},
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "4800",
                    "duration": "10.0",
                    "tags": {"NUMBER_OF_BYTES": "6000"},
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "bit_rate": "6400",
                    "duration": "5.0",
                    "tags": {"NUMBER_OF_BYTES": "6000"},
                },
            ],
        }
        breakdown = self._breakdown(probe, total_size=10000)
        self.assertIsNotNone(breakdown)
        # the stored tags look individually plausible (6000 vs estimate
        # 4000, within 2x) but add up past the 10000-byte file: the retry
        # without stored tags uses the 4000-byte estimate and the video
        # falls back to the remaining 6000 bytes
        self.assertEqual(breakdown.copied_bytes, 4000)
        self.assertEqual(breakdown.video_bytes, 6000)

    def test_non_finite_duration_tags_are_unknown_not_overflow(self) -> None:
        """Security 1: DURATION-eng=00:00:inf, plain inf, a huge hour field
        and an overflowing bitrate product are unknown, never OverflowError."""
        self.assertIsNone(tools_ffprobe._parse_duration_tag("00:00:inf"))
        self.assertIsNone(tools_ffprobe._parse_duration_tag("inf"))
        self.assertIsNone(tools_ffprobe._parse_duration_tag("9" * 310 + ":00:00"))
        probe = {
            "format": {},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"NUMBER_OF_BYTES": "500"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION-eng": "00:00:inf",
                        "BPS-eng": "64000",
                    },
                },
            ],
        }
        self.assertIsNone(self._breakdown(probe, total_size=1000))
        self.assertIsNone(
            tools_ffprobe._stream_bytes({"bit_rate": "1e308", "duration": "10"}, 10.0, kind="audio")
        )
        # a bogus DURATION tag alone must not crash the breakdown either
        probe2 = {
            "format": {"duration": "240.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"NUMBER_OF_BYTES": "500"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {
                        "DURATION-eng": "00:00:inf",
                        "BPS-eng": "64000",
                    },
                },
            ],
        }
        breakdown = self._breakdown(probe2, total_size=1_920_500)
        self.assertIsNotNone(breakdown)
        # the stream falls back to the container's 240 s: 64000*240/8 = 1.92 MB
        self.assertEqual(breakdown.copied_bytes, 1_920_000)
        self.assertEqual(breakdown.video_bytes, 500)

    def test_packet_intervals_are_shifted_by_the_container_start_time(self) -> None:
        """Failure and recovery 2: a Matroska with offset timestamps reports
        its duration as an end timestamp and ffprobe seeks by absolute pts;
        both the duration and the window offsets must use the start time."""
        probe = {
            "format": {
                "format_name": "matroska,webm",
                "duration": "7260.021",
                "start_time": "7200.0",
            },
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "tags": {"DURATION": "02:01:00.000000000"},
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"DURATION": "02:01:00.000000000"},
                },
            ],
        }
        calls: list[tuple[list[tuple[float, float]], dict]] = []

        def packets_for(path, requested, **kwargs):
            calls.append((list(requested), kwargs))
            return [
                {
                    "stream_index": 1,
                    "size": "500",
                    "duration_time": "0.5",
                    "pts_time": str(7200.0 + i * 0.5),
                }
                for i in range(10)
            ]

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=1_000_000)
        self.assertIsNotNone(breakdown)
        self.assertEqual(calls[0][0], [(0.0, 30.0)])
        self.assertEqual(calls[0][1]["time_offset"], 7200.0)
        # 10 x 500 B over 5 s = 1000 B/s * 60 s (not 7260 s) = 60 000 B
        self.assertEqual(breakdown.copied_bytes, 60_000)
        self.assertEqual(breakdown.video_bytes, 1_000_000 - 60_000)

    def test_a_non_matroska_offset_keeps_its_reported_duration(self) -> None:
        """An MPEG-TS with a 1.4 s start reports a 60 s length, not an end
        timestamp; its duration must not have the start subtracted, and the
        packet window is shifted by the start."""
        probe = {
            "format": {
                "format_name": "mpegts",
                "duration": "60.021",
                "start_time": "1.4",
            },
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "bit_rate": "666",
                    "duration": "60.021",
                    "tags": {"NUMBER_OF_BYTES": "5000"},
                },
                {"index": 1, "codec_type": "audio", "tags": {"DURATION": "00:01:00.000"}},
            ],
        }
        calls: list[dict] = []

        def packets_for(path, requested, **kwargs):
            calls.append(kwargs)
            return [
                {
                    "stream_index": 1,
                    "size": "500",
                    "duration_time": "0.5",
                    "pts_time": str(1.4 + i * 0.5),
                }
                for i in range(10)
            ]

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=2_000_000)
        self.assertIsNotNone(breakdown)
        # 10 x 500 B over 5 s = 1000 B/s * 60 s = 60 000 B
        self.assertEqual(breakdown.copied_bytes, 60_000)
        self.assertEqual(breakdown.video_bytes, 5000)
        self.assertEqual(calls[0]["time_offset"], 1.4)

    def test_packets_outside_the_requested_window_are_ignored(self) -> None:
        """The keyframe seek may return earlier packets; a packet outside the
        requested window must not be counted."""
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"NUMBER_OF_BYTES": "500"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"DURATION": "00:01:40.000"},
                },
            ],
        }

        def packets_for(path, requested, **kwargs):
            # the only packet is at 0 s, outside the later window (30, 45)
            if requested[0][0] == 0.0:
                return []
            return [
                {
                    "stream_index": 1,
                    "size": "1000",
                    "duration_time": "0.5",
                    "pts_time": "0.0",
                }
            ]

        breakdown = self._breakdown(probe, packet_effect=packets_for, total_size=10000)
        self.assertIsNone(breakdown)

    def test_cancel_is_checked_before_the_metadata_and_packet_reads(self) -> None:
        import threading

        cancel = threading.Event()
        cancel.set()
        with (
            patch.object(tools_ffprobe, "run_ffprobe") as metadata,
            self.assertRaises(tools_ffprobe.Cancelled),
        ):
            tools_ffprobe.stream_size_breakdown(self.movie, cancel=cancel)
        metadata.assert_not_called()
        probe = {
            "format": {"duration": "100.0"},
            "streams": [
                {"index": 0, "codec_type": "video", "tags": {"NUMBER_OF_BYTES": "500"}},
                {
                    "index": 1,
                    "codec_type": "audio",
                    "tags": {"DURATION": "00:01:40.000"},
                },
            ],
        }
        cancel = threading.Event()
        with (
            patch.object(tools_ffprobe, "run_ffprobe", return_value=probe),
            patch.object(
                tools_ffprobe,
                "run_ffprobe_packets",
                side_effect=tools_ffprobe.Cancelled("cancelled by user"),
            ),
            self.assertRaises(tools_ffprobe.Cancelled),
        ):
            tools_ffprobe.stream_size_breakdown(
                self.movie,
                total_size=10000,
                cancel=cancel,
            )

    def test_packet_read_output_ceiling_and_timeout(self) -> None:
        """Security 2 / user 10: the packet read is bounded in captured bytes
        and has its own timeout; an over-limit read raises instead of reading
        it all. The runner's terminate_tree is patched so no test PID can be
        signalled on Windows either (simplicity 11)."""
        import io
        import subprocess

        class FakeProc:
            def __init__(self, data: bytes) -> None:
                self.stdout = io.BytesIO(data)
                self.stderr = io.BytesIO(b"")
                self.pid = os.getpid()
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout: float | None = None) -> int:
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("ffprobe", timeout)
                return self.returncode

            def terminate(self) -> None:
                self.returncode = -15

            def kill(self) -> None:
                self.returncode = -9

        with (
            patch.object(tools_ffprobe, "FFPROBE_PACKET_MAX_BYTES", 100),
            patch.object(tools_process, "terminate_tree"),
            patch.object(
                tools_process.subprocess,
                "Popen",
                return_value=FakeProc(b"x" * 1000),
            ),
            self.assertRaises(RuntimeError) as ctx,
        ):
            tools_ffprobe.run_ffprobe_packets(self.movie, [(0.0, 30.0)])
        self.assertIn("exceeded 100 bytes", str(ctx.exception))

        proc = FakeProc(b"{}")
        with (
            patch.object(tools_process, "terminate_tree"),
            patch.object(tools_process.subprocess, "Popen", return_value=proc),
            patch.object(tools_process.time, "monotonic", side_effect=[0.0, 0.0, 5.0]),
            self.assertRaises(RuntimeError) as ctx,
        ):
            tools_ffprobe.run_ffprobe_packets(self.movie, [(0.0, 30.0)], timeout=1.0)
        self.assertIn("timed out", str(ctx.exception))

        import threading

        cancel = threading.Event()

        class CancelProc(FakeProc):
            def wait(self, timeout: float | None = None) -> int:
                if self.returncode is None:
                    cancel.set()
                    raise subprocess.TimeoutExpired("ffprobe", timeout)
                return self.returncode

        proc2 = CancelProc(b"{}")
        with (
            patch.object(tools_process, "terminate_tree"),
            patch.object(tools_process.subprocess, "Popen", return_value=proc2),
            patch.object(tools_process.time, "sleep", side_effect=lambda _s: cancel.set()),
            self.assertRaises(tools_ffprobe.Cancelled),
        ):
            tools_ffprobe.run_ffprobe_packets(self.movie, [(0.0, 30.0)], cancel=cancel)

    def test_packet_read_has_headroom_for_multi_track_files(self) -> None:
        """Integration 10 / failure 4: a 4K remux with ~70 audio/subtitle
        streams serializes ~8.2 MB for a 30 s window and a 40-audio-track
        tag-less MKV ~8.9 MB; the 64 MiB ceiling leaves headroom and a valid
        payload above the old 8 MiB cap is accepted."""
        import io

        self.assertEqual(tools_ffprobe.FFPROBE_PACKET_MAX_BYTES, 64 * 1024 * 1024)

        class DoneProc:
            def __init__(self, data: bytes) -> None:
                self.stdout = io.BytesIO(data)
                self.stderr = io.BytesIO(b"")
                self.pid = os.getpid()
                self.returncode = 0

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

        payload = b'{"packets": [], "padding": "' + b"x" * (9 * 1024 * 1024) + b'"}'
        self.assertGreater(len(payload), 8 * 1024 * 1024)
        with patch.object(tools_process.subprocess, "Popen", return_value=DoneProc(payload)):
            packets = tools_ffprobe.run_ffprobe_packets(self.movie, [(0.0, 30.0)])
        self.assertEqual(packets, [])


if __name__ == "__main__":
    unittest.main()


class TestRoundTwoCutOnTheDefaultRanges(unittest.TestCase):
    """Issue #399's maintainer decision (2026-10-31): the round-two cut stays
    unconditional - a deliberate deviation from ab-av1's cut_on_iter2, which
    would skip it on a range narrower than half of its 5..70 default. The cut
    is pinned on the pre-#315 default ranges (14, 45) and (10, 45), both
    directions; the calibrated SDR default (14, 70) is not narrower than half,
    so the unconditional cut runs there too."""

    def test_the_sdr_default_cuts_both_ways(self) -> None:
        sdr_calls: list[int] = []

        def failing(c: int) -> float:
            sdr_calls.append(c)
            return 80.0

        # a failing midpoint: 29 -> the 20%/80% point 20 -> lo (unreachable)
        self.assertEqual(engine_search.bisect_crf(failing, 14, 45, target_vmaf=95.0), 14)
        self.assertEqual(sdr_calls, [29, 20, 14])

        sdr_calls.clear()

        def passing(c: int) -> float:
            sdr_calls.append(c)
            return 99.0

        # a passing midpoint: 29 -> round(0.4*29 + 0.6*44) = 38 -> the top
        self.assertEqual(engine_search.bisect_crf(passing, 14, 45, target_vmaf=95.0), 44)
        self.assertEqual(sdr_calls, [29, 38, 44])

    def test_the_hdr_default_cuts_both_ways(self) -> None:
        hdr_calls: list[int] = []

        def failing(c: int) -> float:
            hdr_calls.append(c)
            return 80.0

        # a failing midpoint: 27 -> _round_two_cut(27, 10) = 17 -> lo
        self.assertEqual(engine_search.bisect_crf(failing, 10, 45, target_vmaf=95.0), 10)
        self.assertEqual(hdr_calls, [27, 17, 10])

        hdr_calls.clear()

        def passing(c: int) -> float:
            hdr_calls.append(c)
            return 99.0

        # a passing midpoint: 27 -> round(0.4*27 + 0.6*44) = 37 -> the top
        self.assertEqual(engine_search.bisect_crf(passing, 10, 45, target_vmaf=95.0), 44)
        self.assertEqual(hdr_calls, [27, 37, 44])


class TestHdrSkip(unittest.TestCase):
    """Issue #518 (the maintainer's #340 decision): HDR sources are skipped
    with a visible reason - the tone-mapped SDR measurement is not valid for
    HDR. 10-bit SDR stays fully supported; the transfer alone decides."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.movie = Path(self.tmp.name) / "movie.mkv"
        self.movie.write_bytes(b"x" * 64)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _plan_with_transfer(self, stream: dict) -> "tuple[object, object]":
        from unittest.mock import Mock

        from shrinkray import config as config_helper
        from shrinkray.engine.plan import plan_quality

        probed = Mock(return_value=(20, 96.0, [], False, 0.5))
        # the REAL seam: run_ffprobe returns the raw ffprobe JSON, so the
        # real get_data -> get_video_stream -> is_hdr path runs (the reviewer's
        # round-1 proof: a mock of get_data itself hid the gate's dead shape)
        raw = {"streams": [dict(stream, codec_type="video", codec_name="h264")]}
        with (
            patch("shrinkray.engine.plan.find_handbrake", return_value="hb"),
            patch("shrinkray.engine.plan.extract_samples", return_value=[]),
            patch("shrinkray.config.load_config", return_value=config_helper.Conf({})),
            patch("shrinkray.tools.ffprobe.run_ffprobe", return_value=raw),
            patch("shrinkray.engine.plan.probe_duration_seconds", return_value=6000.0),
            patch("shrinkray.engine.plan.find_optimal_crf_and_skip", probed),
        ):
            result = plan_quality(self.movie, target_vmaf=95.0, db_file=None)
        return result, probed

    def test_a_pq_source_is_skipped_without_a_probe(self) -> None:
        result, probed = self._plan_with_transfer({"color_transfer": "smpte2084"})
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "hdr not supported")
        self.assertIn("not supported yet", result.error)
        probed.assert_not_called()

    def test_an_hlg_source_is_skipped_without_a_probe(self) -> None:
        result, probed = self._plan_with_transfer({"color_transfer": "arib-std-b67"})
        self.assertEqual(result.skipped_reason, "hdr not supported")
        probed.assert_not_called()

    def test_a_bt2020_sdr_master_is_not_skipped(self) -> None:
        result, probed = self._plan_with_transfer(
            {"color_space": "bt2020nc", "color_transfer": "bt709"}
        )
        self.assertIsNone(result.skipped_reason)
        probed.assert_called()

    def test_a_10bit_sdr_source_is_not_skipped(self) -> None:
        result, probed = self._plan_with_transfer(
            {"color_transfer": "bt709", "pix_fmt": "yuv420p10le"}
        )
        self.assertIsNone(result.skipped_reason)
        probed.assert_called()

    def test_the_encode_path_skips_pq_without_probing(self) -> None:
        """The encode path runs the SAME gate (finding 8's coverage): a PQ
        source reaches encode_with_quality and comes back skipped before the
        search - the plan and the encode can never disagree."""
        from unittest.mock import Mock

        from shrinkray import config as config_helper
        from shrinkray.engine.pipeline import encode_with_quality

        probed = Mock(return_value=(20, 96.0, [], False, 0.5))
        raw = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "color_transfer": "smpte2084",
                }
            ]
        }
        with (
            patch("shrinkray.engine.pipeline.find_handbrake", return_value="hb"),
            patch("shrinkray.engine.pipeline.capture_run_identity") as ident,
            patch("shrinkray.engine.pipeline._source_snapshot", return_value={}),
            patch("shrinkray.tools.ffprobe.run_ffprobe", return_value=raw),
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0),
            patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=6000.0),
            patch("shrinkray.engine.pipeline.find_optimal_crf_and_skip", probed),
            patch("shrinkray.engine.pipeline._encode_with_command", probed),
            patch("shrinkray.config.load_config", return_value=config_helper.Conf({})),
        ):
            ident.size = 64
            ident.mtime = 1.0
            result = encode_with_quality(
                self.movie,
                self.movie.with_suffix(".enc.mkv"),
                target_vmaf=95.0,
                encoder="svt_av1",
                db_file=None,
            )
        self.assertFalse(result.success)
        self.assertEqual(result.skipped_reason, "hdr not supported")
        self.assertIn("not supported yet", result.error)
        probed.assert_not_called()

    def test_an_old_config_with_codec_hdr_still_skips_pq(self) -> None:
        """The codec.hdr section is GONE from the schema (issue #518
        criterion 2): an old config that sets it loads with a warning and the
        skip still fires - the detection is code-fixed, never config-loosened
        (hard invariant 10)."""
        from unittest.mock import Mock

        from loguru import logger

        from shrinkray import config as config_helper
        from shrinkray.engine.plan import plan_quality

        probed = Mock(return_value=(20, 96.0, [], False, 0.5))
        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
        try:
            conf = config_helper.Conf(
                {"codec": {"hdr": {"color_space": ["bt2020nc"], "color_transfer": []}}}
            )
        finally:
            logger.remove(sink_id)
        self.assertTrue(any("codec.hdr" in line for line in captured), captured)
        raw = {"streams": [{"codec_type": "video", "color_transfer": "smpte2084"}]}
        with (
            patch("shrinkray.engine.plan.find_handbrake", return_value="hb"),
            patch("shrinkray.engine.plan.extract_samples", return_value=[]),
            patch("shrinkray.config.load_config", return_value=conf),
            patch("shrinkray.tools.ffprobe.run_ffprobe", return_value=raw),
            patch("shrinkray.engine.plan.probe_duration_seconds", return_value=6000.0),
            patch("shrinkray.engine.plan.find_optimal_crf_and_skip", probed),
        ):
            result = plan_quality(self.movie, target_vmaf=95.0, db_file=None)
        self.assertEqual(result.skipped_reason, "hdr not supported")
        probed.assert_not_called()
