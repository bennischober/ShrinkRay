"""Tests for a file that stands in the queue twice (issue #780).

The boot backlog and the watcher both queue a file, and that is accepted: which
job reaches it first cannot be predicted. The job that comes second finds the
file decided and ends at once, and a swap's output is no new arrival.
"""

import copy
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from shrinkray import db, service
from shrinkray.config import load_config
from shrinkray.engine import watch as watch_mod
from shrinkray.engine.encoders import encoder_for
from shrinkray.engine.identity import capture_run_identity
from shrinkray.engine.pipeline import Cancelled
from shrinkray.engine.plan import (
    KEPT_ORIGINAL_UNREADABLE_REASON,
    QualityResult,
    encode_fingerprint,
    kept_original_error,
)
from shrinkray.server import jobs
from shrinkray.tools.vmaf import vmaf_recipe
from tests.test_watch import _watch_scan_data


def _scan_data(filename, root, config, **kwargs):
    return _watch_scan_data(filename, root), None


class TestTheSecondJobForAFile(unittest.TestCase):
    """The gates, the stored plan and the records are real; the reads of the
    file's headers and the CRF search are faked."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "library"
        self.root.mkdir()
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"x" * 64)
        os.utime(self.movie, (1_000_000, 1_000_000))
        self.connection = db.connect(Path(self.tmp.name) / "test.db")
        self.addCleanup(self.connection.close)
        self.queue = jobs.JobQueue(self.connection)
        self.codec = "h264"
        self.width, self.height = 1920, 1080
        self.config = load_config()
        self.search = mock.Mock(side_effect=self._no_size_gain)
        stack = ExitStack()
        self.addCleanup(stack.close)
        for target, fake in {
            "shrinkray.engine.plan.is_hdr_file": lambda movie: False,
            "shrinkray.engine.plan.source_bit_depth": lambda movie: 8,
            "shrinkray.engine.plan.probe_duration_seconds": lambda movie: 3600.0,
            "shrinkray.engine.plan._source_dimensions": lambda movie: {
                "width": self.width,
                "height": self.height,
            },
            "shrinkray.engine.plan.source_codec": lambda movie: self.codec,
            "shrinkray.engine.plan.search_quality": self.search,
            "shrinkray.engine.pipeline.encode_with_quality": self._encode_boundary,
            "shrinkray.config.refresh_config": lambda: self.config,
            "shrinkray.server.jobs.cap_threads": lambda threads: 1,
        }.items():
            stack.enter_context(mock.patch(target, fake))
        # the job lists the library with a real scan, which probes each file
        stack.enter_context(
            mock.patch("shrinkray.engine.scan.process_movie", side_effect=_scan_data)
        )
        self._scan()

    def _scan(self) -> None:
        """Stores the file's row, as the watcher does before it queues the file."""
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=self.movie.resolve(),
                mtime=self.movie.stat().st_mtime,
                size=self.movie.stat().st_size,
                name="movie",
                category="Cat",
                duration="01:00:00",
                duration_raw=3600.0,
                codec="h264",
            ),
        )

    def _no_size_gain(self, decision, *, target_vmaf, min_saving_percent, **kwargs):
        return QualityResult(
            input=decision.input,
            output=decision.input,
            success=False,
            target_vmaf=target_vmaf,
            min_saving_percent=min_saving_percent,
            chosen_crf=30,
            achieved_vmaf=96.5,
            input_size=decision.identity.size,
            input_mtime=decision.identity.mtime,
            error="no size gain",
            skipped_reason="no size gain",
            encoder=decision.encoder,
            probe_encoder_preset=kwargs["probe_encoder_preset"],
            crf_range=decision.crf_range,
            sample_count=decision.sample_count,
            sample_seconds=decision.sample_seconds,
            crop_sample_count=kwargs["crop_sample_count"],
            vmaf_recipe=vmaf_recipe(
                crop=None,
                width=decision.width,
                height=decision.height,
                bit_depth=decision.bit_depth,
            ).fingerprint(),
        )

    def _encode_boundary(self, movie, output, *, target_vmaf, **kwargs):
        """The real one ends the same way when the stored plan is a skip."""
        stat = movie.stat()
        return QualityResult(
            input=movie,
            output=output,
            success=False,
            target_vmaf=target_vmaf,
            input_size=stat.st_size,
            input_mtime=stat.st_mtime,
            error="no size gain",
            skipped_reason="no size gain",
        )

    def _run(self, path: Path, **payload) -> dict:
        job = self.queue.enqueue(
            jobs.Job(
                kind=jobs.JobKind.ENCODE, payload={"paths": [str(path)], "quality": True, **payload}
            )
        )
        return jobs.execute_encode(job, self.connection, threading.Event(), queue=self.queue)

    def _folder_job(self) -> dict:
        return self._run(self.root)

    def _file_job(self) -> dict:
        return self._run(self.movie, watcher=True)

    def _records(self) -> list:
        """Everything the database holds about files, and the stage rows."""
        return [
            tuple(row)
            for query in (
                "SELECT * FROM files",
                "SELECT * FROM encodes",
                "SELECT * FROM plans",
                "SELECT * FROM failures",
                "SELECT id FROM jobs WHERE stage = 1",
            )
            for row in self.connection.execute(query)
        ]

    def _assert_already_decided(self, result: dict, reason: str) -> None:
        (outcome,) = result["outcomes"]
        self.assertEqual(outcome["state"], "skipped")
        self.assertEqual(outcome["error"], f"already decided: {reason}")
        self.assertEqual(
            jobs.JobWorker._outcome_counts(result),
            "0 encoded, 1 skipped (1 already decided), 0 failed",
        )

    def test_a_file_the_search_rejected_is_decided_once(self) -> None:
        self._folder_job()
        before = self._records()
        result = self._file_job()
        self.search.assert_called_once()
        self._assert_already_decided(result, "no size gain")
        self.assertEqual(self._records(), before)

    def test_a_file_a_gate_rejected_is_decided_once(self) -> None:
        self.codec = "mpeg2video"
        self._folder_job()
        before = self._records()
        result = self._file_job()
        self._assert_already_decided(result, "source codec not a candidate")
        self.assertEqual(self._records(), before)

    def _grown_encodes(self) -> list[tuple[str, list[str]]]:
        """The search says yes, and each encode then does not shrink the file.

        Returns the final preset and the audio filter of every encode that ran.
        """

        def worth_an_encode(decision, **kwargs):
            result = self._no_size_gain(decision, **kwargs)
            result.success, result.skipped_reason, result.error = True, None, None
            return result

        encodes: list[tuple[str, list[str]]] = []

        def grown(movie, output, *, encoder_preset, audio_languages, subtitle_languages, **kwargs):
            encodes.append((encoder_preset, audio_languages))
            result = self._encode_boundary(movie, output, **kwargs)
            result.skipped_reason, result.chosen_crf = db.OUTPUT_NOT_SMALLER, 30
            result.encode_fingerprint = encode_fingerprint(
                capture_run_identity(movie),
                crf=30,
                encoder=encoder_for(8),
                encoder_preset=encoder_preset,
                crop=None,
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
            )
            return result

        self.search.side_effect = worth_an_encode
        patcher = mock.patch("shrinkray.engine.pipeline.encode_with_quality", side_effect=grown)
        patcher.start()
        self.addCleanup(patcher.stop)
        return encodes

    def test_an_encode_that_did_not_shrink_the_file_is_not_repeated(self) -> None:
        """The most expensive verdict: the search said yes, the encode no."""
        encodes = self._grown_encodes()
        self._folder_job()
        before = self._records()
        result = self._file_job()
        self.assertEqual(len(encodes), 1)
        self._assert_already_decided(result, db.OUTPUT_NOT_SMALLER)
        self.assertEqual(self._records(), before)

    def test_other_output_settings_repeat_that_encode(self) -> None:
        """They change the output's size, and that size was the verdict."""
        encodes = self._grown_encodes()
        self._folder_job()
        self._run(self.movie, watcher=True, encoder_preset="9")
        self.assertEqual([preset for preset, _ in encodes[1:]], ["9"])
        for key in ("handbrake_audio_languages", "handbrake_subtitle_languages"):
            with self.subTest(key=key):
                self._file_job()  # decided under the settings before the change
                done = len(encodes)
                self.config = copy.copy(self.config)
                setattr(self.config, key, ["eng"])
                self._file_job()
                self.assertEqual(len(encodes), done + 1)
                self._assert_already_decided(self._file_job(), db.OUTPUT_NOT_SMALLER)

    def test_a_new_search_with_the_same_answer_does_not_repeat_that_encode(self) -> None:
        """A search setting voids the stored plan, so only the new search can
        show that the encode would be the one that did not shrink the file."""
        for key, value in (("min_saving_percent", 5), ("handbrake_probe_encoder_preset", "7")):
            with self.subTest(key=key):
                encodes = self._grown_encodes()
                self.connection.execute("DELETE FROM files")
                self._scan()
                self._folder_job()
                self.search.reset_mock()
                self.config = copy.copy(self.config)
                self.assertNotEqual(getattr(self.config, key), value)
                setattr(self.config, key, value)
                self._assert_already_decided(self._file_job(), db.OUTPUT_NOT_SMALLER)
                self.search.assert_called_once()
                self.assertEqual(len(encodes), 1)
                skips = self.connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0]
                self.assertEqual(skips, 1)
                # the search stored its plan, so the next job needs none
                self._assert_already_decided(self._file_job(), db.OUTPUT_NOT_SMALLER)
                self.search.assert_called_once()

    def test_a_new_search_with_another_answer_repeats_that_encode(self) -> None:
        encodes = self._grown_encodes()
        self._folder_job()
        same_answer = self.search.side_effect

        def another_crf(decision, **kwargs):
            result = same_answer(decision, **kwargs)
            result.chosen_crf = 28
            return result

        self.search.side_effect = another_crf
        self.config = copy.copy(self.config)
        self.config.min_saving_percent = 5
        self._file_job()
        self.assertEqual(len(encodes), 2)

    def _plan_job(self) -> None:
        # what is recorded so far is older than the plans that follow
        self.connection.execute("UPDATE encodes SET encoded_at = '2020-01-01 00:00:00'")
        self.connection.commit()
        job = self.queue.enqueue(
            jobs.Job(kind=jobs.JobKind.PLAN, payload={"paths": [str(self.root)], "quality": True})
        )
        jobs.execute_plan(job, self.connection, threading.Event(), queue=self.queue)

    def test_a_plan_job_in_between_does_not_repeat_that_encode(self) -> None:
        """Every start with `auto_backlog` plans the library before it encodes,
        and the plan job writes the file's plan anew."""
        encodes = self._grown_encodes()
        self._folder_job()
        self._plan_job()
        self.assertEqual(self.search.call_count, 2)
        self._assert_already_decided(self._folder_job(), db.OUTPUT_NOT_SMALLER)
        self.assertEqual(len(encodes), 1)

    def test_a_new_plan_does_not_lend_that_verdict_to_a_changed_file(self) -> None:
        """The plan is about the new bytes, the encode was about the old ones."""
        encodes = self._grown_encodes()
        self._folder_job()
        self.movie.write_bytes(b"y" * 80)
        os.utime(self.movie, (2_000_000, 2_000_000))
        self._plan_job()
        self._file_job()
        self.assertEqual(len(encodes), 2)

    def _link_the_movie(self) -> Path:
        """Moves the movie elsewhere and leaves a link to it in the library."""
        target = Path(self.tmp.name).resolve() / "elsewhere" / "movie.mkv"
        target.parent.mkdir()
        self.movie.rename(target)
        try:
            self.movie.symlink_to(target)
        except OSError as e:
            self.skipTest(f"no symbolic links here: {e}")
        return target

    def test_a_link_and_its_target_are_one_file(self) -> None:
        """The folder job lists the target, the watcher names the link."""
        target = self._link_the_movie()
        for first, second in ((self._folder_job, self._file_job), (self._file_job,) * 2):
            with self.subTest(first=first.__name__):
                self.connection.execute("DELETE FROM files")
                self._scan()
                self.search.reset_mock()
                first()
                self._assert_already_decided(second(), "no size gain")
                self.search.assert_called_once()
        with self.subTest("encoded"):
            self._record_an_in_place_encode(target)
            with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True):
                self._assert_already_encoded(self._folder_job())
                # a folder job scans, which renews the row's scan time; this one must not
                self.connection.execute("UPDATE files SET scanned_at = '2020-01-01 00:00:00'")
                self.connection.commit()
                before = self._records()
                self._assert_already_encoded(self._file_job())
                self.assertEqual(self._records(), before)
                self._assert_already_encoded(self._folder_job())

    def test_a_link_to_a_swapped_in_file_is_encoded_with_an_output_folder_too(self) -> None:
        """There an encode at another path than the source's is compared with
        the source's size; an in-place one is not, whatever name leads to it."""
        target = self._link_the_movie()
        self.connection.execute("DELETE FROM files")
        self._scan()
        self._record_an_in_place_encode(target)
        out = Path(self.tmp.name).resolve() / "out"
        layout = service.MirroredLayout.of(out, [self.root])
        with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True):
            finished = service.finished_movies(self.connection, [self.movie], out, layout)
        self.assertEqual(finished, {str(self.movie)})

    def test_a_changed_file_is_decided_again(self) -> None:
        for change in ("time", "size"):
            with self.subTest(change=change):
                self._folder_job()
                if change == "size":
                    self.movie.write_bytes(b"y" * 65)
                    os.utime(self.movie, (1_000_000.5, 1_000_000.5))
                else:
                    # inside the second that the plan lookup tolerates
                    os.utime(self.movie, (1_000_000.5, 1_000_000.5))
                before = self._records()
                (outcome,) = self._file_job()["outcomes"]
                self.assertNotIn(jobs.ALREADY_DECIDED, outcome["error"])
                self.assertNotEqual(self._records(), before)

    def test_a_recorded_kept_check_failure_is_decided_again(self) -> None:
        """Issue #1047: the fail-closed kept-original skip is not a durable verdict."""
        found = self.movie.stat()
        result = QualityResult(
            input=self.movie,
            output=self.movie,
            success=False,
            target_vmaf=96.0,
            error=kept_original_error(KEPT_ORIGINAL_UNREADABLE_REASON),
            skipped_reason=KEPT_ORIGINAL_UNREADABLE_REASON,
            input_size=found.st_size,
            input_mtime=found.st_mtime,
        )
        service.record_quality_results(self.connection, self.movie, result, self.config)
        service.record_plan(self.connection, self.movie, result, self.config)
        (outcome,) = self._file_job()["outcomes"]
        self.assertNotIn(jobs.ALREADY_DECIDED, outcome["error"])
        self.search.assert_called_once()

    def test_a_kept_check_failure_with_the_database_unreadable_again_is_decided_again(
        self,
    ) -> None:
        """Issue #1047: the retry job re-decides when the database flaps unreadable."""
        found = self.movie.stat()
        result = QualityResult(
            input=self.movie,
            output=self.movie,
            success=False,
            target_vmaf=96.0,
            error=kept_original_error(KEPT_ORIGINAL_UNREADABLE_REASON),
            skipped_reason=KEPT_ORIGINAL_UNREADABLE_REASON,
            input_size=found.st_size,
            input_mtime=found.st_mtime,
        )
        service.record_quality_results(self.connection, self.movie, result, self.config)
        service.record_plan(self.connection, self.movie, result, self.config)
        before = self.connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0]
        with mock.patch(
            "shrinkray.engine.plan._database_file_present",
            side_effect=OSError("stale mount"),
        ):
            (outcome,) = self._file_job()["outcomes"]
        self.assertEqual(outcome["state"], "skipped")
        self.assertNotIn(jobs.ALREADY_DECIDED, outcome["error"])
        after = self.connection.execute("SELECT COUNT(*) FROM encodes").fetchone()[0]
        self.assertEqual(after, before + 1, "the job records a fresh verdict")

    def test_other_settings_decide_the_file_again(self) -> None:
        self._folder_job()
        self._run(self.movie, watcher=True, target_vmaf=90.0)
        self.assertEqual(self.search.call_count, 2)

    def test_a_gates_verdict_ends_with_the_setting_behind_it(self) -> None:
        """The stored verdict of a gate must not reject a file the gate now
        lets through, neither at the look-up nor at the search stage."""
        self.config = copy.copy(self.config)
        self.config.min_source_width, self.config.min_source_height = 3840, 2160
        (outcome,) = self._folder_job()["outcomes"]
        self.assertIn("resolution", outcome["error"])
        self.search.assert_not_called()
        self.config = load_config()
        self._file_job()
        self.search.assert_called_once()

    def test_a_failed_folder_job_leaves_the_file_to_the_next_job(self) -> None:
        self.search.side_effect = RuntimeError("the probe failed")
        self._folder_job()
        self.search.side_effect = self._no_size_gain
        (outcome,) = self._file_job()["outcomes"]
        self.assertEqual(self.search.call_count, 2)
        self.assertEqual(outcome["error"], "no size gain")

    def test_a_cancelled_folder_job_leaves_the_file_to_the_next_job(self) -> None:
        self.search.side_effect = Cancelled("stopped")
        with self.assertRaises(Cancelled):
            self._folder_job()
        self.search.side_effect = self._no_size_gain
        (outcome,) = self._file_job()["outcomes"]
        self.assertEqual(self.search.call_count, 2)
        self.assertEqual(outcome["error"], "no size gain")

    def test_a_failure_after_the_verdict_opens_the_file_again(self) -> None:
        self._folder_job()
        db.record_failure(self.connection, self.movie, "the disk was full")
        (outcome,) = self._file_job()["outcomes"]
        self.assertNotIn(jobs.ALREADY_DECIDED, outcome["error"])
        self.assertEqual(db.open_failures(self.connection, -1)[0], [])

    def _record_an_in_place_encode(self, movie: Path) -> None:
        """What an in-place run leaves: the file is the output, half the source's size."""
        size = movie.stat().st_size
        row = db.get_file_by_path(self.connection, movie)
        db.add_encode(
            self.connection,
            row["id"],
            "VMAF>96",
            "svt_av1",
            size * 2,
            size,
            50.0,
            output_file=str(movie),
        )
        self.codec = "av1"

    def _assert_already_encoded(self, result: dict) -> None:
        self.assertEqual([o["state"] for o in result["outcomes"]], ["already_encoded"])
        self.assertEqual(
            jobs.JobWorker._outcome_counts(result),
            "0 encoded, 1 skipped (1 already decided), 0 failed",
        )

    def test_a_job_for_an_encoded_file_does_not_say_it_encoded(self) -> None:
        self._record_an_in_place_encode(self.movie)
        with mock.patch("shrinkray.engine.pipeline.durations_match", return_value=True):
            self._assert_already_encoded(self._file_job())


