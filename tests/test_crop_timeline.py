"""The timeline crop detector (issue #181, the #131 spike's follow-up).

One keyframe-only cropdetect pass over the whole runtime replaces the two
independent measurements the code had before: the plan's ten 2-second windows
(detect_crop_rect) and the scan's separate 10-frame flag probe
(has_black_bars). The pass's readings are filtered to SUSTAINED runs (a
run-length in SECONDS, never readings — the keyframe interval varies by
encoder — with a floor of 3 readings), the safe crop is the union of the
sustained picture areas (only bars every sustained segment shares), and the
summary is cached per file version in the `crops` table. Classification by
runtime share is report-only; the crop decision never uses it.
"""

import contextlib
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from shrinkray import db
from shrinkray.engine.crop import (
    CropReading,
    CropSummary,
    crop_bars_or_fallback,
    crop_summary_from_timeline,
    detect_crop_summary_cached,
    sustained_runs,
)
from shrinkray.tools.process import _run


def _reading(timestamp: float, w: int, h: int, x: int = 0, y: int = 0) -> CropReading:
    return CropReading(timestamp=timestamp, width=w, height=h, x=x, y=y)


class TestSustainedRuns(unittest.TestCase):
    """The run-length filter: seconds of runtime, with a readings floor."""

    def test_a_sustained_segment_survives(self) -> None:
        # a 40 s segment read every ~1 s: 41 readings, span 40 s
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        sustained = sustained_runs(readings)
        self.assertEqual(len(sustained), 41)
        self.assertEqual(sustained[0].rect(), (1920, 800, 0, 140))

    def test_a_short_run_is_noise_and_is_dropped(self) -> None:
        # a 4 s dark-scene flash: 5 readings, span 4 s < MIN_RUN_SECONDS
        readings = [_reading(100.0 + float(i), 1920, 800, 0, 140) for i in range(5)]
        sustained = sustained_runs(readings)
        self.assertEqual(sustained, [])

    def test_the_readings_floor_rejects_a_sparse_satisfier(self) -> None:
        # two readings 60 s apart could satisfy the seconds rule by luck on a
        # file with 30 s keyframes; the 3-reading floor must reject it
        readings = [_reading(0.0, 1920, 800, 0, 140), _reading(60.0, 1920, 800, 0, 140)]
        self.assertEqual(sustained_runs(readings), [])
        # and one reading alone can never be sustained
        self.assertEqual(sustained_runs([_reading(0.0, 1920, 800, 0, 140)]), [])

    def test_a_sparse_stream_with_enough_readings_is_kept(self) -> None:
        # 4 readings across 45 s (30 s+ intervals): seconds AND floor pass —
        # the filter must be invariant to the keyframe interval
        readings = [_reading(0.0, 1920, 800, 0, 140)]
        for i in range(1, 4):
            readings.append(_reading(float(i) * 15.0, 1920, 800, 0, 140))
        sustained = sustained_runs(readings)
        self.assertEqual(len(sustained), 4)

    def test_two_runs_are_filtered_independently(self) -> None:
        # 40 s of bars, 5 s of dark noise, 40 s of bars again: both sustained
        # segments survive, the middle does not
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        readings += [_reading(40.0 + float(i), 1920, 1080, 0, 0) for i in range(6)]
        readings += [_reading(46.0 + float(i), 1920, 800, 0, 140) for i in range(41)]
        sustained = sustained_runs(readings)
        self.assertEqual(len(sustained), 41 + 41)


class TestCropSummaryFromTimeline(unittest.TestCase):
    """The reduction: safe union crop + the report-only ratio table."""

    def test_the_safe_crop_is_the_union_of_sustained_pictures(self) -> None:
        # two sustained letterboxed segments, 140 px and 200 px of bars: the
        # crop keeps only the bars BOTH share => 140 px top and bottom
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        readings += [_reading(40.0 + float(i), 1920, 680, 0, 200) for i in range(41)]
        summary = crop_summary_from_timeline(readings, (1920, 1080))
        self.assertEqual(summary.bars, (140, 140, 0, 0))

    def test_a_bar_free_sustained_segment_vetoes_the_crop(self) -> None:
        # the spike's safe-union rule: one sustained full-frame segment keeps
        # the whole picture, so bars = None
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        readings += [_reading(40.0 + float(i), 1920, 1080, 0, 0) for i in range(41)]
        summary = crop_summary_from_timeline(readings, (1920, 1080))
        self.assertIsNone(summary.bars)
        self.assertEqual(summary.flag, 0)

    def test_the_ratio_table_records_shares_for_the_report(self) -> None:
        # 40 s at 2.39:1 then 40 s bar-free => 50/50 shares; report-only data
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        readings += [_reading(40.0 + float(i), 1920, 1080, 0, 0) for i in range(41)]
        summary = crop_summary_from_timeline(readings, (1920, 1080))
        shares = sorted(round(v, 2) for v in summary.ratios.values())
        self.assertEqual(shares, [0.5, 0.5])
        rects = list(summary.ratios.keys())
        self.assertIn((1920, 800, 0, 140), rects)

    def test_no_sustained_segments_yield_no_crop(self) -> None:
        # everything noise (isolated dark frames): no crop, no ratios
        readings = [_reading(float(i) * 45.0, 1920, 1070, 0, 5) for i in range(2)]
        summary = crop_summary_from_timeline(readings, (1920, 1080))
        self.assertIsNone(summary.bars)
        self.assertEqual(summary.ratios, {})
        self.assertEqual(summary.readings, 2)
        self.assertEqual(summary.sustained_readings, 0)

    def test_the_flag_projects_a_bars_summary(self) -> None:
        summary = crop_summary_from_timeline(
            [_reading(float(i), 1920, 800, 0, 140) for i in range(41)], (1920, 1080)
        )
        self.assertEqual(summary.flag, 1)


