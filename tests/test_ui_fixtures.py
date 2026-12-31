"""The shapes the dashboard fixtures are held to (issue #767).

`ui/fixtures/server-shape.json` lists the fields of every payload the dashboard
reads. This module builds each payload through the server's own routes and
executors and compares its fields with that file; `ui/src/lib/fixtures.test.ts`
compares every fixture with the same file. A field added to, or removed from,
the server is red here until the file follows, and the fixtures are red until
they follow the file. `ui/fixtures/crf-searches.json` is held to the server's CRF
search in the same way.
"""

import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import db
from shrinkray.config import ConfigModel
from shrinkray.engine.lock import EncodeBusyError
from shrinkray.engine.plan import QualityResult
from shrinkray.engine.search import DEFAULT_CRF_RANGE, DEFAULT_TARGET_VMAF, bisect_crf
from shrinkray.server import jobs
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app
from shrinkray.tools import vmaf as tools_vmaf

FIXTURES = Path(__file__).resolve().parents[1] / "ui" / "fixtures"
SHAPE_FILE = FIXTURES / "server-shape.json"
SEARCHES_FILE = FIXTURES / "crf-searches.json"


def _shapes(entries: list[dict]) -> list[list[str]]:
    """The distinct field lists of entries that come in several forms."""
    return [list(fields) for fields in sorted({tuple(sorted(entry)) for entry in entries})]


