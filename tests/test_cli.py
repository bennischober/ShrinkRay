"""CLI command tests. Split from tests/test_shrinkray.py (2026-10-23)."""

import contextlib
import errno
import functools
import itertools
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from unittest.mock import patch

import typer
from typer.testing import CliRunner

from shrinkray import config as config_helper
from shrinkray import db
from shrinkray.__main__ import app
from shrinkray.engine import scan


class TestMain(unittest.TestCase):
    def test_the_module_entry_point_prints_help_and_exits_zero(self):
        """python -m shrinkray works: the guard calls app() (issue #262).

        The console script calls app itself, but the module form imported
        the commands and stopped - exit 0 with no output, the worst failure
        mode (a caller believes it encoded). sys.executable, no binaries
        needed: --help renders without a toolchain.
        """
        import subprocess
        import sys

        repo = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, "-m", "shrinkray", "--help"],
            capture_output=True,
            text=True,
            cwd=repo,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for command in ("encode", "plan", "serve", "retained", "doctor"):
            self.assertIn(command, proc.stdout)

    def test_encode_help_summary_documents_the_exit_codes(self) -> None:
        """`encode --help` states the exit codes the run now returns
        (issue #792): 0 when every file was encoded or skipped, 1 when at
        least one file failed."""
        result = CliRunner().invoke(app, ["encode", "--help"])
        self.assertEqual(result.exit_code, 0, result.output)
        # CI renders the help with ANSI escapes and reflows the docstring, so a
        # whitespace-only normalization misses a phrase split by escape bytes.
        text = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
        text = " ".join(text.split())
        self.assertIn("Exit code 0", text)
        self.assertIn("at least one file failed", text)

    def test_get_category(self):
        from shrinkray.__main__ import get_category

        root = Path("D:/Movies")
        # normal: root/Category/MovieFolder/file.mkv
        self.assertEqual(
            get_category(Path("D:/Movies/Action/Movie 2020/movie.mkv"), root), "Action"
        )
        # movie directly in the root
        self.assertEqual(get_category(Path("D:/Movies/movie.mkv"), root), "Uncategorized")
        # deeper nesting => still the first folder level
        self.assertEqual(get_category(Path("D:/Movies/Action/Sub/movie.mkv"), root), "Action")

    def test_get_name(self):
        from shrinkray.__main__ import get_name

        self.assertEqual(get_name(Path("D:/Movies/Action/Movie.mkv")), "Movie")
        # multi-file folder => folder name
        self.assertEqual(get_name(Path("D:/Movies/Action/movie_t0.mkv")), "Action")

    def test_find_movies_exclude(self):

        from shrinkray.__main__ import find_movies

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.mkv").write_bytes(b"x")
            (root / "out").mkdir()
            (root / "out" / "b.mkv").write_bytes(b"x")

            movies = find_movies(root, [".mkv"], exclude=root / "out")
            names = [m.name for m in movies]
            self.assertIn("a.mkv", names)
            self.assertNotIn("b.mkv", names)
            # without exclusion both are found
            movies = find_movies(root, [".mkv"])
            self.assertEqual(len(movies), 2)

    def test_scan_movies_parallel_deterministic(self):

        from shrinkray.__main__ import scan_movies

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # create test files (no valid media => all error, but order is checked;
            # aged, or the witness holds them back before the probe can error -
            # issue #738's scan change)
            (root / "Cat1").mkdir()
            (root / "Cat1" / "a1.mkv").write_bytes(b"x")
            (root / "Cat1" / "a2.mkv").write_bytes(b"x")
            (root / "Cat2").mkdir()
            (root / "Cat2" / "b1.mkv").write_bytes(b"x")
            for movie in ("Cat1/a1.mkv", "Cat1/a2.mkv", "Cat2/b1.mkv"):
                os.utime(root / movie, (0, 0))

            config = config_helper.Conf()

            for workers in (1, 2, 8):
                _, _movies, errors = scan_movies(root, config, workers=workers)
                # all files error => error messages in deterministic file order
                self.assertEqual(len(errors), 3)
                self.assertIn("a1.mkv", errors[0])
                self.assertIn("a2.mkv", errors[1])
                self.assertIn("b1.mkv", errors[2])


class TestTargetVmafFlag(unittest.TestCase):
    """Issue #596: --target-vmaf takes at most one decimal, rejected at parse
    time with the rule named."""

    def test_encode_rejects_two_decimals(self) -> None:
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        runner = CliRunner()
        result = runner.invoke(app, ["encode", "/nonexistent/x.mkv", "--target-vmaf", "95.55"])
        self.assertEqual(result.exit_code, 2, result.output)
        # the rich box wraps the message: assert on wrap-safe fragments
        self.assertIn("has more than one", result.output)
        self.assertIn("decimal place", result.output)
        self.assertIn("95.55", result.output)

    def test_plan_rejects_two_decimals(self) -> None:
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        runner = CliRunner()
        result = runner.invoke(app, ["plan", "/nonexistent/x.mkv", "--target-vmaf", "95.55"])
        self.assertEqual(result.exit_code, 2, result.output)
        self.assertIn("has more than one", result.output)
        self.assertIn("decimal place", result.output)
        self.assertIn("95.55", result.output)

    def test_float_representation_never_rejects_valid_values(self) -> None:
        """95.1/99.9 parse to non-exact binaries: the validator's round-compare
        must accept them."""
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        runner = CliRunner()
        for value in ("95.1", "99.9", "95.5", "96"):
            result = runner.invoke(app, ["plan", "/nonexistent/x.mkv", "--target-vmaf", value])
            self.assertNotEqual(result.exit_code, 2, result.output)
            self.assertNotIn("more than one decimal place", result.output)


class TestTargetVmafBoundsCli(unittest.TestCase):
    """Issue #785: the CLI refuses below 80, warns for 80-92.9 on stderr, and
    plan/encode warn on every run whose configured target is in the band."""

    def setUp(self) -> None:
        config_helper.reset_config()

    def tearDown(self) -> None:
        config_helper.reset_config()

    def test_plan_and_encode_refuse_a_target_below_80(self) -> None:
        runner = CliRunner()
        for command in ("encode", "plan"):
            with self.subTest(command=command):
                result = runner.invoke(app, [command, "/nonexistent/x.mkv", "--target-vmaf", "40"])
                self.assertEqual(result.exit_code, 2, result.output)
                self.assertIn("below the minimum 80", result.output)
                self.assertIn("refused", result.output)
                self.assertIn("40", result.output)

    def test_a_target_in_the_warning_band_warns_on_stderr(self) -> None:
        runner = CliRunner()
        for command in ("encode", "plan"):
            with self.subTest(command=command):
                result = runner.invoke(app, [command, "/nonexistent/x.mkv", "--target-vmaf", "85"])
                self.assertNotEqual(result.exit_code, 2, result.output)
                self.assertIn("below 93", result.stderr)
                self.assertIn("lower targets trade visual quality", result.stderr)

    def test_plan_and_encode_warn_once_per_run_for_a_config_in_the_band(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 85}}', encoding="utf-8")
            runner = CliRunner()
            for command in ("encode", "plan"):
                for attempt in range(2):
                    with self.subTest(command=command, attempt=attempt):
                        with mock.patch("shrinkray.config.log_warning") as config_warn:
                            result = runner.invoke(
                                app,
                                [command, str(root / "missing.mkv"), "--config", str(cfg)],
                            )
                        local_config_was_quiet = config_warn.call_count == 0
                        self.assertTrue(
                            local_config_was_quiet,
                            "CLI printed the loader warning too: "
                            + repr(config_warn.call_args_list),
                        )
                        self.assertEqual(
                            result.stderr.count("target_vmaf 85 is below 93"),
                            1,
                            result.stderr,
                        )

    def test_a_flag_overrides_the_configured_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 85}}', encoding="utf-8")
            runner = CliRunner()
            for command in ("encode", "plan"):
                with self.subTest(command=command, flag="96"):
                    config_helper.reset_config()
                    with mock.patch("shrinkray.config.log_warning") as config_warn:
                        result = runner.invoke(
                            app,
                            [
                                command,
                                str(root / "missing.mkv"),
                                "--config",
                                str(cfg),
                                "--target-vmaf",
                                "96",
                            ],
                        )
                    self.assertTrue(
                        config_warn.call_count == 0,
                        "a flag override still warned about the configured target",
                    )
                    text = result.output + result.stderr
                    self.assertNotIn("below 93", text)
                with self.subTest(command=command, flag="90"):
                    config_helper.reset_config()
                    with mock.patch("shrinkray.config.log_warning") as config_warn:
                        result = runner.invoke(
                            app,
                            [
                                command,
                                str(root / "missing.mkv"),
                                "--config",
                                str(cfg),
                                "--target-vmaf",
                                "90",
                            ],
                        )
                    self.assertTrue(config_warn.call_count == 0)
                    self.assertIn("target_vmaf 90 is below 93", result.stderr)
                    self.assertNotIn("target_vmaf 85 is below 93", result.stderr)
                    self.assertEqual(result.stderr.count("below 93"), 1, result.stderr)

    def test_the_flag_help_is_built_from_the_shared_bounds(self) -> None:
        from shrinkray.config import MAX_TARGET_VMAF, MIN_TARGET_VMAF, WARN_BELOW_TARGET_VMAF

        wanted = (
            f"({MIN_TARGET_VMAF:g}-{MAX_TARGET_VMAF:g}, at most one decimal; "
            f"below {WARN_BELOW_TARGET_VMAF:g} warns)."
        )
        runner = CliRunner()
        for command in ("encode", "plan"):
            with self.subTest(command=command):
                result = runner.invoke(app, [command, "--help"], env={"COLUMNS": "240"})
                self.assertEqual(result.exit_code, 0, result.output)
                text = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).split())
                self.assertIn(wanted, text)

    def test_a_config_below_80_exits_with_one_rule_line_not_a_traceback(self) -> None:
        from loguru import logger

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 40}}', encoding="utf-8")
            runner = CliRunner()
            for command in ("encode", "plan"):
                with self.subTest(command=command):
                    config_helper.reset_config()
                    captured: list[str] = []
                    sink_id = logger.add(
                        lambda message, sink=captured: sink.append(str(message)), level="ERROR"
                    )
                    try:
                        result = runner.invoke(
                            app,
                            [command, str(root / "missing.mkv"), "--config", str(cfg)],
                        )
                    finally:
                        logger.remove(sink_id)
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
                    self.assertEqual(len(captured), 1, captured)
                    line = captured[0].rstrip("\n")
                    self.assertEqual(line.count("\n"), 0, "the error must be one line")
                    self.assertIn(str(cfg), line)
                    self.assertIn("below the minimum 80", line)
                    self.assertIn("shrinkray setup", line)
                    self.assertNotIn("pydantic", line.lower())
                    self.assertNotIn("Traceback", result.output)


class TestInvalidConfigJsonCli(unittest.TestCase):
    """Issue #1031: invalid JSON is one line naming the config file and the
    fix, not a JSONDecodeError traceback, in plan/encode and serve boot."""

    def setUp(self) -> None:
        config_helper.reset_config()

    def tearDown(self) -> None:
        config_helper.reset_config()

    def test_plan_and_encode_refuse_invalid_json_with_one_line_not_a_traceback(self) -> None:
        from loguru import logger

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96,}}', encoding="utf-8")
            runner = CliRunner()
            for command in ("encode", "plan"):
                with self.subTest(command=command):
                    config_helper.reset_config()
                    captured: list[str] = []
                    sink_id = logger.add(
                        lambda message, sink=captured: sink.append(str(message)), level="ERROR"
                    )
                    try:
                        result = runner.invoke(
                            app, [command, str(Path(tmp) / "missing.mkv"), "--config", str(cfg)]
                        )
                    finally:
                        logger.remove(sink_id)
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
                    self.assertEqual(len(captured), 1, captured)
                    line = captured[0].rstrip("\n")
                    self.assertEqual(line.count("\n"), 0, "the error must be one line")
                    self.assertIn(str(cfg), line)
                    self.assertIn("JSON syntax", line)
                    self.assertIn("Fix the JSON syntax in the file", line)
                    self.assertNotIn("Traceback", result.output)

    def test_serve_refuses_invalid_json_with_one_line_and_no_database(self) -> None:
        from loguru import logger

        captured: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {}, clear=False),
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            for name in (
                "SHRINKRAY_TOKEN",
                "SHRINKRAY_TOKEN_FILE",
                "SHRINKRAY_CONFIG",
                "SHRINKRAY_CONFIG_SEED",
            ):
                os.environ.pop(name, None)
            config_helper.reset_config()
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96,}}', encoding="utf-8")
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                result = CliRunner().invoke(
                    app,
                    [
                        "serve",
                        "--db",
                        str(Path(tmp) / "x.db"),
                        "--root",
                        tmp,
                        "--config",
                        str(cfg),
                    ],
                )
            finally:
                logger.remove(sink_id)
                config_helper.reset_config()
            self.assertFalse((Path(tmp) / "x.db").exists(), "the refused start opened the database")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the refusal is one line")
        self.assertIn(str(cfg), line)
        self.assertIn("JSON syntax", line)
        self.assertIn("Fix the JSON syntax in the file", line)
        self.assertNotIn("Traceback", result.output)

    def test_plan_refuses_a_json_number_past_the_digit_limit_with_one_line(self) -> None:
        from loguru import logger

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"a": ' + "9" * 5000 + "}", encoding="utf-8")
            captured: list[str] = []
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                result = CliRunner().invoke(
                    app, ["plan", str(Path(tmp) / "missing.mkv"), "--config", str(cfg)]
                )
            finally:
                logger.remove(sink_id)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the error must be one line")
        self.assertIn(str(cfg), line)
        self.assertIn("could not be parsed", line)
        self.assertIn("a number in it is too long to parse", line)
        self.assertNotIn("sys.set_int_max_str_digits", line)
        self.assertNotIn("Exceeds the limit", line)
        self.assertNotIn("Traceback", result.output)

    def test_plan_and_encode_refuse_a_directory_config_with_one_line(self) -> None:
        """Issue #1053: a directory passed as --config is refused on fresh load
        instead of treated as a missing file and run on the code defaults."""
        from loguru import logger

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config-dir"
            cfg.mkdir()
            runner = CliRunner()
            for command in ("encode", "plan"):
                with self.subTest(command=command):
                    config_helper.reset_config()
                    captured: list[str] = []
                    sink_id = logger.add(
                        lambda message, sink=captured: sink.append(str(message)), level="ERROR"
                    )
                    try:
                        result = runner.invoke(
                            app, [command, str(Path(tmp) / "missing.mkv"), "--config", str(cfg)]
                        )
                    finally:
                        logger.remove(sink_id)
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
                    self.assertEqual(len(captured), 1, captured)
                    line = captured[0].rstrip("\n")
                    self.assertEqual(line.count("\n"), 0, "the error must be one line")
                    self.assertIn(str(cfg), line)
                    self.assertIn("directory", line)
                    self.assertIn("Point the config path at the config.json file itself.", line)
                    self.assertNotIn("not found", line)
                    self.assertNotIn("default values", line)
                    self.assertNotIn("Traceback", result.output)

    def test_serve_refuses_a_directory_config_with_one_line_and_no_database(self) -> None:
        """Issue #1053: serve boot refuses a directory --config with one line
        before opening the database."""
        from loguru import logger

        captured: list[str] = []
        served: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {}, clear=False),
            patch("shrinkray.service.all_problems", return_value=[]),
            patch(
                "shrinkray.server.app._serve_forever",
                side_effect=lambda *args, **kwargs: served.append("called"),
            ),
        ):
            for name in (
                "SHRINKRAY_TOKEN",
                "SHRINKRAY_TOKEN_FILE",
                "SHRINKRAY_CONFIG",
                "SHRINKRAY_CONFIG_SEED",
            ):
                os.environ.pop(name, None)
            config_helper.reset_config()
            cfg = Path(tmp) / "config-dir"
            cfg.mkdir()
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                result = CliRunner().invoke(
                    app,
                    [
                        "serve",
                        "--db",
                        str(Path(tmp) / "x.db"),
                        "--root",
                        tmp,
                        "--config",
                        str(cfg),
                    ],
                )
            finally:
                logger.remove(sink_id)
                config_helper.reset_config()
            self.assertFalse((Path(tmp) / "x.db").exists(), "the refused start opened the database")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
        self.assertEqual(served, [], "the refused start reached the server loop")
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the refusal is one line")
        self.assertIn(str(cfg), line)
        self.assertIn("directory", line)
        self.assertIn("Point the config path at the config.json file itself.", line)
        self.assertNotIn("not found", line)
        self.assertNotIn("default values", line)
        self.assertNotIn("Traceback", result.output)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_plan_and_encode_refuse_a_config_in_an_unreadable_folder_with_one_line(self) -> None:
        from loguru import logger

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            cfg = data / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96}}', encoding="utf-8")
            data.chmod(0)
            try:
                for command in ("encode", "plan"):
                    with self.subTest(command=command):
                        config_helper.reset_config()
                        captured: list[str] = []
                        sink_id = logger.add(
                            lambda message, sink=captured: sink.append(str(message)), level="ERROR"
                        )
                        try:
                            result = CliRunner().invoke(
                                app,
                                [command, str(Path(tmp) / "missing.mkv"), "--config", str(cfg)],
                            )
                        finally:
                            logger.remove(sink_id)
                        self.assertEqual(result.exit_code, 1, result.output)
                        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
                        self.assertEqual(len(captured), 1, captured)
                        line = captured[0].rstrip("\n")
                        self.assertEqual(line.count("\n"), 0, "the error must be one line")
                        self.assertIn(str(cfg), line)
                        self.assertIn("could not be read", line)
                        self.assertIn("permissions", line)
                        self.assertNotIn("Traceback", result.output)
            finally:
                data.chmod(0o755)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_plan_and_encode_refuse_an_unreadable_config_option_with_one_line(self) -> None:
        from loguru import logger

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96}}', encoding="utf-8")
            cfg.chmod(0o000)
            try:
                for command in ("encode", "plan"):
                    with self.subTest(command=command):
                        config_helper.reset_config()
                        captured: list[str] = []
                        sink_id = logger.add(
                            lambda message, sink=captured: sink.append(str(message)), level="ERROR"
                        )
                        try:
                            result = CliRunner().invoke(
                                app,
                                [command, str(Path(tmp) / "missing.mkv"), "--config", str(cfg)],
                            )
                        finally:
                            logger.remove(sink_id)
                        self.assertEqual(result.exit_code, 1, result.output)
                        self.assertNotIn("Invalid value for '--config'", result.output)
                        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
                        self.assertEqual(len(captured), 1, captured)
                        line = captured[0].rstrip("\n")
                        self.assertEqual(line.count("\n"), 0, "the error must be one line")
                        self.assertIn(str(cfg), line)
                        self.assertIn("could not be read", line)
                        self.assertIn("permissions", line)
                        self.assertNotIn("Traceback", result.output)
            finally:
                cfg.chmod(0o644)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_serve_refuses_an_unreadable_config_option_with_one_line_and_no_database(
        self,
    ) -> None:
        from loguru import logger

        captured: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {}, clear=False),
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            for name in (
                "SHRINKRAY_TOKEN",
                "SHRINKRAY_TOKEN_FILE",
                "SHRINKRAY_CONFIG",
                "SHRINKRAY_CONFIG_SEED",
            ):
                os.environ.pop(name, None)
            config_helper.reset_config()
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96}}', encoding="utf-8")
            cfg.chmod(0o000)
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                result = CliRunner().invoke(
                    app,
                    [
                        "serve",
                        "--db",
                        str(Path(tmp) / "x.db"),
                        "--root",
                        tmp,
                        "--config",
                        str(cfg),
                    ],
                )
            finally:
                logger.remove(sink_id)
                cfg.chmod(0o644)
                config_helper.reset_config()
            self.assertFalse((Path(tmp) / "x.db").exists(), "the refused start opened the database")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertNotIn("Invalid value for '--config'", result.output)
        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the refusal is one line")
        self.assertIn(str(cfg), line)
        self.assertIn("could not be read", line)
        self.assertIn("permissions", line)
        self.assertNotIn("Traceback", result.output)