class TestCropCache(unittest.TestCase):
    """The crops table: keyed by size + mtime, one row per file version."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "test.db"
        self.connection = db.connect(self.db_file)
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"x" * 8)
        stat = self.movie.stat()
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie, mtime=stat.st_mtime, size=stat.st_size, name="movie", category="C"
            ),
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def _timeline(self, readings: list[CropReading], frame: tuple[int, int]) -> None:
        def fake_run(movie: Path, limit: int = 24, cancel=None):
            return readings, frame

        return fake_run

    def test_a_computed_summary_is_cached_and_reused(self) -> None:
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        fake = self._timeline(readings, (1920, 1080))
        with patch("shrinkray.engine.crop.run_crop_timeline", side_effect=fake):
            first = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
            self.assertIsNotNone(first)
            self.assertEqual(first.bars, (140, 140, 0, 0))
            # second call: served from the db, the pass must not run again
            with patch(
                "shrinkray.engine.crop.run_crop_timeline",
                side_effect=AssertionError("the pass ran although a cache row exists"),
            ):
                second = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        self.assertEqual(second.bars, (140, 140, 0, 0))
        # one row per file version, keyed by size + mtime
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM crops").fetchone()[0], 1)

    def _opened_connections(self) -> tuple[list[sqlite3.Connection], object]:
        """Patches db.connect to record every connection the cache opens."""
        opened: list[sqlite3.Connection] = []
        real_connect = db.connect

        def recording_connect(db_path: Path) -> sqlite3.Connection:
            connection = real_connect(db_path)
            opened.append(connection)
            return connection

        return opened, patch("shrinkray.db.connect", side_effect=recording_connect)

    def assert_closed(self, connections: list[sqlite3.Connection]) -> None:
        self.assertTrue(connections, "the cache opened no connection to check")
        for connection in connections:
            with self.assertRaises(sqlite3.ProgrammingError, msg="the connection was left open"):
                connection.execute("SELECT 1")

    def test_a_cache_hit_closes_its_connection(self) -> None:
        """Issue #480: the hit returned before the finally that closed the
        connection, leaving it to the garbage collector (a ResourceWarning on
        Python >= 3.13, an open metadata.db handle in the resident server)."""
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        with patch(
            "shrinkray.engine.crop.run_crop_timeline",
            side_effect=self._timeline(readings, (1920, 1080)),
        ):
            detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        opened, recording = self._opened_connections()
        with (
            recording,
            patch(
                "shrinkray.engine.crop.run_crop_timeline",
                side_effect=AssertionError("the pass ran although a cache row exists"),
            ),
        ):
            summary = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        self.assertEqual(summary.bars, (140, 140, 0, 0))
        self.assert_closed(opened)

    def test_a_failing_cache_read_closes_its_connection(self) -> None:
        """An error the cache does not absorb still closes the connection."""

        class _CacheReadFailed(Exception):
            pass

        opened, recording = self._opened_connections()
        with (
            recording,
            patch(
                "shrinkray.engine.crop.get_crop_summary",
                side_effect=_CacheReadFailed("read failed"),
            ),
            self.assertRaises(_CacheReadFailed),
        ):
            detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        self.assert_closed(opened)

    def test_a_corrupt_database_computes_uncached(self) -> None:
        """Issue #486: a damaged metadata.db raises sqlite3.DatabaseError, which
        the fallback did not catch, so the cache that only saves time stopped
        the encode."""
        corrupt = self.root / "corrupt.db"
        corrupt.write_bytes(b"not a database, just garbage bytes" * 128)
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        with (
            patch(
                "shrinkray.engine.crop.run_crop_timeline",
                side_effect=self._timeline(readings, (1920, 1080)),
            ),
            patch("shrinkray.engine.crop.log") as log,
        ):
            summary = detect_crop_summary_cached(self.movie, corrupt, bit_depth=8)
        self.assertIsNotNone(summary)
        self.assertEqual(summary.bars, (140, 140, 0, 0))
        logged = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertIn("crop cache is unavailable", logged)

    def test_a_failing_cache_write_keeps_the_measured_summary(self) -> None:
        """Issue #486: a database that opens but cannot store the row (locked,
        full disk) must not discard a crop that was already measured."""
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        opened, recording = self._opened_connections()
        with (
            recording,
            patch(
                "shrinkray.engine.crop.run_crop_timeline",
                side_effect=self._timeline(readings, (1920, 1080)),
            ),
            patch(
                "shrinkray.db.save_crop_summary",
                side_effect=sqlite3.OperationalError("database or disk is full"),
            ),
            patch("shrinkray.engine.crop.log") as log,
        ):
            summary = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        self.assertIsNotNone(summary)
        self.assertEqual(summary.bars, (140, 140, 0, 0))
        logged = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertIn("could not be cached", logged)
        self.assert_closed(opened)

    def test_a_changed_file_is_remeasured(self) -> None:
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        fake = self._timeline(readings, (1920, 1080))
        with patch("shrinkray.engine.crop.run_crop_timeline", side_effect=fake):
            detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        # the file changed: identity (size + mtime) breaks, the cache misses
        self.movie.write_bytes(b"y" * 99)
        with patch("shrinkray.engine.crop.run_crop_timeline", side_effect=fake) as mock_run:
            summary = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        self.assertEqual(mock_run.call_count, 1, "a changed file must be re-measured")
        self.assertIsNotNone(summary)

    def test_a_failed_pass_caches_nothing(self) -> None:
        with patch(
            "shrinkray.engine.crop.run_crop_timeline",
            return_value=([], None),
        ):
            summary = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        self.assertIsNone(summary)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM crops").fetchone()[0], 0)

    def _interrupted_pass(self, run_result: object) -> str:
        """Drives the real run_crop_timeline with a pass that did not
        complete, asserts nothing is measured or cached, and returns what
        was logged."""
        with (
            patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=300.0),
            patch("shrinkray.engine.crop._run", **run_result),
            patch("shrinkray.engine.crop.log") as log,
        ):
            summary = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=8)
        self.assertIsNone(summary)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM crops").fetchone()[0], 0)
        return " ".join(str(call.args[0]) for call in log.call_args_list)

    def test_an_interrupted_pass_caches_nothing(self) -> None:
        """An ffmpeg that exits early (ctrl+c or a closed terminal reach it
        in the CLI's process group, issue #326) printed readings for part of
        the runtime only: caching them would crop every later run of the
        file to the first part's bars."""
        partial = "".join(
            f"[Parsed_cropdetect_0 @ 0x1] x1:0 x2:1919 y1:140 y2:939 w:1920 h:800 "
            f"x:0 y:140 pts:{i} t:{i * 5}.000000 crop=1920:800:0:140\n"
            for i in range(20)
        ).encode()
        self._interrupted_pass({"return_value": (255, partial)})

    def test_a_timed_out_pass_caches_nothing_and_says_why(self) -> None:
        # the runner's code for a child it terminated at the ceiling; the log
        # carries its reason, not a bare "-2" that reads like a crash code
        logged = self._interrupted_pass(
            {"return_value": (-2, "timed out after 1800s (terminated)")}
        )
        self.assertIn("timed out after 1800s", logged)

    def test_a_hangup_from_outside_is_a_logged_failure_not_a_cancel(self) -> None:
        # Popen reports a child that died of SIGHUP as -1, the runner's
        # cancel code; with no cancel set it is a failure and must be said
        logged = self._interrupted_pass({"return_value": (-1, "")})
        self.assertIn("ffmpeg exited -1", logged)

    def test_an_interrupt_from_outside_is_not_read_as_the_runners_ceiling(self) -> None:
        # a child that died of SIGINT also returns -2; its stderr is ffmpeg's
        # readings, which must not be logged as the reason
        readings = "[Parsed_cropdetect_0 @ 0x1] w:1920 h:800 x:0 y:140 crop=1920:800:0:140\n"
        logged = self._interrupted_pass({"return_value": (-2, readings * 50)})
        self.assertIn("ffmpeg exited -2", logged)
        self.assertNotIn("Parsed_cropdetect", logged)

    def test_an_unstartable_ffmpeg_fails_the_pass_without_raising(self) -> None:
        logged = self._interrupted_pass({"side_effect": FileNotFoundError(2, "No such file")})
        self.assertIn("could not start", logged)

    def test_a_cancel_ends_the_timeline_pass_and_caches_nothing(self) -> None:
        """Issue #384: a cancel during the pass terminates the child within
        a poll tick and caches nothing. The real runner drives a real silent
        child in place of ffmpeg, which would otherwise sleep 10 s; the bound
        is counted from the moment the event is set.
        """
        child = ["cmd", "/c", "ping -n 10 127.0.0.1 >nul"] if os.name == "nt" else ["sleep", "10"]
        cancel = threading.Event()
        set_at: list[float] = []

        def run_child(
            command: list[str],
            cancel: threading.Event | None = None,
            timeout: float | None = None,
        ) -> tuple[int, str]:
            self.assertIsNotNone(cancel, "the pass must hand the runner its cancel event")
            return _run(child, cancel=cancel, timeout=timeout)

        def fire() -> None:
            set_at.append(time.monotonic())
            cancel.set()

        with (
            patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=3600.0),
            patch("shrinkray.engine.crop._run", side_effect=run_child),
        ):
            threading.Timer(0.3, fire).start()
            summary = detect_crop_summary_cached(
                self.movie, self.db_file, cancel=cancel, bit_depth=8
            )
            elapsed = time.monotonic() - set_at[0]
        self.assertIsNone(summary)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM crops").fetchone()[0], 0)
        self.assertLess(elapsed, 1.0, f"the cancel took {elapsed:.1f}s to end the pass")

    def test_a_stateless_run_computes_without_a_cache(self) -> None:
        readings = [_reading(float(i), 1920, 800, 0, 140) for i in range(41)]
        fake = self._timeline(readings, (1920, 1080))
        with patch("shrinkray.engine.crop.run_crop_timeline", side_effect=fake) as mock_run:
            summary = detect_crop_summary_cached(self.movie, None, bit_depth=8)
        self.assertEqual(mock_run.call_count, 1)
        self.assertEqual(summary.bars, (140, 140, 0, 0))
        # no db involvement: nothing was stored
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM crops").fetchone()[0], 0)


