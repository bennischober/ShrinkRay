"""Where a run stands and whether the folder was looked through (issue #922)."""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray.engine import pause, search
from shrinkray.engine import watch as watch_mod
from shrinkray.engine.watch import Stability
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app
from shrinkray.server.jobs import Job, JobKind


class StatusCase(unittest.TestCase):
    """The resident app over a real folder; nothing measures a video."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        app_module.state = self.state = AppState(self.root / "metadata.db")
        self.addCleanup(self._drop_state)
        self.client = TestClient(fast_app, client=("127.0.0.1", 50000))

    def _drop_state(self) -> None:
        self.state.shutdown()
        app_module.state = None

    def status(self) -> dict[str, Any]:
        """The status block, the same on both routes."""
        single = self.client.get("/api/status").json()
        snapshot = self.client.get("/api/snapshot").json()["status"]
        for field in ("run", "first_scan_done"):
            self.assertEqual(single[field], snapshot[field])
        return single

    def movie(self, name: str) -> Path:
        path = self.media / name
        path.write_bytes(b"x" * 16)
        return path

    def watcher_job(self, path: Path) -> Job:
        payload = {"paths": [str(path)], "quality": True, "watcher": True}
        return self.state.queue.enqueue(Job(kind=JobKind.ENCODE, payload=payload))


class TestTheRunPosition(StatusCase):
    def run_queue(self, at_file: Any = None, jobs: int = -1) -> list[tuple[Any, list[dict]]]:
        """Runs the queued jobs, all or the next ``jobs``; each file is left alone.

        Returns per file the status' position and the positions its events sent.
        """
        seen: list[tuple[Any, list[dict]]] = []
        events = self.state.bus.subscribe()[1]

        def unsettled(path: Path) -> Stability:
            if at_file:
                at_file(path)
            sent = []
            while not events.empty():
                sent.append(events.get()[1]["run"])
            seen.append((self.status()["run"], sent))
            return Stability(young_for=1.0, incomplete=None)

        with mock.patch.object(watch_mod, "check_stability", side_effect=unsettled):
            while jobs and (job := self.state.queue.take_next()):
                jobs -= 1
                self.state.worker._execute(job)
        return seen

    def test_nothing_running_has_no_position(self) -> None:
        self.watcher_job(self.movie("a.mkv"))
        self.assertIsNone(self.status()["run"])

    def test_a_folder_job_counts_the_files_of_its_list(self) -> None:
        paths = [str(self.movie(name)) for name in ("a.mkv", "b.mkv", "c.mkv")]
        for kind in (JobKind.PLAN, JobKind.ENCODE):
            with self.subTest(kind=kind):
                job = self.state.queue.enqueue(
                    Job(kind=kind, payload={"paths": paths, "quality": True})
                )
                seen = self.run_queue()
                self.assertEqual(
                    [run for run, _ in seen],
                    [{"job_id": job.id, "done": done, "total": 3} for done in range(3)],
                )
                self.assertIsNone(self.status()["run"])

    def test_the_watchers_jobs_are_one_run_that_grows(self) -> None:
        jobs = [self.watcher_job(self.movie(name)) for name in ("a.mkv", "b.mkv")]

        def arrives(path: Path) -> None:
            if path.name == "a.mkv" and len(jobs) == 2:
                # a third film is found, and the one at work is queued again
                jobs.append(self.watcher_job(self.movie("c.mkv")))
                jobs.append(self.watcher_job(path))

        seen = self.run_queue(arrives)
        # a.mkv, b.mkv, c.mkv, a.mkv again: three files
        self.assertEqual(
            [(run["done"], run["total"]) for run, _ in seen], [(0, 3), (1, 3), (2, 3), (2, 3)]
        )
        self.assertEqual([run["job_id"] for run, _ in seen], [job.id for job in jobs])
        # the next arrival starts a new run
        self.watcher_job(self.movie("d.mkv"))
        self.assertEqual([(run["done"], run["total"]) for run, _ in self.run_queue()], [(0, 1)])

    def test_films_queued_twice_after_a_restart_are_counted_once(self) -> None:
        # the restored jobs, then the new watcher submits every file again
        paths = [self.movie(name) for name in ("a.mkv", "b.mkv", "c.mkv")]
        for path in paths + paths:
            self.watcher_job(path)
        self.assertEqual(
            [(run["done"], run["total"]) for run, _ in self.run_queue()],
            [(0, 3), (1, 3), (2, 3), (2, 3), (2, 3), (2, 3)],
        )

    def test_a_film_replaced_since_it_was_queued_is_one_more(self) -> None:
        for moment, restart, again in (
            ("after its job", False, False),
            ("during its job", False, False),
            ("after a restored job", True, False),
            # the new watcher submits every restored file again
            ("after a restored job", True, True),
            ("during a restored job", True, True),
        ):
            with self.subTest(moment=moment, queued_again=again):
                paths = [self.movie(name) for name in ("a.mkv", "b.mkv", "c.mkv")]
                for path in paths:
                    self.watcher_job(path)
                if restart:
                    self._drop_state()
                    app_module.state = self.state = AppState(self.root / "metadata.db")
                if again:
                    for path in paths:
                        self.watcher_job(path)
                replaced_at = "a.mkv" if moment.startswith("during") else "b.mkv"

                def replace(path: Path, at: str = replaced_at, film: Path = paths[0]) -> None:
                    if path.name == at and film.stat().st_size == 16:
                        film.write_bytes(b"y" * 32)
                        self.watcher_job(film)

                seen = self.run_queue(replace)
                # "film b of 4": c and the new a wait behind it; the second jobs
                # of a restart add none
                self.assertEqual(
                    [(run["done"], run["total"]) for run, _ in seen][1:],
                    [(1, 4), (2, 4), (3, 4)] + [(3, 4)] * (3 if again else 0),
                )

    def test_a_cancel_of_every_waiting_film_ends_the_watchers_run(self) -> None:
        jobs = [self.watcher_job(self.movie(name)) for name in ("a.mkv", "b.mkv", "c.mkv")]
        self.run_queue(jobs=1)
        for job in jobs[1:]:
            self.assertTrue(self.state.queue.cancel(job.id or 0))
        for name in ("d.mkv", "e.mkv"):
            self.watcher_job(self.movie(name))
        self.assertEqual(
            [(run["done"], run["total"]) for run, _ in self.run_queue()], [(0, 2), (1, 2)]
        )

    def test_a_cancel_of_the_waiting_films_keeps_the_count_of_the_one_at_work(self) -> None:
        for moment in ("taken", "at its file"):
            with self.subTest(moment=moment):
                jobs = [self.watcher_job(self.movie(name)) for name in ("a.mkv", "b.mkv", "c.mkv")]
                self.run_queue(jobs=1)
                if moment == "taken":
                    taken = self.state.queue.take_next()
                    assert taken is not None
                    self.state.queue.cancel(jobs[2].id or 0)
                    with mock.patch.object(
                        self.state.queue, "take_next", side_effect=[taken, None]
                    ):
                        seen = self.run_queue()
                else:
                    last = jobs[2].id or 0
                    seen = self.run_queue(lambda _, job_id=last: self.state.queue.cancel(job_id))
                self.assertEqual([(run["done"], run["total"]) for run, _ in seen], [(1, 2)])

    def test_a_pause_says_where_the_run_stands(self) -> None:
        for name in ("a.mkv", "b.mkv"):
            self.watcher_job(self.movie(name))
        events = self.state.bus.subscribe()[1]
        sent: list[dict] = []

        def held(state_dir: Path, cancel: threading.Event, on_pause: Any) -> None:
            on_pause("paused by the operator")
            while not events.empty():
                sent.append(events.get()[1])

        with mock.patch.object(pause, "wait_while_paused", side_effect=held):
            self.run_queue()
        self.assertEqual(
            [event["run"] for event in sent if event["stage"] == "paused"],
            [{"done": 0, "total": 2}, {"done": 1, "total": 2}],
        )


class TestTheFirstScan(StatusCase):
    def watch_once(self) -> None:
        with mock.patch.object(watch_mod, "WATCH_LOCK_FILE", self.root / "watch.lock"):
            watch_mod.watch(
                [self.media], self.root / "out", once=True, db_file=self.root / "metadata.db"
            )

    def setUp(self) -> None:
        super().setUp()
        flag = mock.patch.object(watch_mod, "FIRST_SCAN_DONE", False)
        flag.start()
        self.addCleanup(flag.stop)

    def test_a_look_through_an_empty_folder_ends_the_first_scan(self) -> None:
        self.assertFalse(self.status()["first_scan_done"])
        self.watch_once()
        self.assertTrue(self.status()["first_scan_done"])

    def watch_with_unreadable(self, folder: Path) -> None:
        folder.mkdir()
        scandir = os.scandir

        def refuse(path: Any = ".") -> Any:
            if Path(path) == folder:
                raise PermissionError(13, "Permission denied", str(path))
            return scandir(path)

        with mock.patch.object(os, "scandir", side_effect=refuse):
            self.watch_once()

    def test_a_folder_that_cannot_be_read_has_not_been_looked_through(self) -> None:
        with mock.patch.object(watch_mod, "log_error") as logged:
            self.watch_with_unreadable(self.media / "Movies")
        self.assertFalse(self.status()["first_scan_done"])
        self.assertIn(str(self.media / "Movies"), logged.call_args.args[0])

    def test_an_unreadable_hidden_folder_is_not_part_of_the_library(self) -> None:
        self.watch_with_unreadable(self.media / ".trash")
        self.assertTrue(self.status()["first_scan_done"])

    def test_a_paused_watcher_has_not_looked(self) -> None:
        pause.set_operator_paused(self.root, True)
        self.watch_once()
        self.assertFalse(self.status()["first_scan_done"])

    def test_a_pass_that_a_pause_cuts_short_has_not_looked_at_everything(self) -> None:
        self.movie("a.mkv")
        with (
            mock.patch.object(watch_mod, "pause_reason", side_effect=[None, "paused"]),
            mock.patch.object(watch_mod, "check_stability", return_value=Stability(0.0, None)),
        ):
            self.watch_once()
        self.assertFalse(self.status()["first_scan_done"])


class TestTheTestPiece(unittest.TestCase):
    def test_a_probe_event_names_the_piece_at_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            movie = Path(tmp) / "a.mkv"
            movie.write_bytes(b"x")
            samples = [(movie, 0.0), (movie, 10.0)]
            events: list[dict] = []
            with (
                mock.patch.object(search, "_tool_versions", return_value=""),
                mock.patch.object(search, "_cached_or_none", return_value=(96.0, 1, None, None)),
            ):
                search.probe_crf(
                    samples,
                    27,
                    Path(tmp),
                    "HandBrakeCLI",
                    movie,
                    4.0,
                    "svt_av1",
                    "5",
                    progress=events.append,
                    probe_index=3,
                )
        self.assertEqual(
            [(e["probe"]["index"], e["probe"]["sample"], e["probe"]["samples"]) for e in events],
            [(3, 1, 2), (3, 2, 2)],
        )


if __name__ == "__main__":
    unittest.main()