class TestDoctorCli(unittest.TestCase):
    """The doctor command's CLI surface (service logic tested in TestDb)."""

    def setUp(self):

        self.tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self.tmp.name) / "test.db"
        self.connection = db.connect(self.db_file)

    def tearDown(self):
        self.connection.close()
        self.tmp.cleanup()

    def test_doctor_healthy_exit_zero(self):
        """A healthy library prints the all-clear and exits 0."""

        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=movie, mtime=100.0, size=1, name="movie", category="C"),
            )
            runner = CliRunner()
            with patch("shrinkray.service.all_problems", return_value=[]):
                result = runner.invoke(app, ["doctor", "--db", str(self.db_file)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("healthy", result.output)

    def test_doctor_reports_a_restored_original_and_exits_one(self) -> None:
        """Issue #790: a restored original whose catalog row still describes
        the encode reaches the CLI: exit 1, the finding in the table."""
        from typer.testing import CliRunner

        from shrinkray import replace
        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 1000)
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=movie, mtime=1.0, size=400, name="movie", category="M"),
            )
            db.add_retained(
                self.connection,
                movie,
                replace.retained_path_for(movie),
                encode_id=None,
                size_before=1000,
                size_after=400,
            )
            with patch("shrinkray.service.all_problems", return_value=[]):
                result = CliRunner().invoke(app, ["doctor", "--db", str(self.db_file)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("original restored", result.output)

    def test_doctor_prints_a_bracketed_folder_and_its_command_verbatim(self):
        """Issue #774 round 14: doctor's cells are plain text. A lowercase
        bracket segment in a folder name ("[director cut]") was parsed as
        a Rich style tag and dropped, so the printed recover command named
        another folder. Round 15: the table folds a long command across
        lines, so the command is also printed after the table, unbroken."""
        import io

        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray import replace, service
        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / ("A Rather Long Folder Name " * 3 + "[director cut]")
            folder.mkdir()
            movie = folder / "film.mkv"  # never created: the swap stopped
            replace.retained_path_for(movie).write_bytes(b"ORIGINAL")
            replace.staging_path_for(movie).write_bytes(b"NEW")
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=movie, mtime=100.0, size=1, name="film", category="C"),
            )
            out = io.StringIO()
            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                # 80 columns (round 15): the table folds its cells, so the
                # command must also stand unbroken on a line of its own
                patch("shrinkray.__main__.console", Console(file=out, width=80)),
            ):
                result = CliRunner().invoke(app, ["doctor", "--db", str(self.db_file)])
            self.assertEqual(result.exit_code, 1, result.output)
            lines = out.getvalue().splitlines()
            self.assertIn(service.retained_recover_command(folder), lines)
            # the folded table cell still carries the bracket segment
            self.assertIn("[director cut", "".join(lines))

    @unittest.skipIf(sys.platform == "win32", "a colon is not legal in a Windows file name")
    def test_doctor_prints_an_emoji_code_in_a_command_verbatim(self):
        """Issue #774 round 17: Rich replaced `:one:` and `:cd:` in the
        repeated command with emoji, so the command named another folder."""
        import io

        from rich.console import Console
        from typer.testing import CliRunner

        from shrinkray import replace, service
        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / "Disc:one:Extras :cd:"
            folder.mkdir()
            movie = folder / "film.mkv"  # never created: the swap stopped
            replace.retained_path_for(movie).write_bytes(b"ORIGINAL")
            replace.staging_path_for(movie).write_bytes(b"NEW")
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=movie, mtime=100.0, size=1, name="film", category="C"),
            )
            out = io.StringIO()
            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch("shrinkray.__main__.console", Console(file=out, width=80)),
            ):
                result = CliRunner().invoke(app, ["doctor", "--db", str(self.db_file)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn(service.retained_recover_command(folder), out.getvalue().splitlines())

    def test_the_no_database_line_prints_a_bracketed_db_path_verbatim(self) -> None:
        """Issue #838: the styled no-database line escapes the db path - a
        bracketed folder name is data, the [green] tag is style."""
        import io

        from rich.console import Console

        missing = Path(self.tmp.name) / "[x265]" / "fresh.db"
        out = io.StringIO()
        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.service.stale_scratch_findings", return_value=[]),
            patch(
                "shrinkray.__main__.console",
                Console(file=out, width=200, color_system=None),
            ),
        ):
            result = CliRunner().invoke(app, ["doctor", "--db", str(missing)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(f"no database found at '{missing}'", out.getvalue())

    def test_a_toolchain_problem_prints_a_bracketed_path_verbatim(self) -> None:
        """Issue #838: a toolchain problem is interpolated into a styled
        [red] line - the path it names is data, not markup."""
        import io

        from rich.console import Console

        missing = Path(self.tmp.name) / "fresh.db"
        out = io.StringIO()
        with (
            patch(
                "shrinkray.service.all_problems",
                return_value=["ffprobe missing at /opt/[x265]/bin/ffprobe"],
            ),
            patch("shrinkray.service.stale_scratch_findings", return_value=[]),
            patch(
                "shrinkray.__main__.console",
                Console(file=out, width=200, color_system=None),
            ),
        ):
            result = CliRunner().invoke(app, ["doctor", "--db", str(missing)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("ffprobe missing at /opt/[x265]/bin/ffprobe", out.getvalue())

    def test_the_scratch_findings_table_prints_bracketed_cells_verbatim(self) -> None:
        """Issue #838: the doctor's scratch-debris table carries paths and
        details that are data - the cells are plain Text, never markup."""
        import io

        from rich.console import Console

        from shrinkray.service import DoctorFinding

        missing = Path(self.tmp.name) / "fresh.db"
        movie_path = str(Path(self.tmp.name) / "[x265]" / "probe-1")
        finding = DoctorFinding(
            movie=movie_path,
            issue="debris",
            detail="leftover [x265] workdir",
        )
        out = io.StringIO()
        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.service.stale_scratch_findings", return_value=[finding]),
            patch(
                "shrinkray.__main__.console",
                Console(file=out, width=200, color_system=None),
            ),
        ):
            result = CliRunner().invoke(app, ["doctor", "--db", str(missing)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn(movie_path, out.getvalue())
        self.assertIn("leftover [x265] workdir", out.getvalue())

    def test_doctor_without_a_database_checks_the_toolchain_only(self):
        """Issue #241: a fresh install has no database, and 'run doctor' is
        the last install step - the toolchain check must run WITHOUT a
        database, print that the library check was skipped, and exit 0 when
        the toolchain is healthy."""
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "fresh.db"
            runner = CliRunner()
            with patch("shrinkray.service.all_problems", return_value=[]):
                result = runner.invoke(app, ["doctor", "--db", str(missing)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("Toolchain is healthy", result.output)
            self.assertIn("skipped", result.output)
            self.assertFalse(missing.exists(), "doctor created a database to report on it")

    def test_doctor_without_a_database_still_fails_on_a_broken_toolchain(self):
        """The install check must catch the broken-toolchain case: no db +
        missing libvmaf => non-zero exit and the vmaf message named."""
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "fresh.db"
            runner = CliRunner()
            with patch(
                "shrinkray.service.all_problems",
                return_value=["ffmpeg has no libvmaf filter: the CRF search cannot measure."],
            ):
                result = runner.invoke(app, ["doctor", "--db", str(missing)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("libvmaf", result.output)
            self.assertIn("toolchain", result.output.lower())

    def test_a_broken_toolchain_does_not_swallow_the_scratch_report(self):
        """The no-db path reports BOTH facts (round-15's finding): a fresh
        install with a broken toolchain AND overnight debris gets the
        toolchain message AND the findings table in one run - the db path
        renders findings regardless of problems too."""

        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing_db = root / "fresh.db"
            scratch = root / "scratch"
            scratch.mkdir()
            from shrinkray.engine.identity import probe_scratch_prefix

            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            workdir = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            workdir.mkdir()
            (workdir / "sample_0.mkv").write_bytes(b"m" * 16)
            import time as time_mod

            from shrinkray import service as service_mod

            aged = time_mod.time() - 2 * service_mod.SCRATCH_STALE_SECONDS
            os.utime(workdir, (aged, aged))
            os.utime(workdir / "sample_0.mkv", (aged, aged))
            runner = CliRunner()
            with (
                patch(
                    "shrinkray.service.all_problems",
                    return_value=["ffmpeg has no libvmaf filter: the CRF search cannot measure."],
                ),
                patch.dict(os.environ, {"TMPDIR": str(scratch)}),
            ):
                result = runner.invoke(app, ["doctor", "--db", str(missing_db)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("libvmaf", result.output, "the toolchain fact is named")
            self.assertIn("stale probe scratch", result.output, "the debris fact is named")

    def test_doctor_reports_stale_scratch_without_a_database(self):
        """The scratch check runs even with NO database (round-14 finding 1):
        crash debris is a no-database fact - the stateless one-shot
        container's probe workdirs die the same death, and this is the
        deployment the docs name. A stale workdir + no db = the findings
        table, exit 1; a clean scratch + no db = the old all-clear."""

        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing_db = root / "fresh.db"
            scratch = root / "scratch"
            scratch.mkdir()
            from shrinkray.engine.identity import probe_scratch_prefix

            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            workdir = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            workdir.mkdir()
            (workdir / "sample_0.mkv").write_bytes(b"m" * 16)
            import time as time_mod

            from shrinkray import service as service_mod

            aged = time_mod.time() - 2 * service_mod.SCRATCH_STALE_SECONDS
            os.utime(workdir, (aged, aged))
            os.utime(workdir / "sample_0.mkv", (aged, aged))
            runner = CliRunner()
            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch.dict(os.environ, {"TMPDIR": str(scratch)}),
            ):
                result = runner.invoke(app, ["doctor", "--db", str(missing_db)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("stale probe scratch", result.output)
            self.assertFalse(missing_db.exists(), "doctor created a database to report on it")

    def test_doctor_reports_stale_scratch_in_the_table(self):
        """Issue #440: crash debris on the configured scratch shows in the
        findings table (path, issue, size/age detail) and exits 1 - and
        nothing is deleted."""

        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x")
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=movie, mtime=100.0, size=1, name="movie", category="C"),
            )
            scratch = root / "scratch"
            scratch.mkdir()
            from shrinkray.engine.identity import probe_scratch_prefix

            workdir = scratch / (probe_scratch_prefix(movie) + "x7y8z9a1")
            workdir.mkdir()
            (workdir / "sample_0.mkv").write_bytes(b"m" * 64)
            # stale past the floor: a fresh workdir is a LIVE probe's workdir,
            # which doctor must never report
            import time as time_mod

            from shrinkray import service as service_mod

            old = time_mod.time() - 2 * service_mod.SCRATCH_STALE_SECONDS
            os.utime(workdir, (old, old))
            for child in workdir.iterdir():
                os.utime(child, (old, old))
            runner = CliRunner()
            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch.dict(os.environ, {"TMPDIR": str(scratch)}),
            ):
                result = runner.invoke(app, ["doctor", "--db", str(self.db_file)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("stale probe scratch", result.output)
            # the table folds the long path; assert the parts that survive
            # the fold (the grammar is the operator's attribution)
            self.assertIn("shrinkray-probe", result.output)
            self.assertIn("movie", result.output)
            # report-only: the debris still exists after the report
            self.assertTrue(workdir.is_dir())
            self.assertTrue((workdir / "sample_0.mkv").exists())

    def test_doctor_finding_exits_one(self):
        """A dead path produces the findings table and exit 1 (scripts/
        cron can detect unhealth)."""

        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db.upsert_file(
                self.connection,
                db.MovieRecord(
                    path=root / "gone.mkv", mtime=100.0, size=1, name="gone", category="C"
                ),
            )
            runner = CliRunner()
            with patch("shrinkray.service.all_problems", return_value=[]):
                result = runner.invoke(app, ["doctor", "--db", str(self.db_file)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertIn("dead path", result.output)
            self.assertIn("gone.mkv", result.output)


class TestReadmeInvocations(unittest.TestCase):
    """Every `shrinkray ...` invocation documented in the README must use only
    commands and options the real CLI defines (regression: the encode example
    showed --encoder, an option that does not exist - issue #32)."""

    README = Path(__file__).resolve().parent.parent / "README.md"

    def _invocations(self) -> list[list[str]]:
        """Extracts the argv lists of all shrinkray invocations in the README."""
        import shlex

        text = self.README.read_text(encoding="utf-8")
        # join backslash line continuations so a wrapped command is one line
        text = text.replace("\\\n", " ")
        invocations = []
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()  # strip inline comments
            if "shrinkray" not in line:
                continue
            tokens = shlex.split(line)
            if "shrinkray" not in tokens:
                continue
            argv = tokens[tokens.index("shrinkray") + 1 :]
            if argv:
                invocations.append(argv)
        return invocations

    def test_readme_options_exist(self):
        import typer

        from shrinkray.__main__ import app

        commands = typer.main.get_command(app).commands
        self.assertTrue(commands, "the CLI app exposes no commands?")
        invocations = self._invocations()
        self.assertGreaterEqual(len(invocations), 10, "the README stopped documenting invocations?")
        for argv in invocations:
            command_name = argv[0]
            self.assertIn(
                command_name,
                commands,
                f"README documents a command the CLI does not define: {command_name}",
            )
            known = {
                opt for param in commands[command_name].params for opt in getattr(param, "opts", [])
            }
            for token in argv[1:]:
                if not token.startswith("--"):
                    continue
                flag = token.split("=", 1)[0]
                self.assertIn(
                    flag,
                    known,
                    f"README documents an option the CLI does not define: "
                    f"{flag} (on '{command_name}')",
                )

    def test_every_serve_invocation_names_a_root(self):
        """`serve` re-encodes eligible files under every `--root` in place and
        refuses to start without one (issue #771), so every documented serve
        example must name a root."""
        serve_invocations = [argv for argv in self._invocations() if argv[0] == "serve"]
        self.assertTrue(serve_invocations, "the README stopped documenting serve?")
        for argv in serve_invocations:
            flags = {token.split("=", 1)[0] for token in argv if token.startswith("--")}
            self.assertIn(
                "--root",
                flags,
                f"README documents serve without --root: {' '.join(argv)}",
            )


class TestServeRefusalIsOneLine(unittest.TestCase):
    """A run_app refusal is the CLI's one-line error, not a traceback (issue #771),
    and only a refusal is: any other failure keeps its traceback (hard invariant 5)."""

    def test_serve_without_a_root_logs_one_line_and_exits(self) -> None:
        """The real run_app, reached through the serve command: only the
        toolchain probe is mocked (a loopback bind needs no token), so the root
        refusal's class and the CLI's handler are both under test."""
        from loguru import logger

        captured: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {}, clear=False),
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            for name in (
                "SHRINKRAY_TOKEN",
                "SHRINKRAY_TOKEN_FILE",
                "SHRINKRAY_CONFIG",
                "SHRINKRAY_CONFIG_SEED",
            ):
                os.environ.pop(name, None)
            sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
            try:
                result = CliRunner().invoke(app, ["serve", "--db", str(Path(tmp) / "x.db")])
            finally:
                logger.remove(sink_id)
            self.assertEqual(list(Path(tmp).iterdir()), [], "the refusal created a file")
        self.assertEqual(result.exit_code, 1, result.output)
        # a typer.Exit, not the refusal escaping into typer's traceback renderer
        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
        self.assertEqual(len(captured), 1, captured)
        self.assertEqual(captured[0].count("\n"), 1, "the refusal is one line")
        self.assertIn("refusing to start without a root", captured[0])
        self.assertIn("--root", captured[0])
        self.assertNotIn("Traceback", result.output)

    def test_serve_refuses_a_config_below_80_with_one_line_and_no_database(self) -> None:
        """Issue #785: the 40 an older setup saved stops a fresh start as a
        deliberate refusal naming the file and the remedy, not a traceback."""
        from loguru import logger

        captured: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {}, clear=False),
            patch("shrinkray.service.all_problems", return_value=[]),
        ):
            for name in (
                "SHRINKRAY_TOKEN",
                "SHRINKRAY_TOKEN_FILE",
                "SHRINKRAY_CONFIG",
                "SHRINKRAY_CONFIG_SEED",
            ):
                os.environ.pop(name, None)
            config_helper.reset_config()
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 40}}', encoding="utf-8")
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                result = CliRunner().invoke(
                    app,
                    [
                        "serve",
                        "--db",
                        str(Path(tmp) / "x.db"),
                        "--root",
                        tmp,
                        "--config",
                        str(cfg),
                    ],
                )
            finally:
                logger.remove(sink_id)
                config_helper.reset_config()
            self.assertFalse((Path(tmp) / "x.db").exists(), "the refused start opened the database")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the refusal is one line")
        self.assertIn(str(cfg), line)
        self.assertIn("below the minimum 80", line)
        self.assertIn("shrinkray setup", line)
        self.assertNotIn("Traceback", result.output)

    def test_a_plain_value_error_from_run_app_is_not_swallowed(self) -> None:
        """A ValueError that is not a StartupRefusal (the server, the teardown)
        must reach the operator with its traceback, not be rendered as a
        one-line refusal."""
        boom = ValueError("a real failure inside the resident app")
        with (
            patch("shrinkray.server.app.run_app", side_effect=boom),
            patch("shrinkray.__main__.log_error") as log_error,
        ):
            result = CliRunner().invoke(app, ["serve", "--root", "/media"])
        self.assertIs(result.exception, boom)
        log_error.assert_not_called()


class TestPresetConfigFallback(unittest.TestCase):
    """The CLI's preset flags fall back to the config keys (issue #328):
    the TUI saves handbrake.encoder_preset/probe_encoder_preset, the
    resident app honours them - the CLI ignored both and encoded Mode A
    files at a different speed than Mode B with the SAME saved config.
    An explicit flag still wins.

    The config is a process-global singleton, so every test here must start
    and end with a clean cache: without this, a config loaded by one test
    leaks into the next file that reads it (issue #328's review).
    """

    def setUp(self) -> None:
        config_helper.reset_config()

    def tearDown(self) -> None:
        config_helper.reset_config()

    def _config_file(self, root: Path) -> Path:
        cfg = root / "config.json"
        cfg.write_text(
            json.dumps({"handbrake": {"encoder_preset": "7", "probe_encoder_preset": "8"}})
        )
        return cfg

    @contextmanager
    def _toolchain_ok(self):
        # the stability constants are patched to 0 (issue #437): these tests
        # run the real CLI on fresh fixtures, and their subject is the preset
        # fallback, not stability - the real seam runs instantly, no test sleeps
        from shrinkray.engine import watch as watch_mod

        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch.object(watch_mod, "STABLE_MIN_AGE", 0.0),
            patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
        ):
            yield

    def test_encode_without_flags_uses_the_config_presets(self):
        from typer.testing import CliRunner

        from shrinkray.__main__ import app
        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the witness (#587)
            cfg = self._config_file(root)
            captured: dict = {}

            def fake_quality(movie_in, output_file, **kwargs):
                captured["encoder_preset"] = kwargs.get("encoder_preset")
                captured["probe_encoder_preset"] = kwargs.get("probe_encoder_preset")
                return QualityResult(
                    input=movie_in,
                    output=output_file,
                    success=False,
                    skipped_reason="resolution too low",
                    target_vmaf=96.0,
                )

            with (
                self._toolchain_ok(),
                patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_quality),
                patch("shrinkray.__main__.record_quality_results") as record,
            ):
                record.return_value = SimpleNamespace(
                    encoded=False, skipped=True, error=None, encode_id=None
                )
                result = CliRunner().invoke(
                    app,
                    ["encode", str(movie), str(root / "out"), "--config", str(cfg)],
                )
            self.assertEqual(result.exit_code, 0, result.output)
            # the CONFIG values reached the engine (not the shipped defaults, both 5)
            self.assertEqual(captured["encoder_preset"], "7")
            self.assertEqual(captured["probe_encoder_preset"], "8")

    def test_plan_without_flags_uses_the_config_presets(self):
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the witness (#587)
            cfg = self._config_file(root)
            captured: dict = {}

            def fake_plan(movie, **kwargs):
                captured["encoder_preset"] = kwargs.get("encoder_preset")
                captured["probe_encoder_preset"] = kwargs.get("probe_encoder_preset")
                from shrinkray.engine.plan import QualityResult

                return QualityResult(
                    input=movie,
                    output=movie.with_suffix(".av1.mkv"),
                    success=True,
                    chosen_crf=22,
                    achieved_vmaf=95.0,
                    input_size=100,
                    output_size=50,
                )

            with (
                self._toolchain_ok(),
                patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
            ):
                result = CliRunner().invoke(app, ["plan", str(movie), "--config", str(cfg)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(captured["encoder_preset"], "7")
            self.assertEqual(captured["probe_encoder_preset"], "8")

    def test_an_explicit_flag_still_wins(self):
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            movie = root / "movie.mkv"
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the witness (#587)
            cfg = self._config_file(root)
            captured: dict = {}

            def fake_plan(movie, **kwargs):
                captured["encoder_preset"] = kwargs.get("encoder_preset")
                from shrinkray.engine.plan import QualityResult

                return QualityResult(
                    input=movie,
                    output=movie.with_suffix(".av1.mkv"),
                    success=True,
                    chosen_crf=22,
                    achieved_vmaf=95.0,
                    input_size=100,
                    output_size=50,
                )

            with (
                self._toolchain_ok(),
                patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
            ):
                result = CliRunner().invoke(
                    app,
                    ["plan", str(movie), "--config", str(cfg), "--encoder-preset", "2"],
                )
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(captured["encoder_preset"], "2")


class TestTerminalCloseCancelsEncode(unittest.TestCase):
    """Closing the terminal cancels the encode (issue #326): SIGHUP used to
    kill the CLI while its detached HandBrake child kept encoding for hours
    and the staging TemporaryDirectory never ran its cleanup. The CLI now
    installs a SIGHUP/SIGINT/SIGTERM handler that sets the engine's cancel
    event; the engine terminates the child tree and unwinds through the
    normal cleanup."""

    def _stubs(self, root: Path) -> Path:
        """Stub toolchain: the preflight probes (ffprobe JSON, --version,
        --encoder-preset-list) answer instantly; the encode's children write
        their output file immediately and then run long (sleep 60) so the
        cancel poll has a real child to terminate when SIGHUP arrives.
        """
        stubs = root / "stubs"
        stubs.mkdir()
        (stubs / "ffprobe").write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            '  *show_entries=format=duration*) echo \'{"format":{"duration":"300.0"}}\';;\n'
            '  *-show_streams*) echo \'{"streams":[{"index":0,"codec_name":"h264","codec_type":"video","width":1920,"height":1080,"duration":"300.0","bit_rate":"1"},{"index":1,"codec_name":"aac","codec_type":"audio","duration":"300.0","bit_rate":"0"}]}\';;\n'
            '  *) echo \'{"format":{"duration":"300.0"},"streams":[]}\';;\n'
            "esac\n"
        )
        (stubs / "ffmpeg").write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            "  *filter=libvmaf*) echo '  libvmaf AVOptions:';;\n"
            "  *) :;;\n"
            "esac\n"
            "# any invocation with an output path writes it (sample extraction)\n"
            'prev=""\n'
            'for a in "$@"; do\n'
            '  case "$a" in\n'
            "    *.mkv|*.ts|*.mp4|*.bin)\n"
            '      if [ "$prev" != "-i" ]; then printf \'fake media bytes fake media bytes\' > "$a"; fi\n'
            "      ;;\n"
            "  esac\n"
            '  prev="$a"\n'
            "done\n"
            "exit 0\n"
        )
        (stubs / "HandBrakeCLI").write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            "  *--version*) echo 'HandBrakeCLI 1.11.2'; exit 0;;\n"
            "  *--encoder-preset-list*) echo 'auto 1 2 3 4 5 6 7 8 9 10'; exit 0;;\n"
            "esac\n"
            "# the encode's child: write the output immediately, then run long\n"
            'prev=""\n'
            'for a in "$@"; do\n'
            '  if [ "$prev" = "-o" ] || [ "$prev" = "--output" ]; then\n'
            "    printf 'fake mkv bytes fake mkv bytes' > \"$a\"\n"
            "  fi\n"
            '  prev="$a"\n'
            "done\n"
            "echo 'Encoding: task 1 of 1, 1.00 %'\nsleep 60\n"
        )
        for stub in stubs.iterdir():
            stub.chmod(0o755)
        return stubs

    @unittest.skipIf(sys.platform == "win32", "POSIX signals only")
    def test_sighup_cancels_the_encode_and_cleans_staging(self):
        import signal
        import subprocess
        import sys
        import time as time_mod

        repo = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lib = root / "lib"
            lib.mkdir()
            movie = lib / "movie.mkv"
            movie.write_bytes(b"x" * 64)
            # the file reads as COMPLETE (issue #437): the CLI now waits for
            # the stability witness before encoding, and a just-written file
            # is younger than STABLE_MIN_AGE - age it past the floor so this
            # test's subject (signal cancellation) is what is under test
            old = time_mod.time() - 120
            os.utime(movie, (old, old))
            stubs = self._stubs(root)

            env = dict(os.environ)
            env["PATH"] = f"{stubs}:{env.get('PATH', '')}"
            # the stability witness is a SUBPROCESS here (issue #537): the
            # suite's in-process constant patches cannot reach the child, and
            # the spawn deadline below must not measure the witness's pacing
            # (the fixture is aged past STABLE_MIN_AGE, so since #479 the
            # witness accepts it without a sleep; the test's subject is the
            # signal, not stability). The test-only env override (watch.py's
            # comment) zeroes both constants in the child, so the test does
            # not depend on the witness's defaults; no retry wrapper, the
            # wait stays bounded.
            env["SHRINKRAY_STABLE_CHECK_INTERVAL"] = "0"
            env["SHRINKRAY_STABLE_MIN_AGE"] = "0"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "shrinkray",
                    "encode",
                    str(movie),
                    "--db",
                    str(root / "test.db"),
                ],
                cwd=repo,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                # the CLI under test starts with SIGHUP at its default, as in
                # a terminal, even when this test run inherited it ignored
                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
                text=True,
            )
            try:
                # wait until the HandBrake stub is actually running (the
                # encode started), bounded
                deadline = time_mod.monotonic() + 60
                hb_pid = None
                while time_mod.monotonic() < deadline and hb_pid is None:
                    # an encode child (--quality), not a preflight probe: a
                    # signal during the preflight would meet no handler yet
                    out = subprocess.run(
                        ["pgrep", "-f", f"{stubs / 'HandBrakeCLI'} .*--quality"],
                        capture_output=True,
                        text=True,
                    )
                    pids = [int(p) for p in out.stdout.split()]
                    hb_pid = pids[0] if pids else None
                    if hb_pid is None:
                        time_mod.sleep(0.2)
                self.assertIsNotNone(hb_pid, "the HandBrake stub never started")
                # the terminal closes: interactive bash forwards SIGHUP to
                # its job, then the kernel sends SIGHUP again to the old
                # foreground group - two signals in quick succession
                proc.send_signal(signal.SIGHUP)
                time_mod.sleep(0.01)
                proc.send_signal(signal.SIGHUP)
                # the CLI must EXIT (not hang), well inside the stub's 60s
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    self.fail("the CLI did not exit after SIGHUP")
                # cancelled (exit 1), not killed by SIGHUP's default action
                self.assertEqual(proc.returncode, 1, "the CLI did not exit as a cancel")
                self.assertEqual(movie.read_bytes(), b"x" * 64, "the source was changed")
                # the HandBrake child is gone (not orphaned, still encoding)
                deadline = time_mod.monotonic() + 15
                while time_mod.monotonic() < deadline:
                    out = subprocess.run(
                        ["pgrep", "-f", str(stubs / "HandBrakeCLI")], capture_output=True, text=True
                    )
                    if not out.stdout.strip():
                        break
                    time_mod.sleep(0.2)
                self.assertFalse(out.stdout.strip(), "the HandBrake child survived SIGHUP")
                # the staging dir was cleaned (no .shrinkray-* left in lib)
                debris = [p.name for p in lib.iterdir() if p.name.startswith(".shrinkray-")]
                self.assertEqual(debris, [], f"staging debris: {debris}")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    # reap: an unreaped kill leaves returncode None and the
                    # Popen's __del__ warns "still running" - the resource
                    # guard (issue #510/#548) turns that into an error at
                    # the NEXT test's setup (measured in the 32-spinner
                    # round on the 545 branch, 2026-11-04)
                    proc.wait()
                # a failed run must not leave the stub encoding in its own
                # session: find it by its unique path and end it by pid
                leftover = subprocess.run(
                    ["pgrep", "-f", str(stubs / "HandBrakeCLI")], capture_output=True, text=True
                )
                for pid in leftover.stdout.split():
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(int(pid), signal.SIGKILL)
                if proc.stdout:
                    proc.stdout.close()


class TestCancelOnTerminalClose(unittest.TestCase):
    """The signal scope behind issue #326: a signal cancels, a repeated one
    changes nothing, and the previous handlers come back on every exit path."""

    def setUp(self) -> None:
        import signal

        # start from the default dispositions: a test run that inherits an
        # ignored signal (nohup, a shell's `cmd &`) must not change the result
        sigs = [signal.SIGINT, signal.SIGTERM] + (
            [] if sys.platform == "win32" else [signal.SIGHUP]
        )
        saved = {s: signal.getsignal(s) for s in sigs}
        signal.signal(signal.SIGINT, signal.default_int_handler)
        for s in sigs[1:]:
            signal.signal(s, signal.SIG_DFL)
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in saved.items()])
        self.before = signal.getsignal(signal.SIGINT)

    def test_a_signal_sets_the_event_and_a_repeated_one_is_absorbed(self) -> None:
        import signal

        from shrinkray.__main__ import _cancel_on_terminal_close

        with _cancel_on_terminal_close() as cancel:
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            handler(signal.SIGINT, None)
            self.assertTrue(cancel.is_set())
            # raising here would unwind past the engine's terminate_tree
            handler(signal.SIGINT, None)
            self.assertTrue(cancel.is_set())
        self.assertIs(signal.getsignal(signal.SIGINT), self.before)

    def test_the_previous_handlers_return_when_the_body_raises(self) -> None:
        import signal

        from shrinkray.__main__ import _cancel_on_terminal_close

        with self.assertRaises(typer.Exit), _cancel_on_terminal_close():
            raise typer.Exit(1)
        self.assertIs(signal.getsignal(signal.SIGINT), self.before)

    def test_a_cancelled_plan_exits_nonzero_without_a_traceback(self) -> None:
        from typer.testing import CliRunner

        from shrinkray.tools.process import Cancelled

        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp).resolve() / "movie.mkv"
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the witness (#587)
            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch(
                    "shrinkray.engine.plan.plan_quality", side_effect=Cancelled("cancelled by user")
                ),
                patch(
                    "shrinkray.__main__.scan_movies",
                    return_value=(None, [movie], None),
                ),
                patch("shrinkray.__main__.log_error") as log_error,
            ):
                result = CliRunner().invoke(app, ["plan", str(movie)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertNotIsInstance(result.exception, Cancelled)
        log_error.assert_called_once_with("cancelled by user")

    def test_a_signal_after_the_final_encode_keeps_the_source(self) -> None:
        """A cancel that lands after the engine's last check (the encode has
        finished) must not be lost: no swap, no record, exit 1."""
        import signal

        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp).resolve() / "movies"
            lib.mkdir()
            movie = lib / "one.mkv"
            movie.write_bytes(b"x" * 100)

            def fake_encode(movie_in, output, **kwargs):
                Path(output).write_bytes(b"y" * 50)
                os.kill(os.getpid(), signal.SIGINT)  # ctrl+c, after the last check
                return QualityResult(
                    input=Path(movie_in),
                    output=Path(output),
                    success=True,
                    chosen_crf=20,
                    achieved_vmaf=96.0,
                    input_size=100,
                    output_size=50,
                )

            from shrinkray.engine import watch as watch_mod

            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
                patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_encode),
                patch("shrinkray.__main__.log_error") as log_error,
                # the stability constants (issue #437): the subject is the
                # signal-after-the-last-check, not stability - no test sleeps
                patch.object(watch_mod, "STABLE_MIN_AGE", 0.0),
                patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
            ):
                result = CliRunner().invoke(app, ["encode", str(lib)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertEqual(movie.read_bytes(), b"x" * 100, "the source was swapped")
            self.assertEqual([p.name for p in lib.iterdir()], ["one.mkv"])
        log_error.assert_called_once_with("cancelled by user")

    def test_a_signal_between_plans_stops_before_the_next_movie(self) -> None:
        """A signal that lands while no child runs must not wait for the next
        movie's crop pass: the plan stops before planning it, exit 1."""
        import signal

        from shrinkray.engine.plan import QualityResult

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp).resolve() / "movies"
            lib.mkdir()
            movies = [lib / "a.mkv", lib / "b.mkv"]
            for m in movies:
                m.write_bytes(b"x" * 16)
                os.utime(m, (0, 0))  # old enough for the witness (#587)

            def fake_plan(movie_in, **kwargs):
                os.kill(os.getpid(), signal.SIGINT)  # ctrl+c, no child running
                return QualityResult(
                    input=movie_in,
                    output=movie_in,
                    success=False,
                    skipped_reason="resolution too low",
                    target_vmaf=96.0,
                )

            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan) as plan,
                patch("shrinkray.__main__.scan_movies", return_value=(None, movies, None)),
                patch("shrinkray.__main__.log_error"),
            ):
                result = CliRunner().invoke(app, ["plan", str(lib)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(plan.call_count, 1, "the second movie was planned after the cancel")

    @unittest.skipIf(sys.platform == "win32", "SIGHUP is POSIX-only")
    def test_after_a_cancel_a_late_hangup_cannot_kill_the_exit(self) -> None:
        """Closing a terminal under bash sends SIGHUP twice: the second may
        land after the scope, while the cancelled command exits. It must not
        take SIGHUP's default action then; an uncancelled scope restores it."""
        import signal

        from shrinkray.__main__ import _cancel_on_terminal_close

        with _cancel_on_terminal_close():
            pass
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_DFL)
        with _cancel_on_terminal_close():
            handler = signal.getsignal(signal.SIGHUP)
            assert callable(handler)
            handler(signal.SIGHUP, None)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_an_ignored_signal_stays_ignored(self) -> None:
        """`nohup` ignores SIGHUP so a long encode survives logout: the scope
        must not turn that hangup into a cancel."""
        import signal

        from shrinkray.__main__ import _cancel_on_terminal_close

        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            with _cancel_on_terminal_close():
                self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGINT, previous)


class TestRetainedRecover(unittest.TestCase):
    """`shrinkray retained recover --dir` (issue #774): full paths, and a
    folder left unrecovered is a failure exit, never a quiet success."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "Title" / "movie.mkv"
        self.source.parent.mkdir()
        from shrinkray import replace

        replace.retained_path_for(self.source).write_bytes(b"ORIGINAL")
        replace.staging_path_for(self.source).write_bytes(b"NEW")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_restored_source_is_printed_by_its_full_path(self) -> None:
        result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(self.root)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertIn(str(self.source), result.output.replace("\n", ""))

    def test_a_folder_another_encoder_holds_exits_1_untouched(self) -> None:
        from shrinkray.engine import lock as lock_mod

        held = lock_mod.acquire_encode_slot(self.source.parent, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(self.root)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertFalse(self.source.exists())

    def test_a_folder_whose_slot_cannot_be_taken_exits_1(self) -> None:
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        self.source.parent.chmod(0o555)
        try:
            result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(self.root)])
        finally:
            self.source.parent.chmod(0o755)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertFalse(self.source.exists())

    def test_encode_naming_the_file_restores_it_before_resolving(self) -> None:
        """Round 6: `shrinkray encode <file>` on a file whose swap a crash
        interrupted puts it back through the folder's slot instead of
        refusing it as missing."""
        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.__main__.scan_movies", side_effect=RuntimeError("resolved")),
        ):
            result = CliRunner().invoke(app, ["encode", str(self.source)])
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        # it got past the resolution (which raises "does not exist" on a
        # missing file) to the scan, stubbed here
        self.assertIsInstance(result.exception, RuntimeError, result.output)

    def test_encode_naming_a_held_file_exits_1_untouched(self) -> None:
        from shrinkray.engine import lock as lock_mod

        held = lock_mod.acquire_encode_slot(self.source.parent, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        with patch("shrinkray.service.all_problems", return_value=[]):
            result = CliRunner().invoke(app, ["encode", str(self.source)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertFalse(self.source.exists())

    def test_encode_naming_a_file_whose_restore_fails_exits_1_with_the_reason(self) -> None:
        """Round 21: the slot was taken but the restore failed (the retained
        original's rename refused - a file held open on Windows). The CLI
        reports the failed restore and exits 1, instead of going on to
        "does not exist"."""
        from shrinkray import replace

        real_rename = os.rename

        def refuse_the_original(src: object, dst: object) -> None:
            if str(src).endswith(replace.RETAINED_SUFFIX):
                raise PermissionError("the file is in use")
            real_rename(src, dst)

        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.replace.os.rename", side_effect=refuse_the_original),
            patch("shrinkray.__main__.log_error") as log_error,
        ):
            result = CliRunner().invoke(app, ["encode", str(self.source)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertFalse(self.source.exists())
        self.assertEqual(replace.retained_path_for(self.source).read_bytes(), b"ORIGINAL")
        message = log_error.call_args.args[0]
        self.assertIn(f"'{self.source}': interrupted swap not recovered", message)
        self.assertIn("the file is in use", message)
        self.assertNotIn("does not exist", message)

    def test_a_bracketed_folder_is_printed_verbatim(self) -> None:
        """Round 14: the full path is data, not Rich markup; a lowercase
        bracket segment in a folder name used to vanish from the line. Round
        15: and a path longer than the console is one unbroken line."""
        import io

        from rich.console import Console

        from shrinkray import replace

        source = self.root / ("A Rather Long Folder Name " * 3 + "[director cut]") / "film.mkv"
        source.parent.mkdir()
        replace.retained_path_for(source).write_bytes(b"ORIGINAL")
        replace.staging_path_for(source).write_bytes(b"NEW")
        out = io.StringIO()
        # 80 columns, as when piped (round 15): the line is longer than that
        # and must still be one line, never broken by an inserted newline
        with patch("shrinkray.__main__.console", Console(file=out, width=80)):
            result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(self.root)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(f"{source}: restored the original", out.getvalue().splitlines())

    @unittest.skipIf(sys.platform == "win32", "a colon is not legal in a Windows file name")
    def test_an_emoji_code_in_a_folder_is_printed_verbatim(self) -> None:
        """Round 17: Rich replaced `:one:` and `:cd:` with emoji, so the
        printed path named a folder that does not exist."""
        import io

        from rich.console import Console

        from shrinkray import replace

        source = self.root / "Disc:one:Extras :cd:" / "film.mkv"
        source.parent.mkdir()
        replace.retained_path_for(source).write_bytes(b"ORIGINAL")
        replace.staging_path_for(source).write_bytes(b"NEW")
        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=80)):
            result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(self.root)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(f"{source}: restored the original", out.getvalue().splitlines())

    def test_the_no_swap_line_prints_a_bracketed_dir_verbatim(self) -> None:
        """Issue #838: the styled no-swap line escapes the directory - a
        bracketed folder name is data, the [green] tag is style."""
        import io

        from rich.console import Console

        empty = self.root / "[x265] films"
        empty.mkdir()
        out = io.StringIO()
        with patch(
            "shrinkray.__main__.console",
            Console(file=out, width=200, color_system=None),
        ):
            result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(empty)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(f"No interrupted swap in '{empty}'.", out.getvalue())

    def test_a_path_that_is_not_a_folder_exits_1(self) -> None:
        """Round 10: a mistyped --dir walks nothing and must not read as a
        clean folder ("No interrupted swap", exit 0)."""
        for path in (self.root / "missing", self.source.parent / "file.mkv"):
            if path.name == "file.mkv":
                path.write_bytes(b"x")
            with patch("shrinkray.__main__.log_error") as log_error:
                result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(path)])
            self.assertEqual(result.exit_code, 1, result.output)
            self.assertNotIn("No interrupted swap", result.output)
            self.assertIn("is not a folder", log_error.call_args.args[0])

    def test_a_staging_only_source_exits_1_and_is_kept(self) -> None:
        """Round 7, finding 2: `retained recover --dir` never discards the
        staging copy of a source whose retained original is gone."""
        from shrinkray import replace

        replace.retained_path_for(self.source).unlink()
        result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(self.root)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(replace.staging_path_for(self.source).read_bytes(), b"NEW")

    def _link(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")

    def test_a_linked_file_is_recovered_at_its_target_under_its_lock(self) -> None:
        """Issue #896: `retained recover --dir` follows a file link in the
        folder to the target's swap and takes the target folder's slot."""
        from shrinkray import replace

        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        replace.retained_path_for(target).write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        self._link(library / "shown.mkv", target)
        result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(library)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(target).exists())
        self.assertIn(f"{target}: restored the original", result.output.replace("\n", ""))

    def test_a_linked_files_held_target_folder_exits_1_untouched(self) -> None:
        """Issue #896: the slot a linked file's recovery needs is its target
        folder's, and a live holder there leaves the swap untouched."""
        from shrinkray import replace
        from shrinkray.engine import lock as lock_mod

        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        replace.retained_path_for(target).write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        self._link(library / "shown.mkv", target)
        held = lock_mod.acquire_encode_slot(target.parent, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(library)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertFalse(target.exists())
        self.assertTrue(replace.staging_path_for(target).exists())
        self.assertFalse((library / ".shrinkray_encode.lock").exists())

    def test_a_linked_file_that_cannot_be_inspected_exits_1(self) -> None:
        """Issue #896: a link the walk cannot resolve (a loop) is reported,
        not read as a clean folder."""
        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        loop = library / "loop.mkv"
        self._link(loop, loop)
        with patch("shrinkray.__main__.log_error") as log_error:
            result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(library)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertNotIn("No interrupted swap", result.output)
        message = log_error.call_args.args[0]
        self.assertIn(str(loop), message)
        self.assertIn("was not checked for an interrupted swap", message)

    def test_a_linked_target_with_an_orphaned_staging_copy_is_cleaned(self) -> None:
        """Issue #896: a linked target present beside its staging copy (a
        recovery killed between its rename and unlink) is cleaned."""
        from shrinkray import replace

        root = Path(self.tmp.name).resolve()
        library = root / "library"
        library.mkdir()
        target = root / "store" / "film.mkv"
        target.parent.mkdir()
        target.write_bytes(b"ORIGINAL")
        replace.staging_path_for(target).write_bytes(b"NEW")
        self._link(library / "shown.mkv", target)
        result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(library)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(target.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(target).exists())
        self.assertIn(
            f"{target}: discarded an orphaned staging copy", result.output.replace("\n", "")
        )

    def test_a_dry_run_touches_nothing_and_takes_no_slot(self) -> None:
        """Round 7, finding 3: `encode --dry-run` on a file whose swap was
        interrupted reports what a real run would do and leaves the staging
        copy, the retained original and the lock state exactly as they were."""
        from shrinkray import replace

        folder = self.source.parent
        before = sorted((p.name, p.read_bytes()) for p in folder.iterdir())
        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.__main__.restore_interrupted_source") as restore,
            patch("shrinkray.engine.lock.acquire_encode_slot") as acquire,
        ):
            result = CliRunner().invoke(app, ["encode", "--dry-run", str(self.source)])
        self.assertEqual(result.exit_code, 0, result.output)
        restore.assert_not_called()
        acquire.assert_not_called()
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in folder.iterdir()), before)
        self.assertFalse((folder / ".shrinkray_encode.lock").exists())
        self.assertFalse(self.source.exists())
        self.assertTrue(replace.staging_path_for(self.source).exists())

    def test_a_staging_copy_that_cannot_be_removed_exits_1(self) -> None:
        """Round 4, finding 4: a discard that failed is not a success."""
        from shrinkray import replace

        self.source.write_bytes(b"ORIGINAL")
        replace.retained_path_for(self.source).unlink()
        real_unlink = Path.unlink

        def unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name.endswith(replace.STAGING_SUFFIX):
                raise PermissionError(13, "in use", str(path))
            real_unlink(path, missing_ok=missing_ok)

        with mock.patch.object(Path, "unlink", autospec=True, side_effect=unlink):
            result = CliRunner().invoke(app, ["retained", "recover", "--dir", str(self.root)])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertTrue(replace.staging_path_for(self.source).exists())


class TestEncodeFolderAndGlobSwapRecovery(unittest.TestCase):
    """Issue #839: a one-shot `encode <folder>` or `encode '<glob>'` resolves
    every interrupted swap in the folders it covers before it resolves its
    input, including a folder with nothing else to encode; a folder another
    encoder holds is named and left alone; `--dry-run` reports and touches
    nothing."""

    def setUp(self) -> None:
        from shrinkray import replace

        self.tmp = tempfile.TemporaryDirectory()
        # resolved: encode walks and prints the canonical recovery root (a
        # symlinked TMPDIR - macOS - or an 8.3 short name would not match)
        self.root = Path(self.tmp.name).resolve()
        self.title = self.root / "Title (2020)"
        self.title.mkdir()
        self.source = self.title / "film.mkv"
        replace.retained_path_for(self.source).write_bytes(b"ORIGINAL")
        replace.staging_path_for(self.source).write_bytes(b"NEW")
        self.other = self.root / "Other" / "other.mkv"
        self.other.parent.mkdir()
        self.other.write_bytes(b"x" * 8)
        self.messages: list[str] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, *argv: str) -> tuple["object", list[list[Path]]]:
        """Runs the CLI with the scan stubbed, recording the file list it got."""
        scanned: list[list[Path]] = []

        def fake_scan(root, config, **kwargs):
            scanned.append(list(kwargs.get("files") or []))
            return {}, [], True

        def recording_error(message, *args, **kwargs):
            self.messages.append(str(message))

        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.__main__.scan_movies", side_effect=fake_scan),
            patch("shrinkray.__main__.log_error", side_effect=recording_error),
            patch("shrinkray.__main__.log_warning", side_effect=recording_error),
        ):
            result = CliRunner().invoke(app, list(argv))
        return result, scanned

    def test_a_folder_encode_resolves_an_interrupted_swap_before_scanning(self) -> None:
        from shrinkray import replace

        result, scanned = self._run("encode", str(self.root))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(self.source).exists())
        # recovered BEFORE resolve_input_paths: the restored source is in the
        # scan's file list, beside the ordinary file
        self.assertEqual(scanned, [sorted([self.source.resolve(), self.other.resolve()])])
        self.assertIn(f"{self.source}: restored the original", result.output.replace("\n", ""))

    def test_a_folder_with_nothing_else_to_encode_still_resolves_its_swap(self) -> None:
        self.other.unlink()
        result, scanned = self._run("encode", str(self.root))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertEqual(scanned, [[self.source.resolve()]])

    def test_a_glob_encode_resolves_the_swap_when_it_is_its_only_match(self) -> None:
        from shrinkray import replace

        # before the fix, resolve_input_paths raised "matched no movie file"
        # for a glob whose only match was the interrupted source
        self.other.unlink()
        result, scanned = self._run("encode", str(self.root / "*" / "*.mkv"))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertEqual(scanned, [[self.source.resolve()]])

    def test_a_dry_run_on_a_folder_and_a_glob_reports_the_swap_and_touches_nothing(self) -> None:
        from shrinkray import replace

        before = sorted((p.name, p.read_bytes()) for p in self.title.iterdir())
        for argument in (str(self.root), str(self.root / "*" / "*.mkv")):
            with (
                self.subTest(argument=argument),
                patch("shrinkray.engine.lock.acquire_encode_slot") as acquire,
            ):
                result, _scanned = self._run("encode", "--dry-run", argument)
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn(
                f"{self.source}: would restore the original", result.output.replace("\n", "")
            )
            acquire.assert_not_called()
            self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.title.iterdir()), before)
            self.assertFalse(self.source.exists())
            self.assertTrue(replace.staging_path_for(self.source).exists())
            self.assertEqual(list(self.root.rglob(".shrinkray_encode.lock")), [])

    def test_a_folder_another_encoder_holds_is_named_and_left_alone(self) -> None:
        from shrinkray import replace
        from shrinkray.engine import lock as lock_mod

        held = lock_mod.acquire_encode_slot(self.title, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        result, scanned = self._run("encode", str(self.root))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse(self.source.exists())
        self.assertTrue(replace.staging_path_for(self.source).exists())
        self.assertEqual(scanned, [[self.other.resolve()]])
        self.assertTrue(
            any("left '" in message and str(self.title) in message for message in self.messages),
            self.messages,
        )

    def test_an_orphaned_staging_copy_beside_a_present_source_is_discarded(self) -> None:
        from shrinkray import replace

        self.source.write_bytes(b"SOURCE")
        with patch("shrinkray.engine.lock.acquire_encode_slot") as acquire:
            dry, _scanned = self._run("encode", "--dry-run", str(self.root))
        acquire.assert_not_called()
        self.assertTrue(replace.staging_path_for(self.source).exists())
        self.assertIn(
            f"{self.source}: would discard an orphaned staging copy", dry.output.replace("\n", "")
        )
        result, scanned = self._run("encode", str(self.root))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.source.read_bytes(), b"SOURCE")
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertTrue(replace.retained_path_for(self.source).exists())
        self.assertEqual(scanned, [sorted([self.source.resolve(), self.other.resolve()])])

    def test_a_looping_link_warns_once_in_a_folder_or_glob_encode(self) -> None:
        """Issue #896: the scan lookup and the recovery walk do not report
        the same uninspectable link twice."""
        from loguru import logger

        library = self.root / "library"
        library.mkdir()
        movie = library / "ok.mkv"
        movie.write_bytes(b"x")
        loop = library / "loop.mkv"
        try:
            loop.symlink_to(loop)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        for argument in (str(library), str(library / "*.mkv")):
            with self.subTest(argument=argument):
                captured: list[str] = []
                sink_id = logger.add(
                    lambda message, target=captured: target.append(str(message)), level="INFO"
                )
                try:
                    self.messages.clear()
                    result, scanned = self._run("encode", "--dry-run", argument)
                finally:
                    logger.remove(sink_id)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn(movie.resolve(), scanned[0])
                # every seam: the scan's warning and any recovery report line
                unchecked = [
                    line
                    for line in captured + self.messages
                    if "was not checked for an interrupted swap" in line
                ]
                self.assertEqual(len(unchecked), 1, unchecked + captured + self.messages)
                self.assertIn(str(loop), unchecked[0])

    def test_a_link_into_an_unreadable_folder_warns_once_in_a_folder_or_glob_encode(self) -> None:
        """Issue #896: the scan's warned-link key and the recovery walk's
        unchecked key agree for a link whose target folder cannot be
        inspected, so folder and glob encode still report it once."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        from loguru import logger

        library = self.root / "library"
        library.mkdir()
        (library / "ok.mkv").write_bytes(b"x")
        store = self.root / "store"
        store.mkdir()
        target = store / "film.mkv"
        target.write_bytes(b"x")
        shown = library / "shown.mkv"
        try:
            shown.symlink_to(target)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        store.chmod(0o000)
        try:
            for argument in (str(library), str(library / "*.mkv")):
                with self.subTest(argument=argument):
                    captured: list[str] = []
                    sink_id = logger.add(
                        lambda message, target=captured: target.append(str(message)), level="INFO"
                    )
                    try:
                        self.messages.clear()
                        result, _scanned = self._run("encode", "--dry-run", argument)
                    finally:
                        logger.remove(sink_id)
                    self.assertEqual(result.exit_code, 0, result.output)
                    unchecked = [
                        line
                        for line in captured + self.messages
                        if "was not checked for an interrupted swap" in line
                    ]
                    self.assertEqual(len(unchecked), 1, unchecked + captured + self.messages)
                    self.assertIn(str(shown), unchecked[0])
        finally:
            store.chmod(0o755)

    def test_a_chained_link_loop_is_reported_once_per_link_in_a_folder_or_glob_encode(
        self,
    ) -> None:
        """Issue #896: the scan dedupes each warned link under its own name,
        not under the loop target it resolves to."""
        from loguru import logger

        library = self.root / "library"
        library.mkdir()
        (library / "ok.mkv").write_bytes(b"x")
        first = library / "a.mkv"
        second = library / "b.mkv"
        try:
            first.symlink_to(second)
            second.symlink_to(second)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        for argument in (str(library), str(library / "*.mkv")):
            with self.subTest(argument=argument):
                captured: list[str] = []
                sink_id = logger.add(
                    lambda message, target=captured: target.append(str(message)), level="INFO"
                )
                try:
                    self.messages.clear()
                    result, _scanned = self._run("encode", "--dry-run", argument)
                finally:
                    logger.remove(sink_id)
                self.assertEqual(result.exit_code, 0, result.output)
                unchecked = [
                    line
                    for line in captured + self.messages
                    if "was not checked for an interrupted swap" in line
                ]
                self.assertEqual(len(unchecked), 2, unchecked + captured + self.messages)
                self.assertEqual(
                    sum(f"skipped '{first}'" in line for line in unchecked), 1, unchecked
                )
                self.assertEqual(
                    sum(f"skipped '{second}'" in line for line in unchecked), 1, unchecked
                )

    def test_a_link_the_scan_does_not_match_is_still_reported_by_folder_encode(self) -> None:
        """Issue #896: the recovery walk checks every file link, so a
        non-movie loop the scan does not match is still reported."""
        library = self.root / "library"
        library.mkdir()
        (library / "ok.mkv").write_bytes(b"x")
        loop = library / "notes.txt"
        try:
            loop.symlink_to(loop)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        result, _scanned = self._run("encode", "--dry-run", str(library))
        self.assertEqual(result.exit_code, 0, result.output)
        unchecked = [m for m in self.messages if "was not checked for an interrupted swap" in m]
        self.assertEqual(len(unchecked), 1, self.messages)
        self.assertIn(str(loop), unchecked[0])

    def test_a_link_below_a_non_recursive_glob_is_still_reported(self) -> None:
        """Issue #896: the walk recurses below a glob's literal folder, so a
        loop the non-recursive glob does not match is still reported."""
        library = self.root / "library"
        (library / "sub").mkdir(parents=True)
        (library / "ok.mkv").write_bytes(b"x")
        loop = library / "sub" / "loop.mkv"
        try:
            loop.symlink_to(loop)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        result, _scanned = self._run("encode", "--dry-run", str(library / "*.mkv"))
        self.assertEqual(result.exit_code, 0, result.output)
        unchecked = [m for m in self.messages if "was not checked for an interrupted swap" in m]
        self.assertEqual(len(unchecked), 1, self.messages)
        self.assertIn(str(loop), unchecked[0])

    def test_encode_naming_a_loop_warns_once_and_exits_1(self) -> None:
        """Issue #896: a named loop link is resolved for the dry run and the
        real run through one layer, so it warns once, not twice."""
        from loguru import logger

        library = self.root / "library"
        library.mkdir()
        loop = library / "loop.mkv"
        try:
            loop.symlink_to(loop)
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")
        for argv in (("encode", "--dry-run"), ("encode",)):
            with self.subTest(argv=argv):
                captured: list[str] = []
                sink_id = logger.add(
                    lambda message, target=captured: target.append(str(message)), level="INFO"
                )
                try:
                    self.messages.clear()
                    result, _scanned = self._run(*argv, str(loop))
                finally:
                    logger.remove(sink_id)
                self.assertEqual(result.exit_code, 1, result.output)
                unchecked = [
                    line
                    for line in captured + self.messages
                    if "was not checked for an interrupted swap" in line
                ]
                self.assertEqual(len(unchecked), 1, unchecked + captured + self.messages)
                self.assertIn(str(loop), unchecked[0])

    def test_a_staging_only_source_is_reported_as_left_alone(self) -> None:
        from shrinkray import replace

        replace.retained_path_for(self.source).unlink()
        result, scanned = self._run("encode", str(self.root))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse(self.source.exists())
        self.assertEqual(replace.staging_path_for(self.source).read_bytes(), b"NEW")
        self.assertEqual(scanned, [[self.other.resolve()]])
        self.assertTrue(
            any(
                f"'{self.source}' left alone:" in message
                and "only a staging copy remains" in message
                for message in self.messages
            ),
            self.messages,
        )

    def test_a_bracket_only_pattern_resolves_an_interrupted_swap(self) -> None:
        from shrinkray import replace

        # resolve_input_paths treats a bracket-only pattern as a glob too
        # (review round 1, finding 1): the walk covers its literal folder
        pattern = str(self.root / "[T]itle (2020)" / "film.mkv")
        result, scanned = self._run("encode", pattern)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertEqual(scanned, [[self.source.resolve()]])

    def test_a_dry_run_of_a_glob_whose_only_match_is_a_swap_exits_0_after_the_report(self) -> None:
        from shrinkray import replace

        self.other.unlink()
        with patch("shrinkray.engine.lock.acquire_encode_slot") as acquire:
            result, _scanned = self._run("encode", "--dry-run", str(self.root / "*" / "*.mkv"))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(f"{self.source}: would restore the original", result.output.replace("\n", ""))
        self.assertNotIn("matched no movie file", " ".join(self.messages))
        acquire.assert_not_called()
        self.assertFalse(self.source.exists())
        self.assertTrue(replace.staging_path_for(self.source).exists())

    def test_a_dry_run_of_a_relative_glob_whose_only_match_is_a_swap_exits_0(self) -> None:
        """Final-wave finding: a relative glob was compared against the
        absolute source path, matched nothing and exited 1 after the report,
        where the real run restores the source and exits 0."""
        from shrinkray import replace

        self.other.unlink()
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with patch("shrinkray.engine.lock.acquire_encode_slot") as acquire:
                dry, _scanned = self._run("encode", "--dry-run", "*/*.mkv")
            self.assertEqual(dry.exit_code, 0, dry.output)
            self.assertIn(
                f"{self.source}: would restore the original", dry.output.replace("\n", "")
            )
            self.assertNotIn("matched no movie file", " ".join(self.messages))
            acquire.assert_not_called()
            self.assertFalse(self.source.exists())
            self.assertTrue(replace.staging_path_for(self.source).exists())
            real, _scanned = self._run("encode", "*/*.mkv")
        finally:
            os.chdir(previous)
        self.assertEqual(real.exit_code, 0, real.output)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(self.source).exists())

    def test_a_dry_run_reports_a_held_folder_as_held_not_as_would_restore(self) -> None:
        from shrinkray.engine import lock as lock_mod

        held = lock_mod.acquire_encode_slot(self.title, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        result, _scanned = self._run("encode", "--dry-run", str(self.root))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("would restore", result.output)
        self.assertNotIn("would discard", result.output)
        self.assertTrue(
            any(
                "left '" in message and str(self.title) in message and "alone" in message
                for message in self.messages
            ),
            self.messages,
        )

    def test_a_bracket_named_file_below_a_dot_directory_restores_by_name(self) -> None:
        from shrinkray import replace

        # review round 5, finding 1: a literal file under a bracket folder and
        # a dot-directory reaches the named-file branch by its exact path
        hidden = self.root / "[dir]" / ".hidden"
        hidden.mkdir(parents=True)
        source = hidden / "film.mkv"
        replace.retained_path_for(source).write_bytes(b"ORIGINAL")
        replace.staging_path_for(source).write_bytes(b"NEW")
        with patch("shrinkray.engine.lock.acquire_encode_slot") as acquire:
            dry, _scanned = self._run("encode", "--dry-run", str(source))
        self.assertEqual(dry.exit_code, 0, dry.output)
        acquire.assert_not_called()
        self.assertTrue(any("has an interrupted swap" in m for m in self.messages), self.messages)
        self.assertFalse(source.exists())
        result, scanned = self._run("encode", str(source))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(source).exists())
        self.assertEqual(scanned, [[source.resolve()]])

    def test_a_dry_run_of_a_staging_only_source_beside_a_movie_exits_0_like_the_real_run(
        self,
    ) -> None:
        from shrinkray import replace

        replace.retained_path_for(self.source).unlink()
        dry, _scanned = self._run("encode", "--dry-run", str(self.root))
        self.assertEqual(dry.exit_code, 0, dry.output)
        self.assertTrue(
            any(f"'{self.source}' left alone:" in message for message in self.messages),
            self.messages,
        )
        result, _scanned = self._run("encode", str(self.root))
        self.assertEqual(result.exit_code, 0, result.output)

    def test_a_dry_run_of_a_glob_matching_nothing_with_a_swap_elsewhere_exits_1(self) -> None:
        from shrinkray import replace

        # the swap lies below Title (2020)/, which root/*.mkv does not match: a
        # real run restores it and then reports "matched no movie file"
        result, _scanned = self._run("encode", "--dry-run", str(self.root / "*.mkv"))
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn(f"{self.source}: would restore the original", result.output.replace("\n", ""))
        self.assertTrue(any("matched no movie file" in m for m in self.messages), self.messages)
        self.assertFalse(self.source.exists())
        self.assertTrue(replace.staging_path_for(self.source).exists())

    def _dry_then_real(self, *argv: str) -> tuple[int, int]:
        """Exit codes of the dry run and of the real run after it; the dry run
        must leave the interrupted swap as it was."""
        from shrinkray import replace

        dry, _scanned = self._run("encode", "--dry-run", *argv)
        self.assertTrue(replace.swap_interrupted(self.source), dry.output)
        self.assertIn(f"{self.source}: would restore the original", dry.output.replace("\n", ""))
        real, _scanned = self._run("encode", *argv)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL", real.output)
        return dry.exit_code, real.exit_code

    def _link(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as error:  # Windows without the symlink privilege
            self.skipTest(f"no symlinks here: {error}")

    def test_a_dry_run_of_a_glob_below_a_linked_folder_exits_like_the_real_run(self) -> None:
        self.other.unlink()
        library = self.root / "library"
        library.mkdir()
        self.title = self.title.rename(library / self.title.name)
        self.source = self.title / "film.mkv"
        self._link(self.root / "link", library)
        pattern = str(self.root / "link" / "*" / "*.mkv")
        self.assertEqual(self._dry_then_real(pattern), (0, 0))

    def test_a_dry_run_of_a_glob_that_skips_the_hidden_source_exits_like_the_real_run(
        self,
    ) -> None:
        self.other.unlink()
        for sibling in list(self.title.iterdir()):
            sibling.rename(self.title / f".{sibling.name}")
        self.source = self.title / ".film.mkv"
        # `*` never matches a leading dot, so the restored file is no match
        self.assertEqual(self._dry_then_real(str(self.root / "*" / "*.mkv")), (1, 1))

    def test_a_dry_run_of_a_glob_whose_source_the_scan_filters_exits_like_the_real_run(
        self,
    ) -> None:
        self.other.unlink()
        # inside the output directory, which is never a scan target
        pattern = str(self.root / "*" / "*.mkv")
        argv = (pattern, str(self.title))
        self.assertEqual(self._dry_then_real(*argv), (1, 1))

    def test_a_dry_run_of_a_recursive_glob_exits_like_the_real_run(self) -> None:
        self.other.unlink()
        self.assertEqual(self._dry_then_real(str(self.root / "**")), (0, 0))

    def test_a_dry_run_of_a_recursive_glob_with_a_trailing_slash_exits_like_the_real_run(
        self,
    ) -> None:
        # `**/` matches folders only, so the restored file is no match
        self.other.unlink()
        self.assertEqual(self._dry_then_real(str(self.root / "**") + os.sep), (1, 1))

    def test_a_glob_through_a_linked_folder_resolves_the_swap_behind_it(self) -> None:
        # the recovery walk does not follow links; the glob does
        self.other.unlink()
        library = self.root / "library"
        library.mkdir()
        self._link(library / "linked", self.title)
        self.assertEqual(self._dry_then_real(str(library / "*" / "*.mkv")), (0, 0))

    def test_a_glob_that_names_a_dot_directory_resolves_the_swap_in_it(self) -> None:
        # the recovery walk skips dot-directories; this pattern asks for one
        self.other.unlink()
        self.title = self.title.rename(self.root / ".hidden")
        self.source = self.title / "film.mkv"
        self.assertEqual(self._dry_then_real(str(self.root / ".hid*" / "*.mkv")), (0, 0))

    def _library_of_links(self) -> Path:
        """A library folder that holds the interrupted source as a file link."""
        library = self.root / "library"
        library.mkdir()
        self._link(library / "shown.mkv", self.source)
        return library

    def test_a_linked_file_has_its_interrupted_swap_resolved(self) -> None:
        # the swap ran where the link leads, outside the folder and the
        # pattern: only the dangling link in the library points at it
        from shrinkray import replace

        library = self._library_of_links()
        for argument in (str(library), str(library / "*.mkv")):
            with self.subTest(argument=argument):
                self.assertEqual(self._dry_then_real(argument), (0, 0))
                _result, scanned = self._run("encode", argument)
                self.assertEqual(scanned, [[self.source]])
            self.source.rename(replace.retained_path_for(self.source))
            replace.staging_path_for(self.source).write_bytes(b"NEW")

    def test_a_linked_file_leaves_the_folders_below_its_target_alone(self) -> None:
        from shrinkray import replace

        library = self._library_of_links()
        below = self.title / "Extras" / "extra.mkv"
        below.parent.mkdir()
        replace.retained_path_for(below).write_bytes(b"ORIGINAL")
        replace.staging_path_for(below).write_bytes(b"NEW")
        self.assertEqual(self._dry_then_real(str(library)), (0, 0))
        self.assertTrue(replace.swap_interrupted(below))

    def test_a_linked_file_that_stays_missing_is_named_and_not_waited_for(self) -> None:
        from shrinkray import replace
        from shrinkray.engine import lock as lock_mod

        library = self._library_of_links()
        held = lock_mod.acquire_encode_slot(self.title, holder="rival-encode")
        for argv in (("encode", "--dry-run"), ("encode",)):
            with self.subTest(argv=argv, state="held"):
                self.messages.clear()
                _result, scanned = self._run(*argv, str(library))
                self.assertEqual(scanned, [[]])
                self.assertEqual(sum("left '" in m for m in self.messages), 1, self.messages)
        lock_mod.release_encode_slot(held)
        replace.retained_path_for(self.source).unlink()
        for argv in (("encode", "--dry-run"), ("encode",)):
            with self.subTest(argv=argv, state="staging only"):
                self.messages.clear()
                _result, scanned = self._run(*argv, str(library))
                self.assertEqual(scanned, [[]])
                self.assertEqual(sum("left alone" in m for m in self.messages), 1, self.messages)
        self.assertEqual(replace.staging_path_for(self.source).read_bytes(), b"NEW")

    def test_encode_naming_a_linked_file_restores_the_swap_at_its_target(self) -> None:
        """Issue #896: `encode <link>` resolves the file link for the named
        recovery, takes its target folder's slot, and `--dry-run` names the
        target's swap without touching it."""
        from shrinkray import replace

        library = self._library_of_links()
        link = library / "shown.mkv"
        before = sorted((p.name, p.read_bytes()) for p in self.title.iterdir())
        with patch("shrinkray.engine.lock.acquire_encode_slot") as acquire:
            dry, _scanned = self._run("encode", "--dry-run", str(link))
        self.assertEqual(dry.exit_code, 0, dry.output)
        acquire.assert_not_called()
        self.assertTrue(
            any("has an interrupted swap" in m and str(self.source) in m for m in self.messages),
            self.messages,
        )
        self.assertFalse(self.source.exists())
        self.assertTrue(replace.staging_path_for(self.source).exists())
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.title.iterdir()), before)
        self.assertEqual(list(self.root.rglob(".shrinkray_encode.lock")), [])
        real, scanned = self._run("encode", str(link))
        self.assertEqual(real.exit_code, 0, real.output)
        self.assertEqual(self.source.read_bytes(), b"ORIGINAL")
        self.assertFalse(replace.staging_path_for(self.source).exists())
        self.assertEqual(scanned, [[self.source]])

    def test_encode_naming_a_linked_file_under_a_held_target_folder_exits_1(self) -> None:
        """Issue #896: a live encoder holding the target folder refuses the
        named link's restore, and the link's own folder is not locked."""
        from shrinkray import replace
        from shrinkray.engine import lock as lock_mod

        library = self._library_of_links()
        link = library / "shown.mkv"
        held = lock_mod.acquire_encode_slot(self.title, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        result, scanned = self._run("encode", str(link))
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(scanned, [])
        self.assertFalse(self.source.exists())
        self.assertTrue(replace.staging_path_for(self.source).exists())
        self.assertTrue(
            any(
                f"'{link}': interrupted swap not recovered" in m and "rival-encode" in m
                for m in self.messages
            ),
            self.messages,
        )
        self.assertFalse((library / ".shrinkray_encode.lock").exists())

    def test_encode_naming_a_linked_staging_only_file_exits_1_and_is_kept(self) -> None:
        """Issue #896: a link to a staging-only target names the manual step
        and leaves its only bytes alone."""
        from shrinkray import replace

        replace.retained_path_for(self.source).unlink()
        library = self._library_of_links()
        link = library / "shown.mkv"
        for argv in (("encode", "--dry-run"), ("encode",)):
            with self.subTest(argv=argv):
                self.messages.clear()
                result, scanned = self._run(*argv, str(link))
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertEqual(scanned, [])
                self.assertTrue(
                    any(
                        "only a staging copy remains" in m and str(self.source) in m
                        for m in self.messages
                    ),
                    self.messages,
                )
        self.assertEqual(replace.staging_path_for(self.source).read_bytes(), b"NEW")

    def test_the_summary_counts_a_restored_source(self) -> None:
        result, _scanned = self._run("encode", str(self.root))
        self.assertIn(
            "1 source(s) restored from an interrupted swap. "
            "No file was encoded; every other source is untouched.",
            result.output,
        )

    def test_the_summary_names_a_source_the_recovery_left_empty(self) -> None:
        with patch("shrinkray.replace.os.rename", side_effect=PermissionError("refused")):
            result, _scanned = self._run("encode", str(self.root))
        self.assertFalse(self.source.exists())
        # the exit code is about the files the run encoded, as the README says
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(
            "1 source path(s) still empty after an interrupted swap (see the errors "
            f"above): '{self.source}'. No file was encoded; every other source is untouched.",
            result.output,
        )

    def test_the_summary_names_a_source_in_a_folder_another_encoder_holds(self) -> None:
        from shrinkray.engine import lock as lock_mod

        held = lock_mod.acquire_encode_slot(self.title, holder="rival-encode")
        self.addCleanup(lock_mod.release_encode_slot, held)
        result, _scanned = self._run("encode", str(self.root), str(self.root / "out"))
        self.assertIn(f"above): '{self.source}'. No file was encoded", result.output)

    def test_a_folder_a_glob_reaches_twice_is_reported_once(self) -> None:
        from shrinkray import replace
        from shrinkray.engine import lock as lock_mod

        # the walk and the glob both find Title (2020)
        dry, _scanned = self._run("encode", "--dry-run", str(self.root / "*" / "*.mkv"))
        self.assertEqual(dry.output.count("would restore the original"), 1, dry.output)
        held = lock_mod.acquire_encode_slot(self.title, holder="rival-encode")
        self._run("encode", str(self.root / "*" / "*.mkv"))
        lock_mod.release_encode_slot(held)
        self.assertEqual(sum("left '" in m for m in self.messages), 1, self.messages)
        self.messages.clear()
        replace.retained_path_for(self.source).unlink()
        self._run("encode", str(self.root / "*" / "*.mkv"))
        self.assertEqual(sum("left alone" in m for m in self.messages), 1, self.messages)

    def _lock_folder(self, folder: Path, mode: int = 0o444) -> None:
        """Takes permissions from a folder (0444: it can be listed, not entered)."""
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        folder.chmod(mode)  # the TemporaryDirectory cleanup copes with it

    def test_a_folder_that_cannot_be_inspected_does_not_stop_the_others(self) -> None:
        # up to Python 3.13 Path.exists raises for a file in such a folder,
        # from 3.14 it says False; neither may end the run or read as "empty"
        from shrinkray import replace

        locked = self.root / "Locked" / "film.mkv"  # walked before Title (2020)
        locked.parent.mkdir()
        replace.retained_path_for(locked).write_bytes(b"ORIGINAL")
        replace.staging_path_for(locked).write_bytes(b"NEW")
        self._lock_folder(locked.parent)
        for argv in (
            ("encode", "--dry-run", str(self.root)),
            ("encode", "--dry-run", str(self.root / "*" / "*.mkv")),
            ("encode", str(self.root)),
            ("encode", str(self.root / "*" / "*.mkv")),
            ("retained", "recover", "--dir", str(self.root)),
        ):
            with self.subTest(argv=argv):
                self.messages.clear()
                if self.source.exists():
                    self.source.rename(replace.retained_path_for(self.source))
                    replace.staging_path_for(self.source).write_bytes(b"NEW")
                result, _scanned = self._run(*argv)
                # issue #935/#1039: a real folder or glob encode counts the
                # unreadable folder apart from the failed files and exits
                # non-zero; a dry run still only reports it
                expected = 1 if argv[0] == "retained" or "--dry-run" not in argv else 0
                self.assertEqual(result.exit_code, expected, result.output)
                self.assertEqual(self.source.exists(), "--dry-run" not in argv)
                named = [m for m in self.messages if f"'{locked}'" in m]
                self.assertEqual(len(named), 1, self.messages)
                self.assertIn("Permission denied", named[0])
                # not known to be empty, so the summary must not say it is
                self.assertNotIn(str(locked), result.output)
        locked.parent.chmod(0o755)
        self.assertEqual(replace.staging_path_for(locked).read_bytes(), b"NEW")
        self.assertEqual(replace.retained_path_for(locked).read_bytes(), b"ORIGINAL")

    def test_a_swap_in_a_folder_that_cannot_be_listed_is_named(self) -> None:
        # the folder can be entered: the link and the glob lead to the swap by
        # name, but the recovery has to list the folder and cannot
        library = self._library_of_links()
        movie = library / "ok.mkv"
        movie.write_bytes(b"x")
        self._lock_folder(self.title, 0o311)
        by_link, by_glob = str(library), str(self.root / "Title*" / "film.mkv")
        for argv, exit_code in (
            (("encode", "--dry-run", by_link), 0),
            (("encode", by_link), 0),
            (("encode", "--dry-run", by_glob), 1),
            (("encode", by_glob), 1),
        ):
            with self.subTest(argv=argv):
                self.messages.clear()
                result, scanned = self._run(*argv)
                self.assertEqual(result.exit_code, exit_code, result.output)
                named = [m for m in self.messages if f"'{self.source}'" in m]
                self.assertEqual(len(named), 1, self.messages)
                self.assertIn("could not be listed", named[0])
                self.assertEqual(sum("skipped '" in m for m in self.messages), 1, self.messages)
                self.assertFalse(self.source.exists())
                if exit_code == 0:
                    # not handed on: there is nothing to encode or to wait for
                    self.assertEqual(scanned, [[movie]])
                if argv == ("encode", by_link):
                    self.assertIn(f"above): '{self.source}'. No file was", result.output)

    def _library_with_a_link(self, target: Path) -> tuple[Path, Path]:
        """A library with an ordinary movie beside a link; both paths."""
        library = self.root / "library"
        library.mkdir()
        movie = library / "ok.mkv"
        movie.write_bytes(b"x")
        self._link(library / "a.mkv", target)
        return library, movie

    def test_a_link_into_a_locked_folder_does_not_stop_the_others(self) -> None:
        library, movie = self._library_with_a_link(self.other)
        self._lock_folder(self.other.parent)
        with patch("shrinkray.engine.scan.log_warning") as warning:
            result, scanned = self._run("encode", str(library))
        self.assertEqual(result.exit_code, 0, result.output)
        # the link is passed over on every Python version and named (#898)
        self.assertEqual(scanned, [[movie]])
        warning.assert_called_once()
        self.assertIn(str(library / "a.mkv"), warning.call_args.args[0])

    def test_a_link_to_itself_does_not_stop_the_others(self) -> None:
        library, movie = self._library_with_a_link(self.root / "library" / "a.mkv")
        pattern = str(library / "*.mkv")
        for argv in ((pattern,), (pattern, str(self.root / "out"))):
            with (
                self.subTest(argv=argv),
                patch("shrinkray.engine.scan.log_warning") as warning,
            ):
                result, scanned = self._run("encode", *argv)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(scanned, [[movie]])
                warning.assert_called_once()
                self.assertIn(str(library / "a.mkv"), warning.call_args.args[0])

    def _assert_unreachable_root(self, folder: Path) -> None:
        """A glob below a folder that cannot be reached names it once and ends
        in the ordinary "no match" error, not in a traceback."""
        pattern = str(folder / "*.mkv")
        for argv in (("encode", "--dry-run", pattern), ("encode", pattern)):
            with self.subTest(argv=argv):
                self.messages.clear()
                with (
                    patch("shrinkray.engine.scan.log_error") as listing_error,
                    patch("shrinkray.engine.scan.log_warning") as listing_warning,
                ):
                    result, _scanned = self._run(*argv)
                self.assertIsInstance(result.exception, SystemExit)
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn("matched no movie file", self.messages[-1])
                # the listing names the folder with its own reason (error for a
                # blocked folder, warning for a link loop); the recovery's
                # skipped warning is suppressed for the folder the listing
                # already named (issues #935/#1039)
                listed = [
                    str(call.args[0])
                    for calls in (listing_error.call_args_list, listing_warning.call_args_list)
                    for call in calls
                ]
                named = [message for message in listed if str(folder) in message]
                self.assertEqual(len(named), 1, listed)
                self.assertIn("Cannot list the folder", named[0])
                skipped = [m for m in self.messages if "skipped '" in m]
                self.assertEqual(skipped, [], self.messages)

    def test_a_glob_below_a_locked_folder_ends_in_the_no_match_error(self) -> None:
        below = self.root / "Locked" / "sub"
        below.mkdir(parents=True)
        self._lock_folder(below.parent, 0)
        self._assert_unreachable_root(below)

    def test_a_glob_below_a_link_to_itself_ends_in_the_no_match_error(self) -> None:
        loop = self.root / "loop"
        self._link(loop, loop)
        self._assert_unreachable_root(loop)

    def test_an_interrupted_resolve_still_names_the_recovery_unreadable_folder(self) -> None:
        locked = self.root / "Locked"
        locked.mkdir()
        self._lock_folder(locked, 0)
        try:
            with patch("shrinkray.__main__.resolve_input_paths", side_effect=KeyboardInterrupt):
                result, _scanned = self._run("encode", str(self.root))
        finally:
            locked.chmod(0o755)
        self.assertIsInstance(result.exception, SystemExit)
        self.assertEqual(result.exit_code, 130, result.output)
        named = [m for m in self.messages if str(locked) in m]
        self.assertEqual(len(named), 1, self.messages)
        self.assertIn("skipped '", named[0])
        self.assertIn("could not be read", named[0])

    def _longest_staged(self, folder: Path) -> Path:
        """A source whose staging name just fits a 255-byte limit, so that its
        retained name, one byte longer, does not; its staging copy is there."""
        from shrinkray import replace

        folder.mkdir()
        source = folder / ("n" * (255 - len(replace.STAGING_SUFFIX) - len(".mkv")) + ".mkv")
        try:
            replace.staging_path_for(source).write_bytes(b"NEW")
        except OSError as error:  # a shorter limit, or Windows' MAX_PATH
            self.skipTest(f"no such name here: {error}")
        return source

    def test_a_name_too_long_to_retain_still_has_its_staging_copy_discarded(self) -> None:
        from shrinkray import replace

        folder = self.root / "Long"
        source = self._longest_staged(folder)
        source.write_bytes(b"SOURCE")
        for argv, outcome in (
            (("encode", "--dry-run", str(folder)), "would discard an orphaned staging copy"),
            (("encode", str(folder)), "discarded an orphaned staging copy"),
            (("retained", "recover", "--dir", str(folder)), "discarded an orphaned staging copy"),
        ):
            with self.subTest(argv=argv):
                replace.staging_path_for(source).write_bytes(b"NEW")
                result, _scanned = self._run(*argv)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn(f"{source}: {outcome}", result.output)
                self.assertEqual(self.messages, [])
                self.assertEqual(replace.staging_path_for(source).exists(), "--dry-run" in argv)
                self.assertEqual(source.read_bytes(), b"SOURCE")

    def test_a_staging_only_source_with_a_name_too_long_to_retain_is_left_alone(self) -> None:
        from shrinkray import replace

        source = self._longest_staged(self.root / "Long")
        library = self.root / "library"
        library.mkdir()
        self._link(library / "shown.mkv", source)
        for argument in (str(source.parent), str(library)):
            for argv in (("encode", "--dry-run", argument), ("encode", argument)):
                with self.subTest(argv=argv):
                    self.messages.clear()
                    self._run(*argv)
                    self.assertEqual(len(self.messages), 1, self.messages)
                    self.assertIn(f"'{source}' left alone:", self.messages[0])
                    self.assertEqual(replace.staging_path_for(source).read_bytes(), b"NEW")


class TestUnfollowableLinkResolution(unittest.TestCase):
    """Issue #898: one link that cannot be followed is named and passed over.

    A link into a folder that may not be entered raises from Path.is_file on
    Python 3.13 and older; a link that points at itself raises from
    Path.resolve on 3.12. On every supported version the scan asks stat,
    warns with the link's path, and keeps the other movie.
    """

    def setUp(self) -> None:
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("POSIX permission bits, and root ignores them")
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.extensions = [".mkv"]
        self.library = self.root / "library"
        self.library.mkdir()
        self.ok = self.library / "ok.mkv"
        self.ok.write_bytes(b"x")
        self.store = self.root / "store"
        (self.store / "in").mkdir(parents=True)
        self.hidden = self.store / "in" / "film.mkv"
        self.hidden.write_bytes(b"y")
        self.locked_link = self.library / "locked.mkv"
        self.loop = self.root / "loop"
        self.loop.mkdir()
        self.loop_ok = self.loop / "ok.mkv"
        self.loop_ok.write_bytes(b"z")
        self.loop_link = self.loop / "loop.mkv"
        try:
            self.locked_link.symlink_to(self.hidden)
            self.loop_link.symlink_to(self.loop_link)
        except OSError as error:
            self.tmp.cleanup()
            self.skipTest(f"no symlinks here: {error}")
        self.locked = self.root / "lock"
        (self.locked / "sub").mkdir(parents=True)
        (self.locked / "sub" / "film.mkv").write_bytes(b"a")
        self.messages: list[str] = []

    def tearDown(self) -> None:
        for folder in (self.store / "in", self.locked):
            with contextlib.suppress(OSError):
                folder.chmod(0o755)
        self.tmp.cleanup()

    def _run(self, *argv: str) -> tuple["object", list[list[Path]]]:
        scanned: list[list[Path]] = []

        def fake_scan(root, config, **kwargs):
            scanned.append(list(kwargs.get("files") or []))
            return {}, [], True

        def record(message, *args, **kwargs):
            self.messages.append(str(message))

        with (
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.__main__.scan_movies", side_effect=fake_scan),
            patch("shrinkray.__main__.log_error", side_effect=record),
            patch("shrinkray.__main__.log_warning", side_effect=record),
            patch("shrinkray.engine.scan.log_warning", side_effect=record),
        ):
            result = CliRunner().invoke(app, list(argv))
        return result, scanned

    def _assert_link_passed_over(self, link: Path, folder: Path, movie: Path) -> None:
        pattern = str(folder / "*.mkv")
        out = str(self.root / "out")
        for argv in (
            ("encode", str(folder)),
            ("encode", pattern),
            ("plan", str(folder)),
            ("plan", pattern),
            ("encode", str(folder), out),
            ("encode", pattern, out),
        ):
            with self.subTest(argv=argv):
                self.messages.clear()
                result, scanned = self._run(*argv)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(scanned, [[movie]])
                self.assertEqual(len(self.messages), 1, self.messages)
                self.assertIn(str(link), self.messages[0])
                self.assertIn(f"(target '{os.readlink(link)}')", self.messages[0])
                self.assertIn("could not be read", self.messages[0])

    def test_a_link_into_an_unreadable_folder_is_named_and_passed_over(self) -> None:
        (self.store / "in").chmod(0)
        self._assert_link_passed_over(self.locked_link, self.library, self.ok)

    def test_a_link_to_itself_is_named_and_passed_over(self) -> None:
        self._assert_link_passed_over(self.loop_link, self.loop, self.loop_ok)

    def test_a_two_link_loop_names_the_immediate_target(self) -> None:
        folder = self.root / "loop2"
        folder.mkdir()
        ok = folder / "ok.mkv"
        ok.write_bytes(b"x")
        a, b = folder / "a.mkv", folder / "b.mkv"
        try:
            a.symlink_to(b)
            b.symlink_to(a)
        except OSError as error:
            self.skipTest(f"no symlinks here: {error}")
        self.messages.clear()
        result, scanned = self._run("plan", str(folder))
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(scanned, [[ok]])
        self.assertTrue(
            any(f"'{a}' (target '{b}')" in message for message in self.messages), self.messages
        )
        self.assertTrue(
            any(f"'{b}' (target '{a}')" in message for message in self.messages), self.messages
        )

    def test_a_literal_link_argument_names_its_target(self) -> None:
        (self.store / "in").chmod(0)
        for link, target in ((self.locked_link, self.hidden), (self.loop_link, self.loop_link)):
            for command in (("plan",), ("encode", "--dry-run")):
                argv = (*command, str(link))
                with self.subTest(argv=argv):
                    self.messages.clear()
                    result, scanned = self._run(*argv)
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertEqual(scanned, [])
                    said = " ".join(self.messages)
                    self.assertIn(f"'{link}' (target '{target}')", said)
                    self.assertIn("could not be read", said)

    def test_resolve_input_paths_passes_over_a_link_it_cannot_follow(self) -> None:
        (self.store / "in").chmod(0)
        for folder, link, movie in (
            (self.library, self.locked_link, self.ok),
            (self.loop, self.loop_link, self.loop_ok),
        ):
            for argument in (str(folder), str(folder / "*.mkv")):
                with (
                    self.subTest(argument=argument),
                    patch("shrinkray.engine.scan.log_warning") as warning,
                ):
                    root, found, _walked = scan.resolve_input_paths(argument, self.extensions)
                    self.assertEqual(root, folder)
                    self.assertEqual(found, [movie])
                    warning.assert_called_once()
                    self.assertIn(str(link), warning.call_args.args[0])
                    self.assertIn(f"target '{os.readlink(link)}'", warning.call_args.args[0])

    def test_linked_sources_passes_over_a_link_it_cannot_follow(self) -> None:
        (self.store / "in").chmod(0)
        for argument, folder, movie in (
            (str(self.library), self.library, self.ok),
            (str(self.library / "*.mkv"), self.library, self.ok),
            (str(self.loop), self.loop, self.loop_ok),
            (str(self.loop / "*.mkv"), self.loop, self.loop_ok),
        ):
            with self.subTest(argument=argument):
                self.assertEqual(
                    scan.linked_sources(argument, folder, [movie], self.extensions), {}
                )

    def test_an_argument_below_an_unreadable_folder_is_reported(self) -> None:
        self.locked.chmod(0)
        for argument in (
            str(self.locked / "sub"),
            str(self.locked / "sub" / "[a].mkv"),
        ):
            for command in (("encode", "--dry-run"), ("encode",), ("plan",)):
                argv = (*command, argument)
                with self.subTest(argv=argv):
                    self.messages.clear()
                    result, scanned = self._run(*argv)
                    self.assertIsInstance(result.exception, SystemExit, result.output)
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertEqual(scanned, [])
                    self.assertTrue(
                        any(
                            argument in message and "could not be read" in message
                            for message in self.messages
                        ),
                        self.messages,
                    )

    def test_a_bracket_glob_matching_only_an_uninspectable_link_says_so(self) -> None:
        (self.store / "in").chmod(0)
        for pattern, link in (
            (str(self.library / "[l]ocked.mkv"), self.locked_link),
            (str(self.loop / "[l]oop.mkv"), self.loop_link),
        ):
            for command in (("plan",), ("encode", "--dry-run")):
                argv = (*command, pattern)
                with self.subTest(argv=argv):
                    self.messages.clear()
                    result, scanned = self._run(*argv)
                    self.assertEqual(result.exit_code, 1, result.output)
                    self.assertEqual(scanned, [])
                    said = " ".join(self.messages)
                    self.assertIn("could not be read", said)
                    self.assertNotIn("does not exist", said)
                    self.assertIn(str(link), said)

    def test_scan_movies_reaches_the_database_with_an_unfollowable_link(self) -> None:
        (self.store / "in").chmod(0)
        connection = db.connect(self.root / "scan.db")
        try:
            with (
                patch.object(scan, "process_movie", return_value=(None, "unreadable")),
                patch("shrinkray.engine.scan.log_warning"),
            ):
                # the walk's reconcile inspects dot-directories under the root
                scan.scan_movies(
                    self.library,
                    config_helper.Conf(),
                    connection=connection,
                    files=[],
                    walked=True,
                    workers=1,
                )
                # the explicit file's reconcile checks whether it still exists
                scan.scan_movies(
                    self.library,
                    config_helper.Conf(),
                    connection=connection,
                    files=[self.locked_link],
                    walked=False,
                    workers=1,
                )
        finally:
            connection.close()

    def test_find_movies_names_a_bad_link_once_when_the_walk_lists_it_twice(self) -> None:
        (self.store / "in").chmod(0)
        with (
            patch.object(scan, "_walk_movies", return_value=[self.locked_link, self.locked_link]),
            patch("shrinkray.engine.scan.log_warning") as warning,
        ):
            self.assertEqual(scan.find_movies(self.library, self.extensions), [])
        warning.assert_called_once()

    def test_control_characters_in_names_are_escaped(self) -> None:
        folder = self.root / "odd"
        folder.mkdir()
        ok = folder / "ok.mkv"
        ok.write_bytes(b"x")
        link = folder / "evil\nINJECTED\x1b[31m.mkv"
        try:
            link.symlink_to(link)
        except (OSError, UnicodeError):
            self.skipTest("the filesystem takes no such name")
        for argv, code, scanned in (
            (("encode", str(folder)), 0, [[ok]]),
            (("plan", str(folder)), 0, [[ok]]),
            (("plan", str(link)), 1, []),
        ):
            with self.subTest(argv=argv):
                self.messages.clear()
                result, got = self._run(*argv)
                self.assertEqual(result.exit_code, code, result.output)
                self.assertEqual(got, scanned)
                self.assertTrue(self.messages, result.output)
                for message in self.messages:
                    self.assertNotIn("\n", message)
                    self.assertNotIn("\x1b", message)
                self.assertTrue(
                    any("\\x0a" in message and "\\x1b" in message for message in self.messages),
                    self.messages,
                )
        (self.store / "in").chmod(0)
        argument = str(self.store / "in" / "evil\nINJECTED\x1b32m.mkv")
        with (
            patch("shrinkray.engine.scan.log_warning") as warning,
            self.assertRaises(FileNotFoundError) as raised,
        ):
            scan.resolve_input_paths(argument, self.extensions)
        self.assertNotIn("\n", str(raised.exception))
        self.assertNotIn("\x1b", str(raised.exception))
        self.assertIn("\\x0a", str(raised.exception))
        self.assertIn("\\x1b", str(raised.exception))
        warning.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestInputShapes(unittest.TestCase):
    """Issue #123: the Mode A contract is "a file, a folder, or a glob".

    All three shapes must resolve to the same movie list, because the one-shot
    mode exists for the single stubborn file and a quoted glob arrives
    unexpanded on Windows. Real tempfile directories throughout: a fictional
    path is absolute on Windows and relative on Linux, so resolve() differs.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.movies = self.root / "movies"
        self.nested = self.movies / "Matrix"
        self.nested.mkdir(parents=True)
        self.one = self.nested / "one.mkv"
        self.one.write_bytes(b"x")
        self.two = self.movies / "two.mp4"
        self.two.write_bytes(b"y")
        (self.nested / "poster.jpg").write_bytes(b"z")
        self.extensions = [".mkv", ".mp4"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_single_file_is_one_movie(self) -> None:
        """The case the one-shot mode exists for: one stubborn file."""
        _root, found, _walked = scan.resolve_input_paths(str(self.one), self.extensions)
        self.assertEqual(found, [self.one.resolve()])

    def test_a_folder_walks_recursively(self) -> None:
        """A folder behaves as before: every movie under it."""
        _root, found, _walked = scan.resolve_input_paths(str(self.movies), self.extensions)
        self.assertEqual(found, sorted([self.one.resolve(), self.two.resolve()]))

    def test_a_glob_matches_every_file_it_names(self) -> None:
        """A quoted glob arrives unexpanded, so the CLI must expand it."""
        pattern = str(self.movies / "*.mp4")
        _root, found, _walked = scan.resolve_input_paths(pattern, self.extensions)
        self.assertEqual(found, [self.two.resolve()])

    def test_a_recursive_glob_reaches_nested_movies(self) -> None:
        pattern = str(self.movies / "**" / "*.mkv")
        _root, found, _walked = scan.resolve_input_paths(pattern, self.extensions)
        self.assertEqual(found, [self.one.resolve()])

    def test_a_glob_matching_nothing_is_an_error(self) -> None:
        """Silently doing nothing is the failure mode this refuses."""
        pattern = str(self.movies / "*.avi")
        with self.assertRaises(FileNotFoundError) as raised:
            scan.resolve_input_paths(pattern, self.extensions)
        self.assertIn("matched no movie file", str(raised.exception))

    def test_a_missing_path_is_an_error(self) -> None:
        with self.assertRaises(FileNotFoundError):
            scan.resolve_input_paths(str(self.root / "nope"), self.extensions)

    def test_a_glob_keeps_the_pattern_directory_as_category_root(self) -> None:
        """A glob over one folder groups like a directory scan would.

        The category is derived from the root, so the root must be the pattern's
        leading literal directory, not the filesystem root.
        """
        pattern = str(self.movies / "*.mp4")
        root, _found, _walked = scan.resolve_input_paths(pattern, self.extensions)
        self.assertEqual(root, self.movies.resolve())

    def test_the_output_directory_is_excluded_from_a_glob(self) -> None:
        """A glob must not re-encode the outputs a previous run produced."""
        out = self.root / "encoded"
        out.mkdir()
        (out / "done.mkv").write_bytes(b"o")
        pattern = str(self.root / "**" / "*.mkv")
        _root, found, _walked = scan.resolve_input_paths(pattern, self.extensions, exclude=out)
        self.assertIn(self.one.resolve(), found)
        self.assertNotIn((out / "done.mkv").resolve(), found)

    def test_a_non_movie_glob_match_is_ignored(self) -> None:
        """The extension decides, so a glob naming a poster keeps only movies."""
        pattern = str(self.nested / "*")
        _root, found, _walked = scan.resolve_input_paths(pattern, self.extensions)
        self.assertEqual(found, [self.one.resolve()])

    def test_the_glob_shape_rule(self) -> None:
        """Issue #839: one predicate decides which arguments are globs."""
        self.assertTrue(scan.is_glob_argument(str(self.movies / "*.mkv")))
        self.assertTrue(scan.is_glob_argument(str(self.movies / "?wo.mp4")))
        self.assertTrue(scan.is_glob_argument(str(self.movies / "[T]wo.mp4")))
        # a bracket is legal in a literal file or folder name (issue #200)
        bracketed_file = self.movies / "[2024] film.mkv"
        bracketed_file.write_bytes(b"x")
        self.assertFalse(scan.is_glob_argument(str(bracketed_file)))
        bracketed_dir = self.movies / "[extras]"
        bracketed_dir.mkdir()
        self.assertFalse(scan.is_glob_argument(str(bracketed_dir)))
        self.assertFalse(scan.is_glob_argument(str(self.one)))
        self.assertFalse(scan.is_glob_argument(str(self.movies)))


class TestStatelessModeA(unittest.TestCase):
    """Issue #125: a one-shot run must not create a database it never asked for.

    The CLI opened metadata.db unconditionally, so a stranger encoding one file got a
    database as a side effect plus plan-cache behaviour that made the run depend on
    prior state. The database is opt-in now: no --db, no database, and the scan is
    given connection=None (which the engine already supports).
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.movie = self.root / "one.mkv"
        self.movie.write_bytes(b"x" * 8)
        # the file reads as COMPLETE (issue #437): these tests' subject is the
        # database-free one-shot form, not stability - age the fixture past
        # STABLE_MIN_AGE so the real seam does not hold the run
        old = time.time() - 120
        os.utime(self.movie, (old, old))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, *argv: str) -> int:
        """Runs the CLI in the temp dir and returns its exit code."""
        from typer.testing import CliRunner

        runner = CliRunner()
        previous = os.getcwd()
        os.chdir(self.root)
        # the scan/plan preflight (#194) demands ffprobe, which CI does not
        # have: these tests exercise the database behavior, not the preflight.
        # process_movie returns a full row (scan's grouping reads category)
        record = {
            "category": "C",
            "name": "one.mkv",
            "duration": "00:00:01",
            "size": 8,
            "codec": "h264",
            "bitrate": None,
            "aspect_ratio": None,
            "dimensions": {"width": 1920, "height": 1080},
            "compression_rate": 2.5,
            "fps": None,
            "crop": False,
            "hdr": False,
            "other_codecs": "",
            "audio_languages": "",
        }
        with (
            patch("shrinkray.service.shutil.which", return_value="ffprobe"),
            patch("shrinkray.engine.scan.process_movie", return_value=(record, None)),
        ):
            try:
                return runner.invoke(app, list(argv)).exit_code
            finally:
                os.chdir(previous)

    def test_a_stateless_plan_creates_no_database(self) -> None:
        with (
            patch("shrinkray.engine.plan.plan_quality", return_value=_skipped_plan(self.movie)),
            patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
            patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
            patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
        ):
            self._run("plan", str(self.movie))
        self.assertFalse((self.root / "metadata.db").exists())

    def test_a_stateless_plan_passes_no_db_file_to_the_engine(self) -> None:
        """No database means no plan cache: the engine gets db_file=None."""
        with (
            patch(
                "shrinkray.engine.plan.plan_quality", return_value=_skipped_plan(self.movie)
            ) as fake,
            patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
            patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
            patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
            patch("shrinkray.service.shutil.which", return_value="ffprobe"),
        ):
            self._run("plan", str(self.movie))
        self.assertIsNone(fake.call_args.kwargs["db_file"])


def _skipped_plan(movie: Path) -> "object":
    """Builds a skipped plan result for the mocked plan command."""
    from shrinkray.engine.plan import QualityResult

    return QualityResult(
        input=movie,
        output=movie,
        success=False,
        skipped_reason="below min size",
        error="skipped: below min size",
        input_size=movie.stat().st_size,
        output_size=movie.stat().st_size,
    )


class TestEncodeInPlace(unittest.TestCase):
    """Issue #124: the one-shot encode lands in the source's own path.

    The output directory used to be a required positional, so a one-shot run always
    produced a second copy in a second directory - the duplication the product
    excludes, and an output directory the operator never wanted to name. Omitting it
    now encodes in place: the verified output takes the source's path and the
    original is renamed aside and kept. Naming one keeps today's behaviour.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = self.root / "movies"
        self.library.mkdir()
        self.movie = self.library / "one.mkv"
        self.movie.write_bytes(b"x" * 100)
        # the stability constants are patched to 0 in _encode (issue #437):
        # these tests' subject is the in-place encode, not stability - the real
        # seam runs instantly, no test sleeps

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _encode(self, *argv: str) -> "object":
        """Runs encode with the engine faked to write a smaller output."""
        from shrinkray.engine.plan import QualityResult

        def fake_encode(movie, output, **kwargs):
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            Path(output).write_bytes(b"y" * 50)
            return QualityResult(
                input=Path(movie),
                output=Path(output),
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.0,
                input_size=100,
                output_size=50,
            )

        from typer.testing import CliRunner

        runner = CliRunner()
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            from shrinkray.engine import watch as watch_mod

            with (
                patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=fake_encode),
                patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
                patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
                patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
                # CI has no ffprobe; the encode preflight (#194) must pass
                patch("shrinkray.service.shutil.which", return_value="ffprobe"),
                # the stability constants (issue #437): the real seam runs
                # instantly - no test sleeps
                patch.object(watch_mod, "STABLE_MIN_AGE", 0.0),
                patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
            ):
                return runner.invoke(app, list(argv))
        finally:
            os.chdir(previous)

    def test_an_omitted_output_dir_encodes_in_place(self) -> None:
        """The criterion: no second argument, the source's path holds the encode."""
        result = self._encode("encode", str(self.library), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.movie.read_bytes(), b"y" * 50)

    def test_the_original_is_retained_beside_the_source(self) -> None:
        """The source is never deleted: it is renamed aside and kept."""
        from shrinkray.replace import retained_path_for

        result = self._encode("encode", str(self.library), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        retained = retained_path_for(self.movie)
        self.assertTrue(retained.exists(), "the original was not retained")
        self.assertEqual(retained.read_bytes(), b"x" * 100)

    def test_no_second_copy_is_left_behind(self) -> None:
        """In place means one file, not a source plus an output elsewhere."""
        result = self._encode("encode", str(self.library), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        left = sorted(p.name for p in self.library.iterdir() if p.is_file())
        self.assertEqual(len(left), 2, f"expected source+original only, got {left}")

    def test_the_working_directory_is_removed(self) -> None:
        """The in-place staging directory must not litter the library."""
        result = self._encode("encode", str(self.library), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        leftovers = [p.name for p in self.library.iterdir() if p.name.startswith(".shrinkray-")]
        self.assertEqual(leftovers, [], "the staging directory was left behind")

    def test_an_explicit_output_dir_still_writes_there(self) -> None:
        """The regression guard: naming an output directory keeps today's behaviour."""
        out = self.root / "encoded"
        result = self._encode("encode", str(self.library), str(out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue((out / "one.mkv").exists(), "the output was not written")
        self.assertEqual(self.movie.read_bytes(), b"x" * 100, "the source was touched")

    def test_a_source_that_vanishes_around_the_swap_leaves_the_staging_copy(self) -> None:
        """Issue #915: when the source is removed after stage moved the encode
        into the staging name, the staging copy survives the run's working
        directory and waits for recovery."""
        from shrinkray import replace

        def vanishes(source: Path, staged: Path) -> Path:
            source.unlink()
            raise replace.SwapError("the source vanished")

        with patch("shrinkray.service.swap_into_library", side_effect=vanishes):
            result = self._encode("encode", str(self.library), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse(self.movie.exists())
        staged = replace.staging_path_for(self.movie)
        self.assertEqual(staged.read_bytes(), b"y" * 50)
        with self.assertRaises(replace.StagingOnly):
            replace.recover(self.movie)


class TestEncodeTwoFolderMirrorsTheLibrary(unittest.TestCase):
    """Issue #837: the two-folder mode writes each encode at its
    library-relative path below the output folder — the mirrored layout the
    resident jobs already use (#775/#828) — so same-named files never share
    one output path, a not-smaller result unlinks only its own output, and a
    file already at a mirrored target is kept, never overwritten
    (--overwrite overrides; invariant 3)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = self.root / "lib"
        (self.library / "A").mkdir(parents=True)
        (self.library / "B").mkdir()
        self.movie_a = self.library / "A" / "x.mkv"
        self.movie_b = self.library / "B" / "x.mkv"
        self.movie_a.write_bytes(b"a" * 100)
        self.movie_b.write_bytes(b"b" * 100)
        self.out = self.root / "out"
        # the skip/refusal reports the run printed (loguru writes stderr,
        # which CliRunner does not capture): captured through the suite's
        # standard seam, __main__'s log/log_error
        self.messages: list[str] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _default_fake(movie, output, **kwargs):
        """Writes a per-source output and reports a successful encode."""
        from shrinkray.engine.plan import QualityResult

        source = Path(movie)
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"enc:{source.parent.name}/{source.name}".encode())
        return QualityResult(
            input=source,
            output=target,
            success=True,
            chosen_crf=20,
            achieved_vmaf=96.0,
            input_size=source.stat().st_size,
            output_size=target.stat().st_size,
            encode_seconds=60.0,
        )

    def _encode(self, *argv: str, fake=None) -> "object":
        """Runs encode with the engine faked to write a per-source output.

        Returns (result, calls): the CliRunner result and the movie paths the
        engine was handed, so a test can tell an encode from a skip.
        """
        engine_fake = fake or self._default_fake
        calls: list[Path] = []
        self.messages = []

        def recording_fake(movie, output, **kwargs):
            calls.append(Path(movie))
            return engine_fake(movie, output, **kwargs)

        def recording_message(message, *args, **kwargs):
            self.messages.append(str(message))

        runner = CliRunner()
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            from shrinkray.engine import watch as watch_mod

            with (
                patch(
                    "shrinkray.engine.pipeline.encode_with_quality",
                    side_effect=recording_fake,
                ),
                patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
                patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
                patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
                patch("shrinkray.service.shutil.which", return_value="ffprobe"),
                patch("shrinkray.__main__.log", side_effect=recording_message),
                patch("shrinkray.__main__.log_error", side_effect=recording_message),
                patch("shrinkray.service.log", side_effect=recording_message),
                patch("shrinkray.service.log_error", side_effect=recording_message),
                # the stability constants (issue #437): the real seam runs
                # instantly - no test sleeps
                patch.object(watch_mod, "STABLE_MIN_AGE", 0.0),
                patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0),
            ):
                result = runner.invoke(app, list(argv))
        finally:
            os.chdir(previous)
        return result, calls

    def test_two_folder_encodes_to_mirrored_paths(self) -> None:
        """Two same-named sources in different folders each keep their own
        output at the source's library-relative path (issue #837)."""
        result, _calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"enc:A/x.mkv", result.output)
        self.assertEqual((self.out / "B" / "x.mkv").read_bytes(), b"enc:B/x.mkv", result.output)

    def test_two_folder_a_not_smaller_encode_keeps_the_earlier_output(self) -> None:
        """A not-smaller encode unlinks only its own mirrored path; the first
        file's output survives (issue #837: the flat name let the gate delete
        another file's encode)."""
        from shrinkray.engine.plan import QualityResult

        def fake(movie, output, **kwargs):
            source = Path(movie)
            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.parent.name == "B":
                target.write_bytes(b"grown")
                # the engine's not-smaller gate: write, then unlink
                # (engine/pipeline.py encode_with_quality)
                target.unlink()
                return QualityResult(
                    input=source,
                    output=target,
                    success=False,
                    skipped_reason="output not smaller",
                    error="skipped: the encode did not shrink the file (100 -> 5 bytes)",
                    input_size=source.stat().st_size,
                    output_size=source.stat().st_size,
                )
            target.write_bytes(b"enc:A/x.mkv")
            return QualityResult(
                input=source,
                output=target,
                success=True,
                chosen_crf=20,
                achieved_vmaf=96.0,
                input_size=100,
                output_size=11,
            )

        result, _calls = self._encode(
            "encode", str(self.library), str(self.out), "--quality", fake=fake
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"enc:A/x.mkv", result.output)
        self.assertFalse(
            (self.out / "B" / "x.mkv").exists(),
            "B's own output survived its not-smaller gate",
        )

    def test_two_folder_a_replaced_source_is_re_decided(self) -> None:
        """With --db, a source replaced since its encode (another release,
        same running time) is not "already encoded": the layout makes
        finished_movies compare the source's size with the one the encode was
        made from (issue #837's second hazard), and the earlier output at the
        mirrored target is kept."""
        db_file = self.root / "metadata.db"
        from shrinkray import service

        connection = db.connect(db_file)
        try:
            file_id = service.ensure_file_row(connection, self.movie_a)
            db.add_encode(
                connection,
                file_id,
                "VMAF>95",
                "svt_av1",
                self.movie_a.stat().st_size,
                50,
                50.0,
                output_file=str(self.out / "A" / "x.mkv"),
            )
        finally:
            connection.close()
        (self.out / "A").mkdir(parents=True)
        (self.out / "A" / "x.mkv").write_bytes(b"o" * 50)
        self.movie_a.write_bytes(b"z" * 105)  # another release, same running time
        result, calls = self._encode(
            "encode", str(self.library), str(self.out), "--db", str(db_file), "--quality"
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("already encoded", "\n".join(self.messages), result.output)
        self.assertIn("changed since its encode", "\n".join(self.messages))
        self.assertIn("kept, never overwritten", "\n".join(self.messages))
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"o" * 50, result.output)
        self.assertNotIn(self.movie_a, calls, "the replaced source was re-encoded")

    def test_two_folder_occupied_target_is_kept(self) -> None:
        """A file already at the mirrored target is kept, never overwritten
        or unlinked implicitly (invariant 3, the resident occupied-target
        rule #775); the skip says so (issue #837, the db-less run)."""
        (self.out / "A").mkdir(parents=True)
        (self.out / "A" / "x.mkv").write_bytes(b"keep me")
        result, calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"keep me", result.output)
        self.assertIn("kept, never overwritten", "\n".join(self.messages))
        self.assertNotIn(self.movie_a, calls, "the occupied target was re-encoded")
        self.assertEqual((self.out / "B" / "x.mkv").read_bytes(), b"enc:B/x.mkv", result.output)

    def test_two_folder_occupied_target_is_kept_with_a_db(self) -> None:
        """With a database the resident occupied-target rule runs in full:
        a file at the mirrored target that no encode row claims (the first,
        db-less run wrote it) is named and kept (issue #837)."""
        # the first run is db-less: the outputs land, no encode rows exist
        result, _calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"enc:A/x.mkv", result.output)
        # the second run opens a database: the file at the mirrored target is
        # not any row's recorded output, and it is kept
        db_file = self.root / "metadata.db"
        second, second_calls = self._encode(
            "encode", str(self.library), str(self.out), "--db", str(db_file), "--quality"
        )
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"enc:A/x.mkv", second.output)
        self.assertIn("never overwritten", "\n".join(self.messages))
        self.assertEqual(second_calls, [], "an occupied target was re-encoded")

    def _truncating(self, movie, output, **kwargs):
        """The engine's truncated or failed encode: it returns the failure and
        leaves the file it wrote (engine/pipeline.py `_encode_with_command`)."""
        from shrinkray.engine.plan import QualityResult

        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_bytes(b"half")
        return QualityResult(
            input=Path(movie),
            output=Path(output),
            success=False,
            error="output is truncated (duration mismatch)",
            input_size=100,
        )

    def test_two_folder_a_failed_encode_leaves_nothing_and_is_retried(self) -> None:
        """A failed encode's file must not stand at the output name: the next
        run would keep it as the finished output and never encode the file."""
        first, _calls = self._encode(
            "encode", str(self.library), str(self.out), "--quality", fake=self._truncating
        )
        self.assertEqual(first.exit_code, 1, first.output)
        left = [p for p in self.out.rglob("*") if p.is_file() and p.suffix == ".mkv"]
        self.assertEqual(left, [], "a failed encode left its file")
        second, calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertEqual(calls, [self.movie_a, self.movie_b])

    def test_two_folder_a_killed_encode_is_retried(self) -> None:
        """A hard kill cannot clean up. What it leaves is under ShrinkRay's
        partial name, so the next run removes it and encodes the file."""

        def killed(movie, output, **kwargs):
            self._truncating(movie, output)
            raise KeyboardInterrupt  # stands for the kill: nothing after it runs

        with patch("shrinkray.__main__.settle_partial"):
            self._encode("encode", str(self.movie_a), str(self.out), "--quality", fake=killed)
        self.assertFalse((self.out / "x.mkv").exists(), "a half-written file has the final name")
        self.assertEqual(len(list(self.out.glob(".shrinkray-partial-*"))), 1)
        again, calls = self._encode("encode", str(self.movie_a), str(self.out), "--quality")
        self.assertEqual(again.exit_code, 0, again.output)
        self.assertEqual(calls, [self.movie_a])
        self.assertEqual((self.out / "x.mkv").read_bytes(), b"enc:A/x.mkv")
        self.assertEqual(list(self.out.glob(".shrinkray-partial-*")), [])

    def test_two_folder_a_file_that_appears_during_the_encode_is_kept(self) -> None:
        """The search and the encode take hours: a file that takes the output
        name meanwhile is not ShrinkRay's to replace, and the database must
        not claim it as the encode."""
        db_file = self.root / "metadata.db"

        def intruded(movie, output, **kwargs):
            result = self._default_fake(movie, output)
            (self.out / "x.mkv").write_bytes(b"theirs")
            return result

        result, _calls = self._encode(
            "encode",
            str(self.movie_a),
            str(self.out),
            "--db",
            str(db_file),
            "--quality",
            fake=intruded,
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "x.mkv").read_bytes(), b"theirs")
        self.assertIn("appeared at the output path", "\n".join(self.messages))
        self.assertIn("skipped 1", result.output)
        connection = db.connect(db_file)
        try:
            row = connection.execute("SELECT output_file, outcome FROM encodes").fetchone()
        finally:
            connection.close()
        self.assertIsNone(row["output_file"])
        self.assertEqual(row["outcome"], "discarded")

    def test_two_folder_replace_swaps_from_the_mirrored_output(self) -> None:
        """`--replace` with an output folder: each source holds its own encode,
        its original is kept, and the swap leaves no copy behind."""
        result, _calls = self._encode(
            "encode", str(self.library), str(self.out), "--replace", "--quality"
        )
        self.assertEqual(result.exit_code, 0, result.output)
        for folder, original in (("A", b"a" * 100), ("B", b"b" * 100)):
            encode = f"enc:{folder}/x.mkv".encode()
            source = self.library / folder / "x.mkv"
            self.assertEqual(source.read_bytes(), encode)
            self.assertEqual(source.with_name("x.mkv.shrinkray-original").read_bytes(), original)
        self.assertEqual([p for p in self.out.rglob("*") if p.suffix == ".mkv"], [])

    def test_two_folder_a_replace_whose_swap_failed_is_retried(self) -> None:
        """The encode must not reach its output name before the swap: a
        declined or killed swap would leave it there, and the next run would
        keep it and never touch the source again."""
        from shrinkray.replace import SwapError

        db_file = str(self.root / "metadata.db")
        for case, (movie, extra, failure) in {
            "disk full": (self.movie_a, [], SwapError("no space left on device")),
            "killed, with a database": (self.movie_b, ["--db", db_file], KeyboardInterrupt()),
        }.items():
            command = ["encode", str(movie), str(self.out), "--replace", "--quality", *extra]
            original = movie.read_bytes()
            with self.subTest(case=case):
                with (
                    patch("shrinkray.service.stage_for_swap", side_effect=failure),
                    # a kill runs no cleanup
                    patch("shrinkray.__main__.settle_partial"),
                ):
                    self._encode(*command)
                self.assertEqual(movie.read_bytes(), original)
                self.assertFalse((self.out / "x.mkv").exists())
                again, calls = self._encode(*command)
                self.assertEqual(again.exit_code, 0, again.output)
                self.assertEqual(calls, [movie])
                self.assertEqual(movie.read_bytes(), f"enc:{movie.parent.name}/x.mkv".encode())
                self.assertEqual([p for p in self.out.rglob("*") if p.suffix == ".mkv"], [])

    def test_two_folder_replace_leaves_a_file_at_the_output_name_alone(self) -> None:
        """`--replace` writes nothing at the output name, so a file there is
        neither in the way nor touched."""
        self.out.mkdir()
        (self.out / "x.mkv").write_bytes(b"theirs")
        result, calls = self._encode(
            "encode", str(self.movie_a), str(self.out), "--replace", "--quality"
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(calls, [self.movie_a])
        self.assertEqual(self.movie_a.read_bytes(), b"enc:A/x.mkv")
        self.assertEqual((self.out / "x.mkv").read_bytes(), b"theirs")

    def test_two_folder_the_mirrored_folder_is_held_during_the_encode(self) -> None:
        """`encode lib out` and `encode lib/A/x.mkv out/A` write the same file:
        a run that held only its own output folder let the second one remove
        the first one's running encode."""
        from shrinkray.engine.lock import EncodeBusyError, guard_encodes

        refused: list[Path] = []

        def contended(movie, output, **kwargs):
            for folder in (self.out, Path(output).parent):
                try:
                    with guard_encodes(folder, holder="other"):
                        pass
                except EncodeBusyError:
                    refused.append(folder)
            return self._default_fake(movie, output)

        for extra in ([], ["--replace"]):
            with self.subTest(extra=extra):
                refused.clear()
                result, _calls = self._encode(
                    "encode", str(self.library), str(self.out), "--quality", *extra, fake=contended
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(
                    refused, [self.out, self.out / "A", self.out, self.out / "B"], result.output
                )
                for output in self.out.rglob("*.mkv"):
                    output.unlink()

    def test_two_folder_a_bracket_pattern_mirrors_below_its_literal_folder(self) -> None:
        """A pattern with `[` but no `*` took the pattern itself as the
        library root, and every file was refused as outside it."""
        result, calls = self._encode(
            "encode", str(self.library / "[AB]" / "x.mkv"), str(self.out), "--quality"
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(calls, [self.movie_a, self.movie_b])
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"enc:A/x.mkv")
        self.assertEqual((self.out / "B" / "x.mkv").read_bytes(), b"enc:B/x.mkv")

    def test_two_folder_a_linked_source_lands_where_the_library_shows_it(self) -> None:
        """A link in the library to a file on another disk: the scan hands on
        the real path, which is not below the library. The output goes to the
        link's own place in the library."""
        disk = self.root / "disk2"
        (disk / "C").mkdir(parents=True)
        (disk / "y.mkv").write_bytes(b"y" * 100)
        (disk / "C" / "z.mkv").write_bytes(b"z" * 100)
        try:
            (self.library / "A" / "linked.mkv").symlink_to(disk / "y.mkv")
            (self.library / "C").symlink_to(disk / "C", target_is_directory=True)
            # a link to itself somewhere in the library is nobody's source
            (self.library / "loop").symlink_to(self.library / "loop")
        except OSError:
            self.skipTest("this platform does not let the test create symbolic links")
        for argument, output, encode in (
            (self.library, "A/linked.mkv", b"enc:disk2/y.mkv"),
            (self.library / "*" / "z.mkv", "C/z.mkv", b"enc:C/z.mkv"),
            (self.library / "[C]" / "z.mkv", "C/z.mkv", b"enc:C/z.mkv"),
        ):
            with self.subTest(argument=argument):
                (self.out / output).unlink(missing_ok=True)
                result, _calls = self._encode("encode", str(argument), str(self.out), "--quality")
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual((self.out / output).read_bytes(), encode, self.messages)

    def test_two_folder_a_link_never_leads_the_output_to_a_hidden_place(self) -> None:
        """The scan ignores dot folders and other file types. A second link to
        the same file there, or a file kept there, is not where the library
        shows the film."""
        hidden = self.library / ".trash"
        hidden.mkdir()
        disk = self.root / "disk2"
        disk.mkdir()
        for name in ("p.mkv", "q.mkv"):
            (disk / name).write_bytes(name.encode() * 20)
        (hidden / "kept.mkv").write_bytes(b"k" * 100)
        try:
            (hidden / "p.mkv").symlink_to(disk / "p.mkv")
            (self.library / "A" / "p-film.mkv").symlink_to(disk / "p.mkv")
            (self.library / "A" / "q.bak").symlink_to(disk / "q.mkv")
            (self.library / "A" / "q-film.mkv").symlink_to(disk / "q.mkv")
            (self.library / "A" / "stored.mkv").symlink_to(hidden / "kept.mkv")
            # a second name of a film the library shows anyway
            (self.library / "A" / "again.mkv").symlink_to(self.movie_b)
        except OSError:
            self.skipTest("this platform does not let the test create symbolic links")
        for argument in (self.library, self.library / "**" / "*.mkv"):
            with self.subTest(argument=argument):
                shutil.rmtree(self.out, ignore_errors=True)
                result, _calls = self._encode("encode", str(argument), str(self.out), "--quality")
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(
                    sorted(p.relative_to(self.out).as_posix() for p in self.out.rglob("*.*")),
                    ["A/p-film.mkv", "A/q-film.mkv", "A/stored.mkv", "A/x.mkv", "B/x.mkv"],
                )

    def test_two_folder_a_link_keeps_the_container_of_its_file(self) -> None:
        """The engine picks the container by the source's own extension, and
        `--replace` puts the result at the source's own path. The added
        extension never takes the place of another file."""
        disk = self.root / "disk2"
        disk.mkdir()
        (disk / "real.mp4").write_bytes(b"r" * 100)
        (self.library / "A" / "film.mp4").write_bytes(b"f" * 100)
        try:
            (self.library / "A" / "film.mkv").symlink_to(disk / "real.mp4")
        except OSError:
            self.skipTest("this platform does not let the test create symbolic links")
        config = self.root / "both.json"
        config.write_text('{"file": {"extensions": [".mkv", ".mp4"]}}', encoding="utf-8")
        written: list[str] = []

        def fake(movie, output, **kwargs):
            written.append(Path(output).suffix)
            return self._default_fake(movie, output)

        for extra in ([], ["--replace"]):
            with self.subTest(extra=extra):
                written.clear()
                result, calls = self._encode(
                    "encode",
                    str(self.library / "A"),
                    str(self.out),
                    "--quality",
                    "--config",
                    str(config),
                    *extra,
                    fake=fake,
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual([movie.suffix for movie in calls], written)
                self.assertIn(".mp4", written)
                if not extra:
                    for output, encode in (
                        ("film.mkv.mp4", b"enc:disk2/real.mp4"),
                        ("film.mp4", b"enc:A/film.mp4"),
                    ):
                        self.assertEqual((self.out / output).read_bytes(), encode)

    def test_two_folder_a_named_link_lands_under_its_own_name(self) -> None:
        """All three argument shapes agree on the output's name."""
        store = self.root / "store"
        store.mkdir()
        (store / "abc123.mkv").write_bytes(b"s" * 100)
        link = self.library / "A" / "film.mkv"
        try:
            link.symlink_to(store / "abc123.mkv")
        except OSError:
            self.skipTest("this platform does not let the test create symbolic links")
        result, _calls = self._encode("encode", str(link), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual([p.name for p in self.out.iterdir() if p.suffix != ".lock"], ["film.mkv"])

    def test_two_folder_a_pattern_guards_its_folder_without_a_wildcard(self) -> None:
        """That folder is the library the output mirrors. An output folder in
        it could be one the pattern takes a source from."""
        film = self.library / "A" / "B" / "x.mkv"
        film.parent.mkdir()
        film.write_bytes(b"a film")
        for pattern, output in (
            ("lib/*/**/*.mkv", self.library / "A"),
            ("lib/[AB]/x.mkv", self.library / "A"),
            ("li*/**/*.mkv", self.out),
        ):
            with self.subTest(pattern=pattern), self._probed_as("av1"):
                _result, calls = self._encode(
                    "encode", pattern, str(output), "--quality", "--overwrite"
                )
                self.assertEqual(calls, [])
                self.assertIn("inside the library", "\n".join(self.messages))
        self.assertEqual(film.read_bytes(), b"a film")
        result, _calls = self._encode("encode", "lib/*/x.mkv", str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"enc:A/x.mkv")

    def test_two_folder_a_looping_link_costs_only_its_own_files(self) -> None:
        """Before Python 3.13 resolving one raises a RuntimeError."""
        self.out.mkdir()
        try:
            (self.out / "A").symlink_to(self.out / "A")
            (self.library / "loop").symlink_to(self.library / "loop")
        except OSError:
            self.skipTest("this platform does not let the test create symbolic links")
        for argument in (str(self.library), "lib/*/x.mkv"):
            with self.subTest(argument=argument):
                (self.out / "B" / "x.mkv").unlink(missing_ok=True)
                result, calls = self._encode("encode", argument, str(self.out), "--quality")
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn("skipped 0, failed 1", result.output)
                self.assertEqual([movie.parent.name for movie in calls], ["B"])

    def test_two_folder_a_kill_between_link_and_unlink_leaves_a_usable_output(self) -> None:
        """The output then still has its partial name too: a second name of
        ShrinkRay's own, not a link to somebody's file."""
        from shrinkray import service

        self.out.mkdir()
        target = self.out / "x.mkv"
        partial = service.partial_output_path(target)
        partial.write_bytes(b"a finished encode")
        try:
            os.link(partial, target)
        except OSError:
            self.skipTest("this platform does not let the test create hard links")
        encode = ("encode", str(self.movie_a), str(self.out), "--quality")
        _result, calls = self._encode(*encode)
        self.assertEqual(calls, [])
        self.assertIn("already holds a file", "\n".join(self.messages))
        with self._probed_as("av1"):
            result, _calls = self._encode(*encode, "--overwrite")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(target.read_bytes(), b"enc:A/x.mkv")
        self.assertFalse(partial.exists())
        # with any other name the file is somebody's: it stays refused
        os.link(target, self.root / "elsewhere.mkv")
        with self._probed_as("av1"):
            _result, calls = self._encode(*encode, "--overwrite")
        self.assertEqual(calls, [])
        self.assertIn("is a hard link", "\n".join(self.messages))

    def test_two_folder_a_skipped_file_keeps_nothing_of_a_killed_run(self) -> None:
        """A kill can leave a whole encode under ShrinkRay's own names. A file
        that is skipped from then on never reaches the encode that would
        remove it, so every run that comes to the file does."""
        from shrinkray import service
        from shrinkray.engine.lock import guard_encodes
        from shrinkray.replace import staging_path_for

        # why the next run skips the file: finished, swapped in, or, without a
        # database, because a file stands at the output path
        for case, (database, extra) in enumerate(((True, []), (True, ["--replace"]), (False, []))):
            for name_left in (service.partial_output_path, staging_path_for):
                with self.subTest(database=database, extra=extra, left=name_left.__name__):
                    out = self.root / f"out-{case}-{name_left.__name__}"
                    library = self.root / f"lib-{case}-{name_left.__name__}"
                    source = library / "A" / "x.mkv"
                    source.parent.mkdir(parents=True)
                    source.write_bytes(b"a" * 100)
                    encode = ["encode", str(library), str(out), "--quality", *extra]
                    if database:
                        encode += ["--db", str(library.with_suffix(".db"))]
                    target = out / "A" / "x.mkv"
                    with patch("shrinkray.engine.pipeline.durations_match", return_value=True):
                        result, calls = self._encode(*encode)
                        self.assertEqual((result.exit_code, len(calls)), (0, 1), result.output)
                        finished = source if extra else target
                        if extra and name_left is staging_path_for:
                            continue  # --replace writes nothing at the output name
                        left = name_left(target)
                        left.parent.mkdir(exist_ok=True)
                        # another run may be writing it: its folder is taken
                        with guard_encodes(out, holder="another"):
                            left.write_bytes(b"a killed run's encode")
                            result, calls = self._encode(*encode)
                        self.assertEqual((result.exit_code, calls), (0, []), result.output)
                        self.assertTrue(left.exists())
                        result, calls = self._encode(*encode)
                    self.assertEqual((result.exit_code, calls), (0, []), result.output)
                    self.assertIn("skipped 1, failed 0", result.output)
                    self.assertFalse(left.exists())
                    self.assertEqual(finished.read_bytes(), b"enc:A/x.mkv")

    def test_two_folder_a_later_skip_does_not_disown_the_recorded_output(self) -> None:
        """An `--overwrite` that ends without a new output writes a newer row;
        the file at the output path is still this file's encode."""
        from shrinkray.engine.plan import QualityResult

        def not_smaller(movie, output, **kwargs):
            return QualityResult(
                input=Path(movie),
                output=Path(output),
                success=False,
                skipped_reason="output not smaller",
                input_size=Path(movie).stat().st_size,
            )

        encode = ("encode", str(self.movie_a), str(self.out), "--db", str(self.root / "m.db"))
        self._encode(*encode)
        with self._probed_as("av1"):
            _result, calls = self._encode(*encode, "--overwrite", fake=not_smaller)
        self.assertEqual(len(calls), 1)
        _result, calls = self._encode(*encode)
        self.assertEqual(calls, [])
        self.assertIn("matching this file's recorded encode", "\n".join(self.messages))
        # and a source replaced since that encode is still named as the reason
        self.movie_a.write_bytes(b"another film" * 20)
        _result, calls = self._encode(*encode)
        self.assertEqual(calls, [])
        self.assertIn("240 bytes now, 100 when encoded", "\n".join(self.messages))

    def test_two_folder_an_output_path_that_cannot_be_read_is_a_failure(self) -> None:
        """A name too long there, or a folder nobody may enter: no policy
        kept the file from being encoded, so the exit code says so."""
        target = self.out / "A" / "x.mkv"
        real_lstat = os.lstat

        def refusing(path, *args, **kwargs):
            if Path(path) == target:
                raise PermissionError(errno.EACCES, "permission denied")
            return real_lstat(path, *args, **kwargs)

        with patch("shrinkray.service.os.lstat", side_effect=refusing):
            result, calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("skipped 0, failed 1", result.output)
        self.assertEqual([movie.parent.name for movie in calls], ["B"])

    @unittest.skipIf(
        os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
        "needs a folder this user cannot enter",
    )
    def test_two_folder_a_closed_output_folder_costs_only_its_own_files(self) -> None:
        """The resume check asks for the recorded outputs before the first
        file. Before Python 3.14 `Path.is_file` raises for a folder that may
        not be entered, which ended the whole run."""
        encode = ("encode", str(self.library), str(self.out), "--db", str(self.root / "m.db"))
        result, calls = self._encode(*encode)
        self.assertEqual((result.exit_code, len(calls)), (0, 2), result.output)
        (self.out / "B" / "x.mkv").unlink()
        (self.out / "A").chmod(0)
        try:
            result, calls = self._encode(*encode)
        finally:
            (self.out / "A").chmod(0o755)
        self.assertEqual(calls, [self.movie_b], result.output)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("Encoded 1 file(s), skipped 0, failed 1", result.output)
        self.assertIn("cannot be inspected", "\n".join(self.messages))

    def test_two_folder_an_unusable_subfolder_leaves_no_parent_behind(self) -> None:
        deep = self.library / "C" / "bad"
        deep.mkdir(parents=True)
        (deep / "z.mkv").write_bytes(b"z" * 100)
        real_mkdir = Path.mkdir

        def refusing(path, *args, **kwargs):
            if path.name == "bad":
                real_mkdir(path.parent, parents=True, exist_ok=True)
                raise OSError(errno.EINVAL, "invalid argument")
            return real_mkdir(path, *args, **kwargs)

        with patch.object(Path, "mkdir", refusing):
            result, _calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["A", "B"])

    def test_two_folder_one_unusable_output_folder_does_not_end_the_run(self) -> None:
        """A folder the output filesystem refuses costs its own files: the
        others are encoded, and the run still ends with an error."""
        self.out.mkdir()
        (self.out / "A").write_bytes(b"a file where the folder should be")
        for extra in ([], ["--replace"]):
            with self.subTest(extra=extra):
                result, calls = self._encode(
                    "encode", str(self.library), str(self.out), "--quality", *extra
                )
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertEqual(calls, [self.movie_b])
                self.assertIn("Encoded 1 file(s), skipped 0, failed 1", result.output)
                self.assertIn("could not use", "\n".join(self.messages))
                self.assertEqual(self.movie_a.read_bytes(), b"a" * 100)
                (self.out / "B" / "x.mkv").unlink(missing_ok=True)

    def test_two_folder_one_busy_output_folder_does_not_end_the_run(self) -> None:
        from shrinkray.engine.lock import guard_encodes

        with guard_encodes(self.out / "A", holder="another"):
            result, calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(calls, [self.movie_b])
        self.assertIn("Encoded 1 file(s), skipped 1, failed 0", result.output)
        self.assertIn("another encoder", "\n".join(self.messages))

    def test_two_folder_a_busy_output_directory_ends_the_run(self) -> None:
        """Every file needs the output directory itself: nothing to go on with,
        whether the first file lands in it or in a folder below."""
        from shrinkray.engine.lock import guard_encodes

        for first in ("A/x.mkv", "0.mkv"):
            (self.library / first).write_bytes(b"0" * 100)
            with self.subTest(first=first), guard_encodes(self.out, holder="another"):
                result, calls = self._encode(
                    "encode", str(self.library), str(self.out), "--quality"
                )
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertEqual(calls, [])
                self.assertNotIn("not encoded", "\n".join(self.messages))

    def test_a_target_unreachable_skip_prints_the_measured_facts(self) -> None:
        """Issue #820: the CLI encode run prints the best probe's VMAF and CRF
        and the lower-target suggestion; no saving percentage or size factor."""
        from shrinkray.engine.plan import QualityResult

        def unreachable(movie, output, **kwargs):
            return QualityResult(
                input=Path(movie),
                output=Path(output),
                success=False,
                target_vmaf=96.0,
                chosen_crf=14,
                achieved_vmaf=95.5,
                skipped_reason="target unreachable",
                input_size=Path(movie).stat().st_size,
                output_size=Path(movie).stat().st_size,
                best_probe_crf=22,
                best_probe_vmaf=95.87,
            )

        result, _calls = self._encode(
            "encode", str(self.library), str(self.out), "--quality", fake=unreachable
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(
            "x.mkv: Skipped: target VMAF 96.0 unreachable. Best probe VMAF 95.87 at CRF 22. "
            "No size was measured at CRF 22. Set Required VMAF in shrinkray setup "
            "(or pass --target-vmaf) below 95.87 (for example 95.8), then run shrinkray "
            "plan or encode again to let ShrinkRay measure whether the file can be encoded.",
            result.output,
        )
        for line in result.output.splitlines():
            if "Skipped:" in line:
                for fabricated in ("%", "saved", "factor"):
                    self.assertNotIn(fabricated, line.lower())

    def test_a_cancelled_encode_still_prints_the_decided_skip_notes(self) -> None:
        """Round 2: a note for a skip already decided must not be lost when a
        later file stops the run."""
        import signal

        from shrinkray.engine.plan import QualityResult

        def fake(movie, output, **kwargs):
            source = Path(movie)
            if source.parent.name == "B":
                os.kill(os.getpid(), signal.SIGINT)
                return self._default_fake(movie, output, **kwargs)
            return QualityResult(
                input=source,
                output=Path(output),
                success=False,
                target_vmaf=96.0,
                chosen_crf=14,
                achieved_vmaf=95.5,
                skipped_reason="target unreachable",
                input_size=source.stat().st_size,
                output_size=source.stat().st_size,
                best_probe_crf=22,
                best_probe_vmaf=95.87,
            )

        sigs = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):
            sigs.append(signal.SIGHUP)
        saved = {s: signal.getsignal(s) for s in sigs}
        try:
            result, _calls = self._encode(
                "encode", str(self.library), str(self.out), "--quality", fake=fake
            )
        finally:
            for sig, handler in saved.items():
                signal.signal(sig, handler)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("x.mkv: Skipped: target VMAF 96.0 unreachable.", result.output)

    def test_two_folder_leaves_no_empty_folders(self) -> None:
        """A file that is not encoded, or swapped into the library, leaves
        nothing below the output folder. A folder that was there stays."""
        from shrinkray.engine.plan import QualityResult

        deep = self.library / "C" / "D"
        deep.mkdir(parents=True)
        (deep / "y.mkv").write_bytes(b"y" * 100)
        (self.out / "B").mkdir(parents=True)

        def skipped(movie, output, **kwargs):
            return QualityResult(
                input=Path(movie),
                output=Path(output),
                success=False,
                skipped_reason="resolution too low",
                input_size=100,
            )

        for extra, fake in (([], skipped), (["--replace"], None)):
            with self.subTest(extra=extra):
                result, calls = self._encode(
                    "encode", str(self.library), str(self.out), "--quality", *extra, fake=fake
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(len(calls), 3)
                self.assertEqual(list(self.out.rglob("*")), [self.out / "B"])

    def test_two_folder_an_encode_that_cannot_be_moved_is_a_failure(self) -> None:
        """Hours of work are gone: the run must not report success."""
        db_file = self.root / "metadata.db"
        broken = OSError(errno.EIO, "input/output error")
        for extra in ([], ["--overwrite"]):
            with (
                self.subTest(extra=extra),
                patch("shrinkray.service.os.link", side_effect=broken),
                patch("shrinkray.service.os.rename", side_effect=broken),
                patch("shrinkray.service.os.replace", side_effect=broken),
            ):
                result, _calls = self._encode(
                    "encode",
                    str(self.movie_a),
                    str(self.out),
                    "--db",
                    str(db_file),
                    "--quality",
                    *extra,
                )
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertIn("Encoded 0 file(s), skipped 0, failed 1", result.output)
                self.assertIn("could not be moved", "\n".join(self.messages))
                self.assertEqual([p.name for p in self.out.iterdir()], [])
                with contextlib.closing(db.connect(db_file)) as connection:
                    row = connection.execute(
                        "SELECT output_file, outcome FROM encodes ORDER BY id DESC"
                    ).fetchone()
                self.assertEqual((row["output_file"], row["outcome"]), (None, "discarded"))

    @contextlib.contextmanager
    def _probed_as(self, codec: str | None, seconds: "dict[Path, float] | None" = None):
        """ffprobe's answers: the codec of the file at the output path (None:
        unreadable) and the running times (every other file: 100 s)."""
        streams = [{"codec_type": "video", "codec_name": codec}]
        times = {path.resolve(): value for path, value in (seconds or {}).items()}

        def duration(path):
            return times.get(Path(path).resolve(), 100.0)

        with (
            patch("shrinkray.service.run_ffprobe", return_value={"streams": streams})
            if codec is not None
            else patch("shrinkray.service.run_ffprobe", side_effect=RuntimeError("bad file")),
            patch("shrinkray.service.probe_duration", side_effect=duration),
            patch("shrinkray.engine.pipeline.probe_duration_seconds", side_effect=duration),
        ):
            yield

    def _record(self, db_file: Path, movie: Path, output: Path) -> None:
        """Records `output` as the encode of `movie`."""
        from shrinkray import service

        with contextlib.closing(db.connect(db_file)) as connection:
            db.add_encode(
                connection,
                service.ensure_file_row(connection, movie),
                "VMAF>95",
                "svt_av1",
                100,
                output.stat().st_size,
                50.0,
                output_file=str(output.resolve()),
            )

    def test_two_folder_overwrite_keeps_an_av1_file_of_another_film(self) -> None:
        """AV1 alone does not prove an earlier output of this file: an in-place
        encode is the library file itself, and may be the only copy."""
        from shrinkray import service

        other = self.root / "other"
        other.mkdir()
        target = other / "x.mkv"
        cases = ("another running time", "cataloged", "encoded in place", "another file's output")
        for case in cases:
            with self.subTest(case=case):
                target.write_bytes(b"another film")
                db_file = self.root / f"{len(case)}.db"
                extra = [] if case == "another running time" else ["--db", str(db_file)]
                if case == "cataloged":
                    with contextlib.closing(db.connect(db_file)) as connection:
                        service.ensure_file_row(connection, target)
                elif case == "encoded in place":
                    self._record(db_file, target, target)
                elif extra:
                    self._record(db_file, self.movie_b, target)
                seconds = {} if extra else {target: 200.0}
                with self._probed_as("av1", seconds):
                    result, calls = self._encode(
                        "encode",
                        str(self.movie_a),
                        str(other),
                        "--overwrite",
                        "--quality",
                        *extra,
                    )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(calls, [])
                self.assertEqual(target.read_bytes(), b"another film")
                self.assertIn("kept, also with --overwrite", "\n".join(self.messages))

    def test_two_folder_overwrite_replaces_the_recorded_output_of_a_changed_source(self) -> None:
        """The database knows the file as this source's own encode, so another
        release with another running time replaces it."""
        self.out.mkdir()
        target = self.out / "x.mkv"
        target.write_bytes(b"an earlier output")
        db_file = self.root / "metadata.db"
        self._record(db_file, self.movie_a, target)
        with self._probed_as("av1", {target: 200.0}):
            result, _calls = self._encode(
                "encode",
                str(self.movie_a),
                str(self.out),
                "--overwrite",
                "--quality",
                "--db",
                str(db_file),
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(target.read_bytes(), b"enc:A/x.mkv", self.messages)
        self.assertEqual([p.name for p in self.out.iterdir()], ["x.mkv"])

    def test_two_folder_overwrite_never_replaces_a_source(self) -> None:
        """Issue #837: no output path may be another source file. ShrinkRay
        writes AV1 only, so a file in another codec, or one that cannot be
        read, is kept with --overwrite too: nothing would bring it back."""
        for codec in ("h264", None):
            with self.subTest(codec=codec), self._probed_as(codec):
                result, calls = self._encode(
                    "encode",
                    str(self.movie_a),
                    str(self.library / "B"),
                    "--overwrite",
                    "--quality",
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(calls, [])
                self.assertEqual(self.movie_b.read_bytes(), b"b" * 100)
                self.assertIn("kept, also with --overwrite", "\n".join(self.messages))

    def test_two_folder_overwrite_keeps_a_source_that_appears_during_the_encode(self) -> None:
        def intruded(movie, output, **kwargs):
            result = self._default_fake(movie, output)
            (self.out / "x.mkv").write_bytes(b"theirs")
            return result

        with self._probed_as("hevc"):
            result, _calls = self._encode(
                "encode",
                str(self.movie_a),
                str(self.out),
                "--overwrite",
                "--quality",
                fake=intruded,
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "x.mkv").read_bytes(), b"theirs")

    def test_two_folder_overwrite_keeps_an_output_the_new_encode_is_no_match_for(self) -> None:
        """An encode that lost a track, or that was made from bytes the source
        no longer has, never costs an earlier output, as it never costs a
        source with --replace."""
        target = self.out / "x.mkv"
        db_file = self.root / "metadata.db"
        source = self.movie_a.read_bytes()
        lost = "output lost 1 audio track(s)"

        def lost_track(movie, output, **kwargs):
            result = self._default_fake(movie, output)
            result.error = lost
            return result

        def changed_source(movie, output, **kwargs):
            before = movie.stat()
            result = self._default_fake(movie, output)
            result.input_size, result.input_mtime = before.st_size, before.st_mtime
            movie.write_bytes(source + b" and more")
            return result

        command = ["encode", str(self.movie_a), str(self.out), "--quality"]
        for extra in (["--db", str(db_file)], []):
            for fake, reason in (
                (lost_track, f"the encode failed verification: {lost}"),
                (changed_source, "the source changed during the encode"),
            ):
                with (
                    self.subTest(extra=extra, reason=reason),
                    self._probed_as("av1", {target: 100.9}),
                ):
                    self.messages.clear()
                    self.movie_a.write_bytes(source)
                    shutil.rmtree(self.out, ignore_errors=True)
                    self.out.mkdir()
                    target.write_bytes(b"an earlier output")
                    if extra:
                        self._record(db_file, self.movie_a, target)
                    result, _calls = self._encode(*command, *extra, "--overwrite", fake=fake)
                    self.assertIn("Encoded 0 file(s), skipped 1", result.output)
                    self.assertEqual(target.read_bytes(), b"an earlier output")
                    self.assertEqual([p.name for p in self.out.iterdir()], ["x.mkv"])
                    self.assertIn(reason, "\n".join(self.messages))
                    self.assertIn("is kept", "\n".join(self.messages))
        with contextlib.closing(db.connect(db_file)) as connection:
            rows = connection.execute("SELECT outcome, outcome_reason FROM encodes ORDER BY id")
            outcomes = [tuple(row) for row in rows]
        self.assertEqual([outcome for outcome, _ in outcomes], ["applied", "discarded"] * 2)
        self.assertIn(lost, outcomes[1][1])
        # at a free path the lost track is reported (by the engine), and the
        # encode stands. One of older bytes does not: every later run would
        # keep it as finished
        for extra in (["--db", str(db_file)], []):
            for fake, encoded in ((lost_track, 1), (changed_source, 0), (lost_track, 1)):
                with self.subTest(free=True, extra=extra, fake=fake.__name__):
                    self.messages.clear()
                    self.movie_a.write_bytes(source)
                    target.unlink(missing_ok=True)
                    result, _calls = self._encode(*command, *extra, fake=fake)
                    self.assertIn(f"Encoded {encoded} file(s)", result.output)
                    self.assertEqual(len(list(self.out.iterdir())), encoded)
                    if not encoded:
                        reason = "the source changed during the encode"
                        self.assertIn(reason, "\n".join(self.messages))

    def test_two_folder_an_encode_outlives_its_source(self) -> None:
        """A source removed after the engine's last look at it leaves the encode
        as the last copy, which never takes the name of an output."""

        def removed(movie, output, **kwargs):
            before = movie.stat()
            result = self._default_fake(movie, output)
            result.input_size, result.input_mtime = before.st_size, before.st_mtime
            movie.unlink()
            return result

        target = self.out / "x.mkv"
        source = self.movie_a.read_bytes()
        command = ["encode", str(self.movie_a), str(self.out), "--quality", "--overwrite"]
        for earlier in (None, b"an earlier output"):
            with self.subTest(earlier=earlier), self._probed_as("av1", {target: 100.9}):
                shutil.rmtree(self.out, ignore_errors=True)
                self.out.mkdir()
                self.movie_a.write_bytes(source)
                if earlier is not None:
                    target.write_bytes(earlier)
                with patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0):
                    result, _calls = self._encode(*command, fake=removed)
                self.assertIn("Encoded 0 file(s), skipped 1", result.output)
                kept = self.out / "x.mkv.shrinkray-kept"
                self.assertEqual(kept.read_bytes(), b"enc:A/x.mkv")
                self.assertEqual(target.read_bytes() if target.exists() else None, earlier)

        # an original that an older swap has left there is not this source's
        shutil.rmtree(self.out)
        self.movie_a.write_bytes(source)
        self.movie_a.with_name("x.mkv.shrinkray-original").write_bytes(b"older")
        with (
            self._probed_as("av1"),
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0),
        ):
            result, _calls = self._encode(*command, fake=removed)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Encoded 0 file(s), skipped 1, failed 0", result.output)
        self.assertNotIn("failed swap", result.output)
        self.assertEqual((self.out / "x.mkv.shrinkray-kept").read_bytes(), b"enc:A/x.mkv")

    def _removing_engine(self, encode: bytes = b"encode", seconds: float | None = 3600.0):
        """The real engine, with an encoder that removes its source at the end."""
        from shrinkray.engine import pipeline

        real = pipeline.encode_with_quality

        def engine(movie, output, **kwargs):
            script = (
                f"import os, sys; open(sys.argv[2], 'wb').write({encode!r}); os.remove(sys.argv[1])"
            )
            command = [sys.executable, "-c", script, str(movie), str(output)]
            with (
                patch.object(pipeline, "find_handbrake", return_value="hb"),
                patch.object(pipeline, "_tool_versions", return_value="hb=1"),
                patch.object(pipeline, "detect_crop_summary_cached", return_value=None),
                patch.object(pipeline, "_probe_movie", return_value=(20, 96.5, [], None)),
                patch.object(pipeline, "build_encode_command", return_value=command),
            ):
                return real(movie, output, **kwargs)

        def length(path):
            if Path(path).name.startswith(".shrinkray-partial"):
                return seconds
            return 3600.0 if Path(path).exists() else None

        for reader in ("engine.pipeline", "tools.ffprobe"):
            reading = patch(f"shrinkray.{reader}.probe_duration_seconds", side_effect=length)
            reading.start()
            self.addCleanup(reading.stop)
        return engine

    def _files_in_out(self) -> list[Path]:
        return [path for path in self.out.rglob("*") if path.is_file()]

    def test_two_folder_a_run_that_loses_its_source_keeps_the_encode(self) -> None:
        """The engine cannot finish without the source, so the file fails and
        is named, and the run goes on to the next (issue #877). The whole
        encode is in the output folder, also one that is not smaller: it can be
        the last copy."""
        source = self.movie_a.read_bytes()
        db_file = self.root / "metadata.db"
        for argument, landings in (
            (self.library, ("A/x.mkv", "B/x.mkv")),
            (self.movie_a, ("x.mkv",)),
        ):
            for extra in ([], ["--db", str(db_file)], ["--replace"]):
                for encode in (b"encode", source + b"!"):
                    with self.subTest(argument=argument.name, extra=extra, size=len(encode)):
                        self.movie_a.write_bytes(source)
                        self.movie_b.write_bytes(source)
                        shutil.rmtree(self.out, ignore_errors=True)
                        command = ["encode", str(argument), str(self.out), "--quality", *extra]
                        engine = self._removing_engine(encode)
                        result, _calls = self._encode(*command, fake=engine)
                        self.assertEqual(result.exit_code, 1, result.output)
                        kept = [self.out / f"{landing}.shrinkray-kept" for landing in landings]
                        self.assertEqual(sorted(self._files_in_out()), kept)
                        messages = "\n".join(self.messages)
                        for path in kept:
                            self.assertEqual(path.read_bytes(), encode)
                            self.assertIn(f"its encode is kept as '{path}'", messages)
                        self.assertIn("No such file or directory", messages)
                        # the summary calls no source untouched that is gone
                        self.assertIn(
                            f"failed {len(landings)}: 0.00 GB -> 0.00 GB (no bytes to total). "
                            f"{len(landings)} source(s) missing or unreadable at the end of the run "
                            "(see the errors above).",
                            result.output,
                        )
                        self.assertNotIn("untouched", result.output)

    def test_two_folder_a_success_does_not_hide_a_lost_source(self) -> None:
        """One file is encoded, the other loses its source: "Sources are
        untouched" would be wrong for the second."""

        def second_is_lost(movie, output, **kwargs):
            if movie == self.movie_b:
                movie.unlink()
                raise FileNotFoundError(f"'{movie}' is gone")
            return self._default_fake(movie, output)

        result, _calls = self._encode(
            "encode", str(self.library), str(self.out), "--quality", fake=second_is_lost
        )
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("Encoded 1 file(s), skipped 0, failed 1", result.output)
        self.assertIn("1 source(s) missing or unreadable at the end of the run", result.output)
        self.assertNotIn("untouched", result.output)

    def test_two_folder_a_failed_move_does_not_hide_a_lost_source(self) -> None:
        """The encode is finished, the source is gone, and the output cannot be
        moved to its name (one share that holds both drops)."""

        def loses_its_source(movie, output, **kwargs):
            encoded = self._default_fake(movie, output)
            movie.unlink()
            return encoded

        with patch("shrinkray.service._flush", side_effect=OSError(errno.EIO, "I/O error")):
            result, _calls = self._encode(
                "encode", str(self.library), str(self.out), "--quality", fake=loses_its_source
            )
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("Encoded 0 file(s), skipped 0, failed 2", result.output)
        self.assertIn("2 source(s) missing or unreadable at the end of the run", result.output)
        self.assertNotIn("untouched", result.output)

    def test_two_folder_a_source_lost_before_its_turn_is_not_untouched(self) -> None:
        """The first file fails and every source goes away meanwhile: the
        second is never tried, and it is counted and named all the same."""
        from shrinkray.engine import watch as watch_mod

        def loses_everything(movie, output, **kwargs):
            self.movie_a.unlink()
            self.movie_b.unlink()
            raise RuntimeError("the mount is gone")

        # no waiting for a file that cannot be read
        at_once = functools.partial(watch_mod.wait_until_settled, limit=0)
        with patch.object(watch_mod, "wait_until_settled", at_once):
            result, calls = self._encode(
                "encode", str(self.library), str(self.out), "--quality", fake=loses_everything
            )
        self.assertEqual(calls, [self.movie_a])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("Encoded 0 file(s), skipped 1, failed 1", result.output)
        self.assertIn("2 source(s) missing or unreadable at the end of the run", result.output)
        self.assertNotIn("untouched", result.output)
        messages = "\n".join(self.messages)
        for movie in (self.movie_a, self.movie_b):
            self.assertIn(f"The source '{movie}' is missing or cannot be read", messages)

    def test_two_folder_only_a_cut_off_encode_is_no_last_copy(self) -> None:
        """The source went away and took the end of the encode with it: the
        length that was read before the encode says so. A length that cannot be
        read says nothing."""
        command = ["encode", str(self.movie_a), str(self.out), "--quality"]
        source = self.movie_a.read_bytes()
        kept = self.out / "x.mkv.shrinkray-kept"
        for seconds, left, said in (
            (1800.0, [], "its encode is cut off and is removed"),
            (None, [kept], f"kept as '{kept}', but nothing could tell whether it is whole"),
        ):
            with self.subTest(seconds=seconds):
                self.movie_a.write_bytes(source)
                engine = self._removing_engine(seconds=seconds)
                result, _calls = self._encode(*command, fake=engine)
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertEqual(self._files_in_out(), left)
                self.assertIn(said, "\n".join(self.messages))

    def test_two_folder_a_whole_encode_of_a_source_that_is_there_goes(self) -> None:
        """The swap was declined, because the source changed: no last copy."""

        def changing(movie, output, **kwargs):
            result = self._default_fake(movie, output)
            result.input_size, result.input_mtime = movie.stat().st_size, 1.0
            return result

        command = ["encode", str(self.movie_a), str(self.out), "--quality", "--replace"]
        source = self.movie_a.read_bytes()
        with (
            patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=3600.0),
            patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=3600.0),
        ):
            result, _calls = self._encode(*command, fake=changing)
        self.assertIn("Encoded 0 file(s), skipped 1", result.output)
        self.assertEqual(self.movie_a.read_bytes(), source)
        self.assertEqual(self._files_in_out(), [])

    def test_two_folder_the_encode_of_a_source_of_unknown_length_is_kept(self) -> None:
        """Nothing tells whether it is whole. An empty file is no encode."""
        from shrinkray import service

        self.out.mkdir()
        target = self.out / "x.mkv"
        partial = service.partial_output_path(target)
        for encode, left in ((b"", []), (b"encode", ["x.mkv.shrinkray-kept"])):
            with (
                self.subTest(encode=encode),
                patch("shrinkray.engine.pipeline.probe_duration_seconds", return_value=3600.0),
            ):
                partial.write_bytes(encode)
                service.settle_partial(self.root / "gone.mkv", partial, target, None)
                self.assertEqual([path.name for path in self._files_in_out()], left)

    def test_two_folder_a_killed_runs_encode_outlives_its_source(self) -> None:
        """A run lists its files at the start and can come to one hours later.
        When the source has gone since, what a killed run left can be a whole
        encode, and the last copy."""
        from shrinkray import service

        def removing(movie, output, **kwargs):
            self.movie_b.unlink()
            return self._default_fake(movie, output)

        films = {movie: movie.read_bytes() for movie in (self.movie_a, self.movie_b)}
        partial = service.partial_output_path(self.out / "B" / "x.mkv")
        command = ["encode", str(self.library), str(self.out), "--quality"]
        # the run sees that the file has gone while it waits for it, or later
        for seen in ("could not be read", None):
            for extra in ([], ["--overwrite"], ["--replace"], ["--db", str(self.root / "m.db")]):
                with self.subTest(seen=seen, extra=extra):
                    shutil.rmtree(self.out, ignore_errors=True)
                    partial.parent.mkdir(parents=True)
                    partial.write_bytes(b"a killed run's encode")
                    for movie, source in films.items():
                        movie.write_bytes(source)
                    self.movie_a.with_name("x.mkv.shrinkray-original").unlink(missing_ok=True)
                    with (
                        patch(
                            "shrinkray.engine.watch.wait_until_settled", side_effect=[None, seen]
                        ),
                        patch("shrinkray.engine.pipeline.durations_match", return_value=True),
                    ):
                        result, _calls = self._encode(*command, *extra, fake=removing)
                    self.assertIn("skipped 1, failed 0", result.output)
                    self.assertEqual(partial.read_bytes(), b"a killed run's encode")
                    self.assertIn(f"so '{partial}', which an", "\n".join(self.messages))

    def test_two_folder_a_source_that_vanishes_during_the_swap(self) -> None:
        """The copy beside the source takes minutes for a large file. The swap
        then fails, and the encode is kept in the output folder."""
        import shrinkray.replace

        real_copy = shutil.copyfileobj
        command = ["encode", str(self.library), str(self.out), "--quality", "--replace"]
        for whole_folder in (True, False):
            with self.subTest(whole_folder=whole_folder):
                shutil.rmtree(self.out, ignore_errors=True)
                self.movie_a.parent.mkdir(exist_ok=True)
                self.movie_a.write_bytes(b"a" * 100)
                shutil.rmtree(self.library / "B", ignore_errors=True)

                def vanishing_copy(src, dst, whole_folder=whole_folder):
                    real_copy(src, dst)
                    if whole_folder:
                        shutil.rmtree(self.movie_a.parent)
                    else:
                        self.movie_a.unlink()

                def length(path):
                    return 3600.0 if Path(path).exists() else None

                with (
                    patch.object(shrinkray.replace.shutil, "copyfileobj", vanishing_copy),
                    patch("shrinkray.engine.pipeline.probe_duration_seconds", side_effect=length),
                    patch("shrinkray.tools.ffprobe.probe_duration_seconds", side_effect=length),
                ):
                    result, _calls = self._encode(*command)
                self.assertIn("Encoded 0 file(s), skipped 1, failed 0", result.output)
                self.assertEqual(self._files_in_out(), [self.out / "A" / "x.mkv.shrinkray-kept"])
                self.assertIn("its encode is kept as", "\n".join(self.messages))

    def test_two_folder_an_encode_without_its_source_replaces_nothing(self) -> None:
        """A file at its path is kept, whoever put it there, and so is every
        encode that was kept before."""
        target = self.out / "x.mkv"
        names = [f"x.mkv.shrinkray-kept{number}" for number in ("", "-2", "-3", "-4")]
        kept = [self.out / name for name in names]
        source = self.movie_a.read_bytes()
        self.out.mkdir()
        runs = itertools.product(("--overwrite", "--replace"), (False, True))
        for number, (extra, link_refused) in enumerate(runs, start=1):
            encode = b"encode %d" % number
            with (
                self.subTest(extra, link_refused=link_refused),
                self._probed_as("av1", {target: 100.9}),
            ):
                self.movie_a.write_bytes(source)
                target.write_bytes(b"an earlier output")
                command = ["encode", str(self.movie_a), str(self.out), extra, "--quality"]
                engine = self._removing_engine(encode)
                refusal = OSError(errno.EPERM, "no links") if link_refused else None
                with patch("shrinkray.service.os.link", side_effect=refusal, wraps=os.link):
                    result, _calls = self._encode(*command, fake=engine)
                self.assertEqual(result.exit_code, 1, result.output)
                self.assertCountEqual(self._files_in_out(), [target, *kept[:number]])
                self.assertEqual(target.read_bytes(), b"an earlier output")
                self.assertEqual(kept[number - 1].read_bytes(), encode)
                self.assertIn(
                    f"its encode is kept as '{kept[number - 1]}'", "\n".join(self.messages)
                )

    def test_two_folder_an_encode_without_its_source_can_have_a_long_name(self) -> None:
        """The output name just fits, and nothing longer does."""
        source = self.movie_a.with_name("\u00d6" * 125 + ".mkv")
        self.movie_a.rename(source)
        command = ["encode", str(source), str(self.out), "--quality"]
        for number in ("", "-2"):
            source.write_bytes(b"a" * 100)
            self._encode(*command, fake=self._removing_engine(b"encode" + number.encode()))
            (kept,) = [path for path in self._files_in_out() if path.name.endswith("kept" + number)]
            self.assertRegex(kept.name, f"^[0-9a-f]{{16}}\\.shrinkray-kept{number}$")
            self.assertEqual(kept.read_bytes(), b"encode" + number.encode())
            messages = "\n".join(self.messages)
            self.assertIn(source.name, messages)
            self.assertIn(f"its encode is kept as '{kept}'", messages)
        # a run that comes to the path clears neither
        source.write_bytes(b"another release" * 99)
        result, _calls = self._encode(*command)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(len(self._files_in_out()), 3)

    def test_two_folder_an_encode_that_the_failed_swap_left_staged_is_kept(self) -> None:
        """The disk refused to put the earlier file back too, so its recovery
        needs the staging name, and deletes the encode there."""
        from shrinkray import service
        from shrinkray.replace import staging_path_for

        target = self.out / "x.mkv"
        partial, staged = service.partial_output_path(target), staging_path_for(target)
        broken = OSError(errno.EIO, "Input/output error")
        rename = os.rename

        def only_aside(source, destination):
            if str(destination).endswith(".shrinkray-original"):
                return rename(source, destination)
            raise broken

        for refused in (False, True):
            with self.subTest(link_refused=refused):
                shutil.rmtree(self.out, ignore_errors=True)
                self.out.mkdir()
                target.write_bytes(b"earlier")
                partial.write_bytes(b"encode")
                with (
                    patch("shrinkray.replace.os.rename", side_effect=only_aside),
                    patch(
                        "shrinkray.service.os.link",
                        side_effect=broken if refused else None,
                        wraps=os.link,
                    ),
                    patch("shrinkray.service.log_error") as logged,
                    self.assertRaises(service.SwapError),
                ):
                    service._replace_output(None, self.movie_a, partial, target)
                self.assertEqual(staged.read_bytes(), b"encode")
                self.assertEqual(partial.exists(), not refused)
                said = "".join(call.args[0] for call in logged.call_args_list)
                self.assertEqual(f"stays at '{staged}'" in said, refused)
                self.assertEqual(
                    "the next run that comes to this folder deletes it" in said, refused
                )

    def test_two_folder_a_file_that_comes_back_is_encoded(self) -> None:
        """The kept encode is not its output: the file can be another one."""
        db_file = self.root / "metadata.db"
        for extra in ([], ["--db", str(db_file)]):
            with self.subTest(extra=extra):
                shutil.rmtree(self.out, ignore_errors=True)
                command = ["encode", str(self.movie_a), str(self.out), "--quality", *extra]
                self._encode(*command, fake=self._removing_engine())
                self.movie_a.write_bytes(b"another release" * 10)
                result, _calls = self._encode(*command)
                self.assertIn("Encoded 1 file(s)", result.output)
                self.assertEqual((self.out / "x.mkv").read_bytes(), b"enc:A/x.mkv")
                kept = self.out / "x.mkv.shrinkray-kept"
                self.assertEqual(kept.read_bytes(), b"encode")

    def test_two_folder_no_moment_costs_the_source_and_its_encode(self) -> None:
        """The source is removed before each file-system call that follows the
        encode, also when the disk then refuses every move. A copy of the film
        is always left, and so is the file that stood at the output path, also
        after another film with the same output path. Only an encode that is
        deleted with the source still there cannot help against a removal from
        then on, and one that the disk lets nobody rename is only announced."""
        from shrinkray import service

        source, encode = self.movie_a.read_bytes(), b"enc:A/x.mkv"
        target = self.out / "x.mkv"
        partial = service.partial_output_path(target)
        moves = ("link", "rename", "replace")
        real = {name: getattr(os, name) for name in ("stat", "lstat", "unlink", "fsync", *moves)}

        def contents() -> list[bytes]:
            return [path.read_bytes() for path in self.root.rglob("*") if path.is_file()]

        def run(extra: list[str], earlier: bytes | None, refused: tuple[str, ...], nth: int) -> int:
            """One run; returns the number of calls after the encode."""
            calls: list[str] = []
            late: list[bool] = []
            encoded: list[bool] = []

            def engine(movie, output, **kwargs):
                result = self._default_fake(movie, output)
                result.input_mtime = movie.stat().st_mtime
                encoded.append(True)
                return result

            def counted(name):
                def call(*args, **kwargs):
                    if encoded:
                        calls.append(name)
                        if len(calls) == nth:
                            encoded.clear()  # this test's own calls do not count
                            deleting = name == "unlink" and args[0] == partial
                            late.append(deleting or encode not in contents())
                            self.movie_a.unlink(missing_ok=True)
                            encoded.append(True)
                        if name in refused:
                            raise OSError(errno.EIO, "Input/output error")
                    return real[name](*args, **kwargs)

                return call

            shutil.rmtree(self.root)
            self.movie_a.parent.mkdir(parents=True)
            self.movie_a.write_bytes(source)
            self.out.mkdir()
            if earlier is not None:
                target.write_bytes(earlier)
            with contextlib.ExitStack() as stack:
                stack.enter_context(self._probed_as("av1"))
                probe = patch("shrinkray.tools.ffprobe.probe_duration_seconds", return_value=100.0)
                stack.enter_context(probe)
                for name in real:
                    stack.enter_context(patch.object(os, name, counted(name)))
                self._encode(
                    "encode", str(self.movie_a), str(self.out), "--quality", *extra, fake=engine
                )
            for again in (False, True):
                if again:
                    if any("deletes it" in message for message in self.messages):
                        break
                    other = self.root / "other" / "x.mkv"
                    other.parent.mkdir()
                    other.write_bytes(b"another film" * 10)
                    self._encode("encode", str(other), str(self.out), "--quality")
                left = contents()
                if late != [True]:
                    self.assertTrue(source in left or encode in left, (left, calls[nth - 2 : nth]))
                if earlier is not None:
                    self.assertIn(earlier, left)
            return len(calls)

        for extra, earlier in (
            ([], None),
            (["--overwrite"], b"an earlier output"),
            (["--replace"], None),
        ):
            for refused in ((), ("rename",), ("link", "rename"), moves):
                with self.subTest(extra=extra, refused=refused):
                    after = run(extra, earlier, refused, 0)
                    self.assertGreater(after, 2)
                for nth in range(1, after + 1):
                    with self.subTest(extra=extra, refused=refused, nth=nth):
                        run(extra, earlier, refused, nth)

    def test_two_folder_a_last_copy_that_cannot_be_moved_stays(self) -> None:
        """Under its hidden name, which the run tells."""
        from shrinkray import service

        command = ["encode", str(self.movie_a), str(self.out), "--quality"]
        refusal = OSError(errno.EIO, "Input/output error")
        with (
            patch("shrinkray.service.os.link", side_effect=refusal),
            patch("shrinkray.service.os.rename", side_effect=refusal),
        ):
            self._encode(*command, fake=self._removing_engine(seconds=None))
        partial = service.partial_output_path(self.out / "x.mkv")
        self.assertEqual(self._files_in_out(), [partial])
        self.assertEqual(partial.read_bytes(), b"encode")
        messages = "\n".join(self.messages)
        self.assertIn(f"its encode stays at '{partial}'", messages)
        self.assertIn("but nothing could tell whether it is whole", messages)
        self.assertIn(f"the next run that comes to '{self.out / 'x.mkv'}' deletes it", messages)

    def test_two_folder_overwrite_sets_an_unproven_output_aside(self) -> None:
        """An AV1 file with a similar running time is most likely an earlier
        output, but it can be another film, or a library file encoded in place.
        Unless the database records it as this file's encode, it is kept."""
        target = self.out / "x.mkv"
        aside = self.out / "x.mkv.shrinkray-original"
        db_file = self.root / "metadata.db"
        for extra in ([], ["--db", str(db_file)]):
            command = ["encode", str(self.movie_a), str(self.out), "--overwrite", "--quality"]
            with self.subTest(extra=extra), self._probed_as("av1", {target: 100.9}):
                self.out.mkdir(exist_ok=True)
                target.write_bytes(b"an earlier output, or not")
                result, _calls = self._encode(*command, *extra)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(target.read_bytes(), b"enc:A/x.mkv", self.messages)
                self.assertEqual(aside.read_bytes(), b"an earlier output, or not")
                self.assertIn(aside.name, "\n".join(self.messages))

                # the kept file is never written over by the next run
                target.write_bytes(b"yet another one")
                again, calls = self._encode(*command, *extra)
                self.assertEqual(again.exit_code, 0, again.output)
                self.assertEqual(calls, [], "hours of encoding for a move that is refused")
                self.assertEqual(target.read_bytes(), b"yet another one")
                self.assertEqual(aside.read_bytes(), b"an earlier output, or not")
                self.assertIn("is still there", "\n".join(self.messages))
                shutil.rmtree(self.out)
        with contextlib.closing(db.connect(db_file)) as connection:
            kept = [Path(row["retained_path"]).name for row in db.list_retained(connection)]
        self.assertEqual(kept, [aside.name], "`retained list` does not know the kept file")

    def _overwrite_with_broken_renames(self, broken: "dict[str, BaseException]"):
        """Runs --overwrite over an unrecorded output; a rename of a file with
        one of the suffixes raises."""
        self.out.mkdir(exist_ok=True)
        (self.out / "x.mkv").write_bytes(b"an earlier output")
        real_rename = os.rename

        def rename(source, destination):
            for suffix, error in broken.items():
                if str(source).endswith(suffix):
                    raise error
            return real_rename(source, destination)

        with self._probed_as("av1"), patch("shrinkray.replace.os.rename", side_effect=rename):
            result, _calls = self._encode(
                "encode", str(self.movie_a), str(self.out), "--overwrite", "--quality"
            )
        return result, sorted(p.name for p in self.out.iterdir() if p.suffix != ".lock")

    def test_two_folder_overwrite_restores_the_output_when_the_move_fails(self) -> None:
        refused = OSError(errno.EIO, "input/output error")
        result, left = self._overwrite_with_broken_renames({".shrinkray-staging": refused})
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("failed 1", result.output)
        self.assertEqual(left, ["x.mkv"])
        self.assertEqual((self.out / "x.mkv").read_bytes(), b"an earlier output")

    def test_two_folder_overwrite_interrupted_between_its_renames_is_recovered(self) -> None:
        """What a kill there leaves, or a restore that is refused as well, is
        the in-place swap's own state: the next run in the folder resolves it."""
        refused = OSError(errno.EIO, "input/output error")
        cases = {
            "killed": {".shrinkray-staging": KeyboardInterrupt()},
            "restore refused": {".shrinkray-staging": refused, ".shrinkray-original": refused},
        }
        for case, broken in cases.items():
            with self.subTest(case=case):
                _result, left = self._overwrite_with_broken_renames(broken)
                self.assertEqual(left, ["x.mkv.shrinkray-original", "x.mkv.shrinkray-staging"])
                result, calls = self._encode(
                    "encode", str(self.movie_a), str(self.out), "--quality"
                )
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(calls, [])
                self.assertEqual([p.name for p in self.out.iterdir()], ["x.mkv"])
                self.assertEqual((self.out / "x.mkv").read_bytes(), b"an earlier output")

    def test_two_folder_overwrite_never_takes_its_own_row_as_proof(self) -> None:
        """The encode is recorded before it is moved: a file of the same size
        at the output path would match the new row."""
        self.out.mkdir()
        target = self.out / "x.mkv"
        target.write_bytes(b"other bytes")
        self.assertEqual(target.stat().st_size, len(b"enc:A/x.mkv"))
        with self._probed_as("av1"):
            result, _calls = self._encode(
                "encode",
                str(self.movie_a),
                str(self.out),
                "--overwrite",
                "--quality",
                "--db",
                str(self.root / "metadata.db"),
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(target.read_bytes(), b"enc:A/x.mkv")
        self.assertEqual((self.out / "x.mkv.shrinkray-original").read_bytes(), b"other bytes")

    def test_two_folder_a_killed_runs_row_is_no_proof_either(self) -> None:
        """A kill between the record and the move leaves the row of an encode
        that never stood at the output path."""
        target = self.out / "x.mkv"
        aside = self.out / "x.mkv.shrinkray-original"
        killed = {
            "before the move": patch(
                "shrinkray.__main__.publish_output", side_effect=KeyboardInterrupt
            ),
            "between its renames": patch(
                "shrinkray.service.swap_into_library", side_effect=KeyboardInterrupt
            ),
        }
        for number, (case, kill) in enumerate(killed.items()):
            command = ["encode", str(self.movie_a), str(self.out), "--overwrite", "--quality"]
            command += ["--db", str(self.root / f"metadata{number}.db")]
            with self.subTest(case=case), self._probed_as("av1"):
                self.out.mkdir()
                target.write_bytes(b"other bytes")
                os.utime(target, (time.time() - 3600,) * 2)
                self.assertEqual(target.stat().st_size, len(b"enc:A/x.mkv"))
                with kill:
                    self._encode(*command)
                self.assertEqual(target.read_bytes(), b"other bytes")
                result, _calls = self._encode(*command)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(target.read_bytes(), b"enc:A/x.mkv")
                self.assertEqual(aside.read_bytes(), b"other bytes")
                # its own encode did reach the path, so that row is a proof
                again, calls = self._encode(*command)
                self.assertEqual(again.exit_code, 0, again.output)
                self.assertEqual(calls, [self.movie_a])
                self.assertEqual(aside.read_bytes(), b"other bytes")
                shutil.rmtree(self.out)

    def _killed_around_the_move(self, point: str, target: Path, *, links: bool):
        """The patches that end a run at one point of its move, without cleanup."""

        def rename(source, destination):
            if str(source).endswith(".shrinkray-staging"):
                raise KeyboardInterrupt
            return real_rename(source, destination)

        real_rename = os.rename
        stack = contextlib.ExitStack()
        stack.enter_context(patch("shrinkray.__main__.settle_partial"))
        if not links:
            refused = PermissionError("no links")
            stack.enter_context(patch("shrinkray.service.os.link", side_effect=refused))
        if point == "before":
            kill = patch("shrinkray.__main__.publish_output", side_effect=KeyboardInterrupt)
        elif point == "between":
            kill = patch("shrinkray.replace.os.rename", side_effect=rename)
        else:
            kill = patch("shrinkray.db.complete_encode", side_effect=KeyboardInterrupt)
        stack.enter_context(kill)
        return stack

    def test_two_folder_a_run_killed_around_the_move_is_resumed(self) -> None:
        """The row counts as discarded until the encode is at the output path. The
        next run finds out whether it got there, so nothing is claimed that is
        not there, a finished encode counts as one, and `doctor` is content."""
        target = self.out / "x.mkv"
        aside = self.out / "x.mkv.shrinkray-original"
        cases = [
            (standing, point, links)
            for standing in ("nothing", "recorded", "unrecorded")
            for point in ("before", "between", "after")
            for links in (True, False)
            if point != "between" or standing == "unrecorded"
        ]

        def encode(movie, output, **kwargs):
            result = self._default_fake(movie, output)
            Path(output).write_bytes(b"ENCODE BYTE")
            return result

        for number, (standing, point, links) in enumerate(cases):
            database = ["--db", str(self.root / f"metadata{number}.db")]
            command = ["encode", str(self.movie_a), str(self.out), "--quality", *database]
            with (
                self.subTest(standing=standing, point=point, links=links),
                self._probed_as("av1"),
            ):
                if standing == "recorded":
                    self._encode(*command)
                elif standing == "unrecorded":
                    self.out.mkdir()
                    target.write_bytes(b"other bytes")
                if standing != "nothing":
                    os.utime(target, (time.time() - 3600,) * 2)
                earlier = target.read_bytes() if standing != "nothing" else None
                with self._killed_around_the_move(point, target, links=links):
                    self._encode(*command, "--overwrite", fake=encode)

                result, calls = self._encode(*command, fake=encode)
                self.assertEqual(result.exit_code, 0, result.output)
                moved = point == "after"
                self.assertEqual(calls, [] if moved or earlier else [self.movie_a])
                expected = earlier if earlier and not moved else b"ENCODE BYTE"
                self.assertEqual(target.read_bytes(), expected)
                finished = [m for m in self.messages if "already encoded" in m]
                self.assertEqual(len(finished), int(moved), self.messages)
                names = {p.name for p in self.out.iterdir() if p.suffix != ".lock"}
                kept = {aside.name} if moved and standing == "unrecorded" else set()
                self.assertEqual(names, {target.name} | kept)
                report, _calls = self._encode("doctor", *database)
                self.assertEqual(report.exit_code, 0, report.output)

                # and only what is proven is replaced from here on
                again, _calls = self._encode(*command, "--overwrite", fake=encode)
                self.assertEqual(again.exit_code, 0, again.output)
                with contextlib.closing(sqlite3.connect(database[1])) as connection:
                    latest = connection.execute(
                        "SELECT output_file, outcome, outcome_reason FROM encodes ORDER BY id DESC"
                    ).fetchone()
                self.assertEqual(latest, (str(target.resolve()), "applied", None))
                self.assertEqual(target.read_bytes(), b"ENCODE BYTE")
                self.assertEqual(aside.exists(), standing == "unrecorded")
                if standing == "unrecorded":
                    self.assertEqual(aside.read_bytes(), b"other bytes")
            shutil.rmtree(self.out, ignore_errors=True)

    def test_two_folder_overwrite_right_after_a_kill_knows_the_output(self) -> None:
        """The killed run finished its encode, so nothing is set aside for it."""
        target = self.out / "x.mkv"
        command = ["encode", str(self.movie_a), str(self.out), "--quality"]
        command += ["--db", str(self.root / "metadata.db")]
        with self._probed_as("av1"):
            with self._killed_around_the_move("after", target, links=True):
                self._encode(*command)
            result, calls = self._encode(*command, "--overwrite")
        self.assertEqual((result.exit_code, calls), (0, [self.movie_a]), result.output)
        self.assertEqual({p.name for p in self.out.glob("x.mkv*")}, {target.name})

    def test_two_folder_a_row_never_claims_what_a_run_without_it_left(self) -> None:
        """A run that does not know this database cleans up after the killed
        one too, so a missing partial does not say that the encode was moved.
        Its output has the same size when the settings are the same."""
        target = self.out / "x.mkv"
        aside = self.out / "x.mkv.shrinkray-original"
        stateless = ["encode", str(self.movie_a), str(self.out), "--quality"]

        def same_size(content):
            def encode(movie, output, **kwargs):
                result = self._default_fake(movie, output)
                Path(output).write_bytes(content)
                return result

            return encode

        cases = [(True, "before", -3600), (True, "between", -3600), (False, "before", 3600)]
        for number, (standing, point, age) in enumerate(cases):
            for other in ([], ["--db", str(self.root / f"other{number}.db")]):
                command = [*stateless, "--db", str(self.root / f"metadata{number}{len(other)}.db")]
                with self.subTest(point=point, other=other), self._probed_as("av1"):
                    if standing:
                        self._encode(*stateless, fake=same_size(b"other bytes"))
                        os.utime(target, (time.time() + age,) * 2)
                    with self._killed_around_the_move(point, target, links=True):
                        self._encode(*command, "--overwrite", fake=same_size(b"ENCODE BYTE"))
                    self._encode(*stateless, *other, fake=same_size(b"other bytes"))
                    if not standing:
                        os.utime(target, (time.time() + age,) * 2)
                    self.assertEqual({p.name for p in self.out.glob("*.mkv")}, {target.name})
                    self.assertEqual(target.read_bytes(), b"other bytes")

                    result, _calls = self._encode(
                        *command, "--overwrite", fake=same_size(b"ENCODE BYTE")
                    )
                    self.assertEqual(result.exit_code, 0, result.output)
                    self.assertEqual(target.read_bytes(), b"ENCODE BYTE")
                    self.assertEqual(aside.read_bytes(), b"other bytes")
                shutil.rmtree(self.out)

    def test_two_folder_a_killed_encode_is_made_again_wherever_the_next_run_writes(self) -> None:
        """Its only copy is a hidden file in the first run's output folder."""
        target = self.out / "x.mkv"
        elsewhere = str(self.root / "elsewhere")
        for number, following in enumerate(
            (
                [str(self.movie_a), elsewhere],
                [str(self.movie_a), elsewhere, "--replace"],
                [str(self.library), str(self.out)],
                [str(self.movie_a)],
            )
        ):
            options = ["--quality", "--db", str(self.root / f"metadata{number}.db")]
            with self.subTest(following=following[1:]), self._probed_as("av1"):
                with self._killed_around_the_move("before", target, links=True):
                    self._encode("encode", str(self.movie_a), str(self.out), *options)
                report, _calls = self._encode("doctor", *options[1:])
                self.assertEqual(report.exit_code, 0, report.output)
                result, calls = self._encode("encode", *following, *options)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn(self.movie_a, calls, self.messages)
            shutil.rmtree(self.out)
            shutil.rmtree(elsewhere, ignore_errors=True)

    def test_two_folder_a_killed_runs_row_says_nothing_about_the_hidden_name(self) -> None:
        """Another run can have been killed since, with its own file there."""
        from shrinkray import service

        target = self.out / "x.mkv"
        hidden = service.partial_output_path(target)
        aside = self.out / "x.mkv.shrinkray-original"
        for number, point in enumerate(("before", "after")):
            command = ["encode", str(self.movie_a), str(self.out), "--quality"]
            command += ["--db", str(self.root / f"metadata{number}.db")]
            with self.subTest(point=point), self._probed_as("av1"):
                with self._killed_around_the_move(point, target, links=True):
                    self._encode(*command)
                encode = b"enc:A/x.mkv"
                hidden.unlink()
                if point == "before":
                    # a run without the database encoded the file again, later
                    # and with the same size, and was killed after its link
                    target.write_bytes(b"other bytes")
                    os.utime(target, (time.time() + 3600,) * 2)
                    os.link(target, hidden)
                    self._encode(*command, "--overwrite")
                    self.assertEqual(aside.read_bytes(), b"other bytes")
                else:
                    hidden.write_bytes(b"the start of another encode")
                    result, calls = self._encode(*command)
                    self.assertEqual((result.exit_code, calls), (0, []), result.output)
                    self.assertIn("already encoded", "\n".join(self.messages))
                self.assertEqual(target.read_bytes(), encode)
                self.assertFalse(hidden.exists())
            shutil.rmtree(self.out)

    def test_two_folder_a_killed_swap_counts_without_the_file_it_kept(self) -> None:
        """The README says to delete the kept file once it is not needed."""
        target = self.out / "x.mkv"
        aside = self.out / "x.mkv.shrinkray-original"
        command = ["encode", str(self.movie_a), str(self.out), "--quality"]
        command += ["--db", str(self.root / "metadata.db")]
        self.out.mkdir()
        target.write_bytes(b"other bytes")
        with self._probed_as("av1"):
            with self._killed_around_the_move("after", target, links=True):
                self._encode(*command, "--overwrite")
            aside.unlink()
            # the row comes some time after the encode's last write
            os.utime(target, (time.time() - 30,) * 2)
            result, calls = self._encode(*command)
            self.assertEqual((result.exit_code, calls), (0, []), result.output)
            self.assertIn("already encoded", "\n".join(self.messages))
            # its own output now: replaced, not set aside
            self._encode(*command, "--overwrite")
        self.assertFalse(aside.exists())

    def test_two_folder_a_killed_runs_row_never_claims_another_file(self) -> None:
        """Somebody put another file at the output path before the next run."""
        target = self.out / "x.mkv"
        db_file = self.root / "metadata.db"
        command = ["encode", str(self.movie_a), str(self.out), "--quality", "--db", str(db_file)]
        with self._probed_as("av1"):
            with self._killed_around_the_move("after", target, links=False):
                self._encode(*command)
            target.write_bytes(b"a longer file of somebody else")
            result, calls = self._encode(*command)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(calls, [])
        self.assertEqual(target.read_bytes(), b"a longer file of somebody else")
        with contextlib.closing(sqlite3.connect(db_file)) as connection:
            rows = connection.execute("SELECT output_file, outcome FROM encodes").fetchall()
        self.assertEqual(rows, [(None, "discarded")])

    def test_two_folder_overwrite_records_the_kept_file_by_its_full_path(self) -> None:
        """The ledger is read from any folder."""
        self.out.mkdir()
        (self.out / "x.mkv").write_bytes(b"an earlier output")
        with self._probed_as("av1"):
            result, _calls = self._encode(
                *("encode", str(self.movie_a), "out", "--overwrite", "--quality"),
                *("--db", str(self.root / "metadata.db")),
            )
        self.assertEqual(result.exit_code, 0, result.output)
        with contextlib.closing(sqlite3.connect(self.root / "metadata.db")) as connection:
            rows = connection.execute("SELECT source_path, retained_path FROM retained").fetchall()
        kept = self.out.resolve() / "x.mkv"
        self.assertEqual(rows, [(str(kept), f"{kept}.shrinkray-original")])

    def test_two_folder_overwrite_refuses_a_name_that_cannot_be_set_aside(self) -> None:
        """The longer name does not fit: say so before hours of encoding."""
        name = "n" * 240 + ".mkv"
        movie = self.library / "A" / name
        movie.write_bytes(b"n" * 100)
        self.out.mkdir()
        (self.out / name).write_bytes(b"an earlier output")
        with self._probed_as("av1"):
            result, calls = self._encode(
                "encode", str(movie), str(self.out), "--overwrite", "--quality"
            )
        self.assertEqual(calls, [])
        self.assertIn("cannot be set aside", "\n".join(self.messages))
        self.assertEqual((self.out / name).read_bytes(), b"an earlier output")
        self.assertEqual(result.exit_code, 0, result.output)

    def test_two_folder_a_refused_target_is_skipped_and_the_run_continues(self) -> None:
        """A per-file ValueError refusal (a symlink at the mirrored target)
        is reported, that file is skipped, and the run continues with the
        rest (issue #837)."""
        (self.out / "A").mkdir(parents=True)
        victim = self.root / "victim.txt"
        victim.write_bytes(b"do not touch")
        (self.out / "A" / "x.mkv").symlink_to(victim)
        result, calls = self._encode("encode", str(self.library), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("symbolic link", "\n".join(self.messages))
        self.assertEqual(victim.read_bytes(), b"do not touch", "the write went through the link")
        self.assertNotIn(self.movie_a, calls, "the refused file was encoded")
        self.assertEqual((self.out / "B" / "x.mkv").read_bytes(), b"enc:B/x.mkv", result.output)

    def test_two_folder_an_output_folder_inside_the_library_refuses_every_file(self) -> None:
        """An output folder inside the scanned folder used to be only excluded
        from the scan, so the engine could be handed a source file as its
        output path; the layout's inside-library guard now refuses every file
        and the run reports it per file instead of writing (issue #837's
        second hazard)."""
        inside = self.library / "out"
        result, calls = self._encode("encode", str(self.library), str(inside), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("lies inside the library", "\n".join(self.messages))
        self.assertEqual(calls, [], "a file was encoded into the library")
        self.assertFalse((inside / "A" / "x.mkv").exists())
        self.assertFalse((inside / "x.mkv").exists())

    def test_a_single_file_argument_writes_the_flat_name(self) -> None:
        """A single-file argument passes the file itself as the layout root,
        so its output stays `output_dir / name` — no folder level is added
        (issue #837's single-file decision)."""
        result, _calls = self._encode("encode", str(self.movie_a), str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "x.mkv").read_bytes(), b"enc:A/x.mkv", result.output)
        self.assertFalse((self.out / "A").exists(), "a folder level was added")

    def test_a_glob_mirrors_under_its_leading_directory(self) -> None:
        """A glob mirrors under its leading literal directory (issue #837's
        glob decision): out/A/x.mkv and out/B/x.mkv, never a flat name."""
        pattern = str(self.library / "*" / "*.mkv")
        result, _calls = self._encode("encode", pattern, str(self.out), "--quality")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.out / "A" / "x.mkv").read_bytes(), b"enc:A/x.mkv", result.output)
        self.assertEqual((self.out / "B" / "x.mkv").read_bytes(), b"enc:B/x.mkv", result.output)
        self.assertFalse((self.out / "x.mkv").exists(), "a flat name was written")


class TestToolchainPreflight(unittest.TestCase):
    """Issue #132: an unusable toolchain is refused before any work starts.

    doctor reported "Library is healthy" on a host that cannot measure a single
    file, and the app served jobs it could only fail. The libvmaf probe existed
    but only lazily from the encode path, and nothing checked that HandBrakeCLI
    knows the svt_av1 encoder at all.
    """

    def test_a_missing_handbrake_is_reported_with_the_minimum_version(self) -> None:
        from shrinkray import service

        with patch("shrinkray.tools.handbrake.find_handbrake", return_value=None):
            problems = service.all_problems()
        handbrake = [p for p in problems if "HandBrakeCLI" in p]
        self.assertEqual(len(handbrake), 1, problems)
        self.assertIn("1.6", handbrake[0], "the minimum version must be named")

    def test_a_handbrake_without_svt_av1_is_reported(self) -> None:
        from shrinkray import service

        with (
            patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
            patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=False),
            patch("shrinkray.tools.handbrake.handbrake_version", return_value="1.4.2"),
        ):
            problems = service.all_problems()
        handbrake = [p for p in problems if "svt_av1" in p]
        self.assertEqual(len(handbrake), 1, problems)
        self.assertIn("1.4.2", handbrake[0], "the actual version must be named")
        self.assertIn("1.6", handbrake[0], "the minimum version must be named")

    def test_an_unmeasurable_vmaf_is_reported(self) -> None:
        from shrinkray import service

        with (
            patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
            patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
            patch(
                "shrinkray.tools.vmaf.detect_vmaf_style",
                side_effect=RuntimeError("ffmpeg has no libvmaf filter!"),
            ),
        ):
            problems = service.all_problems()
        vmaf = [p for p in problems if "VMAF" in p]
        self.assertEqual(len(vmaf), 1, problems)
        self.assertIn("no libvmaf filter", vmaf[0])

    def test_a_missing_ffprobe_is_reported(self) -> None:
        """Issue #194: ffprobe was never checked - scan failed per file."""
        from shrinkray import service

        with patch("shrinkray.service.shutil.which", return_value=None):
            problems = service.all_problems()
        ffprobe = [p for p in problems if "ffprobe" in p]
        self.assertEqual(len(ffprobe), 1, problems)
        self.assertIn("install ffmpeg", ffprobe[0])

    def test_a_complete_toolchain_reports_nothing(self) -> None:
        from shrinkray import service

        with (
            patch("shrinkray.service.shutil.which", return_value="ffprobe"),
            patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
            patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
            patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
        ):
            self.assertEqual(service.all_problems(), [])

    def test_the_app_refuses_to_start_on_a_broken_toolchain(self) -> None:
        from shrinkray.server import app as app_module

        with (
            patch("shrinkray.tools.handbrake.find_handbrake", return_value=None),
            patch(
                "shrinkray.tools.vmaf.detect_vmaf_style",
                side_effect=RuntimeError("ffmpeg has no libvmaf filter!"),
            ),
            patch.object(app_module, "allow_roots"),
            patch.object(app_module, "AppState"),
            self.assertRaises(ValueError) as raised,
        ):
            app_module.run_app(Path("unused.db"))
        message = str(raised.exception)
        self.assertIn("unusable toolchain", message)
        self.assertIn("HandBrakeCLI", message)
        self.assertIn("libvmaf", message)

    def test_the_doctor_refuses_a_broken_toolchain(self) -> None:
        """doctor must fail loudly instead of reporting a healthy library."""
        from shrinkray import service

        with (
            patch("shrinkray.service.shutil.which", return_value=None),
            patch("shrinkray.tools.handbrake.find_handbrake", return_value=None),
            patch(
                "shrinkray.tools.vmaf.detect_vmaf_style",
                side_effect=RuntimeError("ffmpeg has no libvmaf filter!"),
            ),
        ):
            problems = service.all_problems()
        self.assertEqual(len(problems), 3, problems)


class TestStartupBacklog(unittest.TestCase):
    """Issue #126: a fresh container starts the backlog with no client.

    The entrypoint started the resident app and nothing else, so a container pointed
    at a library did nothing until someone opened the dashboard and clicked Scan,
    Plan, Encode - which also makes the observe-only dashboard impossible.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        # a cleanup, not tearDown: cleanups run last-in first-out, so each
        # state's connection (registered later) closes before its file goes
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "library"
        self.root.mkdir()

    def _state(self) -> "object":
        from shrinkray.server import app as app_module

        with (
            mock.patch.object(app_module, "ProgressBus"),
            mock.patch.object(app_module, "JobQueue"),
            mock.patch.object(app_module, "JobWorker"),
        ):
            state = app_module.AppState(Path(self.tmp.name) / "m.db")
        self.addCleanup(state.shutdown)
        return state

    def test_the_backlog_is_off_by_default(self) -> None:
        """A developer's dashboard must not start encoding the library."""
        from shrinkray.server import app as app_module

        state = self._state()
        self.assertEqual(app_module.auto_backlog(state, [self.root], enabled=False), [])
        self.assertFalse(state.queue.enqueue.called)

    def test_the_config_default_is_off(self) -> None:
        """The non-container default is off, per the criterion."""
        from shrinkray.config import Conf

        self.assertFalse(Conf().auto_backlog)

    def test_the_backlog_runs_scan_then_plan_then_encode(self) -> None:
        """The criterion: the order is scan -> plan -> encode."""
        from shrinkray.server import app as app_module

        state = self._state()
        kinds = app_module.auto_backlog(state, [self.root], enabled=True)
        self.assertEqual(kinds, ["scan", "plan", "encode"])

    def test_every_root_reaches_the_scan_payload(self) -> None:
        """Every allowlisted root is scanned, not just the first."""
        from shrinkray.server import app as app_module

        second = Path(self.tmp.name) / "second"
        second.mkdir()
        state = self._state()
        app_module.auto_backlog(state, [self.root, second], enabled=True)
        scan = state.queue.enqueue.call_args_list[0].args[0]
        self.assertEqual(scan.payload["paths"], [str(self.root), str(second)])

    def test_the_plan_and_encode_are_quality_jobs(self) -> None:
        """A fixed-preset encode would be a second, unmeasured path."""
        from shrinkray.server import app as app_module

        state = self._state()
        app_module.auto_backlog(state, [self.root], enabled=True)
        calls = state.queue.enqueue.call_args_list
        self.assertTrue(calls[1].args[0].payload["quality"])
        self.assertTrue(calls[2].args[0].payload["quality"])

    def test_no_roots_enqueues_nothing(self) -> None:
        """An empty allowlist must not enqueue a job that scans nothing."""
        from shrinkray.server import app as app_module

        state = self._state()
        self.assertEqual(app_module.auto_backlog(state, [], enabled=True), [])
        self.assertFalse(state.queue.enqueue.called)

    def test_two_starts_enqueue_one_triple(self) -> None:
        """Two consecutive starts on the same state keep one triple (issue #626).

        The second start reads the restored triple from `queued_jobs()` (the
        mocked seam models the database read) and enqueues nothing.
        """
        from shrinkray.server import app as app_module

        state = self._state()
        kinds = app_module.auto_backlog(state, [self.root], enabled=True)
        self.assertEqual(kinds, ["scan", "plan", "encode"])
        self.assertEqual(state.queue.enqueue.call_count, 3)
        state.queue.queued_jobs.return_value = [
            call.args[0] for call in state.queue.enqueue.call_args_list
        ]
        with mock.patch("shrinkray.server.app.log") as logged:
            kinds = app_module.auto_backlog(state, [self.root], enabled=True)
        self.assertEqual(kinds, [])
        self.assertEqual(state.queue.enqueue.call_count, 3)
        self.assertIn(
            "kept scan, plan, encode (already queued)",
            logged.call_args.args[0],
        )
        # the MIXED branch (issue #626): the scan is already pending, the
        # plan and encode are not - the identical scan is kept, not re-enqueued
        state.queue.queued_jobs.return_value = [state.queue.enqueue.call_args_list[0].args[0]]
        with mock.patch("shrinkray.server.app.log") as logged:
            app_module.auto_backlog(state, [self.root], enabled=True)
        self.assertIn(
            "enqueued plan, encode; kept scan (already queued)",
            logged.call_args.args[0],
        )

    def test_a_changed_root_set_enqueues_the_new_backlog(self) -> None:
        """A start whose roots changed enqueues the new triple (issue #626).

        The old queued triple over the old roots is left untouched: it covers
        the roots it names.
        """
        from shrinkray.server import app as app_module
        from shrinkray.server.jobs import Job, JobKind

        state = self._state()
        app_module.auto_backlog(state, [self.root], enabled=True)
        before = list(state.queue.enqueue.call_args_list)
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        payload: dict = {"paths": [str(other)]}
        state.queue.queued_jobs.return_value = [
            Job(kind=JobKind.SCAN, payload=payload),
            Job(kind=JobKind.PLAN, payload={**payload, "quality": True}),
            Job(kind=JobKind.ENCODE, payload={**payload, "quality": True}),
        ]
        kinds = app_module.auto_backlog(state, [self.root], enabled=True)
        self.assertEqual(kinds, ["scan", "plan", "encode"])
        self.assertEqual(state.queue.enqueue.call_count, 6)
        self.assertEqual(state.queue.enqueue.call_args_list[:3], before)
        scan = state.queue.enqueue.call_args_list[3].args[0]
        self.assertEqual(scan.payload["paths"], [str(self.root)])

    def test_a_running_backlog_counts_as_pending(self) -> None:
        """A RUNNING row is pending for the dedupe (issue #626).

        At boot no running row exists any more when the backlog reads the
        queue: since issue #774 round 11 the worker starts after the backlog,
        and `_recover_stale_jobs` turns the previous instance's running rows
        into interrupted ones. The dedupe still counts a running row, because
        queued_jobs() returns queued and running rows alike; this pins that
        contract for a backlog read while the worker runs, which no caller
        makes today. The mocked JobWorker keeps no real worker alive here, so
        the patched queued_jobs() models that database read.
        """
        from shrinkray.server import app as app_module
        from shrinkray.server.jobs import Job, JobState

        state = self._state()
        app_module.auto_backlog(state, [self.root], enabled=True)
        snapshot = [
            Job(kind=call.args[0].kind, payload=call.args[0].payload, state=JobState.RUNNING)
            for call in state.queue.enqueue.call_args_list
        ]
        state.queue.queued_jobs.return_value = snapshot
        kinds = app_module.auto_backlog(state, [self.root], enabled=True)
        self.assertEqual(kinds, [])
        self.assertEqual(state.queue.enqueue.call_count, 3)


class TestDurationEnvGuard(unittest.TestCase):
    """`_duration_env`'s guard is total (issue #537's review): every
    `float()`-accepted non-duration - nan, inf, negative, too large for
    time.sleep, garbage - falls back to the default; a valid override wins.
    The SIGHUP test depends on the `0` case; the resident watcher's safety
    depends on the -5 case never reaching check_stability."""

    def test_every_non_duration_falls_back_to_the_default(self) -> None:
        from shrinkray.engine.watch import _duration_env

        for raw in ("nan", "inf", "-inf", "-5", "1e10", "86401", "banana", ""):
            with mock.patch.dict(os.environ, {"X": raw}):
                self.assertEqual(
                    _duration_env("X", 60.0),
                    60.0,
                    f"{raw!r} must fall back to the default",
                )

    def test_a_valid_override_wins(self) -> None:
        from shrinkray.engine.watch import _duration_env

        for raw, want in (("0", 0.0), ("0.5", 0.5), ("86400", 86400.0)):
            with mock.patch.dict(os.environ, {"X": raw}):
                self.assertEqual(_duration_env("X", 60.0), want)


class TestStableSeamWiring(unittest.TestCase):
    """The env seam's wiring: both REAL constant names take the override
    (issue #537's round-4 review finding 2 — the guard tests use a
    fabricated name, so a typo'd initializer left the suite green while
    the SIGHUP test measured 30 s sleeps again). Reloads the module with
    the vars set and restores it; the SIGHUP test's child reads the same
    names at ITS import, so this pins the names the child depends on."""

    def test_both_real_constant_names_take_the_override(self) -> None:
        import importlib

        from shrinkray.engine import watch as watch_mod

        env = {
            "SHRINKRAY_STABLE_CHECK_INTERVAL": "7",
            "SHRINKRAY_STABLE_MIN_AGE": "13",
        }
        saved_interval, saved_age = watch_mod.STABLE_CHECK_INTERVAL, watch_mod.STABLE_MIN_AGE
        try:
            with mock.patch.dict(os.environ, env):
                reloaded = importlib.reload(watch_mod)
                self.assertEqual(reloaded.STABLE_CHECK_INTERVAL, 7.0)
                self.assertEqual(reloaded.STABLE_MIN_AGE, 13.0)
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SHRINKRAY_STABLE_CHECK_INTERVAL", None)
                os.environ.pop("SHRINKRAY_STABLE_MIN_AGE", None)
                reloaded = importlib.reload(watch_mod)
                self.assertEqual(reloaded.STABLE_CHECK_INTERVAL, 30.0)
                self.assertEqual(reloaded.STABLE_MIN_AGE, 60.0)
        finally:
            # restore ABSENCE, not the saved values: the suite isolates the
            # vars (conftest's pytest_configure), so a test that leaves them
            # set leaks a pin into every later test that asserts the defaults
            # (round-5 review finding 3)
            os.environ.pop("SHRINKRAY_STABLE_CHECK_INTERVAL", None)
            os.environ.pop("SHRINKRAY_STABLE_MIN_AGE", None)
            importlib.reload(watch_mod)
            self.assertEqual(watch_mod.STABLE_CHECK_INTERVAL, saved_interval)
            self.assertEqual(watch_mod.STABLE_MIN_AGE, saved_age)

    def test_the_constants_are_wired_through_the_guard(self) -> None:
        """The initializer must run the constants through _duration_env
        (round-5 review finding 2): an initializer that assigns a literal
        bypasses the guard, and SHRLNK... -5 would reach check_stability as -5.0
        with every value-assertion green."""
        import inspect

        from shrinkray.engine import watch as watch_mod

        source = inspect.getsource(watch_mod)
        self.assertIn("STABLE_CHECK_INTERVAL = _duration_env(", source)
        self.assertIn("STABLE_MIN_AGE = _duration_env(", source)


class TestRetainedCommand(unittest.TestCase):
    """The retained command's missing-database error (issue #524): the CLI
    defines no scan command, so the error names what actually creates the
    database and what a run without one leaves behind."""

    def test_a_missing_database_names_the_real_producers(self) -> None:
        from loguru import logger

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "fresh.db"
            captured: list[str] = []
            sink_id = logger.add(lambda message: captured.append(str(message)), level="INFO")
            try:
                runner = CliRunner()
                result = runner.invoke(app, ["retained", "list", "--db", str(missing)])
            finally:
                logger.remove(sink_id)
        text = "".join(captured)
        self.assertEqual(result.exit_code, 1, text)
        self.assertIn("not found", text)
        self.assertIn("serve", text, "the resident command that creates the database is named")
        self.assertIn("--db", text, "the flag that makes a run record is named")
        self.assertIn(
            "encode or plan",
            text,
            "the runs that create a database are named (doctor/setup do not)",
        )
        self.assertIn(
            ".shrinkray-original", text, "what a run without a database leaves behind is named"
        )
        self.assertNotIn("scan", text, "the CLI defines no scan command (issue #524)")

    def test_the_total_counts_only_originals_that_exist(self) -> None:
        """Issue #790: the total and the count cover only originals still on
        disk; the rows without their file are stated separately, and the
        per-row "(already removed)" suffix stays."""
        import io

        from rich.console import Console

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            try:
                kept = root / "kept.mkv.shrinkray-original"
                kept.write_bytes(b"K" * 3072)
                db.add_retained(
                    connection,
                    root / "kept.mkv",
                    kept,
                    encode_id=None,
                    size_before=3072,
                    size_after=1024,
                )
                removed = root / "gone.mkv.shrinkray-original"  # never created
                db.add_retained(
                    connection,
                    root / "gone.mkv",
                    removed,
                    encode_id=None,
                    size_before=1024**3,
                    size_after=512 * 1024**2,
                )
            finally:
                connection.close()
            out = io.StringIO()
            with patch(
                "shrinkray.__main__.console",
                Console(file=out, width=200, color_system=None),
            ):
                result = CliRunner().invoke(app, ["retained", "list", "--db", str(db_file)])
            self.assertEqual(result.exit_code, 0, result.output)
            text = out.getvalue()
            self.assertIn("1 of 2 ledger rows have no file on disk", text)
            self.assertIn("1 retained original(s), 3.00 KB reclaimable", text)
            self.assertNotIn("2 retained original(s)", text)
            self.assertIn("(already removed)", text)

    def _list(self, db_file: Path) -> str:
        """Runs `retained list` and returns what it printed."""
        import io

        from rich.console import Console

        out = io.StringIO()
        with patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)):
            result = CliRunner().invoke(app, ["retained", "list", "--db", str(db_file)])
        self.assertEqual(result.exit_code, 0, result.output)
        return out.getvalue()

    def test_two_swaps_without_an_original_are_two_rows_without_a_file(self) -> None:
        """Issue #790: with nothing at the path, neither swap has a file."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            connection = db.connect(root / "meta.db")
            try:
                for _ in range(2):
                    db.add_retained(
                        connection,
                        root / "film.mkv",
                        root / "film.mkv.shrinkray-original",
                        encode_id=None,
                        size_before=900,
                        size_after=300,
                    )
            finally:
                connection.close()
            text = self._list(root / "meta.db")
        self.assertIn("2 of 2 ledger rows have no file on disk", text)
        self.assertNotIn("an earlier swap", text)

    def test_two_swaps_of_one_file_count_its_one_original_once(self) -> None:
        """Issue #790: encoded, restored by hand, encoded again leaves two
        ledger rows for one retained name; the disk holds one original."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kept = root / "film.mkv.shrinkray-original"
            kept.write_bytes(b"K" * 2048)
            connection = db.connect(root / "meta.db")
            try:
                for size_before in (3072, 2048):
                    db.add_retained(
                        connection,
                        root / "film.mkv",
                        kept,
                        encode_id=None,
                        size_before=size_before,
                        size_after=1024,
                    )
            finally:
                connection.close()
            text = self._list(root / "meta.db")
        self.assertIn("1 retained original(s), 2.00 KB reclaimable", text)
        # the path is on disk, so the older row is not called removed
        self.assertIn("(an earlier swap of the same file)", text)
        self.assertNotIn("already removed", text)
        self.assertNotIn("no file on disk", text)

    def test_the_total_is_the_size_on_disk(self) -> None:
        """Issue #790: a run without a database leaves no ledger row, so the
        file at the retained name can be another original than the recorded
        one. What the operator gets back is the file that is there."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kept = root / "film.mkv.shrinkray-original"
            kept.write_bytes(b"K" * 2048)
            connection = db.connect(root / "meta.db")
            try:
                db.add_retained(
                    connection,
                    root / "film.mkv",
                    kept,
                    encode_id=None,
                    size_before=5120,
                    size_after=1024,
                )
            finally:
                connection.close()
            text = self._list(root / "meta.db")
        self.assertIn("1 retained original(s), 2.00 KB reclaimable", text)

    def test_an_original_that_cannot_be_checked_is_not_called_removed(self) -> None:
        """Issue #790: a folder the system refuses to read says nothing about
        the original, so no row of it is "already removed" or totalled."""
        import errno

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kept = root / "film.mkv.shrinkray-original"
            connection = db.connect(root / "meta.db")
            try:
                for _ in range(2):  # an earlier swap of the file is as unknown
                    db.add_retained(
                        connection,
                        root / "film.mkv",
                        kept,
                        encode_id=None,
                        size_before=1024**3,
                        size_after=512 * 1024**2,
                    )
            finally:
                connection.close()
            real_stat = os.stat

            def refuse(path, *args, **kwargs):
                if str(path) == str(kept):
                    raise PermissionError(errno.EACCES, "Permission denied")
                return real_stat(path, *args, **kwargs)

            with patch("shrinkray.service.os.stat", side_effect=refuse):
                text = self._list(root / "meta.db")
        # both swaps of the file name the reason, the older one too
        self.assertEqual(text.count("(could not be checked: Permission denied)"), 2, text)
        self.assertNotIn("already removed", text)
        self.assertNotIn("have no file on disk", text)
        self.assertIn("2 of 2 ledger rows could not be checked and are not in the total", text)

    def test_sizes_use_a_unit_that_fits_the_value(self) -> None:
        """Issue #790: a sub-5 MB original prints in a fitting unit, not
        "0.00 GB"."""
        import io

        from rich.console import Console

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            try:
                small = root / "small.mkv.shrinkray-original"
                small.write_bytes(b"S" * 2 * 1024 * 1024)
                db.add_retained(
                    connection,
                    root / "small.mkv",
                    small,
                    encode_id=None,
                    size_before=2 * 1024 * 1024,
                    size_after=1024 * 1024,
                )
            finally:
                connection.close()
            out = io.StringIO()
            with patch(
                "shrinkray.__main__.console",
                Console(file=out, width=200, color_system=None),
            ):
                result = CliRunner().invoke(app, ["retained", "list", "--db", str(db_file)])
            self.assertEqual(result.exit_code, 0, result.output)
            text = out.getvalue()
            self.assertIn("2.00 MB -> 1.00 MB", text)
            self.assertIn("2.00 MB reclaimable", text)
            self.assertNotIn("0.00 GB", text)

    def test_a_bracketed_retained_path_prints_verbatim(self) -> None:
        """Issue #838: retained list rows are whole-data lines - markup tags
        and emoji codes in a retained path must survive verbatim."""
        import io

        from rich.console import Console

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_file = root / "meta.db"
            connection = db.connect(db_file)
            try:
                retained = root / "film [x265].mkv.shrinkray-original"
                db.add_retained(
                    connection,
                    root / "film [x265].mkv",
                    retained,
                    encode_id=None,
                    size_before=1024**3,
                    size_after=512 * 1024**2,
                )
                emoji_retained = root / "Disc:one:.shrinkray-original"
                db.add_retained(
                    connection,
                    root / "Disc:one:.mkv",
                    emoji_retained,
                    encode_id=None,
                    size_before=1024**3,
                    size_after=512 * 1024**2,
                )
                # an unmatched closing tag: a folder named "[" containing
                # "x265]" reads "/[/x265]/" - as markup that was a
                # MarkupError aborting the whole command
                closing_retained = root / "[" / "x265]" / "film.mkv.shrinkray-original"
                db.add_retained(
                    connection,
                    root / "[" / "x265]" / "film.mkv",
                    closing_retained,
                    encode_id=None,
                    size_before=1024**3,
                    size_after=512 * 1024**2,
                )
            finally:
                connection.close()
            out = io.StringIO()
            with patch(
                "shrinkray.__main__.console",
                Console(file=out, width=200, color_system=None),
            ):
                result = CliRunner().invoke(app, ["retained", "list", "--db", str(db_file)])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn(str(retained), out.getvalue())
            self.assertIn("1.00 GB -> 512.00 MB", out.getvalue())
            self.assertIn(str(emoji_retained), out.getvalue())
            self.assertIn(str(closing_retained), out.getvalue())


class TestUnsearchableDatabasePath(unittest.TestCase):
    """Issue #1048: an unsearchable database path is unreadable, not absent."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        self.db_file = self.data / "metadata.db"
        self.movie = self.root / "film.mkv"
        self.movie.write_bytes(b"S" * 400)
        self.retained = self.root / "film.mkv.shrinkray-original"
        self.retained.write_bytes(b"O" * 1000)
        connection = db.connect(self.db_file)
        try:
            db.add_retained(
                connection,
                self.movie,
                self.retained,
                encode_id=None,
                size_before=1000,
                size_after=400,
            )
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.data.chmod(0o755)
        self.tmp.cleanup()

    @contextmanager
    def _unsearchable_database_folder(self):
        """Makes the database's folder unsearchable; on platforms or as root
        where permission bits do not refuse it, makes its stat raise EACCES."""
        can_chmod = os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0
        if can_chmod:
            self.data.chmod(0)
            try:
                yield
            finally:
                self.data.chmod(0o755)
            return
        original_stat = Path.stat

        def refuse(path, *args, **kwargs):
            if path == self.db_file:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", refuse):
            yield

    def _invoke_retained(self, *argv: str) -> tuple[object, str]:
        from loguru import logger

        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
        try:
            result = CliRunner().invoke(app, list(argv))
        finally:
            logger.remove(sink_id)
        return result, "".join(captured)

    def test_retained_list_reports_an_unsearchable_path_as_unreadable(self) -> None:
        with self._unsearchable_database_folder():
            result, message = self._invoke_retained("retained", "list", "--db", str(self.db_file))
        self.assertEqual(result.exit_code, 1, message)
        self.assertIn(str(self.db_file), message)
        self.assertIn("cannot be inspected or read", message)
        self.assertNotIn("not found", message)

    def test_retained_restore_reports_an_unsearchable_path_as_unreadable(self) -> None:
        with self._unsearchable_database_folder():
            result, message = self._invoke_retained(
                "retained", "restore", str(self.movie), "--db", str(self.db_file)
            )
        self.assertEqual(result.exit_code, 1, message)
        self.assertIn(str(self.db_file), message)
        self.assertIn("cannot be inspected or read", message)
        self.assertNotIn("not found", message)
        self.assertNotIn("by hand", message)
        self.assertEqual(self.movie.read_bytes(), b"S" * 400)
        self.assertTrue(self.retained.exists())

    def test_doctor_reports_an_unsearchable_path_and_still_checks_the_toolchain(self) -> None:
        import io

        from rich.console import Console

        out = io.StringIO()
        with (
            self._unsearchable_database_folder(),
            patch("shrinkray.service.all_problems", return_value=[]) as problems,
            patch("shrinkray.service.stale_scratch_findings", return_value=[]),
            patch(
                "shrinkray.__main__.console",
                Console(file=out, width=200, color_system=None),
            ),
        ):
            result = CliRunner().invoke(app, ["doctor", "--db", str(self.db_file)])
        text = out.getvalue()
        self.assertEqual(result.exit_code, 1, text)
        self.assertEqual(problems.call_count, 1, "the toolchain check still runs")
        self.assertIn(str(self.db_file), text)
        self.assertIn("cannot be inspected or read", text)
        self.assertNotIn("no database found", text)
        self.assertIn("Toolchain is healthy", text)

    def test_a_path_component_that_is_a_file_is_still_absent(self) -> None:
        blocker = self.root / "not-a-folder"
        blocker.write_text("x", encoding="utf-8")
        missing = blocker / "metadata.db"
        result, message = self._invoke_retained("retained", "list", "--db", str(missing))
        self.assertEqual(result.exit_code, 1, message)
        self.assertIn("not found", message)
        self.assertNotIn("cannot be inspected or read", message)