class TestScanFlagProjection(unittest.TestCase):
    """scan's flag is the cached summary's projection when one exists.

    scan NEVER runs the timeline pass itself (a library scan must stay fast);
    the flag stays the cheap 10-frame probe until a plan/encode has cached a
    summary for this exact file version.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "test.db"
        self.connection = db.connect(self.db_file)
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"x" * 8)
        os.utime(self.movie, (0, 0))  # settled, or the witness holds the crop logic back (#738)
        stat = self.movie.stat()
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie, mtime=stat.st_mtime, size=stat.st_size, name="movie", category="C"
            ),
        )
        self.summary = CropSummary(
            bars=(140, 140, 0, 0),
            frame_width=1920,
            frame_height=1080,
            readings=120,
            sustained_readings=118,
            ratios={},
        )

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_a_cached_summary_drives_the_flag(self) -> None:
        from shrinkray.engine.scan import process_movie

        db.save_crop_summary(self.connection, self.movie, self.summary, limit=24)
        with (
            patch("shrinkray.engine.scan.get_data", return_value=_fake_probe_data()),
            patch(
                "shrinkray.engine.scan.has_black_bars",
                side_effect=AssertionError("the cheap probe ran although a summary exists"),
            ) as probe,
        ):
            data, error = process_movie(self.movie, self.root, _config(), db_file=self.db_file)
        self.assertIsNone(error)
        self.assertEqual(data["crop"], 1)
        probe.assert_not_called()

    def test_without_a_summary_the_cheap_probe_runs(self) -> None:
        from shrinkray.engine.scan import process_movie

        with (
            patch("shrinkray.engine.scan.get_data", return_value=_fake_probe_data()),
            patch("shrinkray.engine.scan.has_black_bars", return_value=0) as probe,
        ):
            data, error = process_movie(self.movie, self.root, _config(), db_file=self.db_file)
        self.assertIsNone(error)
        self.assertEqual(data["crop"], 0)
        probe.assert_called_once()

    def test_a_broken_db_falls_back_to_the_cheap_probe(self) -> None:
        from shrinkray.engine.scan import process_movie

        with (
            patch("shrinkray.engine.scan.get_data", return_value=_fake_probe_data()),
            patch("shrinkray.engine.scan.has_black_bars", return_value=0) as probe,
        ):
            data, error = process_movie(
                self.movie, self.root, _config(), db_file=self.root / "missing.db"
            )
        self.assertIsNone(error)
        self.assertEqual(data["crop"], 0)
        probe.assert_called_once()


class TestCropCancelReachesBothPasses(unittest.TestCase):
    """Issue #384: the sampled fallback honours the cancel, and both engine
    entry points hand their cancel event to both crop passes."""

    def test_a_cancel_ends_the_sampled_fallback_within_a_tick(self) -> None:
        from shrinkray.engine.crop import detect_crop_rect

        child = ["cmd", "/c", "ping -n 10 127.0.0.1 >nul"] if os.name == "nt" else ["sleep", "10"]
        cancel = threading.Event()
        windows: list[list[str]] = []
        set_at: list[float] = []

        def run_child(
            command: list[str],
            cancel: threading.Event | None = None,
            timeout: float | None = None,
        ) -> tuple[int, str]:
            windows.append(command)
            return _run(child, cancel=cancel, timeout=timeout)

        def fire() -> None:
            set_at.append(time.monotonic())
            cancel.set()

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            with (
                patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=3600.0),
                patch("shrinkray.engine.crop._run", side_effect=run_child),
            ):
                threading.Timer(0.3, fire).start()
                rect = detect_crop_rect(movie, Path(tmp), count=3, cancel=cancel, bit_depth=8)
                elapsed = time.monotonic() - set_at[0]
        self.assertIsNone(rect)
        self.assertEqual(len(windows), 1, "the windows after the cancel must not start")
        self.assertLess(elapsed, 1.0, f"the cancel took {elapsed:.1f}s to end the fallback")

    def test_a_window_killed_by_a_signal_leaves_the_file_uncropped(self) -> None:
        """A window whose ffmpeg died of a signal (here SIGKILL, -9, with no
        cancel set) measured nothing; cropping from the other windows would
        lose its veto, so the fallback measures no crop and says why."""
        from shrinkray.engine.crop import detect_crop_rect

        bars = (0, "[Parsed_cropdetect_0 @ 0x1] crop=1920:800:0:140\n")
        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x")
            with (
                patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=3600.0),
                patch("shrinkray.engine.crop._run", side_effect=[bars, (-9, ""), bars]),
                patch("shrinkray.engine.crop.log") as log,
            ):
                rect = detect_crop_rect(movie, Path(tmp), count=3, bit_depth=8)
        self.assertIsNone(rect)
        self.assertIn("ffmpeg exited -9", " ".join(str(c.args[0]) for c in log.call_args_list))

    def test_a_file_without_a_video_stream_says_so(self) -> None:
        import subprocess

        from shrinkray.engine.crop import source_frame

        audio_only = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b'{"streams": [{"codec_type": "audio"}]}', stderr=b""
        )
        with (
            patch("shrinkray.engine.crop.subprocess.run", return_value=audio_only),
            patch("shrinkray.engine.crop.log") as log,
        ):
            self.assertIsNone(source_frame(Path("movie.mkv")))
        self.assertIn("no video stream", log.call_args.args[0])

    def _passes_seen(self, module: str, stack: contextlib.ExitStack) -> dict[str, object]:
        """Patches both crop passes in `module`; the fallback raises
        _ReachedFallback so the caller stops there. Returns the cancel each
        pass received."""
        seen: dict[str, object] = {}

        def timeline(
            movie: Path, db_file: Path | None, cancel: object = None, *, bit_depth: object
        ) -> None:
            seen["timeline"] = cancel
            seen["timeline_depth"] = bit_depth

        def fallback(
            movie: Path, workdir: Path, count: int = 10, cancel: object = None, *, bit_depth: object
        ) -> None:
            seen["fallback"] = cancel
            seen["fallback_depth"] = bit_depth
            raise _ReachedFallback

        stack.enter_context(
            patch(f"shrinkray.engine.{module}.detect_crop_summary_cached", side_effect=timeline)
        )
        stack.enter_context(
            patch(f"shrinkray.engine.{module}.detect_crop_rect", side_effect=fallback)
        )
        stack.enter_context(patch(f"shrinkray.engine.{module}.find_handbrake", return_value="hb"))
        return seen

    def test_plan_quality_hands_its_cancel_to_both_passes(self) -> None:
        import shrinkray.engine.plan as plan_module

        cancel = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x" * 8)
            seen = self._passes_seen("plan", stack)
            stack.enter_context(
                patch("shrinkray.engine.plan.get_data", return_value={"hdr": False})
            )
            with self.assertRaises(_ReachedFallback):
                plan_module.plan_quality(movie, cancel=cancel)
        self.assertIs(seen.get("timeline"), cancel, "the timeline pass lost the cancel")
        self.assertIs(seen.get("fallback"), cancel, "the fallback lost the cancel")

    def test_the_encode_probe_hands_its_cancel_to_both_passes(self) -> None:
        import shrinkray.engine.pipeline as pipeline_module

        cancel = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x" * 8)
            seen = self._passes_seen("pipeline", stack)
            with self.assertRaises(_ReachedFallback):
                pipeline_module._probe_movie(
                    movie,
                    target_vmaf=96.0,
                    min_saving_percent=15,
                    crf_range=(14, 45),
                    sample_count=3,
                    sample_seconds=2.0,
                    encoder="svt_av1",
                    probe_encoder_preset="8",
                    cancel=cancel,
                )
        self.assertIs(seen.get("timeline"), cancel, "the timeline pass lost the cancel")
        self.assertIs(seen.get("fallback"), cancel, "the fallback lost the cancel")

    def test_plan_quality_hands_the_source_depth_to_both_passes(self) -> None:
        """Issue #637: the passes set cropdetect's black threshold from the
        source's depth, so plan_quality must hand them the depth it probed."""
        import shrinkray.engine.plan as plan_module

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x" * 8)
            seen = self._passes_seen("plan", stack)
            stack.enter_context(
                patch(
                    "shrinkray.engine.plan.get_data",
                    return_value={"hdr": False, "bit_depth": 10},
                )
            )
            with self.assertRaises(_ReachedFallback):
                plan_module.plan_quality(movie)
        self.assertEqual(seen.get("timeline_depth"), 10, "the timeline pass lost the depth")
        self.assertEqual(seen.get("fallback_depth"), 10, "the fallback lost the depth")

    def test_the_encode_probe_hands_the_source_depth_to_both_passes(self) -> None:
        import shrinkray.engine.pipeline as pipeline_module

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x" * 8)
            seen = self._passes_seen("pipeline", stack)
            with self.assertRaises(_ReachedFallback):
                pipeline_module._probe_movie(
                    movie,
                    target_vmaf=96.0,
                    min_saving_percent=15,
                    crf_range=(14, 45),
                    sample_count=3,
                    sample_seconds=2.0,
                    encoder="svt_av1",
                    probe_encoder_preset="8",
                    source_bit_depth=10,
                )
        self.assertEqual(seen.get("timeline_depth"), 10, "the timeline pass lost the depth")
        self.assertEqual(seen.get("fallback_depth"), 10, "the fallback lost the depth")


