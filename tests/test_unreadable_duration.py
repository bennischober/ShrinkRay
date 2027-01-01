"""A file without a readable duration is one failed file, not a dead run (issue #877).

ffprobe can succeed for a file and still report no duration (a raw H.264 stream
under the name `.mkv`). Its sample windows cannot be placed, so nothing about it
can be measured. Every run over a folder reports it by name with the reason,
leaves it alone and goes on. The engine is real here; only the external
binaries and the engine's bar pass are faked.
"""

import contextlib
import errno
import json
import os
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from shrinkray import db
from shrinkray.__main__ import app
from shrinkray.engine import pipeline, samples
from shrinkray.server import jobs

STREAM = {
    "index": 0,
    "codec_type": "video",
    "codec_name": "h264",
    "width": 1920,
    "height": 1080,
    "pix_fmt": "yuv420p",
    "r_frame_rate": "24/1",
}


def _tools(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    """ffprobe for `a.mkv` (no duration) and any other file (70 s: too short).

    The scan's cropdetect call finds no bars; nothing else may start.
    """
    if command[0] == "ffmpeg" and any("cropdetect" in str(part) for part in command):
        return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
    if command[0] != "ffprobe":
        raise AssertionError(f"unexpected subprocess: {command}")
    about = {"format_name": "h264", "size": "16"}
    if Path(command[-1]).name != "a.mkv":
        about["duration"] = "70.0"
    out = json.dumps({"streams": [STREAM], "format": about}).encode()
    return subprocess.CompletedProcess(command, 0, stdout=out, stderr=b"")


def _captured(command: list[str], **kwargs) -> tuple[int, bytes, bytes]:
    """The bounded runner's shape over the same fake ffprobe answers."""
    proc = _tools(command)
    return proc.returncode, proc.stdout, proc.stderr


class TestARunGoesOnAfterAFileWithoutADuration(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.library = self.root / "movies"
        self.library.mkdir()
        self.odd, self.normal = self.library / "a.mkv", self.library / "b.mkv"
        for movie in (self.odd, self.normal):
            movie.write_bytes(b"x" * 16)
            os.utime(movie, (0, 0))  # old enough for the stability witness
        self.db_file = self.root / "metadata.db"

    @contextlib.contextmanager
    def _engine(self) -> Iterator[None]:
        with contextlib.ExitStack() as stack:
            for target, kwargs in (
                ("subprocess.run", {"side_effect": _tools}),
                ("shrinkray.tools.ffprobe.run_captured", {"side_effect": _captured}),
                ("shrinkray.service.all_problems", {"return_value": []}),
                ("shrinkray.engine.plan.find_handbrake", {"return_value": "hb"}),
                ("shrinkray.engine.pipeline.find_handbrake", {"return_value": "hb"}),
                ("shrinkray.engine.plan.detect_crop_summary_cached", {"return_value": None}),
                ("shrinkray.engine.pipeline.detect_crop_summary_cached", {"return_value": None}),
                ("shrinkray.engine.plan.detect_crop_rect", {"return_value": None}),
                ("shrinkray.engine.pipeline.detect_crop_rect", {"return_value": None}),
            ):
                stack.enter_context(patch(target, **kwargs))
            yield

    def _assert_untouched(self) -> None:
        self.assertEqual(sorted(p.name for p in self.library.glob("*.mkv*")), ["a.mkv", "b.mkv"])
        self.assertEqual(self.odd.read_bytes(), b"x" * 16)

    def test_plan_reports_the_file_and_plans_the_next(self) -> None:
        with self._engine():
            result = CliRunner().invoke(
                app,
                ["plan", str(self.library), "--db", str(self.db_file)],
                env={"COLUMNS": "200"},
            )
        self.assertEqual(result.exit_code, 0, result.output)
        rows = {
            name: next(line for line in result.output.splitlines() if name in line)
            for name in ("a.mkv", "b.mkv")
        }
        self.assertIn("error", rows["a.mkv"])
        self.assertIn("no readable duration", " ".join(result.output.split()))
        self.assertIn("too short", rows["b.mkv"])
        self._assert_untouched()

    def test_encode_reports_the_file_and_decides_the_next(self) -> None:
        with self._engine(), patch("shrinkray.__main__.log_error") as log_error:
            result = CliRunner().invoke(app, ["encode", str(self.library), str(self.root / "out")])
        self.assertEqual(result.exit_code, 1, result.output)
        errors = [call.args[0] for call in log_error.call_args_list]
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("'a.mkv'", errors[0])
        self.assertIn("no readable duration", errors[0])
        self.assertIn("Encoded 0 file(s), skipped 1, failed 1", result.output)
        self._assert_untouched()

    def test_encode_goes_on_after_a_read_error_of_the_file_system(self) -> None:
        """The engine's own look at the source can fail, on a network mount for one."""
        capture = pipeline.capture_run_identity

        def unreadable(movie):
            if movie == self.odd:
                raise OSError(errno.EIO, "Input/output error")
            return capture(movie)

        with (
            self._engine(),
            patch.object(pipeline, "capture_run_identity", side_effect=unreadable),
            patch("shrinkray.__main__.log_error") as log_error,
        ):
            result = CliRunner().invoke(app, ["encode", str(self.library), str(self.root / "out")])
        self.assertEqual(result.exit_code, 1, result.output)
        log_error.assert_called_once_with(
            "Encoding 'a.mkv' failed: [Errno 5] Input/output error",
        )
        self.assertIn("Encoded 0 file(s), skipped 1, failed 1", result.output)
        # the file is still there: the summary may say so
        self.assertIn("every source is untouched", result.output)
        self._assert_untouched()

    def test_a_cancelled_encode_ends_the_run_although_its_file_failed(self) -> None:
        """The signal also kills the running child, whose error is not the file's.

        Also on the last file, after which no later check would see the signal:
        a cancelled run prints no summary and names no failed file.
        """
        tried: list[str] = []
        stop = threading.Event()

        def killed(movie, output, *args, cancel, **kwargs):
            tried.append(movie.name)
            cancel.set()
            raise RuntimeError("sample extraction failed at 7s")

        with (
            self._engine(),
            patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=killed),
            patch(
                "shrinkray.__main__._cancel_on_terminal_close",
                return_value=contextlib.nullcontext(stop),
            ),
        ):
            for argument in (self.library, self.odd):
                with (
                    self.subTest(argument.name),
                    patch("shrinkray.__main__.log_error") as log_error,
                ):
                    stop.clear()
                    tried.clear()
                    command = ["encode", str(argument), str(self.root / "out")]
                    result = CliRunner().invoke(app, command)
                    self.assertEqual((result.exit_code, tried), (1, ["a.mkv"]), result.output)
                    self.assertNotIn("Encoded 0 file(s)", result.output)
                    log_error.assert_called_once_with("cancelled by user")

    def test_the_servers_runs_report_the_file_and_decide_the_next(self) -> None:
        connection = db.connect(self.db_file)
        self.addCleanup(connection.close)
        for kind, execute, key, failed, skipped in (
            (jobs.JobKind.PLAN, jobs.execute_plan, "plans", "error", "skip"),
            (jobs.JobKind.ENCODE, jobs.execute_encode, "outcomes", "skipped", "skipped"),
        ):
            with self.subTest(kind.value), self._engine():
                connection.execute("DELETE FROM failures")
                queue = jobs.JobQueue(connection)
                job = queue.enqueue(
                    jobs.Job(kind=kind, payload={"paths": [str(self.library)], "quality": True})
                )
                result = execute(job, connection, threading.Event(), queue=queue)
                odd, normal = result[key]
                self.assertEqual((odd["movie"], odd["state"]), ("a.mkv", failed))
                self.assertIn("no readable duration", odd["error"])
                self.assertEqual((normal["movie"], normal["state"]), ("b.mkv", skipped))
                _, failures = db.open_failures(connection, 10)
                self.assertEqual([Path(row["path"]) for row in failures], [self.odd])
                self._assert_untouched()


class TestTheDurationRead(unittest.TestCase):
    def test_a_duration_that_places_no_window_is_the_steps_failure(self) -> None:
        for output in (
            b'{"format": {}}',
            b"{}",
            b'{"format": {"duration": "N/A"}}',
            b'{"format": {"duration": null}}',
            b'{"format": {"duration": "0.000000"}}',
            b"not json",
        ):
            with (
                self.subTest(output),
                patch(
                    "shrinkray.engine.samples.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=output),
                ),
                tempfile.TemporaryDirectory() as tmp,
                self.assertRaisesRegex(RuntimeError, "no readable duration.*'odd.mkv'"),
            ):
                samples.extract_samples(Path("odd.mkv"), Path(tmp), 1, 4.0)


if __name__ == "__main__":
    unittest.main()
