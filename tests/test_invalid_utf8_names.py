"""Files whose name is not valid UTF-8 (issue #876).

A POSIX file name is bytes; the odd bytes arrive in Python as lone surrogates.
SQLite takes only valid UTF-8 text and a terminal cannot write a surrogate, so
one such file used to end a `plan`, `encode` or watcher run that uses the
database. It is now reported by name and left alone, and every other file is
handled.
"""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from shrinkray import db, service
from shrinkray.__main__ import app
from shrinkray.config import load_config
from shrinkray.engine import scan, watch
from shrinkray.engine.plan import QualityResult
from shrinkray.server import jobs

ODD_NAME = "caf\udce9.mkv"


def _movie_data(name: str) -> dict:
    """The probe data a scan records for one test file."""
    return {
        "name": name,
        "category": "Uncategorized",
        "duration": "00:01:00",
        "duration_raw": 60.0,
        "fps": 25.0,
        "codec": "h264",
        "bitrate": 1.0,
        "aspect_ratio": "1920x1080",
        "dimensions": {"width": 1920, "height": 1080},
        "crop": 0,
        "hdr": False,
        "other_codecs": "",
        "audio_languages": "",
        "hash": None,
    }


class InvalidUtf8Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self.tmp.name).resolve()
        self.root = self.tmp_root / "library"
        self.root.mkdir()
        self.good = self._file("good.mkv")
        self.db_file = self.tmp_root / "test.db"
        self.connection = db.connect(self.db_file)

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def _file(self, name: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 16)
        old = time.time() - 3600
        os.utime(path, (old, old))
        return path

    def _odd(self, name: str = ODD_NAME) -> Path:
        try:
            return self._file(name)
        except (OSError, UnicodeError):
            self.skipTest("the filesystem takes no such name")

    def _file_paths(self) -> list[str]:
        return [row["path"] for row in self.connection.execute("SELECT path FROM files")]

    def _plan_count(self) -> int:
        return int(self.connection.execute("SELECT COUNT(*) FROM plans").fetchone()[0])


class TestTheDatabase(InvalidUtf8Case):
    def test_lookups_miss_for_a_name_sqlite_cannot_hold(self) -> None:
        odd = self._odd()
        self.assertFalse(db.is_storable_path(odd))
        self.assertTrue(db.is_storable_path(self.good))
        self.assertIsNone(db.get_file_by_path(self.connection, odd))
        self.assertIsNone(db.get_crop_row(self.connection, odd, limit=24))
        self.assertIsNone(
            db.get_valid_plan(
                self.connection,
                odd,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_range=(14, 70),
                sample_count=3,
                sample_seconds=4.0,
            )
        )
        self.assertIsNone(db.recorded_skip(self.connection, odd))
        self.assertIsNone(
            db.latest_ancestry(self.connection, str(odd.resolve()), odd.stat().st_size)
        )

    def test_saving_a_crop_summary_is_a_no_op(self) -> None:
        odd = self._odd()
        db.save_crop_summary(self.connection, odd, None, limit=24)  # type: ignore[arg-type]
        self.assertEqual(self._file_paths(), [])

    def test_a_file_row_cannot_be_ensured_for_it(self) -> None:
        odd = self._odd()
        with self.assertRaisesRegex(RuntimeError, "caf\\\\udce9\\.mkv.*not valid UTF-8"):
            service.ensure_file_row(self.connection, odd)
        self.assertEqual(self._file_paths(), [])


class TestTheScan(InvalidUtf8Case):
    def test_a_scan_reports_it_by_name_and_records_the_other_files(self) -> None:
        odd = self._odd()
        seen: list[Path] = []

        def process_movie(movie: Path, *args: object, **kwargs: object) -> tuple[dict, None]:
            seen.append(movie)
            return _movie_data(movie.name), None

        with patch.object(scan, "process_movie", side_effect=process_movie):
            by_category, movies, errors = scan.scan_movies(
                self.root,
                load_config(),
                workers=1,
                connection=self.connection,
            )
        self.assertEqual(seen, [self.good])
        self.assertEqual(len(movies), 2)
        self.assertIn(self.good, movies)
        self.assertIn(odd, movies)
        self.assertEqual(len(errors), 1)
        self.assertIn("caf\\udce9.mkv", errors[0])
        self.assertIn("not valid UTF-8", errors[0])
        self.assertEqual(next(iter(by_category.values()))[0]["name"], "good.mkv")
        self.assertEqual(self._file_paths(), [str(self.good)])