class TestCropLimitFollowsBitDepth(unittest.TestCase):
    """Issue #637: cropdetect reads an absolute limit in the stream's NATIVE
    range, so the 8-bit value 24 found no black in limited-range 10-bit video
    (black is code 64) and every 10-bit source kept its bars. The threshold
    scales with the depth; the 8-bit filter string stays byte-identical."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"x" * 8)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_threshold_scales_with_the_bit_depth(self) -> None:
        from shrinkray.engine.crop import cropdetect_limit

        self.assertEqual(cropdetect_limit(None), 24)
        self.assertEqual(cropdetect_limit(8), 24)
        self.assertEqual(cropdetect_limit(10), 96)
        self.assertEqual(cropdetect_limit(12), 384)

    def _timeline_filter(self, bit_depth: int | None) -> str:
        """Runs the real cached detector (stateless) and returns its -vf."""
        with (
            patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=60.0),
            patch("shrinkray.engine.crop._run", return_value=(0, "")) as run,
        ):
            detect_crop_summary_cached(self.movie, None, bit_depth=bit_depth)
        args = run.call_args.args[0]
        return str(args[args.index("-vf") + 1])

    def test_planning_a_10_bit_source_measures_bars_at_10_bit_black(self) -> None:
        """The defect end to end, through the real detectors (only the ffmpeg
        seam is stubbed): planning a 10-bit source must hand every cropdetect
        run the 10-bit threshold. On the broken code both passes ran with 24,
        which no limited-range 10-bit pixel is at or below."""
        import shrinkray.engine.plan as plan_module

        with (
            patch(
                "shrinkray.engine.plan.get_data",
                return_value={"hdr": False, "bit_depth": 10},
            ),
            patch("shrinkray.engine.plan.find_handbrake", return_value="hb"),
            patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=600.0),
            patch("shrinkray.engine.crop._run", return_value=(0, "")) as run,
            patch(
                "shrinkray.engine.plan.extract_samples",
                side_effect=_ReachedFallback("stop before the CRF search"),
            ),
            patch(
                "shrinkray.engine.plan.stream_size_breakdown",
                side_effect=lambda path, **kwargs: __import__(
                    "shrinkray.tools.ffprobe", fromlist=["StreamSizeBreakdown"]
                ).StreamSizeBreakdown(video_bytes=path.stat().st_size, copied_bytes=0),
            ),
            self.assertRaises(_ReachedFallback),
        ):
            plan_module.plan_quality(self.movie)
        filters = [str(call.args[0][call.args[0].index("-vf") + 1]) for call in run.call_args_list]
        self.assertTrue(filters, "no cropdetect pass ran")
        for vf in filters:
            self.assertTrue(vf.startswith("cropdetect=limit=96:"), vf)

    def test_the_timeline_pass_measures_10_bit_at_its_native_black(self) -> None:
        self.assertEqual(self._timeline_filter(10), "cropdetect=limit=96:round=2:reset=1")

    def test_the_timeline_pass_keeps_the_8_bit_filter_unchanged(self) -> None:
        self.assertEqual(self._timeline_filter(8), "cropdetect=limit=24:round=2:reset=1")
        # a plain yuv420p stream names no depth: None after the re-read is 8-bit
        with patch(
            "shrinkray.tools.ffprobe.run_ffprobe",
            return_value={"streams": [{"codec_type": "video", "pix_fmt": "yuv420p"}]},
        ):
            self.assertEqual(self._timeline_filter(None), "cropdetect=limit=24:round=2:reset=1")

    def test_an_unknown_depth_is_read_from_the_stream(self) -> None:
        """Review round 1: a caller's None can be a failed probe, not 8-bit.
        The pass reads the stream itself, so a 10-bit film whose upstream
        probe timed out still gets the 10-bit threshold."""
        with patch(
            "shrinkray.tools.ffprobe.run_ffprobe",
            return_value={"streams": [{"codec_type": "video", "pix_fmt": "yuv420p10le"}]},
        ):
            self.assertEqual(self._timeline_filter(None), "cropdetect=limit=96:round=2:reset=1")

    def test_an_unreadable_depth_is_logged_not_silent(self) -> None:
        with (
            patch(
                "shrinkray.tools.ffprobe.run_ffprobe",
                side_effect=RuntimeError("ffprobe failed: timed out"),
            ),
            patch("shrinkray.engine.crop.log") as log,
        ):
            self.assertEqual(self._timeline_filter(None), "cropdetect=limit=24:round=2:reset=1")
        logged = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertIn("could not be read", logged)
        self.assertIn("8-bit black threshold", logged)

    def test_the_sampled_fallback_reads_an_unknown_depth_too(self) -> None:
        from shrinkray.engine.crop import detect_crop_rect

        with (
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=600.0),
            patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
            patch(
                "shrinkray.tools.ffprobe.run_ffprobe",
                return_value={"streams": [{"codec_type": "video", "pix_fmt": "yuv420p10le"}]},
            ),
            patch("shrinkray.engine.crop._run", return_value=(0, "crop=1920:800:0:140")) as run,
        ):
            detect_crop_rect(self.movie, self.root, count=1, bit_depth=None)
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-vf") + 1], "cropdetect=limit=96:round=2:reset=0")

    def test_the_sampled_fallback_measures_10_bit_at_its_native_black(self) -> None:
        from shrinkray.engine.crop import detect_crop_rect

        with (
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=600.0),
            patch("shrinkray.engine.crop.source_frame", return_value=(1920, 1080)),
            patch("shrinkray.engine.crop._run", return_value=(0, "crop=1920:800:0:140")) as run,
        ):
            rect = detect_crop_rect(self.movie, self.root, count=2, bit_depth=10)
        self.assertEqual(rect, (140, 140, 0, 0))
        for call in run.call_args_list:
            args = call.args[0]
            self.assertEqual(args[args.index("-vf") + 1], "cropdetect=limit=96:round=2:reset=0")

    def test_the_scan_probe_measures_10_bit_at_its_native_black(self) -> None:
        """Pins the scan probe to the shared rule. Before #637 it passed a
        bare `cropdetect`, whose default limit is the fraction 24/255 that
        ffmpeg scales to the depth, so it was NOT affected by the defect (review
        round 2): this guards the explicit limit, not a fixed bug."""
        from shrinkray.engine.crop import has_black_bars

        with patch("shrinkray.engine.crop.subprocess.run") as run:
            run.return_value.stderr = b"crop=1920:800:0:140"
            flag = has_black_bars(self.movie, {"width": 1920, "height": 1080}, bit_depth=10)
        self.assertEqual(flag, 1)
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-vf") + 1], "cropdetect=limit=96")


class TestCropCacheKeysOnTheThreshold(unittest.TestCase):
    """Issue #637: a summary measured at another threshold is not this
    measurement - every row cached before the fix found no bars on a 10-bit
    source, and reusing it would keep those bars forever."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.db_file = self.root / "test.db"
        self.connection = db.connect(self.db_file)
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"x" * 8)
        os.utime(self.movie, (0, 0))  # settled, or the witness holds the crop logic back (#738)
        stat = self.movie.stat()
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie, mtime=stat.st_mtime, size=stat.st_size, name="movie", category="C"
            ),
        )
        # what the pre-fix detector cached for a 10-bit letterboxed film
        self.no_bars = CropSummary(
            bars=None,
            frame_width=1920,
            frame_height=1080,
            readings=1335,
            sustained_readings=1335,
            ratios={},
        )
        db.save_crop_summary(self.connection, self.movie, self.no_bars, limit=24)

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_an_8_bit_source_keeps_its_cached_row(self) -> None:
        from shrinkray.engine.crop import get_crop_summary

        self.assertIsNotNone(get_crop_summary(self.connection, self.movie, bit_depth=8))
        self.assertIsNotNone(get_crop_summary(self.connection, self.movie, bit_depth=None))

    def test_a_10_bit_source_remeasures_a_row_cached_at_the_8_bit_threshold(self) -> None:
        from shrinkray.engine.crop import get_crop_summary

        self.assertIsNone(get_crop_summary(self.connection, self.movie, bit_depth=10))
        measured = CropSummary(
            bars=(140, 140, 0, 0),
            frame_width=1920,
            frame_height=1080,
            readings=1335,
            sustained_readings=1335,
            ratios={},
        )
        with (
            patch(
                "shrinkray.engine.crop.run_crop_timeline", return_value=([], (1920, 1080))
            ) as run,
            patch("shrinkray.engine.crop.crop_summary_from_timeline", return_value=measured),
        ):
            summary = detect_crop_summary_cached(self.movie, self.db_file, bit_depth=10)
        self.assertEqual(run.call_args.args[1], 96)
        self.assertIsNotNone(summary)
        self.assertEqual(summary.bars if summary else None, (140, 140, 0, 0))
        cached = get_crop_summary(self.connection, self.movie, bit_depth=10)
        self.assertEqual(cached.bars if cached else None, (140, 140, 0, 0))

    def test_the_scan_does_not_project_a_row_cached_at_another_threshold(self) -> None:
        """The scan's flag reads the cache too: a stale 'no bars' row must
        not stand in for the 10-bit measurement."""
        from shrinkray.engine.scan import process_movie

        with (
            patch(
                "shrinkray.engine.scan.get_data",
                return_value={**_fake_probe_data(), "bit_depth": 10},
            ),
            patch("shrinkray.engine.scan.has_black_bars", return_value=1) as probe,
        ):
            data, error = process_movie(self.movie, self.root, _config(), db_file=self.db_file)
        self.assertIsNone(error)
        self.assertEqual(data["crop"], 1)
        self.assertEqual(probe.call_args.kwargs["bit_depth"], 10)


