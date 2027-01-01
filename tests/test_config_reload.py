"""The config on /data and the reload at the next file (issue #247).

The container's config must survive restarts and image updates, so the first
command creates /data/config.json from the image's defaults and never overwrites
it. A long-running process applies a saved change at its next file, and an edit
that does not parse or validate never replaces a working config.
"""

import errno
import json
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import config as config_module
from shrinkray.config import (
    CONFIG_ENV_VAR,
    CONFIG_SEED_ENV_VAR,
    load_config,
    refresh_config,
    reset_config,
    seed_config_file,
    seed_config_from_env,
)
from shrinkray.engine import plan as engine_plan
from shrinkray.engine import watch as watch_mod
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app

REPO = Path(__file__).resolve().parent.parent


def _write_config(path: Path, data: dict, mtime_ns: int) -> None:
    """Writes a config with an explicit mtime, so a change never depends on
    the filesystem's timestamp granularity."""
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, ns=(mtime_ns, mtime_ns))


class TestSeedConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.seed = self.root / "seed.json"
        self.seed.write_text('{"app": {"auto_backlog": true}}', encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_a_missing_config_is_created_from_the_seed(self) -> None:
        target = self.root / "data" / "config.json"  # the folder does not exist yet
        self.assertTrue(seed_config_file(target, self.seed))
        self.assertEqual(target.read_bytes(), self.seed.read_bytes())

    def test_an_existing_config_is_never_overwritten(self) -> None:
        """The operator's file wins: a new image's defaults must not replace it."""
        target = self.root / "config.json"
        target.write_text('{"handbrake": {"max_threads": 4}}', encoding="utf-8")
        self.assertFalse(seed_config_file(target, self.seed))
        self.assertEqual(target.read_text(encoding="utf-8"), '{"handbrake": {"max_threads": 4}}')

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_the_copy_takes_the_seed_permissions_not_the_temp_files(self) -> None:
        """mkstemp creates 0600; a config the operator cannot read from their
        share would be a support ticket."""
        os.chmod(self.seed, 0o644)
        target = self.root / "config.json"
        seed_config_file(target, self.seed)
        self.assertEqual(target.stat().st_mode & 0o777, 0o644)

    def test_no_temp_file_is_left_behind(self) -> None:
        target = self.root / "config.json"
        seed_config_file(target, self.seed)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json", "seed.json"])

    def test_a_target_created_concurrently_is_kept(self) -> None:
        """A second process that wins the race keeps its file; the link fails
        rather than replacing it, and the temp copy is removed."""
        target = self.root / "config.json"
        real_link = os.link

        def racing_link(src: str, dst: Path) -> None:
            Path(dst).write_text('{"winner": true}', encoding="utf-8")
            real_link(src, dst)

        with mock.patch.object(config_module.os, "link", side_effect=racing_link):
            self.assertFalse(seed_config_file(target, self.seed))
        self.assertEqual(target.read_text(encoding="utf-8"), '{"winner": true}')
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["config.json", "seed.json"])

    def test_the_environment_drives_the_seeding(self) -> None:
        target = self.root / "config.json"
        with mock.patch.dict(
            os.environ, {CONFIG_ENV_VAR: str(target), CONFIG_SEED_ENV_VAR: str(self.seed)}
        ):
            seed_config_from_env()
        self.assertTrue(target.is_file())

    def test_without_the_environment_nothing_happens(self) -> None:
        """Outside the container neither variable is set: no file appears."""
        with mock.patch.dict(os.environ, {}, clear=True):
            seed_config_from_env()
        self.assertEqual([p.name for p in self.root.iterdir()], ["seed.json"])

    def test_an_unreadable_seed_is_reported_not_raised(self) -> None:
        target = self.root / "config.json"
        env = {CONFIG_ENV_VAR: str(target), CONFIG_SEED_ENV_VAR: str(self.root / "missing.json")}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(config_module, "log_error") as log_error,
        ):
            seed_config_from_env()
        self.assertFalse(target.exists())
        log_error.assert_called_once()
        self.assertIn("missing.json", log_error.call_args.args[0])

    def test_every_cli_command_seeds_first(self) -> None:
        """The CLI's callback runs before the command, so the container's first
        command (server or one-shot) creates the operator's config."""
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        target = self.root / "config.json"
        env = {CONFIG_ENV_VAR: str(target), CONFIG_SEED_ENV_VAR: str(self.seed)}
        with mock.patch.dict(os.environ, env):
            # `recover` without --dir fails fast after the callback ran
            result = CliRunner().invoke(app, ["retained", "recover"])
        self.assertEqual(result.exit_code, 1)
        self.assertTrue(target.is_file())


class TestRefreshConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"
        self.mtime = time.time_ns() - 10**12
        _write_config(self.path, {"handbrake": {"max_threads": 2}}, self.mtime)
        reset_config()
        self.config = load_config(config_file=self.path)

    def tearDown(self) -> None:
        reset_config()
        self.tmp.cleanup()

    def _change(self, data: dict | str) -> None:
        self.mtime += 10**9
        if isinstance(data, str):
            self.path.write_text(data, encoding="utf-8")
            os.utime(self.path, ns=(self.mtime, self.mtime))
        else:
            _write_config(self.path, data, self.mtime)

    def test_an_unchanged_file_is_not_read_again(self) -> None:
        with mock.patch.object(config_module.json, "loads") as loads:
            self.assertIs(refresh_config(), self.config)
        loads.assert_not_called()

    def test_a_saved_change_is_applied(self) -> None:
        self._change({"handbrake": {"max_threads": 6}})
        self.assertEqual(refresh_config().handbrake_max_threads, 6)
        self.assertIsNone(config_module.config_error)

    def test_an_invalid_edit_keeps_the_previous_settings(self) -> None:
        """A half-typed or out-of-schema edit must not stop or reconfigure a
        running app: the last good config stays, and the reason is visible."""
        for bad in ("{not json", {"eligibility": {"min_source_height": 720}}):
            with self.subTest(bad=bad):
                self._change(bad)
                self.assertIs(refresh_config(), self.config)
                self.assertIn("not applied", config_module.config_error or "")
                self.assertIn(str(self.path), config_module.config_error or "")

    def test_a_bad_file_is_reported_once_not_per_file(self) -> None:
        self._change("{not json")
        with mock.patch.object(config_module, "log_error") as log_error:
            refresh_config()
            refresh_config()
            refresh_config()
        log_error.assert_called_once()

    def test_fixing_the_file_clears_the_error(self) -> None:
        self._change("{not json")
        refresh_config()
        self._change({"handbrake": {"max_threads": 3}})
        self.assertEqual(refresh_config().handbrake_max_threads, 3)
        self.assertIsNone(config_module.config_error)

    def test_a_deleted_file_is_an_error_not_a_reset_to_defaults(self) -> None:
        self.path.unlink()
        self.assertIs(refresh_config(), self.config)
        self.assertIn("no longer exists", config_module.config_error or "")

    def test_an_explicit_file_wins_over_an_already_cached_config(self) -> None:
        """--config is an instruction, not a cache hint (issue #328).

        load_config returned the cached config before consulting config_file, so a
        process that had loaded any config silently ignored the explicit file.
        The repo's own tracked ./config.json is what made this visible: a test
        running from the repo root read it instead of the file it passed.
        """
        other = Path(self.tmp.name) / "other.json"
        _write_config(other, {"handbrake": {"max_threads": 9}}, self.mtime)
        # self.config is cached from self.path; the explicit file must still win
        self.assertEqual(load_config(config_file=other).handbrake_max_threads, 9)
        # and the cache now refers to the explicit file, so a no-arg load keeps it
        self.assertEqual(load_config().handbrake_max_threads, 9)

    def test_a_rejected_explicit_file_leaves_the_cache_identity_intact(self) -> None:
        """A bad explicit file must not become the file refresh_config watches.

        Recording the path before Conf(data) validated left the cache pointing at a
        file whose settings are not in effect: refresh_config would then watch the
        rejected file, and a retry would silently return the stale settings.
        """
        bad = Path(self.tmp.name) / "bad.json"
        bad.write_text(json.dumps({"eligibility": {"min_source_height": 720}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(config_file=bad)
        # the cache still refers to the good file, and still yields its settings
        self.assertEqual(load_config().handbrake_max_threads, 2)


class TestConfigFileReadErrors(unittest.TestCase):
    """Issue #1031: invalid JSON or an unreadable config file is one actionable
    line naming the file and the fix, not a raw JSONDecodeError or OSError; a
    running process keeps its last-good settings and reports it in
    config_error."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"
        reset_config()
        self.addCleanup(reset_config)
        self.stamp = time.time_ns() - 10**12

    def _write(self, text: str, *, bump: bool = False) -> None:
        if bump:
            self.stamp += 10**9
        self.path.write_text(text, encoding="utf-8")
        os.utime(self.path, ns=(self.stamp, self.stamp))

    def test_invalid_json_on_load_names_the_file_syntax_and_fix_in_one_line(self) -> None:
        self._write('{"quality": {"target_vmaf": 96,}}')
        with self.assertRaises(config_module.ConfigError) as ctx:
            load_config(config_file=self.path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(self.path), message)
        self.assertIn("JSON syntax", message)
        self.assertIn("Fix the JSON syntax in the file", message)
        self.assertNotIn("Traceback", message)
        self.assertNotIn("json.decoder", message)

    def test_invalid_json_on_reload_keeps_last_good_and_reports_the_fix(self) -> None:
        self._write('{"quality": {"target_vmaf": 95}}')
        kept = load_config(config_file=self.path)
        self._write('{"quality": {"target_vmaf": 95,}}', bump=True)
        self.assertIs(refresh_config(), kept)
        self.assertEqual(kept.target_vmaf, 95)
        error = config_module.config_error or ""
        self.assertIn("not applied", error)
        self.assertIn("previous settings stay in effect", error)
        self.assertIn(str(self.path), error)
        self.assertIn("JSON syntax", error)
        self.assertIn("Fix the JSON syntax in the file", error)
        self.assertNotIn("\n", error)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_an_unreadable_file_on_load_names_the_file_read_and_fix_in_one_line(self) -> None:
        self._write('{"quality": {"target_vmaf": 96}}')
        self.path.chmod(0o000)
        self.addCleanup(self.path.chmod, 0o644)
        with self.assertRaises(config_module.ConfigError) as ctx:
            load_config(config_file=self.path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(self.path), message)
        self.assertIn("could not be read", message)
        self.assertIn("permissions", message)
        self.assertIn("folder", message)
        self.assertNotIn("then fix the file", message)
        self.assertNotIn("Traceback", message)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_an_unreadable_folder_holding_the_config_is_refused_not_defaults(self) -> None:
        """A stat that cannot enter the folder must not read as a missing file:
        the code defaults can widen what gets encoded."""
        self._write('{"quality": {"target_vmaf": 96}}')
        self.path.parent.chmod(0o000)
        self.addCleanup(self.path.parent.chmod, 0o755)
        with self.assertRaises(config_module.ConfigError) as ctx:
            load_config(config_file=self.path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(self.path), message)
        self.assertIn("could not be read", message)
        self.assertIn("permissions", message)
        self.assertIn("folder", message)

    def test_an_unrepresentable_config_path_keeps_last_good_on_refresh(self) -> None:
        """Issue #1046: a ValueError from stat (an embedded NUL path) is
        judged like any other stat failure on refresh, keeping the last-good
        config and reporting the reason instead of raising."""
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        with mock.patch.object(
            config_module, "_file_signature", side_effect=ValueError("embedded null byte")
        ):
            self.assertIs(refresh_config(), kept)
        error = config_module.config_error or ""
        self.assertNotIn("\n", error)
        self.assertIn("not applied", error)
        self.assertIn("previous settings stay in effect", error)
        self.assertIn("embedded null byte", error)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_an_unreadable_file_on_reload_keeps_last_good_and_reports_the_fix(self) -> None:
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        self._write('{"quality": {"target_vmaf": 94}}', bump=True)
        self.path.chmod(0o000)
        self.addCleanup(self.path.chmod, 0o644)
        self.assertIs(refresh_config(), kept)
        error = config_module.config_error or ""
        self.assertIn("not applied", error)
        self.assertIn("previous settings stay in effect", error)
        self.assertIn(str(self.path), error)
        self.assertIn("could not be read", error)
        self.assertIn("permissions", error)
        self.assertNotIn("\n", error)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_restoring_read_permission_after_a_failed_reload_applies_the_file(self) -> None:
        """Issue #1052: restoring read permission changes neither mtime nor
        size, so the reload signature must notice the permission change."""
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        self._write('{"quality": {"target_vmaf": 93}}', bump=True)
        self.path.chmod(0o000)
        self.addCleanup(self.path.chmod, 0o644)
        self.assertIs(refresh_config(), kept)
        self.assertEqual(kept.target_vmaf, 94)
        self.assertIn("permissions", config_module.config_error or "")

        before = self.path.stat()
        self.path.chmod(0o644)
        after = self.path.stat()
        self.assertEqual((after.st_mtime_ns, after.st_size), (before.st_mtime_ns, before.st_size))

        self.assertEqual(refresh_config().target_vmaf, 93)
        self.assertIsNone(config_module.config_error)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_an_unreadable_reload_is_reported_once_while_permissions_stay_denied(self) -> None:
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        self._write('{"quality": {"target_vmaf": 93}}', bump=True)
        self.path.chmod(0o000)
        self.addCleanup(self.path.chmod, 0o644)
        with mock.patch.object(config_module, "log_error") as log_error:
            refresh_config()
            refresh_config()
            refresh_config()
        log_error.assert_called_once()
        self.assertIs(refresh_config(), kept)

    def test_a_non_object_json_on_load_is_refused_with_one_line_naming_the_fix(self) -> None:
        for text, kind in (
            ('"hello"', "a string"),
            ("1", "a number"),
            ("true", "a boolean"),
            ("[]", "a list"),
            ("null", "null"),
            ("[1, 2]", "a list"),
        ):
            with self.subTest(text=text):
                reset_config()
                self._write(text, bump=True)
                with self.assertRaises(config_module.ConfigError) as ctx:
                    load_config(config_file=self.path)
                message = str(ctx.exception)
                self.assertNotIn("\n", message)
                self.assertIn(str(self.path), message)
                self.assertIn("JSON object", message)
                self.assertIn(kind, message)
                self.assertIn("Fix the file", message)
                self.assertNotIn("Traceback", message)

    def test_a_non_object_json_on_reload_keeps_last_good_and_reports_the_fix(self) -> None:
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        for text in ('"abc"', "42", "true", "[]", "null", "[1, 2]"):
            with self.subTest(text=text):
                self._write(text, bump=True)
                self.assertIs(refresh_config(), kept)
                self.assertEqual(kept.target_vmaf, 94)
                error = config_module.config_error or ""
                self.assertIn("not applied", error)
                self.assertIn(str(self.path), error)
                self.assertIn("JSON object", error)
                self.assertNotIn("\n", error)
        self._write('{"quality": {"target_vmaf": 93}}', bump=True)
        self.assertEqual(refresh_config().target_vmaf, 93)
        self.assertIsNone(config_module.config_error)

    def test_a_utf8_bom_config_loads_and_reloads(self) -> None:
        self._write('\ufeff{"quality": {"target_vmaf": 94}}')
        self.assertEqual(load_config(config_file=self.path).target_vmaf, 94)
        self._write('\ufeff{"quality": {"target_vmaf": 93}}', bump=True)
        self.assertEqual(refresh_config().target_vmaf, 93)

    def test_a_config_path_that_is_a_directory_names_the_directory_not_permissions(self) -> None:
        directory = Path(self.tmp.name) / "not-a-file"
        directory.mkdir()
        with self.assertRaises(config_module.ConfigError) as ctx:
            config_module.read_config_data(directory)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(directory), message)
        self.assertIn("directory", message)
        self.assertNotIn("permissions", message)

    def test_a_directory_config_path_on_load_is_refused_with_one_line(self) -> None:
        """Issue #1053: a directory at the config path is a broken path, not a
        missing file; load_config refuses it with the setup wording instead of
        logging "not found" and using the code defaults."""
        directory = Path(self.tmp.name) / "config-dir"
        directory.mkdir()
        with (
            mock.patch.object(
                Path, "read_text", side_effect=AssertionError("must not open a directory")
            ),
            self.assertRaises(config_module.ConfigError) as ctx,
        ):
            load_config(config_file=directory)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(directory), message)
        self.assertIn("directory", message)
        self.assertIn("not a file", message)
        self.assertIn("Point the config path at the config.json file itself.", message)
        self.assertNotIn("not found", message)
        self.assertNotIn("permissions", message)

    @unittest.skipIf(not hasattr(os, "mkfifo"), "FIFOs are POSIX-only")
    def test_a_fifo_config_path_on_load_is_refused_without_reading_it(self) -> None:
        fifo = Path(self.tmp.name) / "config.fifo"
        os.mkfifo(fifo)
        with (
            mock.patch.object(
                Path, "read_text", side_effect=AssertionError("must not open a FIFO")
            ),
            self.assertRaises(config_module.ConfigError) as ctx,
        ):
            load_config(config_file=fifo)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(fifo), message)
        self.assertIn("not a regular file", message)
        self.assertIn("Point the config path at the config.json file itself.", message)

    def test_a_missing_config_path_still_uses_the_defaults(self) -> None:
        """Only a genuinely absent config path uses the code defaults."""
        missing = Path(self.tmp.name) / "absent" / "config.json"
        with mock.patch.object(config_module, "log_warning") as log_warning:
            conf = load_config(config_file=missing)
        self.assertEqual(conf.target_vmaf, config_module.DEFAULT_TARGET_VMAF)
        self.assertEqual(conf.extensions, config_module.DEFAULT_EXTENSIONS)
        self.assertTrue(
            any("not found" in call.args[0] for call in log_warning.call_args_list),
            log_warning.call_args_list,
        )

    def test_a_directory_config_path_is_named_before_it_is_read(self) -> None:
        """On Windows opening a directory raises PermissionError, so the
        directory is recognised from its mode before any read is attempted."""
        directory = Path(self.tmp.name) / "not-a-file"
        directory.mkdir()
        denied = PermissionError(13, "Permission denied", str(directory))
        with (
            mock.patch.object(Path, "read_text", side_effect=denied),
            self.assertRaises(config_module.ConfigError) as ctx,
        ):
            config_module.read_config_data(directory)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(directory), message)
        self.assertIn("directory", message)
        self.assertNotIn("permissions", message)

    def test_a_json_integer_past_the_digit_limit_is_refused_in_one_line(self) -> None:
        self._write('{"a": ' + "9" * 5000 + "}")
        with self.assertRaises(config_module.ConfigError) as ctx:
            load_config(config_file=self.path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(self.path), message)
        self.assertIn("could not be parsed", message)
        self.assertIn("a number in it is too long to parse", message)
        self.assertIn("Fix the JSON", message)
        self.assertNotIn("sys.set_int_max_str_digits", message)
        self.assertNotIn("Exceeds the limit", message)
        self.assertNotIn("Traceback", message)

    def test_a_json_integer_past_the_digit_limit_on_reload_keeps_last_good(self) -> None:
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        self._write('{"a": ' + "9" * 5000 + "}", bump=True)
        self.assertIs(refresh_config(), kept)
        self.assertEqual(kept.target_vmaf, 94)
        error = config_module.config_error or ""
        self.assertIn("not applied", error)
        self.assertIn(str(self.path), error)
        self.assertIn("could not be parsed", error)
        self.assertIn("a number in it is too long to parse", error)
        self.assertNotIn("sys.set_int_max_str_digits", error)
        self.assertNotIn("\n", error)
        self._write('{"quality": {"target_vmaf": 93}}', bump=True)
        self.assertEqual(refresh_config().target_vmaf, 93)
        self.assertIsNone(config_module.config_error)

    def test_a_decoder_recursion_error_on_load_is_refused_with_operator_wording(self) -> None:
        """The operator wording is pinned without depending on how deep the
        interpreter's JSON decoder can recurse before raising."""
        self._write('{"quality": {"target_vmaf": 96}}')
        failure = RecursionError(
            "maximum recursion depth exceeded while decoding a JSON array from a unicode string"
        )
        with (
            mock.patch.object(config_module.json, "loads", side_effect=failure),
            self.assertRaises(config_module.ConfigError) as ctx,
        ):
            load_config(config_file=self.path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(self.path), message)
        self.assertIn("could not be parsed", message)
        self.assertIn("its nesting is too deep", message)
        self.assertIn("Fix the JSON", message)
        self.assertNotIn("Stack overflow", message)
        self.assertNotIn("recursion", message.lower())
        self.assertNotIn("decoding a JSON", message)
        self.assertNotIn("Traceback", message)

    def test_a_decoder_recursion_error_on_reload_keeps_last_good_and_clears_after_fix(
        self,
    ) -> None:
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        self._write('{"quality": {"target_vmaf": 95}}', bump=True)
        failure = RecursionError(
            "maximum recursion depth exceeded while decoding a JSON array from a unicode string"
        )
        with mock.patch.object(config_module.json, "loads", side_effect=failure):
            self.assertIs(refresh_config(), kept)
        error = config_module.config_error or ""
        self.assertIn("not applied", error)
        self.assertIn(str(self.path), error)
        self.assertIn("could not be parsed", error)
        self.assertIn("its nesting is too deep", error)
        self.assertIn("Fix the JSON", error)
        self.assertNotIn("Stack overflow", error)
        self.assertNotIn("recursion", error.lower())
        self.assertNotIn("decoding a JSON", error)
        self.assertNotIn("\n", error)
        self._write('{"quality": {"target_vmaf": 93}}', bump=True)
        self.assertEqual(refresh_config().target_vmaf, 93)
        self.assertIsNone(config_module.config_error)

    def test_a_deeply_nested_json_is_refused_with_operator_wording(self) -> None:
        self._write("[" * 100000 + "]" * 100000)
        with self.assertRaises(config_module.ConfigError) as ctx:
            load_config(config_file=self.path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(self.path), message)
        # CPython 3.15.3's decoder returns this array as a list instead of
        # raising RecursionError (3.10 and 3.15.0b3 raise), so either refusal is
        # valid: nesting too deep or a top-level value that is not an object.
        parse_refusal = (
            "could not be parsed" in message
            and "its nesting is too deep" in message
            and "Fix the JSON" in message
        )
        shape_refusal = (
            "top level must be a JSON object" in message
            and "not a list" in message
            and "Fix the file" in message
        )
        self.assertTrue(parse_refusal or shape_refusal, message)
        self.assertNotIn("Stack overflow", message)
        self.assertNotIn("recursion", message.lower())
        self.assertNotIn("decoding a JSON", message)
        self.assertNotIn("Traceback", message)

    def test_a_deeply_nested_json_on_reload_keeps_last_good(self) -> None:
        self._write('{"quality": {"target_vmaf": 94}}')
        kept = load_config(config_file=self.path)
        self._write("[" * 100000 + "]" * 100000, bump=True)
        self.assertIs(refresh_config(), kept)
        error = config_module.config_error or ""
        self.assertIn("not applied", error)
        # CPython 3.15.3's decoder returns this array as a list instead of
        # raising RecursionError (3.10 and 3.15.0b3 raise), so either refusal is
        # valid: nesting too deep or a top-level value that is not an object.
        parse_refusal = (
            "could not be parsed" in error
            and "its nesting is too deep" in error
            and "Fix the JSON" in error
        )
        shape_refusal = (
            "top level must be a JSON object" in error
            and "not a list" in error
            and "Fix the file" in error
        )
        self.assertTrue(parse_refusal or shape_refusal, error)
        self.assertNotIn("Stack overflow", error)
        self.assertNotIn("recursion", error.lower())
        self.assertNotIn("\n", error)
        self._write('{"quality": {"target_vmaf": 93}}', bump=True)
        self.assertEqual(refresh_config().target_vmaf, 93)
        self.assertIsNone(config_module.config_error)

    def test_an_other_oserror_states_a_remedy_too(self) -> None:
        self._write('{"quality": {"target_vmaf": 96}}')
        failure = OSError(errno.EIO, "Input/output error")
        with (
            mock.patch.object(Path, "read_text", side_effect=failure),
            self.assertRaises(config_module.ConfigError) as ctx,
        ):
            load_config(config_file=self.path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(self.path), message)
        self.assertIn("could not be read", message)
        self.assertIn("Input/output error", message)
        self.assertIn("Check the config path", message)
        self.assertNotIn("then fix the file", message)

    def test_an_empty_config_file_is_refused_as_empty_not_decoder_wording(self) -> None:
        for text in ("", "   \n\t\n"):
            with self.subTest(text=repr(text)):
                reset_config()
                self._write(text, bump=True)
                with self.assertRaises(config_module.ConfigError) as ctx:
                    load_config(config_file=self.path)
                message = str(ctx.exception)
                self.assertNotIn("\n", message)
                self.assertIn(str(self.path), message)
                self.assertIn("empty", message)
                self.assertNotIn("Expecting value", message)

    def test_non_absence_stat_errors_on_the_config_path_are_one_config_error(self) -> None:
        """Issue #1046: PermissionError, NotADirectoryError, ELOOP and other
        stat errors on the config path are reported in one config error line,
        never a traceback or a silent switch to the defaults."""
        self._write('{"quality": {"target_vmaf": 93}}')
        for error in (
            PermissionError(errno.EACCES, "Permission denied", str(self.path)),
            NotADirectoryError(errno.ENOTDIR, "Not a directory", str(self.path)),
            OSError(errno.ELOOP, "Too many levels of symbolic links", str(self.path)),
        ):
            with self.subTest(error=error):
                reset_config()
                with (
                    mock.patch.object(Path, "stat", side_effect=error),
                    self.assertRaises(config_module.ConfigError) as ctx,
                ):
                    load_config(config_file=self.path)
                message = str(ctx.exception)
                self.assertNotIn("\n", message)
                self.assertIn(str(self.path), message)
                self.assertIn("could not be read", message)
                self.assertIn("Check the", message)

    def test_load_config_decides_from_the_signature_stat_not_is_file(self) -> None:
        """Issue #1046: load_config decided whether the config is a regular
        file through a second, unguarded Path.is_file() stat. On Python 3.13
        and older a failing is_file raised a traceback; on 3.14+ it reads as
        "missing" and silently switches to the code defaults."""
        self._write('{"quality": {"target_vmaf": 93}}')
        for refusal in (
            {"side_effect": PermissionError(errno.EACCES, "Permission denied", str(self.path))},
            {"return_value": False},
        ):
            with self.subTest(**refusal):
                reset_config()
                with mock.patch.object(Path, "is_file", **refusal):
                    conf = load_config(config_file=self.path)
                self.assertEqual(conf.target_vmaf, 93)

    def test_a_config_path_that_cannot_be_statted_is_one_config_error(self) -> None:
        """Issue #1046: an unrepresentable path (embedded NUL) cannot be
        stat'ed; it is refused as a config error, never a ValueError traceback."""
        nul_path = Path(str(self.path) + "\0")
        with self.assertRaises(config_module.ConfigError) as ctx:
            load_config(config_file=nul_path)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn("embedded null", message)
        self.assertIn("could not be read", message)

    @unittest.skipIf(not hasattr(os, "mkfifo"), "FIFOs are POSIX-only")
    def test_a_non_regular_config_path_is_refused_without_reading_it(self) -> None:
        fifo = Path(self.tmp.name) / "config.fifo"
        os.mkfifo(fifo)
        with (
            mock.patch.object(
                Path, "read_text", side_effect=AssertionError("must not open a FIFO")
            ),
            self.assertRaises(config_module.ConfigError) as ctx,
        ):
            config_module.read_config_data(fifo, missing_ok=True)
        message = str(ctx.exception)
        self.assertNotIn("\n", message)
        self.assertIn(str(fifo), message)
        self.assertIn("not a regular file", message)


class TestWatcherAppliesSettingsPerFile(unittest.TestCase):
    def test_settings_are_asked_for_before_every_file(self) -> None:
        """A changed config reaches the watcher at the next file: the provider
        is asked once per candidate and its values reach the engine."""
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "in"
            out = Path(tmp) / "out"
            inbox.mkdir()
            out.mkdir()
            old = time.time() - 7200
            for name in ("a.mkv", "b.mkv"):
                movie = inbox / name
                movie.write_bytes(b"movie")
                os.utime(movie, (old, old))

            # one call at the start of the pass, then one per file
            floors = iter([1080, 1080, 2160])
            seen: dict[str, int] = {}

            def provider() -> watch_mod.WatchSettings:
                return watch_mod.WatchSettings(
                    max_threads=None,
                    target_vmaf=94.0,
                    min_source_height=next(floors),
                    min_source_width=1920,
                    min_source_size_gb=0.0,
                    candidate_codecs=engine_plan.SOURCE_CODECS,
                    crop_sample_count=10,
                )

            targets: set[float] = set()

            def fake_quality(movie, output, **kwargs):
                seen[movie.name] = kwargs["min_source_height"]
                targets.add(kwargs["target_vmaf"])
                return engine_plan.QualityResult(
                    input=movie, output=output, success=False, skipped_reason="no size gain"
                )

            with ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(watch_mod, "WATCH_LOCK_FILE", Path(tmp) / "watch.lock")
                )
                stack.enter_context(
                    mock.patch.object(watch_mod, "encode_with_quality", side_effect=fake_quality)
                )
                stack.enter_context(mock.patch.object(watch_mod, "decide", return_value="encode"))
                stack.enter_context(mock.patch.object(watch_mod, "STABLE_CHECK_INTERVAL", 0.0))
                watch_mod.watch([inbox], out, once=True, settings=provider)

        self.assertEqual(sorted(seen.values()), [1080, 2160])
        self.assertEqual(targets, {94.0}, "the configured VMAF must reach the engine")

    def test_an_idle_pass_still_asks_for_settings(self) -> None:
        """With no new file, a broken config edit must still be noticed (and
        reported) within one poll interval, not when the next file arrives."""
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "in"
            out = Path(tmp) / "out"
            inbox.mkdir()
            out.mkdir()
            provider = mock.Mock(
                return_value=watch_mod.WatchSettings(
                    max_threads=None,
                    target_vmaf=96.0,
                    min_source_height=1080,
                    min_source_width=1920,
                    min_source_size_gb=0.0,
                    candidate_codecs=engine_plan.SOURCE_CODECS,
                    crop_sample_count=10,
                )
            )
            with mock.patch.object(watch_mod, "WATCH_LOCK_FILE", Path(tmp) / "watch.lock"):
                watch_mod.watch([inbox], out, once=True, settings=provider)
        provider.assert_called_once()


class TestJobsApplySettingsPerMovie(unittest.TestCase):
    def test_a_plan_job_refreshes_the_config_before_every_movie(self) -> None:
        """A config saved while a backlog job runs applies from its next movie."""
        import threading

        from shrinkray import db
        from shrinkray.config import Conf
        from shrinkray.server import jobs

        with tempfile.TemporaryDirectory() as tmp:
            movies = [Path(tmp) / "a.mkv", Path(tmp) / "b.mkv"]
            for movie in movies:
                movie.write_bytes(b"x" * 16)
                os.utime(movie, (0, 0))  # old enough for the witness (#586)
            connection = db.connect(Path(tmp) / "test.db")
            try:
                queue = jobs.JobQueue(connection)
                job = queue.enqueue(
                    jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(m) for m in movies]})
                )
                configs = iter(
                    [
                        Conf({"eligibility": {"min_source_height": 1080}}),
                        Conf({"eligibility": {"min_source_height": 2160}}),
                    ]
                )
                seen: list[int] = []

                def fake_plan(movie, **kwargs):
                    seen.append(kwargs["min_source_height"])
                    return engine_plan.QualityResult(
                        input=movie,
                        output=movie,
                        success=False,
                        skipped_reason="resolution too low",
                    )

                with (
                    mock.patch.object(jobs, "resolve_movies", return_value=movies),
                    mock.patch(
                        "shrinkray.config.refresh_config", side_effect=lambda: next(configs)
                    ),
                    mock.patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
                    mock.patch("shrinkray.service.record_plan"),
                ):
                    jobs.execute_plan(job, connection, threading.Event())
            finally:
                connection.close()
        self.assertEqual(seen, [1080, 2160])