class TestUnopenableExplicitDatabasePath(unittest.TestCase):
    """Issue #1046: an explicit --db that cannot be opened is a clean CLI
    error naming the path and the remedy, not an uncaught sqlite3 error."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        self.config = self.root / "config.json"
        self.config.write_text('{"quality": {"target_vmaf": 96}}', encoding="utf-8")
        self.movie = self.root / "missing.mkv"
        self.db_file = self.data / "metadata.db"
        connection = db.connect(self.db_file)
        connection.close()
        self.addCleanup(config_helper.reset_config)
        config_helper.reset_config()

    def tearDown(self) -> None:
        self.data.chmod(0o755)
        self.tmp.cleanup()

    @contextmanager
    def _unopenable_database_folder(self):
        """Makes the database's folder unsearchable; on platforms or as root
        where permission bits do not refuse it, makes opening the database fail."""
        can_chmod = os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0
        if can_chmod:
            self.data.chmod(0)
            try:
                yield
            finally:
                self.data.chmod(0o755)
            return
        with patch(
            "shrinkray.db.connect",
            side_effect=sqlite3.OperationalError("unable to open database file"),
        ):
            yield

    def _invoke(self, argv: list[str], *, unopenable: bool = True) -> tuple[Any, list[str]]:
        from loguru import logger

        captured: list[str] = []
        sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
        folder = self._unopenable_database_folder() if unopenable else contextlib.nullcontext()
        try:
            with patch("shrinkray.service.all_problems", return_value=[]), folder:
                result = CliRunner().invoke(app, argv)
        finally:
            logger.remove(sink_id)
        return result, captured

    def _assert_clean_open_error(self, result: Any, captured: list[str], done: str) -> None:
        self.assertEqual(result.exit_code, 1, captured)
        self.assertIsInstance(result.exception, SystemExit, repr(result.exception))
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the error must be one line")
        self.assertIn(str(self.db_file), line)
        self.assertIn("could not be opened", line)
        self.assertIn("Check the path", line)
        self.assertIn("permissions", line)
        self.assertIn(f"nothing was {done}", line)
        self.assertNotIn("Traceback", result.output)

    def test_plan_reports_an_unopenable_explicit_database(self) -> None:
        result, captured = self._invoke(
            [
                "plan",
                str(self.movie),
                "--config",
                str(self.config),
                "--db",
                str(self.db_file),
                "--no-table",
            ]
        )
        self._assert_clean_open_error(result, captured, "planned")

    def test_encode_reports_an_unopenable_explicit_database(self) -> None:
        result, captured = self._invoke(
            [
                "encode",
                str(self.movie),
                "--config",
                str(self.config),
                "--db",
                str(self.db_file),
                "--dry-run",
            ]
        )
        self._assert_clean_open_error(result, captured, "encoded")

    def test_an_explicit_database_under_a_missing_folder_is_reported_cleanly(self) -> None:
        """Cross-platform real open failure: SQLite cannot create the file
        because its folder does not exist."""
        self.db_file = self.root / "missing" / "metadata.db"
        for argv, done in (
            (
                [
                    "plan",
                    str(self.movie),
                    "--config",
                    str(self.config),
                    "--db",
                    str(self.db_file),
                    "--no-table",
                ],
                "planned",
            ),
            (
                [
                    "encode",
                    str(self.movie),
                    "--config",
                    str(self.config),
                    "--db",
                    str(self.db_file),
                    "--dry-run",
                ],
                "encoded",
            ),
        ):
            with self.subTest(command=argv[0]):
                config_helper.reset_config()
                result, captured = self._invoke(argv, unopenable=False)
                self._assert_clean_open_error(result, captured, done)


class TestInstanceDatabaseResolution(unittest.TestCase):
    """Issue #789: doctor and retained resolve the container's instance
    database without flags - the way setup already does, through
    $SHRINKRAY_CONFIG - instead of looking for ./metadata.db in the working
    directory (in the container: /app)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()
        # the working directory must not carry a metadata.db of its own: the
        # pre-fix fallback (./metadata.db) would then find one and the test
        # would not prove the instance database was read
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)

    def tearDown(self) -> None:
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def test_doctor_opens_the_instance_database_without_db_flag(self) -> None:
        """With $SHRINKRAY_CONFIG set and no --db, doctor reads the instance
        database: a dead path recorded there becomes a finding."""
        import io

        from rich.console import Console

        dead = self.data / "movies" / "gone.mkv"
        connection = db.connect(self.data / "metadata.db")
        try:
            db.upsert_file(
                connection,
                db.MovieRecord(path=dead, mtime=1.0, size=100, name="gone", category="Movies"),
            )
        finally:
            connection.close()
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(self.data / "config.json")}),
            patch("shrinkray.service.all_problems", return_value=[]),
            patch("shrinkray.service.stale_scratch_findings", return_value=[]),
            patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)),
        ):
            result = CliRunner().invoke(app, ["doctor"])
        self.assertEqual(result.exit_code, 1, out.getvalue())
        self.assertIn("dead path", out.getvalue())
        self.assertIn(str(dead), out.getvalue())

    def test_retained_list_opens_the_instance_database_without_db_flag(self) -> None:
        """With $SHRINKRAY_CONFIG set and no --db, retained list reads the
        instance database: the ledger row it holds is printed."""
        import io

        from rich.console import Console

        source = self.data / "movies" / "film.mkv"
        original = self.data / "movies" / "film.mkv.shrinkray-original"
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(b"O")  # on disk: the row counts (issue #790)
        connection = db.connect(self.data / "metadata.db")
        try:
            db.add_retained(
                connection,
                source,
                original,
                encode_id=None,
                size_before=1024**3,
                size_after=512 * 1024**2,
            )
        finally:
            connection.close()
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"SHRINKRAY_CONFIG": str(self.data / "config.json")}),
            patch("shrinkray.__main__.console", Console(file=out, width=200, color_system=None)),
        ):
            result = CliRunner().invoke(app, ["retained", "list"])
        self.assertEqual(result.exit_code, 0, out.getvalue())
        self.assertIn(str(original), out.getvalue())
        self.assertIn("1 retained original(s)", out.getvalue())

    def test_doctor_without_the_env_states_the_library_was_not_checked(self) -> None:
        """No $SHRINKRAY_CONFIG and no database in the working directory: the
        FIRST line states the library was not checked, the toolchain verdict
        follows, and the exit code stays 0 (the #241 install-check pin)."""
        import io

        from rich.console import Console

        out = io.StringIO()
        env = mock.patch.dict(os.environ)
        env.start()
        os.environ.pop("SHRINKRAY_CONFIG", None)
        cwd = tempfile.TemporaryDirectory()
        os.chdir(cwd.name)
        try:
            with (
                patch("shrinkray.service.all_problems", return_value=[]),
                patch("shrinkray.service.stale_scratch_findings", return_value=[]),
                patch(
                    "shrinkray.__main__.console", Console(file=out, width=200, color_system=None)
                ),
            ):
                result = CliRunner().invoke(app, ["doctor"])
        finally:
            os.chdir(self.old_cwd)
            cwd.cleanup()
            env.stop()
        self.assertEqual(result.exit_code, 0, out.getvalue())
        first_line = out.getvalue().splitlines()[0]
        self.assertIn("not checked", first_line)
        self.assertIn("Toolchain is healthy", out.getvalue())