class _ReachedFallback(Exception):
    """Stops an engine entry point once it has called the sampled fallback."""


class TestPlanUsesTheTimelineDetector(unittest.TestCase):
    """plan_quality reads the cached summary before the sampled fallback."""

    def test_plan_quality_uses_the_cached_summary(self) -> None:
        import shrinkray.engine.plan as plan_module

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 8)
            db_file = root / "test.db"
            connection = db.connect(db_file)
            stat = movie.stat()
            db.upsert_file(
                connection,
                db.MovieRecord(
                    path=movie, mtime=stat.st_mtime, size=stat.st_size, name="movie", category="C"
                ),
            )
            summary = CropSummary(
                bars=(140, 140, 0, 0),
                frame_width=1920,
                frame_height=1080,
                readings=120,
                sustained_readings=118,
                ratios={},
            )
            db.save_crop_summary(connection, movie, summary, limit=24)
            connection.close()

            def fake_find(movie, workdir, handbrake, **kwargs):
                assert kwargs["crop"] == (140, 140, 0, 0), kwargs["crop"]
                # a real skip result: the search measures nothing further
                return (20, 95.0, [], True, 1.3)

            with (
                patch("shrinkray.engine.plan.detect_crop_summary_cached", return_value=summary),
                patch(
                    "shrinkray.engine.plan.detect_crop_rect",
                    side_effect=AssertionError(
                        "the sampled fallback ran although a summary exists"
                    ),
                ),
                patch("shrinkray.engine.plan.extract_samples", return_value=[]),
                patch(
                    "shrinkray.engine.plan.find_optimal_crf_and_skip",
                    side_effect=fake_find,
                ) as find,
                patch("shrinkray.engine.plan.find_handbrake", return_value="hb"),
                patch("shrinkray.engine.plan.get_data", return_value={"hdr": False}),
                patch(
                    "shrinkray.engine.plan.stream_size_breakdown",
                    side_effect=lambda path, **kwargs: __import__(
                        "shrinkray.tools.ffprobe", fromlist=["StreamSizeBreakdown"]
                    ).StreamSizeBreakdown(video_bytes=path.stat().st_size, copied_bytes=0),
                ),
            ):
                result = plan_module.plan_quality(movie, db_file=db_file)
            find.assert_called_once()
            self.assertEqual(result.crop, (140, 140, 0, 0))