class TestThePlanCommand(InvalidUtf8Case):
    def _plan(self, *argv: str) -> "object":
        seen: list[Path] = []
        errors: list[str] = []

        def recording(message: object, *args: object, **kwargs: object) -> None:
            errors.append(str(message))

        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            seen.append(movie)
            return QualityResult(
                input=movie,
                output=movie,
                success=False,
                skipped_reason="below min size",
                error="skipped: below min size",
                input_size=movie.stat().st_size,
                output_size=movie.stat().st_size,
            )

        previous = os.getcwd()
        os.chdir(self.tmp_root)
        try:
            with (
                patch.object(
                    scan,
                    "process_movie",
                    side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
                ),
                patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
                patch("shrinkray.__main__.log_error", side_effect=recording),
                patch("shrinkray.service.shutil.which", return_value="ffprobe"),
                patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
                patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
                patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
            ):
                result = CliRunner().invoke(app, ["plan", *argv, "--db", str(self.db_file)])
        finally:
            os.chdir(previous)
        self.seen = seen
        self.errors = errors
        return result

    def test_plan_reports_it_and_plans_the_other_files(self) -> None:
        self._odd()
        result = self._plan(str(self.root))
        output = " ".join(result.output.split())
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.seen, [self.good])
        self.assertIn("caf\\udce9.mkv", output)
        self.assertIn("valid UTF-8", output)
        self.assertIn("1 of 2 movie(s) could not be planned", output)
        self.assertEqual(self._file_paths(), [str(self.good)])
        self.assertEqual(self._plan_count(), 1)

    def test_plan_whose_only_file_it_cannot_handle_exits_1(self) -> None:
        self.good.unlink()
        self._odd()
        result = self._plan(str(self.root))
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(self.seen, [])
        self.assertIn("caf\\udce9.mkv", result.output)
        self.assertTrue(
            any("None of the 1 movie(s) could be planned" in line for line in self.errors)
        )


class TestTheEncodeCommand(InvalidUtf8Case):
    def test_encode_reports_it_encodes_the_others_and_exits_1(self) -> None:
        self._odd()
        out = self.tmp_root / "out"
        calls: list[Path] = []
        messages: list[str] = []

        def fake_encode(movie: Path, output: Path, **kwargs: object) -> QualityResult:
            calls.append(Path(movie))
            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"e" * 8)
            return QualityResult(
                input=Path(movie),
                output=target,
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.0,
                input_size=Path(movie).stat().st_size,
                output_size=8,
                encode_seconds=1.0,
            )

        def recording(message: object, *args: object, **kwargs: object) -> None:
            messages.append(str(message))

        previous = os.getcwd()
        os.chdir(self.tmp_root)
        try:
            with (
                patch.object(
                    scan,
                    "process_movie",
                    side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
                ),
                patch(
                    "shrinkray.engine.pipeline.encode_with_quality",
                    side_effect=fake_encode,
                ),
                patch("shrinkray.__main__.log", side_effect=recording),
                patch("shrinkray.__main__.log_error", side_effect=recording),
                patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
                patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
                patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
                patch("shrinkray.service.shutil.which", return_value="ffprobe"),
                patch.object(watch, "STABLE_MIN_AGE", 0.0),
                patch.object(watch, "STABLE_CHECK_INTERVAL", 0.0),
            ):
                result = CliRunner().invoke(
                    app,
                    [
                        "encode",
                        str(self.root),
                        str(out),
                        "--quality",
                        "--db",
                        str(self.db_file),
                    ],
                )
        finally:
            os.chdir(previous)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(calls, [self.good])
        self.assertEqual((out / "good.mkv").read_bytes(), b"e" * 8)
        said = "\n".join(messages)
        self.assertIn("caf\\udce9.mkv", said)
        self.assertIn("not valid UTF-8", said)
        self.assertIn("failed 1", result.output)
        self.assertEqual(self._file_paths(), [str(self.good)])


class TestTheWatcher(InvalidUtf8Case):
    def test_the_watcher_reports_it_and_queues_the_other_files(self) -> None:
        self._odd()
        queued: list[Path] = []
        with (
            patch.object(watch, "WATCH_LOCK_FILE", self.tmp_root / "watch.lock"),
            patch.object(watch, "disk_free_bytes", return_value=1 << 40),
            patch.object(watch, "find_handbrake", return_value="hb"),
            patch.object(watch, "probe_duration_seconds", return_value=600.0),
            patch.object(
                watch,
                "process_movie",
                side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
            ),
            patch.object(watch, "STABLE_CHECK_INTERVAL", 0.0),
            patch.object(watch, "log_error") as log_error,
        ):
            watch.watch(
                [self.root],
                None,
                once=True,
                db_file=self.db_file,
                submit=lambda movie: queued.append(movie) or True,
            )
        self.assertEqual(queued, [self.good])
        said = "".join(call.args[0] for call in log_error.call_args_list)
        self.assertIn("caf\\udce9.mkv", said)
        self.assertIn("not valid UTF-8", said)
        self.assertEqual(self._file_paths(), [str(self.good)])

    def test_the_scans_own_entry_refuses_it(self) -> None:
        odd = self._odd()
        with patch.object(watch, "log_error") as log_error:
            self.assertFalse(watch._scan_into_db(odd, self.root, self.db_file))
        said = "".join(call.args[0] for call in log_error.call_args_list)
        self.assertIn("caf\\udce9.mkv", said)
        self.assertIn("not valid UTF-8", said)

    def test_a_valid_link_name_to_such_a_file_is_skipped_too(self) -> None:
        odd = self._odd()
        link = self.root / "linked.mkv"
        try:
            link.symlink_to(odd)
        except OSError:
            self.skipTest("the filesystem takes no symlink")
        queued: list[Path] = []
        with (
            patch.object(watch, "WATCH_LOCK_FILE", self.tmp_root / "watch.lock"),
            patch.object(watch, "disk_free_bytes", return_value=1 << 40),
            patch.object(watch, "find_handbrake", return_value="hb"),
            patch.object(watch, "probe_duration_seconds", return_value=600.0),
            patch.object(
                watch,
                "process_movie",
                side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
            ),
            patch.object(watch, "STABLE_CHECK_INTERVAL", 0.0),
            patch.object(watch, "log_error"),
        ):
            watch.watch(
                [self.root],
                None,
                once=True,
                db_file=self.db_file,
                submit=lambda movie: queued.append(movie) or True,
            )
        self.assertEqual(queued, [self.good])
        self.assertEqual(self._file_paths(), [str(self.good)])