class TestThreadsHelp(unittest.TestCase):
    """The --threads help states the fallback the code performs, and no help
    string still advertises a "Quality mode" (issue #202 removed it; #528)."""

    def test_the_threads_help_states_the_fallback(self) -> None:
        runner = CliRunner()
        for command in ("encode", "plan"):
            result = runner.invoke(app, [command, "--help"])
            self.assertEqual(result.exit_code, 0, result.output)
            # rich wraps the help at spaces: assert on fragments that stay
            # one token
            self.assertIn(
                "handbrake.max_threads",
                result.output,
                f"{command}'s --threads help names the fallback",
            )
            self.assertNotIn("(0 = all cores)", result.output)
            self.assertNotIn("Quality", result.output, f"{command}'s help strings")

    def test_cap_threads_config_value_semantics(self) -> None:
        """The fallback's target: the config's cap is used as-is; its 0 means
        all cores (cap_threads returns None, the encoder runs uncapped)."""
        from shrinkray.engine.pipeline import cap_threads

        self.assertEqual(cap_threads(4), 4)
        self.assertIsNone(cap_threads(0))
        self.assertIsNone(cap_threads(None))


class TestProgressDescriptionColumn(unittest.TestCase):
    """Issue #838: the progress bar's description column parsed markup and
    emoji, so a movie named 'film [x265].mkv' lost its bracket segment and
    ':one:' turned into an emoji on the bar."""

    def test_the_description_column_prints_a_bracketed_name_verbatim(self) -> None:
        import io

        from rich.console import Console
        from rich.progress import Progress, TextColumn

        from shrinkray.__main__ import _PROGRESS_COLUMNS

        column = next(c for c in _PROGRESS_COLUMNS if isinstance(c, TextColumn))
        with Progress(
            column,
            console=Console(file=io.StringIO(), width=200, color_system=None),
            transient=True,
        ) as progress:
            task_id = progress.add_task("Waiting...", total=100)
            progress.update(task_id, description="Encoding 'film [x265].mkv' :one:")
            text = column.render(progress.tasks[0])
        self.assertIn("film [x265].mkv", text.plain)
        self.assertIn(":one:", text.plain)