def _fake_probe_data() -> dict:
    """The get_data shape process_movie consumes (all read keys present)."""
    return {
        "duration": "00:00:01",
        "duration_raw": 1.0,
        "dimensions": {"width": 1920, "height": 1080},
        "codec": "h264",
        "hdr": False,
        "other_codecs": [],
    }


def _config():
    from shrinkray.config import load_config

    return load_config()


class TestCropBarsOrFallback(unittest.TestCase):
    """Issue #525: a measured "no common bars" verdict stands; the sampled
    detector runs only for a pass that learned nothing."""

    @staticmethod
    def _summary(readings: int, sustained: int) -> CropSummary:
        return CropSummary(
            bars=None,
            frame_width=1920,
            frame_height=1080,
            readings=readings,
            sustained_readings=sustained,
            ratios={},
        )

    def test_a_measured_veto_stands(self) -> None:
        from unittest.mock import Mock

        fallback = Mock(return_value=(100, 100, 0, 0))
        # readings exist and the veto fired (full-frame, noise-sized bars, or
        # no sustained run): the verdict is the decision
        for summary in (self._summary(10, 3), self._summary(10, 0)):
            self.assertIsNone(crop_bars_or_fallback(summary, fallback))
        fallback.assert_not_called()

    def test_an_empty_pass_falls_back(self) -> None:
        from unittest.mock import Mock

        fallback = Mock(return_value=(100, 100, 0, 0))
        self.assertEqual(
            crop_bars_or_fallback(self._summary(0, 0), fallback),
            (100, 100, 0, 0),
        )
        fallback.assert_called_once_with()

    def test_a_failed_pass_falls_back(self) -> None:
        from unittest.mock import Mock

        fallback = Mock(return_value=None)
        self.assertIsNone(crop_bars_or_fallback(None, fallback))
        fallback.assert_called_once_with()

    def test_the_plan_call_site_honours_the_veto(self) -> None:
        """The plan path's crop decision runs through the helper: a measured
        veto stands and the sampled detector is never called (issue #525
        round 1, finding 4 — reverting the call site must fail this)."""
        import tempfile
        from unittest.mock import Mock, patch

        from shrinkray.engine.plan import plan_quality

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "movie.mkv"
            movie.write_bytes(b"x" * 64)
            veto = CropSummary(
                bars=None,
                frame_width=1920,
                frame_height=1080,
                readings=10,
                sustained_readings=3,
                ratios={},
            )
            sampled = Mock(return_value=(100, 100, 0, 0))
            with (
                patch("shrinkray.engine.plan.detect_crop_summary_cached", return_value=veto),
                patch("shrinkray.engine.plan.detect_crop_rect", sampled),
                patch("shrinkray.engine.plan.find_handbrake", return_value="hb"),
                patch("shrinkray.engine.plan.probe_duration_seconds", return_value=6000.0),
                patch(
                    "shrinkray.engine.plan.get_data", return_value={"width": 1920, "height": 1080}
                ),
                patch(
                    "shrinkray.engine.plan.find_optimal_crf_and_skip",
                    return_value=(20, 96.0, [], False, 0.5),
                ),
                patch("shrinkray.engine.plan.extract_samples", return_value=[]),
                patch(
                    "shrinkray.engine.plan.stream_size_breakdown",
                    side_effect=lambda path, **kwargs: __import__(
                        "shrinkray.tools.ffprobe", fromlist=["StreamSizeBreakdown"]
                    ).StreamSizeBreakdown(video_bytes=path.stat().st_size, copied_bytes=0),
                ),
            ):
                result = plan_quality(movie, target_vmaf=95.0, db_file=None)
            sampled.assert_not_called()
            self.assertIsNone(result.crop, "the measured veto must stand")

    def test_the_encode_call_site_honours_the_veto(self) -> None:
        """The encode path's crop decision lives INSIDE _probe_movie, so this
        test drives the real probe pipeline (only the search and the encode
        are mocked): a measured veto stands and the sampled detector is never
        called (issue #525 round 2, finding 1 — reverting the call site fails
        this)."""
        import tempfile
        from unittest.mock import Mock, patch

        from shrinkray.engine import pipeline as engine_pipeline
        from shrinkray.tools import ffprobe as tools_ffprobe

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "movie.mkv"
            src.write_bytes(b"x" * 64)
            out = Path(tmp) / "out.mkv"
            veto = CropSummary(
                bars=None,
                frame_width=1920,
                frame_height=1080,
                readings=10,
                sustained_readings=3,
                ratios={},
            )
            sampled = Mock(return_value=(100, 100, 0, 0))
            seen_commands: list[list[str]] = []

            def fake_encode(input_file, output_file, command, progress=None, **kwargs):
                seen_commands.append(list(command))
                output_file.write_bytes(b"x" * 32)
                return engine_pipeline.EncodeResult(
                    input=input_file, output=output_file, success=True
                )

            with (
                patch(
                    "shrinkray.engine.pipeline.detect_crop_summary_cached",
                    return_value=veto,
                ),
                patch("shrinkray.engine.pipeline.detect_crop_rect", sampled),
                patch(
                    "shrinkray.engine.pipeline.find_optimal_crf_and_skip",
                    return_value=(20, 96.0, [], False, 0.5),
                ),
                patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=6000.0),
                patch.object(
                    engine_pipeline,
                    "_source_snapshot",
                    return_value={
                        "width": 1920,
                        "height": 1080,
                        "codec": "h264",
                        "duration": 6000.0,
                        "bit_depth": 8,
                        "bitrate": None,
                    },
                ),
                patch.object(engine_pipeline, "source_codec", return_value="h264"),
                patch.object(engine_pipeline, "find_handbrake", return_value="hb"),
                patch(
                    "shrinkray.engine.plan.stream_size_breakdown",
                    side_effect=lambda path, **kwargs: tools_ffprobe.StreamSizeBreakdown(
                        video_bytes=path.stat().st_size, copied_bytes=0
                    ),
                ),
                patch.object(engine_pipeline, "_encode_with_command", side_effect=fake_encode),
            ):
                result = engine_pipeline.encode_with_quality(
                    src, out, target_vmaf=95.0, encoder="svt_av1"
                )
            sampled.assert_not_called()
            # the veto's observable effect: the encode runs UNCROPPED — the
            # command's crop is the zero form (no picture removed), and the
            # result its record is made from says the same (issue #804)
            self.assertIsNone(result.crop)
            self.assertTrue(result.success, result.error)
            self.assertEqual(len(seen_commands), 1)
            self.assertIn("--crop 0:0:0:0", " ".join(seen_commands[0]))


if __name__ == "__main__":
    unittest.main()
