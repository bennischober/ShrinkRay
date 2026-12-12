"""The AV1 rate-quality sweep's pure parts (issue #821).

The measurement itself runs in the runtime container (HandBrakeCLI, ffmpeg with
libsvtav1 and libvmaf are not on the host). This module pins what can be wrong
without them: the ladder parsing, the BD-rate math and its not-computable paths,
the exact command builders (the product's HandBrake argv, the ONE merged
``--encopts``, the ffmpeg crop flag), the frame-count alignment gate and the
tune-banner stop.

Pure tests never skip; no test here reads test_media/.
"""

import argparse
import importlib.util
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "av1_rate_quality.py"


def load_sweep_module():
    """Imports scripts/av1_rate_quality.py without adding the repo root to sys.path."""
    spec = importlib.util.spec_from_file_location("av1_rate_quality_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestCrfLadder(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()

    def test_parses_the_default_ladder(self) -> None:
        self.assertEqual(
            self.sweep.parse_crf_ladder("10,14,18,22,26,30,34,40"),
            (10, 14, 18, 22, 26, 30, 34, 40),
        )

    def test_tolerates_spaces_around_values(self) -> None:
        self.assertEqual(self.sweep.parse_crf_ladder(" 10, 14 ,18 "), (10, 14, 18))

    def test_rejects_a_non_integer(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            self.sweep.parse_crf_ladder("10,fast")

    def test_rejects_a_value_outside_svt_av1s_range(self) -> None:
        for value in ("-1", "71"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                self.sweep.parse_crf_ladder(value)

    def test_rejects_an_empty_ladder(self) -> None:
        for value in ("", "10,,14"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                self.sweep.parse_crf_ladder(value)

    def test_rejects_a_duplicate(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            self.sweep.parse_crf_ladder("10,14,14")

    def test_rejects_a_descending_ladder(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            self.sweep.parse_crf_ladder("14,10")


class TestConfigSelection(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()

    def test_parses_the_default_configurations(self) -> None:
        self.assertEqual(
            self.sweep.parse_configs("hb-vq,hb-psnr,ffmpeg"),
            ("hb-vq", "hb-psnr", "ffmpeg"),
        )

    def test_tolerates_spaces_around_values(self) -> None:
        self.assertEqual(self.sweep.parse_configs(" hb-vq, ffmpeg "), ("hb-vq", "ffmpeg"))

    def test_rejects_an_unknown_configuration(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            self.sweep.parse_configs("hb-vq,x265")

    def test_rejects_a_duplicate(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            self.sweep.parse_configs("ffmpeg,ffmpeg")

    def test_rejects_an_empty_selection(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            self.sweep.parse_configs("")


class TestCropParsing(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()

    def test_parses_a_crop(self) -> None:
        self.assertEqual(self.sweep.parse_crop("140,140,0,0"), (140, 140, 0, 0))

    def test_absent_and_empty_are_none(self) -> None:
        self.assertIsNone(self.sweep.parse_crop(None))
        self.assertIsNone(self.sweep.parse_crop(""))

    def test_rejects_the_wrong_shape(self) -> None:
        for value in ("1,2,3", "1,2,3,4,5", "a,b,c,d", "-1,0,0,0"):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                self.sweep.parse_crop(value)


class TestBdRateMath(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()

    def _curve(self, rate_multiplier: float) -> list[tuple[float, float]]:
        # A normal rate-quality curve: bytes rise with VMAF. log10(bytes) is
        # linear in VMAF: rate = 10 ** (2 + 0.01 * quality).
        return [
            (quality, 10 ** (2 + 0.01 * quality) * rate_multiplier)
            for quality in (80.0, 82.0, 84.0, 86.0)
        ]

    def test_double_the_rate_at_equal_quality_is_plus_100_percent(self) -> None:
        result = self.sweep.bd_rate(self._curve(1.0), self._curve(2.0))
        self.assertEqual(result.note, "")
        self.assertIsNotNone(result.value)
        self.assertAlmostEqual(result.value, 100.0, places=6)
        self.assertEqual(result.render(), "+100.00%")

    def test_half_the_rate_at_equal_quality_is_minus_50_percent(self) -> None:
        result = self.sweep.bd_rate(self._curve(1.0), self._curve(0.5))
        self.assertEqual(result.note, "")
        self.assertIsNotNone(result.value)
        self.assertAlmostEqual(result.value, -50.0, places=6)
        self.assertEqual(result.render(), "-50.00%")

    def test_a_rising_rate_curve_computes_a_real_value(self) -> None:
        # Hand-checked: log10(bytes) rises by log10(2) per 2 VMAF, so halving
        # every rate is a constant log10(0.5) difference: -50%.
        reference = [(90.0, 250.0), (92.0, 500.0), (94.0, 1000.0), (96.0, 2000.0)]
        test = [(quality, rate / 2.0) for quality, rate in reference]
        result = self.sweep.bd_rate(reference, test)
        self.assertEqual(result.note, "")
        self.assertIsNotNone(result.value)
        self.assertAlmostEqual(result.value, -50.0, places=6)
        self.assertEqual(result.render(), "-50.00%")

    def test_a_curved_rate_curve_uses_the_natural_spline(self) -> None:
        # Hand-computed natural cubic spline through log10(bytes) = 2, 2.1,
        # 2.4, 3.0 at VMAF 80..83 (unit spacing). The moment equations
        # 4*M1 + M2 = 6*0.2 and M1 + 4*M2 = 6*0.3 give M1 = 0.2, M2 = 0.4,
        # and the integral over a piece is h*(y_i + y_i+1)/2 -
        # h**3*(M_i + M_i+1)/24: 7.0 - 1.2/24 = 6.95 over [80, 83]. The test
        # curve is the straight line from 2 to 3 (integral 7.5), so the BD-rate
        # is 10 ** ((7.5 - 6.95) / 3) - 1. Linear interpolation of the
        # reference would give 7.0 and a different value, so this pins the
        # curvature term the straight-line curves above never reach.
        logs = [2.0, 2.1, 2.4, 3.0]
        reference = [(80.0 + index, 10**value) for index, value in enumerate(logs)]
        test = [(80.0 + index, 10 ** (2.0 + index / 3.0)) for index in range(4)]
        _, _, second = self.sweep._natural_cubic_spline(reference)
        for got, expected in zip(second, (0.0, 0.2, 0.4, 0.0), strict=True):
            self.assertAlmostEqual(got, expected, places=9)
        result = self.sweep.bd_rate(reference, test)
        self.assertEqual(result.note, "")
        self.assertIsNotNone(result.value)
        self.assertAlmostEqual(result.value, (10 ** ((7.5 - 6.95) / 3.0) - 1.0) * 100.0, places=6)

    def test_the_overlap_is_the_common_quality_range(self) -> None:
        result = self.sweep.bd_rate(self._curve(1.0), self._curve(2.0))
        self.assertEqual(result.overlap, (80.0, 86.0))
        not_computable = self.sweep.bd_rate(
            self._curve(1.0), [(quality + 20.0, rate) for quality, rate in self._curve(1.0)]
        )
        self.assertIsNone(not_computable.overlap)

    def test_tied_points_are_not_computable(self) -> None:
        tied = [(80.0, 1000), (80.0, 2000), (84.0, 4000), (86.0, 8000)]
        result = self.sweep.bd_rate(tied, self._curve(1.0))
        self.assertIsNone(result.value)
        self.assertIn("tied points", result.note)
        self.assertEqual(result.render(), "not computable")

    def test_non_monotone_curves_are_not_computable(self) -> None:
        non_monotone = [(80.0, 8000), (82.0, 4000), (84.0, 6000), (86.0, 1000)]
        result = self.sweep.bd_rate(non_monotone, self._curve(1.0))
        self.assertIsNone(result.value)
        self.assertIn("non-monotone", result.note)

    def test_bytes_falling_with_quality_are_not_computable(self) -> None:
        falling = [(90.0, 2000.0), (92.0, 1000.0), (94.0, 500.0), (96.0, 250.0)]
        result = self.sweep.bd_rate(self._curve(1.0), falling)
        self.assertIsNone(result.value)
        self.assertEqual(result.note, "non-monotone curve (test)")
        self.assertEqual(result.render(), "not computable")

    def test_non_overlapping_quality_ranges_are_not_computable(self) -> None:
        low = self._curve(1.0)
        high = [(quality + 20.0, rate) for quality, rate in low]
        result = self.sweep.bd_rate(low, high)
        self.assertIsNone(result.value)
        self.assertIn("non-overlapping", result.note)

    def test_fewer_than_four_points_is_not_computable(self) -> None:
        result = self.sweep.bd_rate(self._curve(1.0)[:3], self._curve(1.0))
        self.assertIsNone(result.value)
        self.assertIn("fewer than 4 points", result.note)


class TestProbeVideo(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()

    def _probe(self, transfer: str) -> dict:
        return {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1920,
                    "height": 1080,
                    "pix_fmt": "yuv420p10le",
                    "color_transfer": transfer,
                }
            ]
        }

    def test_an_hdr_source_is_refused_like_the_product(self) -> None:
        for transfer in ("smpte2084", "arib-std-b67"):
            with (
                self.subTest(transfer=transfer),
                mock.patch.object(self.sweep, "run_ffprobe", return_value=self._probe(transfer)),
                self.assertRaises(self.sweep.SweepError) as caught,
            ):
                self.sweep.probe_video(Path("film.mkv"))
            self.assertIn("hdr not supported", str(caught.exception))

    def test_an_sdr_source_is_accepted(self) -> None:
        with mock.patch.object(self.sweep, "run_ffprobe", return_value=self._probe("bt709")):
            video = self.sweep.probe_video(Path("film.mkv"))
        self.assertEqual((video.width, video.height, video.depth), (1920, 1080, 10))


class TestCommandBuilders(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.window = root / "window_0.mkv"
        self.output = root / "out.mkv"
        self.crop = (140, 140, 0, 0)

    def test_hb_vq_is_the_product_command(self) -> None:
        expected = self.sweep.build_encode_command(
            "HandBrakeCLI",
            self.window,
            self.output,
            22,
            "svt_av1",
            "5",
            crop=self.crop,
        )
        command = self.sweep.build_hb_encode_command(
            "HandBrakeCLI", self.window, self.output, 22, "svt_av1", self.crop
        )
        self.assertEqual(command, expected)
        self.assertNotIn("--encopts", command)

    def test_hb_psnr_merges_tune_into_the_pin(self) -> None:
        base = self.sweep.build_encode_command(
            "HandBrakeCLI",
            self.window,
            self.output,
            22,
            "svt_av1",
            "5",
            crop=self.crop,
            encoder_threads=4,
        )
        expected = list(base)
        index = expected.index("--encopts")
        expected[index + 1] = "pin=4:tune=1"
        command = self.sweep.build_hb_encode_command(
            "HandBrakeCLI",
            self.window,
            self.output,
            22,
            "svt_av1",
            self.crop,
            tune="1",
            threads=4,
        )
        self.assertEqual(command, expected)
        self.assertEqual(command.count("--encopts"), 1)

    def test_hb_psnr_without_a_pin_gets_one_encopts(self) -> None:
        base = self.sweep.build_encode_command(
            "HandBrakeCLI", self.window, self.output, 22, "svt_av1", "5", crop=self.crop
        )
        expected = list(base)
        quality = expected.index("--quality")
        expected = [*expected[: quality + 2], "--encopts", "tune=1", *expected[quality + 2 :]]
        command = self.sweep.build_hb_encode_command(
            "HandBrakeCLI",
            self.window,
            self.output,
            22,
            "svt_av1",
            self.crop,
            tune="1",
        )
        self.assertEqual(command, expected)
        self.assertEqual(command.count("--encopts"), 1)

    def test_ffmpeg_argv_has_the_product_crop(self) -> None:
        expected = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(self.window),
            "-c:v",
            "libsvtav1",
            "-preset",
            "5",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-vf",
            "crop=1920:800:0:140",
            str(self.output),
        ]
        command = self.sweep.build_ffmpeg_encode_command(
            self.window, self.output, 22, self.crop, "yuv420p", 1920, 1080
        )
        self.assertEqual(command, expected)

    def test_ffmpeg_without_bars_has_no_crop_filter(self) -> None:
        command = self.sweep.build_ffmpeg_encode_command(
            self.window, self.output, 22, None, "yuv420p10le", 1920, 1080
        )
        self.assertNotIn("-vf", command)
        self.assertIn("yuv420p10le", command)


class TestAlignmentGate(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = Path(self.tmp.name)
        self.encoded = self.workdir / "encoded.mkv"
        self.reference = self.workdir / "reference.mkv"

    def _score(self, reference_frames: int | None, encoded_frames: int | None) -> object:
        with (
            mock.patch.object(
                self.sweep, "video_frame_count", side_effect=[reference_frames, encoded_frames]
            ),
            mock.patch.object(self.sweep, "measure_vmaf") as measure,
        ):
            try:
                return self.sweep.score_pair(
                    self.encoded,
                    self.reference,
                    self.workdir,
                    None,
                    mock.sentinel.recipe,
                    threading.Event(),
                )
            finally:
                self.measure = measure

    def test_a_frame_count_mismatch_refuses_to_score(self) -> None:
        with self.assertRaises(self.sweep.SweepError) as raised:
            self._score(100, 99)
        self.assertIn("frame counts differ", str(raised.exception))
        self.measure.assert_not_called()

    def test_unreadable_frame_counts_refuse_to_score(self) -> None:
        with self.assertRaises(self.sweep.SweepError) as raised:
            self._score(100, None)
        self.assertIn("unreadable", str(raised.exception))
        self.measure.assert_not_called()

    def test_an_aligned_pair_is_measured_with_the_recipe(self) -> None:
        with (
            mock.patch.object(self.sweep, "video_frame_count", side_effect=[100, 100]),
            mock.patch.object(self.sweep, "measure_vmaf", return_value=95.5) as measure,
        ):
            score = self.sweep.score_pair(
                self.encoded,
                self.reference,
                self.workdir,
                (140, 140, 0, 0),
                mock.sentinel.recipe,
                threading.Event(),
            )
        self.assertEqual(score, 95.5)
        measure.assert_called_once()
        self.assertEqual(measure.call_args.args[0], self.encoded)
        self.assertEqual(measure.call_args.args[1], self.reference)
        self.assertIs(measure.call_args.kwargs["recipe"], mock.sentinel.recipe)


class TestTuneBanner(unittest.TestCase):
    VQ = (
        "Svt[info]: SVT [version]:\tSVT-AV1 Encoder Lib v4.1.0\n"
        "Svt[info]: SVT [config]: preset / tune / pred struct \t\t: 5 / VQ / random access\n"
    )
    PSNR = (
        "Svt[info]: SVT [version]:\tSVT-AV1 Encoder Lib v4.1.0\n"
        "Svt[info]: SVT [config]: preset / tune / pred struct \t\t: 5 / PSNR / random access\n"
    )

    def setUp(self) -> None:
        self.sweep = load_sweep_module()

    def test_parses_the_version_and_tune(self) -> None:
        banner = self.sweep.parse_svt_banner(self.VQ)
        self.assertEqual(banner.version, "SVT-AV1 Encoder Lib v4.1.0")
        self.assertEqual(banner.tune, "VQ")
        self.assertEqual(len(banner.lines), 2)

    def test_distinct_tunes_pass(self) -> None:
        self.sweep.ensure_distinct_tunes(
            self.sweep.parse_svt_banner(self.VQ),
            self.sweep.parse_svt_banner(self.PSNR),
        )

    def test_the_same_tune_stops_the_run(self) -> None:
        vq = self.sweep.parse_svt_banner(self.VQ)
        with self.assertRaises(self.sweep.TuneCheckError) as raised:
            self.sweep.ensure_distinct_tunes(vq, vq)
        self.assertIn("same SVT-AV1 tune", str(raised.exception))

    def test_a_tune_stop_is_recorded_in_the_results_file(self) -> None:
        # main stops the whole run on a tune-check failure; the results file
        # must say so instead of ending on the source's partial rows
        with tempfile.TemporaryDirectory() as tmp:
            results = Path(tmp) / "results.md"
            with (
                mock.patch.object(self.sweep, "RESULT_FILE", results),
                mock.patch.object(self.sweep, "expand_sources", return_value=[Path(tmp) / "a.mkv"]),
                mock.patch.object(self.sweep, "find_handbrake", return_value="HandBrakeCLI"),
                mock.patch.object(self.sweep.shutil, "which", return_value="/usr/bin/ffmpeg"),
                mock.patch.object(self.sweep.signal, "signal"),
                mock.patch.object(
                    self.sweep,
                    "sweep_source",
                    side_effect=self.sweep.TuneCheckError("both HandBrake arms ran tune VQ"),
                ),
            ):
                code = self.sweep.main(["--source", tmp, "--label", "role"])
            self.assertEqual(code, 2)
            text = results.read_text(encoding="utf-8")
            self.assertIn("## role", text)
            self.assertIn("**SKIPPED:** run stopped: both HandBrake arms ran tune VQ", text)

    def test_an_unreadable_tune_stops_the_run(self) -> None:
        with self.assertRaises(self.sweep.TuneCheckError):
            self.sweep.ensure_distinct_tunes(
                self.sweep.parse_svt_banner("no banner here"),
                self.sweep.parse_svt_banner(self.PSNR),
            )


class TestVideoBytes(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()

    def test_sums_the_packet_sizes(self) -> None:
        fake = mock.Mock()
        fake.run.return_value = mock.Mock(returncode=0, stdout="100\n200\n300\n", stderr="")
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(self.sweep, "subprocess", fake),
        ):
            total = self.sweep.video_bytes(Path(tmp) / "out.mkv")
        self.assertEqual(total, 600)
        command = fake.run.call_args.args[0]
        self.assertEqual(command[:5], ["ffprobe", "-v", "error", "-select_streams", "v:0"])
        self.assertIn("-show_entries", command)
        self.assertIn("packet=size", command)

    def test_a_failed_probe_raises(self) -> None:
        fake = mock.Mock()
        fake.run.return_value = mock.Mock(returncode=1, stdout="", stderr="broken")
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(self.sweep, "subprocess", fake),
            self.assertRaises(self.sweep.SweepError),
        ):
            self.sweep.video_bytes(Path(tmp) / "out.mkv")


class TestEncodeTimeout(unittest.TestCase):
    def setUp(self) -> None:
        self.sweep = load_sweep_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name) / "out.mkv"

    def test_the_encode_is_bounded_by_a_generous_timeout(self) -> None:
        self.output.write_bytes(b"encoded")
        with mock.patch.object(self.sweep, "_run", return_value=(0, "banner")) as run:
            stderr = self.sweep.run_encode(
                ["HandBrakeCLI", "--input", "window.mkv"],
                self.output,
                threading.Event(),
            )
        self.assertEqual(stderr, "banner")
        self.assertEqual(run.call_args.kwargs["timeout"], 1800)
        self.assertFalse(run.call_args.kwargs["watchdog"])

    def test_a_timed_out_encode_is_reported_as_a_failure(self) -> None:
        with (
            mock.patch.object(
                self.sweep, "_run", return_value=(-2, "timed out after 1800s (terminated)")
            ),
            self.assertRaises(self.sweep.SweepError) as raised,
        ):
            self.sweep.run_encode(
                ["HandBrakeCLI", "--input", "window.mkv"],
                self.output,
                threading.Event(),
            )
        self.assertEqual(str(raised.exception), "encode timed out after 1800s")


if __name__ == "__main__":
    unittest.main()
