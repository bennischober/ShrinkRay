"""`shrinkray setup`, the terminal UI (issue #252), driven headless.

Textual's pilot runs the real app without a terminal; the suite has no async
test plugin, so each test drives it through asyncio.run from a sync method.
"""

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest import mock

from textual.pilot import Pilot
from textual.widgets import Input, Static, Switch

from shrinkray import db
from shrinkray.config import ConfigError
from shrinkray.engine.pause import operator_paused
from shrinkray.server import jobs
from shrinkray.tui import JobsScreen, SetupApp, read_pending_jobs


def run(app: SetupApp, steps: Callable[[Pilot[None]], Awaitable[None]]) -> None:
    """Runs `steps` against the app in a headless terminal big enough to
    show every field."""

    async def main() -> None:
        async with app.run_test(size=(140, 72)) as pilot:
            await steps(pilot)

    asyncio.run(main())


class TestSetupApp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.config = self.data / "config.json"
        self.config.write_text(
            json.dumps(
                {
                    "handbrake": {
                        "max_threads": 4,
                        "audio_languages": ["deu", "eng", "und", "jpn"],
                        "subtitle_languages": ["eng", "deu", "und"],
                    },
                    "language": "de",  # a key the UI does not show
                    "codec": {
                        "hdr": {"color_space": ["bt2020nc"], "color_transfer": ["smpte2084"]}
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(self.config, 0o640)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _saved(self) -> dict[str, Any]:
        return json.loads(self.config.read_text(encoding="utf-8"))

    def _set(self, app: SetupApp, widget_id: str, value: str) -> None:
        app.query_one(f"#{widget_id}", Input).value = value

    def test_it_shows_the_file_and_the_defaults(self) -> None:
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self.assertEqual(app.query_one("#f-handbrake-max_threads", Input).value, "4")
            self.assertEqual(app.query_one("#f-quality-target_vmaf", Input).value, "96.0")
            self.assertEqual(app.query_one("#f-eligibility-min_source_height", Input).value, "1080")
            # issue #651: the window length is the second sampling default the
            # screen shows, at the shipped 4 s
            self.assertEqual(app.query_one("#f-quality-sample_seconds", Input).value, "4.0")
            # issue #785: the Required VMAF field says what the value means and
            # carries the decided hint
            notes = [str(note.render()) for note in app.query(".note")]
            hint = next(note for note in notes if "Required VMAF" not in note and "VMAF" in note)
            self.assertIn("Default 96. Values below 93 warn; values below 80 are refused.", hint)
            self.assertIn("0-100", hint)
            self.assertIn("how close the output looks to the source", hint)

        run(app, steps)

    def test_it_refuses_config_json_that_is_not_an_object(self) -> None:
        for text in ("[]", "null", '"hello"', "[1, 2]", "42"):
            with self.subTest(text=text):
                self.config.write_text(text, encoding="utf-8")
                with self.assertRaises(ConfigError) as ctx:
                    SetupApp(self.config, None)
                message = str(ctx.exception)
                self.assertNotIn("\n", message)
                self.assertIn(str(self.config), message)
                self.assertIn("JSON object", message)
                self.assertIn("Fix the file", message)

    def test_the_language_filters_are_editable(self) -> None:
        """Issue #337: the TUI is the operator's only control surface, but the
        language filters (which decide which audio/subtitle tracks survive an
        encode — issues #330/#297) had no editor. They render and save like
        the other list fields; empty means keep every track.

        The fixture starts from an EXPLICIT filter (the upgrade case: an operator
        whose config.json already narrowed the tracks), because clearing a filter
        must write the empty list rather than silently leave the old one in place.
        """
        self.config.write_text(
            json.dumps(
                {
                    "handbrake": {
                        "max_threads": 4,
                        "audio_languages": ["deu", "eng", "und", "jpn"],
                        "subtitle_languages": ["eng", "deu", "und"],
                    }
                }
            ),
            encoding="utf-8",
        )
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            # a config that sets the lists renders them comma-separated
            self.assertEqual(
                app.query_one("#f-handbrake-audio_languages", Input).value, "deu, eng, und, jpn"
            )
            # edit + save
            self._set(app, "f-handbrake-audio_languages", "deu, eng")
            self._set(app, "f-handbrake-subtitle_languages", "")
            await pilot.press("ctrl+s")

        run(app, steps)
        saved = self._saved()
        self.assertEqual(saved["handbrake"]["audio_languages"], ["deu", "eng"])
        # empty list = keep every track (the documented opt-out), and the key IS
        # written: clearing an EXISTING filter must not silently leave it in place
        self.assertEqual(saved["handbrake"]["subtitle_languages"], [])

    def test_a_saved_change_keeps_every_other_key(self) -> None:
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-handbrake-max_threads", "6")
            self._set(app, "f-eligibility-candidate_codecs", "mpeg4, vc1")
            await pilot.press("ctrl+s")
            self.assertIn("Saved", str(app.query_one("#message", Static).render()))

        run(app, steps)
        saved = self._saved()
        self.assertEqual(saved["handbrake"]["max_threads"], 6)
        self.assertEqual(saved["eligibility"]["candidate_codecs"], ["mpeg4", "vc1"])
        self.assertEqual(saved["language"], "de")
        self.assertEqual(saved["codec"]["hdr"]["color_space"], ["bt2020nc"])
        # untouched defaults are not written into the file
        self.assertNotIn("quality", saved)
        if os.name != "nt":
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["config.json"])

    def test_a_value_the_app_would_refuse_is_never_written(self) -> None:
        """The same schema as a loaded file: the 1080p floor is raise-only."""
        before = self.config.read_text(encoding="utf-8")
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-eligibility-min_source_height", "720")
            await pilot.press("ctrl+s")
            message = str(app.query_one("#message", Static).render())
            self.assertIn("Not saved", message)
            self.assertIn("1080p floor", message)

        run(app, steps)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_text_that_is_not_a_number_names_the_field(self) -> None:
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-handbrake-max_threads", "four")
            await pilot.press("ctrl+s")
            self.assertIn("Thread cap per encode", str(app.query_one("#message", Static).render()))

        run(app, steps)
        self.assertEqual(self._saved()["handbrake"]["max_threads"], 4)

    def test_a_target_below_80_is_never_written(self) -> None:
        """Issue #785: the editor refuses below 80 with the same rule the
        loader enforces, not wrapped as a not-a-float error."""
        before = self.config.read_text(encoding="utf-8")
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-quality-target_vmaf", "40")
            await pilot.press("ctrl+s")
            widget = app.query_one("#message", Static)
            message = str(widget.render())
            self.assertIn("Not saved", message)
            self.assertIn("Required VMAF", message)
            self.assertIn("below the minimum 80", message)
            self.assertNotIn("is not a float", message)
            self.assertNotIn("target_vmaf 40", message)
            self.assertTrue(widget.has_class("error"))

        run(app, steps)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_a_stored_value_below_80_is_flagged_when_the_screen_opens(self) -> None:
        self.config.write_text('{"quality": {"target_vmaf": 40}}', encoding="utf-8")
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            widget = app.query_one("#message", Static)
            message = str(widget.render())
            self.assertIn("Stored value refused", message)
            self.assertIn("Required VMAF", message)
            self.assertIn("below the minimum 80", message)
            self.assertTrue(widget.has_class("error"))

        run(app, steps)

    def test_the_save_message_is_pinned_outside_the_scrolling_form(self) -> None:
        from textual.containers import VerticalScroll

        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            scroll = app.query_one(VerticalScroll)
            self.assertEqual(list(scroll.query("#message")), [])
            self.assertEqual(list(scroll.query("#warning")), [])
            self.assertEqual(list(scroll.query("#buttons")), [])

        run(app, steps)

    def test_a_narrow_terminal_stacks_each_note_under_its_field(self) -> None:
        app = SetupApp(self.config, None)

        async def steps() -> None:
            async with app.run_test(size=(60, 20)) as pilot:
                await pilot.pause()
                self.assertTrue(app.screen.has_class("narrow"))
                note = next(
                    n for n in app.query(".note") if "how close the output looks" in str(n.render())
                )
                self.assertGreaterEqual(note.region.width, 40)

        asyncio.run(steps())

    def test_shrinking_while_jobs_is_open_keeps_the_form_stacked(self) -> None:
        app = SetupApp(self.config, self.data, self.data / "metadata.db")

        async def steps(pilot: Pilot[None]) -> None:
            self.assertFalse(app.screen.has_class("narrow"))
            app.action_open_jobs()
            await pilot.pause()
            self.assertIsInstance(app.screen, JobsScreen)
            await pilot.resize_terminal(60, 24)
            await pilot.pause()
            app.pop_screen()
            await pilot.pause()
            self.assertNotIsInstance(app.screen, JobsScreen)
            self.assertTrue(app.screen.has_class("narrow"))

        run(app, steps)

    def test_a_target_in_the_warning_band_saves_without_confirmation(self) -> None:
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-quality-target_vmaf", "85")
            await pilot.press("ctrl+s")
            message = str(app.query_one("#message", Static).render())
            self.assertIn("Saved", message)
            self.assertIn("target_vmaf 85 is below 93", message)
            self.assertIn("lower targets trade visual quality", message)
            self.assertFalse(app.query_one("#message", Static).has_class("error"))

        run(app, steps)
        self.assertEqual(self._saved()["quality"]["target_vmaf"], 85.0)

    def test_a_finer_target_names_the_rule_not_a_not_a_float(self) -> None:
        """Issue #596's review: the parse-only test cannot see the editor's
        wrapper - the rule's message must survive edited() and reach the
        operator with the field's label, and the invalid value stays unwritten."""
        before = self.config.read_text(encoding="utf-8")
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-quality-target_vmaf", "95.55")
            await pilot.press("ctrl+s")
            message = str(app.query_one("#message", Static).render())
            self.assertIn("Required VMAF", message)
            self.assertIn("more than one decimal place", message)
            self.assertIn("95.55", message)
            self.assertNotIn("is not a float", message)

        run(app, steps)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_a_change_that_re_measures_the_library_says_so_first(self) -> None:
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            warning = app.query_one("#warning", Static)
            self._set(app, "f-handbrake-max_threads", "8")
            await pilot.pause()
            self.assertEqual(str(warning.render()), "", "a thread cap re-measures nothing")
            self._set(app, "f-quality-target_vmaf", "95")
            await pilot.pause()
            self.assertIn("invalidates every stored plan", str(warning.render()))
            self.assertIn("Required VMAF", str(warning.render()))
            self.assertIn("“Work the backlog on start” on", str(warning.render()))
            # the language filters are part of the plan fingerprint too
            # (issue #778): changing either must announce the re-measure
            self._set(app, "f-handbrake-audio_languages", "eng")
            await pilot.pause()
            self.assertIn("Audio languages kept", str(warning.render()))
            self._set(app, "f-handbrake-subtitle_languages", "eng")
            await pilot.pause()
            self.assertIn("Subtitle languages kept", str(warning.render()))
            # the template must read grammatically for the plural-labelled
            # fields (interface 4)
            text = str(warning.render())
            self.assertIn("Changing ", text)
            self.assertNotIn(" kept is part of ", text)
            await pilot.press("ctrl+s")
            message = str(app.query_one("#message", Static).render())
            self.assertIn("“Work the backlog on start” on", message)
            self.assertIn("looked at again", message)

        run(app, steps)

    def test_discard_restores_the_file_values(self) -> None:
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-handbrake-max_threads", "12")
            app.query_one("#f-app-auto_backlog", Switch).value = True
            await pilot.click("#discard")
            self.assertEqual(app.query_one("#f-handbrake-max_threads", Input).value, "4")
            self.assertFalse(app.query_one("#f-app-auto_backlog", Switch).value)

        run(app, steps)

    def test_the_pause_switch_drives_the_flag(self) -> None:
        app = SetupApp(self.config, self.data)

        async def steps(pilot: Pilot[None]) -> None:
            await pilot.click("#pause")
            self.assertTrue(operator_paused(self.data))
            self.assertIn("Paused", str(app.query_one("#pause-status", Static).render()))
            # a second click within the button's press animation is ignored
            # by Textual, so the resume goes through the same action directly
            app.action_toggle_pause()
            self.assertFalse(operator_paused(self.data))
            self.assertIn("Running", str(app.query_one("#pause-status", Static).render()))

        run(app, steps)

    def test_without_a_data_folder_there_is_no_pause_switch(self) -> None:
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self.assertEqual(len(app.query("#pause")), 0)

        run(app, steps)

    def test_a_missing_config_file_is_created_on_save(self) -> None:
        self.config.unlink()
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self._set(app, "f-handbrake-max_threads", "2")
            await pilot.press("ctrl+s")

        run(app, steps)
        self.assertEqual(self._saved(), {"handbrake": {"max_threads": 2}})

    def test_a_missing_config_opens_the_empty_form_with_the_defaults(self) -> None:
        """Issue #1053: a genuinely absent config still opens the empty setup
        form (only a directory or other non-regular path is refused)."""
        self.config.unlink()
        app = SetupApp(self.config, None)

        async def steps(pilot: Pilot[None]) -> None:
            self.assertEqual(app.data, {})
            self.assertEqual(app.query_one("#f-handbrake-max_threads", Input).value, "0")
            self.assertEqual(app.query_one("#f-quality-target_vmaf", Input).value, "96.0")

        run(app, steps)


class TestTargetVmafParse(unittest.TestCase):
    """Issue #596: the terminal UI refuses a finer target with the rule
    named, so the config never gets a value the loader would refuse."""

    def test_parse_refuses_two_decimals(self) -> None:
        from shrinkray.tui import Field, parse

        field = Field("Quality", "quality.target_vmaf", "Required VMAF", "float", 96.0)
        with self.assertRaises(ValueError) as ctx:
            parse(field, "95.55")
        self.assertIn("more than one decimal place", str(ctx.exception))

    def test_parse_accepts_one_decimal(self) -> None:
        from shrinkray.tui import Field, parse

        field = Field("Quality", "quality.target_vmaf", "Required VMAF", "float", 96.0)
        self.assertEqual(parse(field, "95.5"), 95.5)

    def test_parse_refuses_below_80_with_the_rule(self) -> None:
        from shrinkray.tui import Field, parse

        field = Field("Quality", "quality.target_vmaf", "Required VMAF", "float", 96.0)
        with self.assertRaises(ValueError) as ctx:
            parse(field, "40")
        self.assertIn("below the minimum 80", str(ctx.exception))
        self.assertIn("refused", str(ctx.exception))

    def test_parse_accepts_the_bounds_and_warning_band(self) -> None:
        from shrinkray.tui import Field, parse

        field = Field("Quality", "quality.target_vmaf", "Required VMAF", "float", 96.0)
        for value in ("80", "92.9", "100"):
            with self.subTest(value=value):
                self.assertEqual(parse(field, value), float(value))

    def test_the_field_carries_the_plain_language_hint(self) -> None:
        from shrinkray.config import Conf
        from shrinkray.tui import fields_for

        field = next(f for f in fields_for(Conf({})) if f.key == "quality.target_vmaf")
        self.assertIn("Default 96. Values below 93 warn; values below 80 are refused.", field.note)
        self.assertIn("0-100", field.note)


class TestJobList(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.config = self.data / "config.json"
        self.config.write_text("{}", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed(self) -> tuple[Path, int, int, int]:
        """Seeds a real database with one running and one queued job plus a
        hidden per-file stage row."""
        db_file = self.data / "metadata.db"
        connection = db.connect(db_file)
        try:
            queue = jobs.JobQueue(connection)
            running = queue.enqueue(
                jobs.Job(kind=jobs.JobKind.SCAN, payload={"paths": ["/media/running"]})
            )
            queued = queue.enqueue(
                jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": ["/media/queued"]})
            )
            taken = queue.take_next()
            assert taken is not None
            stage = queue.stage(
                jobs.JobKind.CRF_SEARCH,
                {"paths": ["/media/running"], "pipeline": "plan"},
            )
        finally:
            connection.close()
        return db_file, running.id, queued.id, stage.id

    def test_the_job_list_reads_the_database_in_read_only_mode(self) -> None:
        db_file, running, queued, _stage = self._seed()
        before = db_file.read_bytes()
        calls: list[tuple[str, dict]] = []
        real_connect = sqlite3.connect

        def recording_connect(database, *args, **kwargs):
            calls.append((database, kwargs))
            return real_connect(database, *args, **kwargs)

        with mock.patch("shrinkray.tui.sqlite3.connect", side_effect=recording_connect):
            listed = read_pending_jobs(db_file)
        self.assertEqual([job.id for job in listed], [running, queued])
        self.assertEqual(calls[0][1].get("uri"), True)
        self.assertIn("mode=ro", calls[0][0])
        self.assertEqual(db_file.read_bytes(), before, "the read-only list changed the database")

    def test_a_missing_job_database_creates_no_file(self) -> None:
        before = sorted(p.name for p in self.data.iterdir())
        self.assertEqual(read_pending_jobs(self.data / "missing.db"), [])
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), before)

    def test_the_job_screen_lists_jobs_and_writes_a_cancel_request(self) -> None:
        db_file, running, queued, stage = self._seed()
        app = SetupApp(self.config, self.data, db_file)

        async def steps(pilot: Pilot[None]) -> None:
            app.action_open_jobs()
            await pilot.pause()
            screen = app.screen
            self.assertIsInstance(screen, JobsScreen)
            labels = [str(widget.render()) for widget in screen.query(".job-label")]
            self.assertTrue(any(f"#{running}" in label for label in labels))
            self.assertTrue(any(f"#{queued}" in label for label in labels))
            self.assertFalse(any(f"#{stage}" in label for label in labels))
            await pilot.click(f"#cancel-{queued}")
            self.assertTrue((self.data / "cancel-requests" / str(queued)).is_file())
            self.assertIn(
                "Cancel requested",
                str(screen.query_one("#jobs-message", Static).render()),
            )

        run(app, steps)

    def test_the_container_invocation_uses_the_data_folder_database(self) -> None:
        app = SetupApp(self.config, self.data, None)
        self.assertEqual(app.db_file, self.data / "metadata.db")

    def test_the_whole_cancel_surface_is_hidden_without_a_data_folder(self) -> None:
        app = SetupApp(self.config, None, None)

        async def steps(pilot: Pilot[None]) -> None:
            self.assertEqual(len(app.query("#jobs")), 0)

        run(app, steps)


class TestSetupCommand(unittest.TestCase):
    def test_it_refuses_to_run_without_a_terminal(self) -> None:
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        result = CliRunner().invoke(app, ["setup"])
        self.assertEqual(result.exit_code, 1)

    def test_it_refuses_invalid_json_with_one_line_not_a_traceback(self) -> None:
        import typer
        from loguru import logger

        from shrinkray.__main__ import setup

        captured: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96,}}', encoding="utf-8")
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                with (
                    mock.patch("shrinkray.__main__.sys.stdin.isatty", return_value=True),
                    mock.patch("shrinkray.__main__.sys.stdout.isatty", return_value=True),
                    self.assertRaises(typer.Exit) as ctx,
                ):
                    setup(config_file=cfg, db_file=None)
            finally:
                logger.remove(sink_id)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the error must be one line")
        self.assertIn(str(cfg), line)
        self.assertIn("JSON syntax", line)
        self.assertIn("Fix the JSON syntax in the file", line)
        self.assertNotIn("Traceback", line)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_it_refuses_an_unreadable_config_with_one_line_not_a_traceback(self) -> None:
        import typer
        from loguru import logger

        from shrinkray.__main__ import setup

        captured: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96}}', encoding="utf-8")
            cfg.chmod(0o000)
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                with (
                    mock.patch("shrinkray.__main__.sys.stdin.isatty", return_value=True),
                    mock.patch("shrinkray.__main__.sys.stdout.isatty", return_value=True),
                    self.assertRaises(typer.Exit) as ctx,
                ):
                    setup(config_file=cfg, db_file=None)
            finally:
                logger.remove(sink_id)
                cfg.chmod(0o644)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the error must be one line")
        self.assertIn(str(cfg), line)
        self.assertIn("could not be read", line)
        self.assertIn("permissions", line)
        self.assertNotIn("Traceback", line)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_the_config_option_lets_the_loader_report_an_unreadable_path(self) -> None:
        from loguru import logger
        from typer.testing import CliRunner

        from shrinkray.__main__ import app

        captured: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"quality": {"target_vmaf": 96}}', encoding="utf-8")
            cfg.chmod(0o000)
            # CliRunner's isolated stdin is not a tty; a stand-in sys whose
            # stdio is a tty lets setup reach the loader instead of its
            # interactive-terminal guard.
            fake_sys = mock.Mock()
            fake_sys.stdin.isatty.return_value = True
            fake_sys.stdout.isatty.return_value = True
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                with mock.patch("shrinkray.__main__.sys", fake_sys):
                    result = CliRunner().invoke(app, ["setup", "--config", str(cfg)])
            finally:
                logger.remove(sink_id)
                cfg.chmod(0o644)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertNotIn("Invalid value for '--config'", result.output)
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the error must be one line")
        self.assertIn(str(cfg), line)
        self.assertIn("could not be read", line)
        self.assertIn("permissions", line)
        self.assertNotIn("setup is interactive", line)
        self.assertNotIn("Traceback", result.output)

    @unittest.skipIf(not hasattr(os, "mkfifo"), "FIFOs are POSIX-only")
    def test_it_refuses_a_non_regular_config_path_without_opening_it(self) -> None:
        import typer
        from loguru import logger

        from shrinkray.__main__ import setup

        captured: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "config.fifo"
            os.mkfifo(fifo)
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                with (
                    mock.patch("shrinkray.__main__.sys.stdin.isatty", return_value=True),
                    mock.patch("shrinkray.__main__.sys.stdout.isatty", return_value=True),
                    mock.patch.object(
                        Path, "read_text", side_effect=AssertionError("must not open a FIFO")
                    ),
                    self.assertRaises(typer.Exit) as ctx,
                ):
                    setup(config_file=fifo, db_file=None)
            finally:
                logger.remove(sink_id)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the error must be one line")
        self.assertIn(str(fifo), line)
        self.assertIn("not a regular file", line)

    def test_it_refuses_a_config_path_that_is_a_directory_naming_the_directory(self) -> None:
        import typer
        from loguru import logger

        from shrinkray.__main__ import setup

        captured: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "config-dir"
            directory.mkdir()
            sink_id = logger.add(lambda message: captured.append(str(message)), level="ERROR")
            try:
                with (
                    mock.patch("shrinkray.__main__.sys.stdin.isatty", return_value=True),
                    mock.patch("shrinkray.__main__.sys.stdout.isatty", return_value=True),
                    self.assertRaises(typer.Exit) as ctx,
                ):
                    setup(config_file=directory, db_file=None)
            finally:
                logger.remove(sink_id)
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertEqual(len(captured), 1, captured)
        line = captured[0].rstrip("\n")
        self.assertEqual(line.count("\n"), 0, "the error must be one line")
        self.assertIn(str(directory), line)
        self.assertIn("directory", line)
        self.assertNotIn("permissions", line)

    def test_setup_db_is_the_operator_database(self) -> None:
        from shrinkray.__main__ import setup

        captured: dict[str, Any] = {}

        class _App:
            def __init__(self, config_path, state_dir, db_file):
                captured["config_path"] = config_path
                captured["state_dir"] = state_dir
                captured["db_file"] = db_file

            def run(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            with (
                mock.patch("shrinkray.tui.SetupApp", _App),
                mock.patch("shrinkray.__main__.sys.stdin.isatty", return_value=True),
                mock.patch("shrinkray.__main__.sys.stdout.isatty", return_value=True),
            ):
                setup(config_file=None, db_file=data / "library.db")
        self.assertEqual(captured["state_dir"], data)
        self.assertEqual(captured["db_file"], data / "library.db")


if __name__ == "__main__":
    unittest.main()
