"""plan --no-table: the scripted read-only command without rich rendering
(issue #201). scan already has the flag; plan is the other scripted,
parsed command, so it gets the same one.
"""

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

    def test_plan_renders_the_target_unreachable_facts_in_both_modes(self) -> None:
        """Issue #820: a target-unreachable skip carries the best probe's VMAF
        and CRF and the lower-target suggestion (when above 80); no saving is
        printed on that line."""

        def unreachable(movie: Path, **kwargs: object) -> QualityResult:
            return QualityResult(
                input=movie,
                output=movie,
                success=False,
                target_vmaf=96.0,
                chosen_crf=14,
                achieved_vmaf=95.5,
                skipped_reason="target unreachable",
                error="skipped: target VMAF 96.0 unreachable (best 95.5 at CRF 14)",
                input_size=movie.stat().st_size,
                output_size=movie.stat().st_size,
                best_probe_crf=22,
                best_probe_vmaf=95.87,
            )

        expected = (
            "one.mkv: Skipped: target VMAF 96.0 unreachable. Best probe VMAF 95.87 at CRF 22. "
            "No size was measured at CRF 22. Set Required VMAF in shrinkray setup "
            "(or pass --target-vmaf) below 95.87 (for example 95.8), then run shrinkray "
            "plan or encode again to let ShrinkRay measure whether the file can be encoded."
        )
        for argv in (("plan", str(self.movie)), ("plan", str(self.movie), "--no-table")):
            with self.subTest(argv=argv):
                with (
                    _toolchain_present(),
                    patch("shrinkray.engine.plan.plan_quality", side_effect=unreachable),
                ):
                    output = self._run(*argv)
                self.assertIn(expected, output)
                line = next(line for line in output.splitlines() if "Skipped:" in line)
                for fabricated in ("%", "saved", "factor"):
                    self.assertNotIn(fabricated, line.lower())

    def test_a_cancelled_plan_still_prints_the_decided_skip_notes(self) -> None:
        """Round 2: a note for a skip already decided must not be lost when a
        later file stops the plan."""
        import signal

        from typer.testing import CliRunner

        second = self.root / "two.mkv"
        second.write_bytes(b"x" * 8)
        os.utime(second, (0, 0))

        def unreachable(movie: Path, **kwargs: object) -> QualityResult:
            if movie == self.movie:
                os.kill(os.getpid(), signal.SIGINT)
            return QualityResult(
                input=movie,
                output=movie,
                success=False,
                target_vmaf=96.0,
                chosen_crf=14,
                achieved_vmaf=95.5,
                skipped_reason="target unreachable",
                error="skipped: target VMAF 96.0 unreachable.",
                input_size=movie.stat().st_size,
                output_size=movie.stat().st_size,
                best_probe_crf=22,
                best_probe_vmaf=95.87,
            )

        sigs = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):
            sigs.append(signal.SIGHUP)
        saved_signals = {s: signal.getsignal(s) for s in sigs}
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with (
                _toolchain_present(),
                patch(
                    "shrinkray.__main__.scan_movies",
                    return_value=(None, [self.movie, second], None),
                ),
                patch("shrinkray.engine.plan.plan_quality", side_effect=unreachable),
                patch("shrinkray.__main__.log_error"),
            ):
                result = CliRunner().invoke(app, ["plan", str(self.movie), "--no-table"])
        finally:
            os.chdir(previous)
            for sig, handler in saved_signals.items():
                signal.signal(sig, handler)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("one.mkv: Skipped: target VMAF 96.0 unreachable.", result.output)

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


if __name__ == "__main__":
    unittest.main()
