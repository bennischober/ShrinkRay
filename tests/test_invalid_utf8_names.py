"""Files whose name is not valid UTF-8 (issue #876).

A POSIX file name is bytes; the odd bytes arrive in Python as lone surrogates.
SQLite takes only valid UTF-8 text and a terminal cannot write a surrogate, so
one such file used to end a `plan`, `encode` or watcher run that uses the
database. It is now reported by name and left alone, and every other file is
handled.
"""

import contextlib
import io
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.console import Console
from typer.testing import CliRunner

from shrinkray import db, service
from shrinkray.__main__ import _swap_into_place, app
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


def _fake_encode(calls: list[Path] | None = None):
    """A stand-in encode that writes a smaller output file."""

    def fake_encode(movie: Path, output: Path, **kwargs: object) -> QualityResult:
        if calls is not None:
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

    return fake_encode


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

    def _odd_file(self, name: str) -> Path:
        try:
            return self._file(name)
        except (OSError, UnicodeError):
            self.skipTest("the filesystem takes no such name")

    def _odd(self, name: str = ODD_NAME) -> Path:
        return self._odd_file(name)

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

    def test_escaped_text_escapes_controls_and_surrogates_and_keeps_utf8(self) -> None:
        self.assertEqual(db.escaped_text("café.mkv"), "café.mkv")
        self.assertEqual(db.escaped_text("caf\udce9.mkv"), "caf\\udce9.mkv")
        self.assertEqual(
            db.escaped_text("a\udce9\n\x1b[31m\u2028"),
            "a\\udce9\\x0a\\x1b[31m\\u2028",
        )

    def test_the_message_names_the_path_and_the_remedy(self) -> None:
        odd = self._odd()
        message = db.unstorable_message(odd)
        self.assertIn("caf\\udce9.mkv", message)
        self.assertIn("not valid UTF-8", message)
        self.assertIn("rename the file or folder to a valid UTF-8 name", message)

    def test_the_message_names_an_odd_folder_of_a_validly_named_file(self) -> None:
        inner = self._odd_file("dir\udce9/inside.mkv")
        self.assertFalse(db.is_storable_path(inner))
        message = db.unstorable_message(inner)
        self.assertIn("dir\\udce9", message)
        self.assertIn("inside.mkv", message)

    def test_record_failure_for_it_logs_one_clean_sentence(self) -> None:
        odd = self._odd()
        with patch("shrinkray.db.log_error") as logged:
            db.record_failure(self.connection, odd, db.unstorable_message(odd))
        self.assertEqual(logged.call_count, 1)
        said = logged.call_args.args[0]
        self.assertEqual(said.count("caf\\udce9.mkv"), 1)
        self.assertIn("not kept", said)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM failures").fetchone()[0], 0)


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

    def test_a_stateless_scan_probes_it_like_any_other_file(self) -> None:
        odd = self._odd()
        seen: list[Path] = []

        def process_movie(movie: Path, *args: object, **kwargs: object) -> tuple[dict, None]:
            seen.append(movie)
            return _movie_data(movie.name), None

        with patch.object(scan, "process_movie", side_effect=process_movie):
            _, movies, errors = scan.scan_movies(self.root, load_config(), workers=1)
        self.assertEqual(sorted(seen), sorted([self.good, odd]))
        self.assertEqual(sorted(movies), sorted([self.good, odd]))
        self.assertEqual(errors, [])


