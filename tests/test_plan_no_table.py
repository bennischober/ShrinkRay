"""plan --no-table: the scripted read-only command without rich rendering
(issue #201). scan already has the flag; plan is the other scripted,
parsed command, so it gets the same one.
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


class TestPlanNoTable(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.movie = self.root / "one.mkv"
        self.movie.write_bytes(b"x" * 8)
        os.utime(self.movie, (0, 0))  # old enough for the witness (#587)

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

    def test_plan_no_table_prints_no_table_but_the_summary(self) -> None:
        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=lambda m, **k: _encode_plan(m)),
        ):
            output = self._run("plan", str(self.movie), "--no-table")
        self.assertNotIn("┃", output, "--no-table still rendered the rich table")
        self.assertNotIn("─", output, "--no-table still rendered box-drawing characters")
        self.assertIn("estimated total", output, "the summary line vanished with the table")

    def test_plan_without_the_flag_prints_the_table(self) -> None:
        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=lambda m, **k: _encode_plan(m)),
        ):
            output = self._run("plan", str(self.movie))
        self.assertIn("Encode plan", output, "the default lost its table")

    def test_plan_no_table_names_the_files_it_did_not_decide(self) -> None:
        """#587's review: a wait row left no trace outside the table, so a
        scripted `plan --no-table` during a copy printed nothing about the
        file it did not decide. The one-line summary closes that."""
        young = self.root / "young.mkv"
        young.write_bytes(b"x" * 8)  # fresh mtime: the witness must hold it back
        planned: list[str] = []

        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            planned.append(movie.name)
            return _encode_plan(movie)

        with (
            _toolchain_present(),
            # the young file reads as young by the frozen clock, not by
            # wall-clock luck (#587's review): the freeze the witness's own
            # suite applies around a real mtime (tests/test_file_stability.py)
            patch(
                "shrinkray.engine.watch.time.time",
                return_value=young.stat().st_mtime + 5.0,
            ),
            patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
        ):
            output = self._run("plan", str(young), "--no-table")
        self.assertEqual(planned, [], "a young file was probed")
        self.assertIn("not complete yet; plan them again later", output)
        self.assertIn("1 file(s)", output)
        # the takeover audit: --no-table must name the file and carry the
        # witness's reason, not just the count
        self.assertIn("wait young.mkv:", output)
        self.assertIn("not complete: last write only 5 s ago", output)

    def test_plan_resolves_the_probe_windows(self) -> None:
        """The plan CLI resolves the probe windows with the one precedence
        (issue #526): density by default, and an explicit --sample-every wins
        (the reviewer's mutation: reverting this resolution left the file green)."""
        captured: dict = {}

        def fake_plan(movie: Path, **kwargs: object) -> QualityResult:
            captured["sample_every"] = kwargs.get("sample_every")
            captured["sample_count"] = kwargs.get("sample_count")
            return _encode_plan(movie)

        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
        ):
            self._run("plan", str(self.movie), "--no-table")
        self.assertEqual(captured["sample_every"], 240.0)
        self.assertIsNone(captured["sample_count"])
        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=fake_plan),
        ):
            self._run("plan", str(self.movie), "--no-table", "--sample-every", "300")
        self.assertEqual(captured["sample_every"], 300.0)

    def test_plan_no_table_still_persists_the_decisions(self) -> None:
        """The table is rendering, not the record: --db keeps working.

        record_plan keys on the scanned file row, so the faked scan step
        writes the row exactly as the real scan does.
        """
        db_file = self.root / "plans.db"

        def fake_scan(root_dir, config, **kwargs):
            from shrinkray import db

            connection = kwargs.get("connection")
            if connection is not None:
                record = db.MovieRecord(
                    path=self.movie,
                    mtime=self.movie.stat().st_mtime,
                    size=self.movie.stat().st_size,
                    name="one",
                    category="one",
                )
                db.upsert_file(connection, record)
            return {}, [self.movie], []

        with (
            _toolchain_present(),
            patch("shrinkray.engine.plan.plan_quality", side_effect=lambda m, **k: _encode_plan(m)),
            patch("shrinkray.__main__.scan_movies", side_effect=fake_scan),
        ):
            self._run("plan", str(self.movie), "--no-table", "--db", str(db_file))
        self.assertTrue(db_file.exists(), "the plan cache was not written")
        from shrinkray import db

        connection = db.connect(db_file)
        try:
            row = connection.execute("SELECT COUNT(*) FROM plans").fetchone()
        finally:
            connection.close()
        self.assertGreaterEqual(row[0], 1, "no plan decision was recorded")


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
