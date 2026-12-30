"""The stored plan on the dashboard's state channel (issue #802).

The dashboard reads `/api/snapshot` alone, so a plan that only `/api/library`
serves never reaches it. These tests store a plan through the server's own plan
job and read it back through both routes.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import db, service
from shrinkray.engine.plan import QualityResult
from shrinkray.engine.search import SampleProbe
from shrinkray.server import jobs
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app


class TestTheSnapshotsPlan(unittest.TestCase):
    """Issue #802: the snapshot's library rows carry the stored plan."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = Path(self.tmp.name).resolve() / "media"
        self.media.mkdir()
        app_module.state = AppState(Path(self.tmp.name) / "test.db")
        self.addCleanup(self._drop_state)
        roots = patch.object(app_module, "_allowed_roots", [self.media])
        roots.start()
        self.addCleanup(roots.stop)
        self.connection = app_module.state.connection
        self.client = TestClient(fast_app)

    def _drop_state(self) -> None:
        app_module.state.shutdown()
        app_module.state = None

    def _catalog(self, movie: Path, *, size: int = 16, codec: str = "h264") -> None:
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=movie,
                mtime=movie.stat().st_mtime,
                size=size,
                name=movie.stem,
                category="media",
                codec=codec,
            ),
        )

    def _movie(self, name: str, *, mtime: int = 1_000, codec: str = "h264") -> Path:
        movie = self.media / name
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (mtime, mtime))
        self._catalog(movie, codec=codec)
        return movie

    def _plan(self, movie: Path, *, crf: int = 29, **fields: Any) -> None:
        """Runs the server's plan job over one file, the measurement faked."""

        def measured(source: Path, **_: Any) -> QualityResult:
            return QualityResult(
                input=source,
                output=source,
                success=True,
                input_size=16,
                output_size=4,
                chosen_crf=crf,
                achieved_vmaf=96.4,
                input_mtime=source.stat().st_mtime,
                **fields,
            )

        job = jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(movie)], "quality": True})
        with patch("shrinkray.engine.plan.plan_quality", side_effect=measured):
            result = jobs.execute_plan(job, self.connection, threading.Event())
        self.assertNotIn("error", {entry["state"] for entry in result["plans"]})

    def _snapshot(self, etag: str | None = None) -> dict:
        headers = {"If-None-Match": etag} if etag else {}
        return self.client.get("/api/snapshot", headers=headers).json()

    def _rows(self) -> dict[str, dict]:
        return {row["name"]: row for row in self._snapshot()["library"]}

    def test_the_row_carries_the_stored_plan_as_the_library_route_does(self) -> None:
        planned = self._movie("planned.mkv")
        self._movie("untouched.mkv")
        self._plan(planned)

        rows = self._rows()

        plan = rows["planned"]["plan"]
        self.assertEqual(
            (plan["crf"], plan["achieved_vmaf"], plan["estimated_size"], plan["stale"]),
            (29, 96.4, 4, False),
        )
        self.assertIsNone(rows["untouched"]["plan"])
        library = {row["name"]: row for row in self.client.get("/api/library").json()}
        self.assertEqual(library["planned"]["plan"], plan)

    def test_a_stored_plan_is_news_to_a_poll_that_has_the_library(self) -> None:
        movie = self._movie("a.mkv")
        first = self._snapshot()

        self._plan(movie)
        second = self._snapshot(first["library_etag"])
        self.assertEqual(second["library"][0]["plan"]["crf"], 29)

        # a new plan replaces the row of the newest one
        self._plan(movie, crf=23)
        third = self._snapshot(second["library_etag"])
        self.assertEqual(third["library"][0]["plan"]["crf"], 23)
        self.assertIsNone(self._snapshot(third["library_etag"])["library"])

    def test_the_plan_needs_no_job_row(self) -> None:
        self._plan(self._movie("a.mkv"))
        self.connection.execute("DELETE FROM jobs")
        self.connection.commit()

        self.assertEqual(self._rows()["a"]["plan"]["crf"], 29)

    def test_a_file_that_changed_since_its_plan_is_stale_on_both_routes(self) -> None:
        # a newer file holds the library's maximum mtime, and the size the
        # changed file carries afterwards is the one thing that differs
        changed = self._movie("a.mkv")
        self._movie("newer.mkv", mtime=5_000)
        self._plan(changed)
        for mtime, size in ((2_000, 16), (1_000, 20)):
            with self.subTest(mtime=mtime, size=size):
                os.utime(changed, (1_000, 1_000))
                self._catalog(changed)
                etag = self._snapshot()["library_etag"]
                library_etag = self.client.get("/api/library").headers["etag"]

                os.utime(changed, (mtime, mtime))
                self._catalog(changed, size=size)

                rows = self._snapshot(etag)["library"]
                self.assertTrue(rows[0]["plan"]["stale"])
                again = self.client.get("/api/library", headers={"If-None-Match": library_etag})
                self.assertEqual(again.status_code, 200)
                self.assertTrue(again.json()[0]["plan"]["stale"])

    def test_a_swap_whose_new_file_could_not_be_read_outruns_the_plan(self) -> None:
        movie = self._movie("a.mkv")
        self._plan(movie)
        output = Path(self.tmp.name) / "out.mkv"
        output.write_bytes(b"y" * 4)
        encode_id = service.save_encode(
            self.connection, movie, "VMAF>96", "svt_av1", 16, 4, output_file=str(movie)
        )
        etag = self._snapshot()["library_etag"]

        with patch.object(service, "process_movie", return_value=(None, "unreadable")):
            swap = service.swap_encode_into_place(self.connection, movie, output, encode_id)

        self.assertTrue(swap.replaced, swap.reason)
        # the row still describes the original, so neither the record nor the
        # plan's prediction may be read as the file's state
        row = self._snapshot()["library"][0]
        self.assertEqual((row["size"], row["encode"]), (16, None))
        self.assertTrue(row["plan"]["stale"])
        self.assertTrue(self.client.get("/api/library").json()[0]["plan"]["stale"])

        # the original is back and was scanned after that conversion
        self.connection.execute("UPDATE encodes SET encoded_at = '2000-01-01 00:00:00'")
        self.connection.commit()
        rows = self._snapshot(etag)["library"]
        self.assertFalse(rows[0]["plan"]["stale"])

    def test_a_target_unreachable_plan_reports_its_best_probe_fields(self) -> None:
        """Issue #820: `/api/movie` derives `best_probe_vmaf` and
        `best_probe_crf` from the stored probes list for a target-unreachable
        skip, and leaves them null for any other plan. The library row's
        plan shape (list routes) does not carry them."""
        movie = self._movie("grainy.mkv")
        file_id = self.connection.execute(
            "SELECT id FROM files WHERE path = ?", (str(movie.resolve()),)
        ).fetchone()["id"]

        def save(reason: str | None, probes: list[SampleProbe]) -> None:
            db.save_plan(
                self.connection,
                file_id,
                chosen_crf=14,
                achieved_vmaf=95.5,
                crop=None,
                probes=probes,
                skipped_reason=reason,
                estimated_size=None if reason else 4,
                input_mtime=movie.stat().st_mtime,
                input_size=16,
                encoder="svt_av1",
                encoder_preset="5",
                target_vmaf=96.0,
                crf_low=14,
                crf_high=70,
                sample_count=3,
                sample_seconds=4.0,
            )
            self.connection.commit()

        probes = [SampleProbe(crf=14, vmaf=95.5), SampleProbe(crf=22, vmaf=95.87)]
        save("target unreachable", probes)
        plan = self.client.get("/api/movie", params={"path": str(movie)}).json()["plan"]
        self.assertEqual((plan["best_probe_crf"], plan["best_probe_vmaf"]), (22, 95.87))
        library_plan = self._rows()["grainy"]["plan"]
        self.assertNotIn("best_probe_vmaf", library_plan)
        self.assertNotIn("best_probe_crf", library_plan)

        save("no size gain", probes)
        plan = self.client.get("/api/movie", params={"path": str(movie)}).json()["plan"]
        self.assertIsNone(plan["best_probe_crf"])
        self.assertIsNone(plan["best_probe_vmaf"])

    def test_an_encode_only_target_unreachable_skip_reports_its_best_probe(self) -> None:
        """Issue #820 round 1: a one-shot `shrinkray encode --db` skip records
        its plan with the probes, so `/api/movie` carries the best-probe facts
        even when no plan existed before."""
        from shrinkray.config import load_config

        movie = self._movie("grainy.mkv")
        self.assertIsNone(self.client.get("/api/movie", params={"path": str(movie)}).json()["plan"])
        result = self._unreachable_result(movie)
        outcome = service.record_quality_results(self.connection, movie, result, load_config())
        self.assertTrue(outcome.skipped)
        body = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertEqual(body["history"][-1]["outcome"], "skipped")
        self.assertEqual(body["history"][-1]["outcome_reason"], "target unreachable")
        plan = body["plan"]
        self.assertEqual(plan["skipped_reason"], "target unreachable")
        self.assertEqual((plan["best_probe_crf"], plan["best_probe_vmaf"]), (22, 95.87))
        self.assertFalse(plan["stale"])

    def _unreachable_result(self, movie: Path) -> QualityResult:
        return QualityResult(
            input=movie,
            output=movie,
            success=False,
            target_vmaf=96.0,
            min_saving_percent=15,
            chosen_crf=14,
            achieved_vmaf=95.5,
            probes=[SampleProbe(crf=14, vmaf=95.5), SampleProbe(crf=22, vmaf=95.87)],
            input_size=16,
            output_size=16,
            error="skipped: target VMAF 96.0 unreachable.",
            skipped_reason="target unreachable",
            best_probe_crf=22,
            best_probe_vmaf=95.87,
            input_mtime=movie.stat().st_mtime,
            encoder_preset="10",
            probe_encoder_preset="5",
            crop=(138, 138, 0, 0),
            sample_count=1,
            sample_seconds=10.0,
            vmaf_recipe="rcp-test",
            crf_source="probe",
            encoder="svt_av1",
        )

    def test_a_failed_skip_write_after_the_plan_leaves_the_best_probe_facts(self) -> None:
        """Round 2: the plan row is written before the skip row, so a crash or
        database error between them leaves `/api/movie` showing the measured
        facts instead of a skip row without its plan."""
        from shrinkray.config import load_config

        movie = self._movie("grainy.mkv")
        result = self._unreachable_result(movie)
        with (
            patch.object(service, "save_skip", side_effect=RuntimeError("disk full")),
            self.assertRaises(RuntimeError),
        ):
            service.record_quality_results(self.connection, movie, result, load_config())
        body = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertEqual(body["history"], [])
        plan = body["plan"]
        self.assertEqual(plan["skipped_reason"], "target unreachable")
        self.assertEqual((plan["best_probe_crf"], plan["best_probe_vmaf"]), (22, 95.87))

    def test_an_uncatalogued_movie_keeps_the_plan_of_its_encode_skip(self) -> None:
        """Round 3: a fresh encode skip of a movie with no `files` row yet
        (the watcher's failed scan-row fallback) creates the minimal file row
        before recording the plan, so the skip row is not left without it and
        `/api/movie` carries the best-probe facts."""
        from shrinkray.config import load_config

        movie = self.media / "grainy.mkv"
        movie.write_bytes(b"x" * 16)
        os.utime(movie, (1_000, 1_000))
        result = self._unreachable_result(movie)
        outcome = service.record_quality_results(self.connection, movie, result, load_config())
        self.assertTrue(outcome.skipped)
        files = self.connection.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        plans = self.connection.execute("SELECT COUNT(*) FROM plans").fetchone()[0]
        self.assertEqual((files, plans), (1, 1))
        self.assertIsNotNone(db.recorded_skip(self.connection, movie))
        body = self.client.get("/api/movie", params={"path": str(movie)}).json()
        plan = body["plan"]
        self.assertEqual(plan["skipped_reason"], "target unreachable")
        self.assertEqual((plan["best_probe_crf"], plan["best_probe_vmaf"]), (22, 95.87))
        self.assertFalse(plan["stale"])

    def test_a_failed_plan_write_leaves_no_skip_row_without_its_plan(self) -> None:
        """Round 2: recording the plan first means a failed plan write leaves
        neither row, so the next run re-decides instead of trusting a skip
        without its plan."""
        from shrinkray.config import load_config

        movie = self._movie("grainy.mkv")
        result = self._unreachable_result(movie)
        with (
            patch.object(service, "record_plan", side_effect=RuntimeError("disk full")),
            self.assertRaises(RuntimeError),
        ):
            service.record_quality_results(self.connection, movie, result, load_config())
        body = self.client.get("/api/movie", params={"path": str(movie)}).json()
        self.assertEqual(body["history"], [])
        self.assertIsNone(body["plan"])

    def test_an_av1_file_never_has_a_predicted_saving(self) -> None:
        movie = self._movie("a.mkv")
        self._plan(movie)
        # the plan was stored before AV1 stopped being a source (issue #650)
        self._catalog(movie, codec="av1")

        plan = self._rows()["a"]["plan"]

        self.assertEqual(plan["skipped_reason"], "already AV1 (the output format)")
        self.assertIsNone(plan["estimated_size"])
        self.assertIsNone(plan["crf"])


if __name__ == "__main__":
    unittest.main()
