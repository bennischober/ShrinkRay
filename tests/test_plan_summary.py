"""plan's closing summary and its verbatim name printing: the totals count a
skipped movie at its real size on both sides (issue #788), and every
interpolated name, path and message in plan's Rich output prints verbatim
(issue #838).
"""

import io
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from shrinkray.__main__ import app
from shrinkray.engine.plan import QualityResult


@contextmanager
def _toolchain_present():
    """The plan preflight (#194) checks the toolchain before any work; these
    tests mock the engine itself, so the check must see a working one
    (CI runners have no ffprobe on PATH)."""
    with (
        patch("shrinkray.service.shutil.which", return_value="ffprobe"),
        patch("shrinkray.tools.handbrake.find_handbrake", return_value="hb"),
        patch("shrinkray.tools.handbrake.supports_svt_av1", return_value=True),
        patch("shrinkray.tools.vmaf.detect_vmaf_style", return_value="modern"),
    ):
        yield


def _encode_plan(movie: Path) -> QualityResult:
    return QualityResult(
        input=movie,
        output=movie,
        success=True,
        chosen_crf=22,
        achieved_vmaf=95.2,
        input_size=movie.stat().st_size,
        output_size=movie.stat().st_size // 2,
    )


class TestPlanSummaryTotals(unittest.TestCase):
    """The closing summary counts a skipped movie at its real size on both
    sides (#788): a gate skip carries the input size and no output, so adding
    only its input made every skipped file read as fully saved."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = self.root / "a.mkv"
        self.a.write_bytes(b"x" * 8)
        os.utime(self.a, (0, 0))
        self.b = self.root / "b.mkv"
        self.b.write_bytes(b"x" * 8)
        os.utime(self.b, (0, 0))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(self, *argv: str) -> str:
        from typer.testing import CliRunner

        runner = CliRunner()
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            result = runner.invoke(app, list(argv))
            return result.output
        finally:
            os.chdir(previous)

    def test_plan_summary_counts_skipped_movies_on_both_totals(self) -> None:
        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            if movie.name == "a.mkv":
                return QualityResult(
                    input=movie,
                    output=movie,
                    success=False,
                    skipped_reason="too short",
                    input_size=1024**3,
                )
            return QualityResult(
                input=movie,
                output=movie,
                success=True,
                chosen_crf=22,
                achieved_vmaf=95.2,
                input_size=1024**3,
                output_size=512 * 1024**2,
            )

        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
        ):
            output = self._run("plan", str(self.root), "--no-table")
        self.assertIn(
            "Plan: 2 of 2 movies (1 to encode, 1 skipped); estimated total "
            "2.00 GB -> 1.50 GB (25.0% saved)",
            output,
        )

    def test_plan_summary_with_every_movie_skipped_reports_zero_saving(self) -> None:
        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            return QualityResult(
                input=movie,
                output=movie,
                success=False,
                skipped_reason="too short",
                input_size=1024**3,
            )

        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
        ):
            output = self._run("plan", str(self.a), "--no-table")
        self.assertIn(
            "Plan: 1 of 1 movies (0 to encode, 1 skipped); estimated total "
            "1.00 GB -> 1.00 GB (0.0% saved)",
            output,
        )

    def test_plan_summary_percent_is_computed_from_bytes_not_rounded_gb(self) -> None:
        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            return QualityResult(
                input=movie,
                output=movie,
                success=True,
                chosen_crf=22,
                achieved_vmaf=95.2,
                input_size=1_000_000_000,
                output_size=500_000_000,
            )

        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
        ):
            output = self._run("plan", str(self.a), "--no-table")
        # the two-decimal GB strings would give 49.5% here; the integer byte
        # totals give 50.0%
        self.assertIn("0.93 GB -> 0.47 GB (50.0% saved)", output)


class TestPlanPrintsNamesVerbatim(unittest.TestCase):
    """Issue #838: every interpolated name, path and message in plan's Rich
    output prints verbatim - Rich parses markup tags AND emoji codes out of
    interpolated data, so a lowercase bracket segment vanished and an
    unmatched closing tag aborted the command."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.out = io.StringIO()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _old_file(self, name: str) -> Path:
        movie = self.root / name
        movie.write_bytes(b"x" * 8)
        os.utime(movie, (0, 0))  # old enough for the witness (#587)
        return movie

    def _run(self, *argv: str, **patches: object) -> None:
        """Runs plan with the console captured into self.out.

        width=200, color_system=None: no ANSI and no re-wrap, so the asserted
        text is exactly what the command printed.
        """
        from rich.console import Console
        from typer.testing import CliRunner

        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with (
                _toolchain_present(),
                patch(
                    "shrinkray.__main__.console",
                    Console(file=self.out, width=200, color_system=None),
                ),
                patch("shrinkray.engine.plan.plan_quality", **patches),
            ):
                self.result = CliRunner().invoke(app, list(argv))
        finally:
            os.chdir(previous)

    def test_the_table_prints_bracketed_and_emoji_names_verbatim(self) -> None:
        self._old_file("film [x265].mkv")
        self._old_file(":one: movie.mkv")
        self._run("plan", str(self.root), side_effect=lambda m, **k: _encode_plan(m))
        self.assertEqual(self.result.exit_code, 0, self.result.output)
        self.assertIn("film [x265].mkv", self.out.getvalue())
        self.assertIn(":one: movie.mkv", self.out.getvalue())

    def test_an_error_row_prints_a_bracketed_message_verbatim(self) -> None:
        self._old_file("film [x265].mkv")
        # the message carries an unmatched closing tag too: a probe failure on
        # a folder named "[" containing "x265]" reads "/m/[/x265]/film.mkv",
        # and that string as markup was a MarkupError that aborted the command
        self._run(
            "plan",
            str(self.root),
            side_effect=RuntimeError("probe failed in /m/[/x265]/film.mkv"),
        )
        # an error row is exit 0 with the count line; the row itself is the point
        self.assertIn("probe failed in /m/[/x265]/film.mkv", self.out.getvalue())
        self.assertIn("film [x265].mkv", self.out.getvalue())

    def test_the_wait_line_prints_a_bracketed_name_verbatim(self) -> None:
        young = self.root / "young [x265].mkv"
        young.write_bytes(b"x" * 8)  # fresh mtime: the witness must hold it back
        with patch(
            "shrinkray.engine.watch.time.time",
            return_value=young.stat().st_mtime + 5.0,
        ):
            self._run(
                "plan", str(self.root), "--no-table", side_effect=lambda m, **k: _encode_plan(m)
            )
        self.assertIn("wait young [x265].mkv:", self.out.getvalue())


if __name__ == "__main__":
    unittest.main()