class TestStatusShowsConfigError(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(app_module.AUTH_TOKEN_ENV, None)
        # finding 6 of issue #541: the dev image exports SHRINKRAY_CONFIG, and
        # the route resolves it ahead of the app's own db directory, so an
        # ambient value would redirect every test here at another file
        os.environ.pop(CONFIG_ENV_VAR, None)
        app_module.state = AppState(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None
        reset_config()
        self.env.stop()
        self.tmp.cleanup()

    def test_the_status_carries_the_error_and_its_absence(self) -> None:
        client = TestClient(fast_app)
        reset_config()
        self.assertIsNone(client.get("/api/status").json()["config_error"])
        with mock.patch.object(
            config_module, "config_error", "'/data/config.json' was not applied"
        ):
            self.assertEqual(
                client.get("/api/status").json()["config_error"],
                "'/data/config.json' was not applied",
            )

    def test_the_dashboard_types_the_field(self) -> None:
        """AGENTS.md: a FastAPI field missing from ui/src/lib/api.ts is
        invisible to the dashboard."""
        self.assertIn("config_error?: string | null", (REPO / "ui/src/lib/api.ts").read_text())

    def test_a_config_that_does_not_parse_says_why_not_500(self) -> None:
        """A config.json that exists but does not parse must not surface as an
        opaque 500 body (issue #535), and since #541 the route serves the
        loader's in-effect settings plus the reason instead of parsing at all:
        200, the last-good values, and `config_error` set."""
        client = TestClient(fast_app)
        path = Path(self.tmp.name) / "config.json"
        path.write_text('{"quality": {"target_vmaf": 95}}', encoding="utf-8")
        reset_config()
        config_module.load_config(config_file=path)
        path.write_text("{ not json", encoding="utf-8")
        config_module.refresh_config()

        response = client.get("/api/config")
        self.assertEqual(response.status_code, 200)
        self.assertIn("not applied", response.json()["config_error"])
        self.assertIn("config.json", response.json()["config_error"])


class TestImageKeepsItsConfigOnTheVolume(unittest.TestCase):
    def test_the_image_points_the_config_at_data_and_seeds_it(self) -> None:
        dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
        runtime = dockerfile.split("FROM runtime AS dev")[0]
        self.assertIn(f"{CONFIG_ENV_VAR}=/data/config.json", runtime)
        self.assertIn(f"{CONFIG_SEED_ENV_VAR}=/app/config.json", runtime)
        self.assertIn("COPY container-config.json /app/config.json", runtime)


class TestMinSavingPercentValidation(unittest.TestCase):
    """Issue #316: the threshold's range validation at config load."""

    def test_the_range_is_enforced_and_the_default_is_15(self) -> None:
        from pydantic import ValidationError

        from shrinkray.config import Conf

        self.assertEqual(Conf({}).min_saving_percent, 15)
        Conf({"quality": {"min_saving_percent": 0}})  # the old rule
        Conf({"quality": {"min_saving_percent": 99}})
        with self.assertRaises(ValidationError):
            Conf({"quality": {"min_saving_percent": 100}})
        with self.assertRaises(ValidationError):
            Conf({"quality": {"min_saving_percent": -1}})


class TestEncodeWindow(unittest.TestCase):
    """Issue #434: the daily encode window's config validation and helper."""

    def test_the_validator_requires_both_keys_and_the_format(self) -> None:
        from pydantic import ValidationError

        from shrinkray.config import Conf

        with self.assertRaises(ValidationError):
            Conf({"app": {"encode_window_start": "09:00"}})  # both-or-neither: an error
        with self.assertRaises(ValueError):
            Conf({"app": {"encode_window_start": "09:00", "encode_window_end": "x"}})
        with self.assertRaises(ValidationError):
            # start == end holds nothing open: rejected (issue #434 round 2)
            Conf({"app": {"encode_window_start": "09:00", "encode_window_end": "09:00"}})
        Conf({"app": {"encode_window_start": "09:00", "encode_window_end": "17:00"}})  # valid
        Conf({"app": {}})  # the empty pair: no window

    def test_the_helper_covers_same_day_midnight_crossing_and_no_window(self) -> None:
        from datetime import time

        from shrinkray.config import encode_window_open

        self.assertTrue(encode_window_open("", ""))
        self.assertTrue(encode_window_open("09:00", "17:00", now=time(12, 0)))
        self.assertFalse(encode_window_open("09:00", "17:00", now=time(8, 0)))
        self.assertFalse(encode_window_open("09:00", "17:00", now=time(17, 1)))
        # midnight-crossing: 22:00-06:00 is open at 23:30 and at 05:00
        self.assertTrue(encode_window_open("22:00", "06:00", now=time(23, 30)))
        self.assertTrue(encode_window_open("22:00", "06:00", now=time(5, 0)))
        self.assertFalse(encode_window_open("22:00", "06:00", now=time(12, 0)))
        # the boundaries: start and end are inclusive
        self.assertTrue(encode_window_open("09:00", "17:00", now=time(9, 0)))
        self.assertTrue(encode_window_open("09:00", "17:00", now=time(17, 0)))


if __name__ == "__main__":
    unittest.main()