class TestTheResidentJobs(InvalidUtf8Case):
    def _job(self, kind: jobs.JobKind, payload: dict) -> jobs.Job:
        return jobs.Job(kind=kind, payload=payload)

    def test_a_scan_job_reports_it_and_records_the_other_files(self) -> None:
        odd = self._odd()
        with patch.object(
            scan,
            "process_movie",
            side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
        ):
            result = jobs.execute_scan(
                self._job(jobs.JobKind.SCAN, {"path": str(self.root)}),
                self.connection,
                threading.Event(),
            )
        self.assertEqual(result["movies"], 2)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("caf\\udce9.mkv", result["errors"][0])
        self.assertIn("not valid UTF-8", result["errors"][0])
        self.assertEqual(self._file_paths(), [str(self.good)])
        self.assertTrue(odd.exists())

    def test_a_plan_job_reports_it_and_plans_the_other_files(self) -> None:
        odd = self._odd()
        seen: list[Path] = []

        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            seen.append(movie)
            return QualityResult(
                input=movie,
                output=movie,
                success=False,
                skipped_reason="below min size",
                error="skipped: below min size",
                input_size=movie.stat().st_size,
                output_size=movie.stat().st_size,
            )

        with (
            patch.object(
                scan,
                "process_movie",
                side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
            ),
            patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
        ):
            result = jobs.execute_plan(
                self._job(jobs.JobKind.PLAN, {"paths": [str(self.root)]}),
                self.connection,
                threading.Event(),
            )
        self.assertEqual(seen, [self.good])
        self.assertEqual(len(result["plans"]), 2)
        by_path = {entry["path"]: entry for entry in result["plans"]}
        odd_entry = by_path[str(odd)]
        self.assertEqual(odd_entry["state"], "error")
        self.assertIn("caf\\udce9.mkv", odd_entry["error"])
        self.assertIn("not valid UTF-8", odd_entry["error"])
        self.assertEqual(by_path[str(self.good)]["state"], "skip")
        self.assertEqual(self._file_paths(), [str(self.good)])

    def test_an_encode_job_reports_it_and_encodes_the_other_files(self) -> None:
        odd = self._odd()
        out = self.tmp_root / "out"
        calls: list[Path] = []

        def fake_encode(movie: Path, output: Path, **kwargs: object) -> QualityResult:
            calls.append(Path(movie))
            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"e" * 8)
            return QualityResult(
                input=Path(movie),
                output=target,
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.0,
                input_size=Path(movie).stat().st_size,
                output_size=8,
                encode_seconds=1.0,
            )

        with (
            patch.object(
                scan,
                "process_movie",
                side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
            ),
            patch(
                "shrinkray.engine.pipeline.encode_with_quality",
                side_effect=fake_encode,
            ),
        ):
            result = jobs.execute_encode(
                self._job(
                    jobs.JobKind.ENCODE,
                    {
                        "paths": [str(self.root)],
                        "quality": True,
                        "output_dir": str(out),
                        "roots": [str(self.root)],
                    },
                ),
                self.connection,
                threading.Event(),
            )
        self.assertEqual(calls, [self.good])
        self.assertEqual((out / "good.mkv").read_bytes(), b"e" * 8)
        by_path = {entry["path"]: entry for entry in result["outcomes"]}
        odd_entry = by_path[str(odd)]
        self.assertEqual(odd_entry["state"], "failed")
        self.assertIn("caf\\udce9.mkv", odd_entry["error"])
        self.assertIn("not valid UTF-8", odd_entry["error"])
        self.assertEqual(by_path[str(self.good)]["state"], "encoded")
        self.assertEqual(self._file_paths(), [str(self.good)])


if __name__ == "__main__":
    unittest.main()