class TestThePlanCommand(InvalidUtf8Case):
    def _plan(
        self,
        *argv: str,
        use_db: bool = True,
        failing: frozenset[str] = frozenset(),
        unreachable: bool = False,
        console: object | None = None,
    ) -> "object":
        seen: list[Path] = []
        errors: list[str] = []

        def recording(message: object, *args: object, **kwargs: object) -> None:
            errors.append(str(message))

        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            if movie.name in failing:
                raise RuntimeError(f"ffprobe failed for '{movie}'")
            seen.append(movie)
            fields: dict[str, object] = {}
            if unreachable:
                fields = {
                    "target_vmaf": 96.0,
                    "chosen_crf": 14,
                    "achieved_vmaf": 95.5,
                    "skipped_reason": "target unreachable",
                    "error": "skipped: target VMAF 96.0 unreachable.",
                    "best_probe_crf": 22,
                    "best_probe_vmaf": 95.87,
                }
            else:
                fields = {
                    "skipped_reason": "below min size",
                    "error": "skipped: below min size",
                }
            return QualityResult(
                input=movie,
                output=movie,
                success=False,
                input_size=movie.stat().st_size,
                output_size=movie.stat().st_size,
                **fields,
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
                (
                    patch("shrinkray.__main__.console", console)
                    if console is not None
                    else contextlib.nullcontext()
                ),
            ):
                args = ["plan", *argv] + (["--db", str(self.db_file)] if use_db else [])
                result = CliRunner().invoke(app, args)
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
        self.assertIn("rename", output)
        self.assertIn("run again", output)
        self.assertIn("1 of 2 movie(s) could not be planned", output)
        self.assertEqual(self._file_paths(), [str(self.good)])
        self.assertEqual(self._plan_count(), 1)

    def test_plan_names_the_odd_folder_of_a_validly_named_file(self) -> None:
        self._odd_file("dir\udce9/inside.mkv")
        result = self._plan(str(self.root))
        output = " ".join(result.output.split())
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.seen, [self.good])
        self.assertIn("dir\\udce9", output)
        self.assertIn("inside.mkv", output)
        self.assertIn("rename", output)
        self.assertIn("run again", output)

    def test_plan_no_table_names_the_file_and_the_remedy(self) -> None:
        self._odd()
        result = self._plan(str(self.root), "--no-table")
        output = " ".join(result.output.split())
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.seen, [self.good])
        self.assertIn("error ", result.output)
        self.assertIn("caf\\udce9.mkv", output)
        self.assertIn("rename the file or folder to a valid UTF-8 name", output)
        self.assertIn("see the errors above", output)
        self.assertNotIn("see the error rows above", output)
        self.assertNotIn("┃", result.output)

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

    def test_plan_no_table_whose_only_file_it_cannot_handle_names_it(self) -> None:
        self.good.unlink()
        self._odd()
        result = self._plan(str(self.root), "--no-table")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(self.seen, [])
        self.assertIn("caf\\udce9.mkv", result.output)
        self.assertIn("rename the file or folder to a valid UTF-8 name", result.output)
        self.assertTrue(
            any("None of the 1 movie(s) could be planned" in line for line in self.errors)
        )

    def test_plan_without_a_database_plans_the_odd_file(self) -> None:
        odd = self._odd()
        result = self._plan(str(self.root), use_db=False)
        output = " ".join(result.output.split())
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(sorted(self.seen), sorted([self.good, odd]))
        self.assertIn("caf\\udce9.mkv", output)
        self.assertNotIn("not valid UTF-8", output)
        self.assertIn("Plan: 2 of 2 movies", output)

    def test_plan_without_a_database_escapes_a_failing_odds_reason(self) -> None:
        self._odd()
        for extra in ((), ("--no-table",)):
            with self.subTest(extra=extra):
                buffer = io.BytesIO()
                stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
                try:
                    result = self._plan(
                        str(self.root),
                        *extra,
                        use_db=False,
                        failing=frozenset({ODD_NAME}),
                        console=Console(file=stream, force_terminal=False, width=200),
                    )
                    stream.flush()
                    output = buffer.getvalue().decode("utf-8")
                finally:
                    stream.close()
                self.assertEqual(result.exit_code, 0, output)
                self.assertIn("caf\\udce9.mkv", output)
                self.assertIn("ffprobe failed for", output)
                self.assertNotIn("\udce9", output)

    def test_a_control_character_name_and_reason_are_escaped_in_both_modes(self) -> None:
        control_name = "bad\n\x1b[31m.mkv"
        self._file(control_name)
        for extra in ((), ("--no-table",)):
            with self.subTest(extra=extra):
                buffer = io.BytesIO()
                stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
                try:
                    result = self._plan(
                        str(self.root),
                        *extra,
                        failing=frozenset({control_name}),
                        console=Console(file=stream, force_terminal=False, width=200),
                    )
                    stream.flush()
                    output = buffer.getvalue().decode("utf-8")
                finally:
                    stream.close()
                self.assertEqual(result.exit_code, 0, output)
                self.assertIn("bad\\x0a\\x1b[31m.mkv", output)
                self.assertIn("ffprobe failed for", output)
                self.assertNotIn("\x1b", output)

    def test_a_target_unreachable_note_escapes_a_control_character_name(self) -> None:
        control_name = "bad\n\x1b[31m.mkv"
        self._file(control_name)
        for extra in ((), ("--no-table",)):
            with self.subTest(extra=extra):
                buffer = io.BytesIO()
                stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
                try:
                    result = self._plan(
                        str(self.root),
                        *extra,
                        unreachable=True,
                        console=Console(file=stream, force_terminal=False, width=300),
                    )
                    stream.flush()
                    output = buffer.getvalue().decode("utf-8")
                finally:
                    stream.close()
                self.assertEqual(result.exit_code, 0, output)
                self.assertIn(
                    "bad\\x0a\\x1b[31m.mkv: Skipped: target VMAF 96.0 unreachable.", output
                )
                self.assertNotIn("\x1b", output)

    def test_a_target_unreachable_note_escapes_a_surrogate_name_without_a_database(self) -> None:
        self._odd()
        for extra in ((), ("--no-table",)):
            with self.subTest(extra=extra):
                buffer = io.BytesIO()
                stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
                try:
                    result = self._plan(
                        str(self.root),
                        *extra,
                        use_db=False,
                        unreachable=True,
                        console=Console(file=stream, force_terminal=False, width=300),
                    )
                    stream.flush()
                    output = buffer.getvalue().decode("utf-8")
                finally:
                    stream.close()
                self.assertEqual(result.exit_code, 0, output)
                self.assertIn("caf\\udce9.mkv: Skipped: target VMAF 96.0 unreachable.", output)
                self.assertNotIn("\udce9", output)