class TestTheFixturesShape(unittest.TestCase):
    """Issue #767: the fixtures' contract is what the server really sends."""

    maxDiff = None

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.media = base / "media"
        self.media.mkdir()
        app_module.state = AppState(base / "test.db")
        self.addCleanup(self._drop_state)
        roots = patch.object(app_module, "_allowed_roots", [self.media])
        roots.start()
        self.addCleanup(roots.stop)
        self.state = app_module.state
        self.connection = self.state.connection

    def _drop_state(self) -> None:
        self.state.shutdown()
        app_module.state = None

    def _movie(self, name: str, *, settled: bool = True) -> Path:
        path = self.media / name
        path.write_bytes(b"x" * 16)
        # the completeness witness: long quiet, or a write that is not over yet
        written = 0 if settled else path.stat().st_mtime + 86_400
        os.utime(path, (written, written))
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=16,
                name=path.stem,
                category="media",
                width=1920,
                height=1080,
            ),
        )
        return path

    def _result(self, movie: Path, *, output: Path | None = None, **fields: Any) -> QualityResult:
        return QualityResult(
            input=movie,
            output=output or movie,
            success=output is not None,
            input_size=16,
            output_size=8 if output is not None else 0,
            chosen_crf=28,
            achieved_vmaf=96.4,
            **fields,
        )

    def _run_encode(self) -> tuple[dict, dict[str, list[str]]]:
        """One folder job over files that end in each form of an outcome."""
        done = self._movie("done.mkv")
        self._movie("broken.mkv")
        self._movie("copying.mkv", settled=False)
        self._movie("fresh.mkv")
        self._movie("hdr.mkv")
        file_id = self.connection.execute(
            "SELECT id FROM files WHERE path = ?", (str(done),)
        ).fetchone()["id"]
        db.add_encode(
            self.connection,
            file_id,
            "VMAF>96",
            "svt_av1",
            32,
            16,
            50.0,
            output_file=str(done),
            source_file=str(done),
        )

        def decide(movie: Path, **_: Any) -> SimpleNamespace:
            eligible = movie.name != "hdr.mkv"
            return SimpleNamespace(
                eligible=eligible,
                skipped_reason=None if eligible else "hdr not supported",
                duration=600.0,
            )

        with (
            patch("subprocess.run", return_value=SimpleNamespace(stdout=b"HandBrake 1.11.2\n")),
            patch.object(
                tools_vmaf, "detect_vmaf_style", return_value=tools_vmaf.VMAF_STYLE_MODERN
            ),
        ):
            tool_versions = tools_vmaf._tool_versions("HandBrakeCLI")

        def encode(movie: Path, output: Path, *, target_vmaf: float, **_: Any) -> QualityResult:
            if movie.name == "broken.mkv":
                return self._result(movie, error="HandBrake exited with code 3")
            output.write_bytes(b"y" * 8)
            return self._result(
                movie, output=output, target_vmaf=target_vmaf, tool_versions=tool_versions
            )

        job = self.state.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE,
                payload={"paths": [str(self.media)], "quality": True},
            )
        )
        with (
            patch("shrinkray.engine.plan.decide_quality", side_effect=decide),
            patch("shrinkray.engine.plan.stored_plan_row", return_value=None),
            patch(
                "shrinkray.engine.plan.search_quality",
                side_effect=lambda decision, **_: self._result(self.media / "fresh.mkv"),
            ),
            patch(
                "shrinkray.engine.plan.skipped_result",
                side_effect=lambda decision, target: self._result(
                    self.media / "hdr.mkv", skipped_reason=decision.skipped_reason, error="hdr"
                ),
            ),
            patch("shrinkray.service.record_plan"),
            patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=encode),
        ):
            result = jobs.execute_encode(
                job, self.connection, threading.Event(), queue=self.state.queue
            )
        self.state.queue.finish(job, result)
        stages = {
            row["kind"]: sorted(json.loads(row["result"]))
            for row in self.connection.execute(
                "SELECT kind, result FROM jobs WHERE stage = 1 AND result IS NOT NULL"
            )
        }
        return result, stages

    def _run_plan(self) -> dict:
        """One plan over files that end in each form of a plan entry."""
        folder = self.media / "planned"
        folder.mkdir()
        for name in ("broken.mkv", "good.mkv", "small.mkv"):
            self._movie(f"planned/{name}")

        def plan(movie: Path, **_: Any) -> QualityResult:
            if movie.name == "broken.mkv":
                raise RuntimeError("ffprobe failed")
            reason = "no size gain" if movie.name == "small.mkv" else None
            return self._result(movie, input_mtime=0.0, skipped_reason=reason)

        job = jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(folder)], "quality": True})
        with patch("shrinkray.engine.plan.plan_quality", side_effect=plan):
            return jobs.execute_plan(job, self.connection, threading.Event())

    def test_a_job_result_names_a_file_by_the_path_of_its_library_row(self) -> None:
        """Issue #801: a library row's name is the file's stem or its folder's
        name, a result's `movie` the file name. Only the path is on both sides."""
        folder = self.media / "Title (2000)"
        folder.mkdir()
        movie = self._movie("Title (2000)/Title (2000).mkv")
        decision = SimpleNamespace(eligible=True, skipped_reason=None, duration=600.0)
        failed = self._result(movie, error="HandBrake exited with code 1")
        job = self.state.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": [str(folder)], "quality": True})
        )
        with (
            patch("shrinkray.engine.plan.decide_quality", return_value=decision),
            patch("shrinkray.engine.plan.stored_plan_row", return_value=None),
            patch("shrinkray.engine.plan.search_quality", return_value=self._result(movie)),
            patch("shrinkray.service.record_plan"),
            patch("shrinkray.engine.pipeline.encode_with_quality", return_value=failed),
        ):
            encoded = jobs.execute_encode(
                job, self.connection, threading.Event(), queue=self.state.queue
            )
        with patch("shrinkray.engine.plan.plan_quality", side_effect=RuntimeError("no probe")):
            planned = jobs.execute_plan(
                jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(folder)]}),
                self.connection,
                threading.Event(),
            )

        (row,) = TestClient(fast_app).get("/api/snapshot").json()["library"]
        (outcome,) = encoded["outcomes"]
        (entry,) = planned["plans"]
        self.assertEqual(outcome["state"], "failed")
        self.assertNotEqual(outcome["movie"], row["name"])
        self.assertEqual((outcome.get("path"), entry.get("path")), (row["path"], row["path"]))

    def test_a_job_result_marks_what_it_means_for_a_files_failure(self) -> None:
        """Issue #801: `state` alone reads "skipped" for a failed search and for
        a busy slot."""
        movie = self._movie("one.mkv")
        decision = SimpleNamespace(eligible=True, skipped_reason=None, duration=600.0)

        def run(**patched: Any) -> dict:
            job = self.state.queue.enqueue(
                jobs.Job(kind=jobs.JobKind.ENCODE, payload={"paths": [str(movie)], "quality": True})
            )
            with (
                patch("shrinkray.engine.plan.decide_quality", return_value=decision),
                patch("shrinkray.engine.plan.stored_plan_row", return_value=None),
                patch("shrinkray.engine.plan.search_quality", **patched),
                patch("shrinkray.service.record_plan"),
                patch(
                    "shrinkray.engine.pipeline.encode_with_quality",
                    side_effect=EncodeBusyError("busy"),
                ),
            ):
                result = jobs.execute_encode(
                    job, self.connection, threading.Event(), queue=self.state.queue
                )
            (outcome,) = result["outcomes"]
            return outcome

        failed = run(side_effect=RuntimeError("CRF search failed"))
        busy = run(return_value=self._result(movie))

        self.assertEqual((failed["state"], failed.get("failure")), ("skipped", "decision"))
        self.assertEqual((busy["state"], busy.get("undecided")), ("skipped", True))
        self.assertNotIn("failure", busy)
        ids, _ = db.open_failures(self.connection, -1)
        self.assertEqual(len(ids), 1)

    def test_the_shape_file_lists_what_the_server_sends(self) -> None:
        encoded, stages = self._run_encode()
        planned = self._run_plan()
        scanned = jobs.execute_scan(
            jobs.Job(kind=jobs.JobKind.SCAN, payload={"paths": [str(self.media)]}),
            self.connection,
            threading.Event(),
        )
        db.record_failure(self.connection, self.media / "hdr.mkv", "it failed")

        client = TestClient(fast_app)
        snapshot = client.get("/api/snapshot").json()
        movie = client.get(
            "/api/movie", params={"path": str(self.media / "planned" / "good.mkv")}
        ).json()
        history = client.get("/api/movie", params={"path": str(self.media / "done.mkv")}).json()
        encodes = [row["encode"] for row in snapshot["library"] if row["encode"]]
        # the encode this test ran: the earlier one has no tool versions
        recorded = next(e for e in encodes if e["tool_versions"])
        # the applied swap, the earlier encode and the skip marker
        self.assertEqual({e["outcome"] for e in encodes}, {"applied", "skipped"})

        shape = {
            "snapshot": sorted(snapshot),
            "status": sorted(snapshot["status"]),
            "job": sorted(snapshot["jobs"][0]),
            "failures": sorted(snapshot["failures"]),
            "failure": sorted(snapshot["failures"]["newest"][0]),
            "library": sorted(snapshot["library"][0]),
            "library_plan": sorted(
                next(row["plan"] for row in snapshot["library"] if row["name"] == "good")
            ),
            "encode": sorted(encodes[0]),
            # the form of two texts that the recorder writes
            "encode_texts": {key: recorded[key] for key in ("preset", "tool_versions")},
            "retained": sorted(client.get("/api/retained").json()[0]),
            "movie": sorted(movie),
            "movie_file": sorted(movie["file"]),
            "movie_history": sorted(history["history"][0]),
            "movie_plan": sorted(movie["plan"]),
            "scan_result": sorted(scanned),
            "plan_result": sorted(planned),
            "plan_entries": _shapes(planned["plans"]),
            "encode_result": sorted(encoded),
            "encode_entries": _shapes(encoded["outcomes"]),
            "stage_results": stages,
            # the values of an installation nobody has configured
            "config": {**ConfigModel().model_dump(), "config_error": None},
        }
        # the config route's own keys, so the defaults above are its shape
        self.assertEqual(sorted(client.get("/api/config").json()), sorted(shape["config"]))
        self.assertEqual(
            json.loads(SHAPE_FILE.read_text(encoding="utf-8")),
            shape,
            f"the server's payloads changed: bring ui/fixtures/{SHAPE_FILE.name} in line, "
            "then the fixtures that `npm run test` in ui/ reports",
        )

    def test_the_searches_are_the_ones_the_server_makes(self) -> None:
        searches = json.loads(SEARCHES_FILE.read_text(encoding="utf-8"))
        self.assertTrue(searches)
        for chosen, trails in searches.items():
            for trail, probes in enumerate(trails):
                with self.subTest(crf=chosen, trail=trail):
                    scores = dict(probes)
                    probed: list[int] = []

                    def score(
                        crf: int,
                        scores: dict[int, float] = scores,
                        probed: list[int] = probed,
                    ) -> float:
                        probed.append(crf)
                        return scores[crf]

                    self.assertEqual(
                        bisect_crf(score, *DEFAULT_CRF_RANGE, DEFAULT_TARGET_VMAF), int(chosen)
                    )
                    self.assertEqual(probed, [crf for crf, _ in probes])
                    # a higher CRF never scores better
                    by_crf = [scores[crf] for crf in sorted(scores)]
                    self.assertEqual(by_crf, sorted(by_crf, reverse=True))


if __name__ == "__main__":
    unittest.main()