class TestTheWatcherAfterASwap(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "library"
        self.root.mkdir()
        self.movie = self.root / "movie.mkv"
        self.movie.write_bytes(b"ORIGINAL" * 100)
        os.utime(self.movie, (1_000_000, 1_000_000))
        self.db_file = Path(self.tmp.name) / "meta.db"
        self.connection = db.connect(self.db_file)
        self.addCleanup(self.connection.close)
        self.submitted: list[Path] = []

    def _swap(self) -> None:
        encode = Path(self.tmp.name) / "encode.mkv"
        encode.write_bytes(b"NEW" * 10)
        outcome = service.swap_encode_into_place(self.connection, self.movie, encode)
        self.assertTrue(outcome.replaced)

    def _watch(self, passes: int, between=lambda: None) -> None:
        stop = threading.Event()
        left = [passes]

        def wait(*args, **kwargs) -> None:
            left[0] -= 1
            if left[0] == 0:
                stop.set()
            else:
                between()

        with (
            # everything is settled: only the swap's record can hold a file back
            mock.patch.object(watch_mod, "STABLE_MIN_AGE", float("-inf")),
            mock.patch.object(watch_mod, "WATCH_LOCK_FILE", Path(self.tmp.name) / "watch.lock"),
            mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40),
            mock.patch.object(watch_mod, "process_movie", side_effect=_scan_data),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=wait),
            mock.patch.object(service, "process_movie", side_effect=_scan_data),
        ):
            watch_mod.watch(
                [self.root],
                None,
                stop_event=stop,
                db_file=self.db_file,
                submit=lambda movie: (self.submitted.append(movie), True)[1],
            )

    def test_a_swaps_output_is_not_queued(self) -> None:
        self._watch(3, between=lambda: self._swap() if not self._swapped() else None)
        self.assertTrue(self._swapped())
        self.assertEqual(self.submitted, [self.movie], "the original only")

    def _swapped(self) -> bool:
        return self.movie.read_bytes().startswith(b"NEW")

    def test_a_file_that_replaces_the_output_is_queued(self) -> None:
        def between() -> None:
            if not self._swapped():
                self._swap()
            else:
                self.movie.write_bytes(b"NEWER" * 50)
                os.utime(self.movie, (3_000_000, 3_000_000))

        self._watch(3, between=between)
        self.assertEqual(self.submitted, [self.movie, self.movie])

    def test_a_same_size_file_that_replaces_the_output_is_queued(self) -> None:
        """Issue #1037: a scan row of the same size as the swap output is not
        the swap's output, so the changed bytes are queued from a fresh scan."""
        rescanned = [False]

        def between() -> None:
            if not self._swapped():
                self._swap()
            elif not rescanned[0]:
                rescanned[0] = True
                self.movie.write_bytes(b"OLD" * 10)
                os.utime(self.movie, (3_000_000, 3_000_000))
                db.upsert_file(
                    self.connection,
                    db.MovieRecord(
                        path=self.movie,
                        mtime=3_000_000,
                        size=30,
                        name="movie",
                        category="C",
                    ),
                )

        self._watch(3, between=between)
        self.assertEqual(self.submitted, [self.movie, self.movie])

    def test_a_cached_scan_of_the_unchanged_output_does_not_requeue_it(self) -> None:
        """Issue #1037: a scan/plan that rewrites the unchanged swap output
        takes it from the cache and keeps the mark, so the watcher adopts the
        row and does not queue its own output."""
        from shrinkray.config import load_config
        from shrinkray.engine import scan as scan_mod

        def between() -> None:
            if not self._swapped():
                self._swap()
                with mock.patch(
                    "shrinkray.engine.scan.process_movie",
                    side_effect=AssertionError("a cached scan must not probe"),
                ):
                    scan_mod.scan_movies(
                        self.root,
                        load_config(),
                        workers=1,
                        connection=self.connection,
                        rescan=False,
                        db_file=None,
                    )
                row = db.get_file_by_path(self.connection, self.movie)
                self.assertEqual(row["from_swap"], 1)
                self.assertTrue(db.is_swapped_in(self.connection, self.movie))

        self._watch(3, between=between)
        self.assertEqual(self.submitted, [self.movie], "the original only")

    def test_a_file_that_was_only_scanned_is_queued(self) -> None:
        """A row says that a file was scanned, not that anything decided it."""

        def another_scan() -> None:
            late = self.root / "late.mkv"
            late.write_bytes(b"z" * 10)
            os.utime(late, (1_000_000, 1_000_000))
            db.upsert_file(
                self.connection,
                db.MovieRecord(path=late, mtime=1_000_000, size=10, name="late", category="C"),
            )

        self._watch(2, between=another_scan)
        self.assertEqual(self.submitted, [self.movie, self.root / "late.mkv"])

    def test_an_unreadable_ledger_queues_the_file(self) -> None:
        with mock.patch("shrinkray.db.is_swapped_in", side_effect=OSError("gone")):
            self._watch(1)
        self.assertEqual(self.submitted, [self.movie])


if __name__ == "__main__":
    unittest.main()