class TestTheEncodeCommand(InvalidUtf8Case):
    def test_encode_reports_it_encodes_the_others_and_exits_1(self) -> None:
        self._odd()
        out = self.tmp_root / "out"
        calls: list[Path] = []
        messages: list[str] = []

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
                    side_effect=_fake_encode(calls),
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
        self.assertIn("rename the file or folder to a valid UTF-8 name", said)
        self.assertIn("failed 1", result.output)
        self.assertEqual(self._file_paths(), [str(self.good)])

    def test_a_target_unreachable_skip_note_escapes_a_control_character_name(self) -> None:
        control_name = "bad\n\x1b[31m.mkv"
        self._file(control_name)
        out = self.tmp_root / "out"

        def unreachable(movie: Path, output: Path, **kwargs: object) -> QualityResult:
            return QualityResult(
                input=Path(movie),
                output=Path(output),
                success=False,
                target_vmaf=96.0,
                chosen_crf=14,
                achieved_vmaf=95.5,
                skipped_reason="target unreachable",
                error="skipped: target VMAF 96.0 unreachable.",
                input_size=Path(movie).stat().st_size,
                output_size=Path(movie).stat().st_size,
                best_probe_crf=22,
                best_probe_vmaf=95.87,
            )

        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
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
                    side_effect=unreachable,
                ),
                patch("shrinkray.__main__.log", side_effect=lambda *a, **k: None),
                patch("shrinkray.__main__.log_error", side_effect=lambda *a, **k: None),
                patch(
                    "shrinkray.__main__.console",
                    Console(file=stream, force_terminal=False, width=300),
                ),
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
            stream.flush()
            output = buffer.getvalue().decode("utf-8")
        finally:
            stream.close()
            os.chdir(previous)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("bad\\x0a\\x1b[31m.mkv: Skipped: target VMAF 96.0 unreachable.", output)
        self.assertNotIn("\x1b", output)

    def test_a_target_unreachable_note_escapes_a_surrogate_name_without_a_database(
        self,
    ) -> None:
        self._odd()
        out = self.tmp_root / "out"

        def unreachable(movie: Path, output: Path, **kwargs: object) -> QualityResult:
            return QualityResult(
                input=Path(movie),
                output=Path(output),
                success=False,
                target_vmaf=96.0,
                chosen_crf=14,
                achieved_vmaf=95.5,
                skipped_reason="target unreachable",
                error="skipped: target VMAF 96.0 unreachable.",
                input_size=Path(movie).stat().st_size,
                output_size=Path(movie).stat().st_size,
                best_probe_crf=22,
                best_probe_vmaf=95.87,
            )

        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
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
                    side_effect=unreachable,
                ),
                patch("shrinkray.__main__.log", side_effect=lambda *a, **k: None),
                patch("shrinkray.__main__.log_error", side_effect=lambda *a, **k: None),
                patch(
                    "shrinkray.__main__.console",
                    Console(file=stream, force_terminal=False, width=300),
                ),
                patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
                patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
                patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
                patch("shrinkray.service.shutil.which", return_value="ffprobe"),
                patch.object(watch, "STABLE_MIN_AGE", 0.0),
                patch.object(watch, "STABLE_CHECK_INTERVAL", 0.0),
            ):
                result = CliRunner().invoke(
                    app,
                    ["encode", str(self.root), str(out), "--quality"],
                )
            stream.flush()
            output = buffer.getvalue().decode("utf-8")
        finally:
            stream.close()
            os.chdir(previous)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("caf\\udce9.mkv: Skipped: target VMAF 96.0 unreachable.", output)
        self.assertNotIn("\udce9", output)

    def test_encode_without_a_database_encodes_the_odd_file(self) -> None:
        odd = self._odd()
        out = self.tmp_root / "out"
        calls: list[Path] = []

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
                    side_effect=_fake_encode(calls),
                ),
                patch("shrinkray.__main__.log", side_effect=lambda *a, **k: None),
                patch("shrinkray.__main__.log_error", side_effect=lambda *a, **k: None),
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
                    ],
                )
        finally:
            os.chdir(previous)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(sorted(calls), sorted([self.good, odd]))
        self.assertEqual((out / "good.mkv").read_bytes(), b"e" * 8)
        self.assertEqual((out / ODD_NAME).read_bytes(), b"e" * 8)

    def test_the_replaced_sentence_escapes_an_odd_name(self) -> None:
        odd = self._odd()
        outcome = service.SwapOutcome(
            replaced=True,
            retained_path=odd.with_name(odd.name + ".shrinkray-original"),
            size_before=100,
            size_after=50,
        )
        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
        try:
            with (
                patch("shrinkray.service.swap_encode_into_place", return_value=outcome),
                patch(
                    "shrinkray.__main__.console",
                    Console(file=stream, force_terminal=False, width=200),
                ),
            ):
                for connection in (None, self.connection):
                    _swap_into_place(connection, odd, self.tmp_root / "out.mkv")
            stream.flush()
            output = buffer.getvalue().decode("utf-8")
        finally:
            stream.close()
        self.assertIn("caf\\udce9.mkv", output)
        self.assertNotIn("\udce9", output)

    def test_encode_dry_run_reports_it_and_exits_1(self) -> None:
        self._odd()
        messages: list[str] = []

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
                patch("shrinkray.__main__.log_error", side_effect=recording),
                patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
                patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
                patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
                patch("shrinkray.service.shutil.which", return_value="ffprobe"),
            ):
                result = CliRunner().invoke(
                    app,
                    [
                        "encode",
                        str(self.root),
                        "--dry-run",
                        "--db",
                        str(self.db_file),
                    ],
                )
        finally:
            os.chdir(previous)
        self.assertEqual(result.exit_code, 1, result.output)
        said = "\n".join(messages)
        self.assertIn("caf\\udce9.mkv", said)
        self.assertIn("not valid UTF-8", said)
        self.assertIn("rename the file or folder to a valid UTF-8 name", said)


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
        self.assertIn("rename the file or folder to a valid UTF-8 name", said)
        self.assertEqual(self._file_paths(), [str(self.good)])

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
            patch("shrinkray.server.jobs.log_error") as job_log,
            patch("shrinkray.db.log_error") as db_log,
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
        self.assertIn("rename the file or folder to a valid UTF-8 name", odd_entry["error"])
        self.assertEqual(by_path[str(self.good)]["state"], "skip")
        said = "".join(call.args[0] for call in job_log.call_args_list)
        self.assertEqual(said.count("caf\\udce9.mkv"), 1)
        self.assertIn("rename the file or folder to a valid UTF-8 name", said)
        self.assertEqual(db_log.call_args_list, [])
        self.assertTrue(odd.exists())
        self.assertEqual(self._file_paths(), [str(self.good)])

    def test_an_encode_job_reports_it_and_encodes_the_other_files(self) -> None:
        odd = self._odd()
        out = self.tmp_root / "out"
        calls: list[Path] = []

        with (
            patch.object(
                scan,
                "process_movie",
                side_effect=lambda movie, *a, **k: (_movie_data(movie.name), None),
            ),
            patch(
                "shrinkray.engine.pipeline.encode_with_quality",
                side_effect=_fake_encode(calls),
            ),
            patch("shrinkray.server.jobs.log_error") as job_log,
            patch("shrinkray.db.log_error") as db_log,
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
        self.assertIn("rename the file or folder to a valid UTF-8 name", odd_entry["error"])
        self.assertEqual(by_path[str(self.good)]["state"], "encoded")
        said = "".join(call.args[0] for call in job_log.call_args_list)
        self.assertEqual(said.count("caf\\udce9.mkv"), 1)
        self.assertIn("rename the file or folder to a valid UTF-8 name", said)
        self.assertEqual(db_log.call_args_list, [])
        self.assertTrue(odd.exists())
        self.assertEqual(self._file_paths(), [str(self.good)])


if __name__ == "__main__":
    unittest.main()
