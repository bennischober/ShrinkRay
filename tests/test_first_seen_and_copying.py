"""When a film was first seen and which files are still being copied (issue #945).

`files.scanned_at` is overwritten by every scan, so `files.first_seen` keeps when
the film was first seen and older rows stay unknown (NULL). The watcher names the
files it is waiting for because they are still being copied (`status.copying`)
in memory; a watcher that stops waits for nothing.
"""

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import db
from shrinkray.engine import watch as watch_mod
from shrinkray.engine.watch import Stability
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app


def scan_data(movie: Path, root: Path, *args: object, **kwargs: object) -> tuple[dict, None]:
    from shrinkray.engine.scan import get_category

    return {
        "name": movie.stem,
        "category": get_category(movie, root),
        "duration": "00:10:00",
        "duration_raw": 600.0,
        "fps": 25.0,
        "codec": "h264",
        "bitrate": 1000.0,
        "aspect_ratio": "16:9",
        "dimensions": {"width": 1920, "height": 1080},
        "crop": None,
        "hdr": False,
        "other_codecs": "",
        "audio_languages": "",
        "hash": None,
    }, None


class FirstSeenCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        app_module.state = AppState(self.root / "metadata.db")
        self.addCleanup(self._drop_state)
        self.state = app_module.state
        roots = mock.patch.object(app_module, "_allowed_roots", [self.media])
        roots.start()
        self.addCleanup(roots.stop)
        self.client = TestClient(fast_app)

    def _drop_state(self) -> None:
        self.state.shutdown()
        app_module.state = None

    def _movie(self, name: str) -> Path:
        path = self.media / name
        path.write_bytes(b"x" * 16)
        db.upsert_file(
            self.state.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=16,
                name=path.stem,
                category="media",
            ),
        )
        return path

    def routes(self, path: Path) -> dict[str, Any]:
        snapshot = self.client.get("/api/snapshot").json()
        library = self.client.get("/api/library").json()
        movie = self.client.get("/api/movie", params={"path": str(path)}).json()
        return {
            "snapshot": next(row for row in snapshot["library"] if row["path"] == str(path)),
            "library": next(row for row in library if row["path"] == str(path)),
            "movie": movie["file"],
        }

    def test_first_seen_is_recorded_once_and_sent_by_both_library_routes_and_movie(self) -> None:
        path = self._movie("new.mkv")
        row = db.get_file_by_path(self.state.connection, path)
        assert row is not None
        first_seen = row["first_seen"]
        self.assertIsNotNone(first_seen)

        # a later scan updates scanned_at but never the first sighting
        self.state.connection.execute(
            "UPDATE files SET first_seen = '2020-01-01 00:00:00' WHERE path = ?", (str(path),)
        )
        self.state.connection.commit()
        db.upsert_file(
            self.state.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=16,
                name=path.stem,
                category="media",
            ),
        )
        self.assertEqual(
            db.get_file_by_path(self.state.connection, path)["first_seen"],
            "2020-01-01 00:00:00",
        )
        for where, body in self.routes(path).items():
            self.assertEqual(body["first_seen"], "2020-01-01 00:00:00", where)

    def test_a_film_catalogued_before_the_column_is_sent_as_unknown(self) -> None:
        path = self._movie("old.mkv")
        self.state.connection.execute(
            "UPDATE files SET first_seen = NULL WHERE path = ?", (str(path),)
        )
        self.state.connection.commit()
        # a rescan still knows nothing about when it first appeared
        db.upsert_file(
            self.state.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=16,
                name=path.stem,
                category="media",
            ),
        )
        for where, body in self.routes(path).items():
            self.assertIsNone(body["first_seen"], where)

    def test_an_earlier_sighting_wins_over_a_later_row_and_unknown_stays_unknown(self) -> None:
        path = self._movie("scanned.mkv")
        self.state.connection.execute(
            "UPDATE files SET first_seen = '2026-12-27 10:10:00' WHERE path = ?", (str(path),)
        )
        self.state.connection.commit()
        earlier = db.MovieRecord(
            path=path,
            mtime=path.stat().st_mtime,
            size=16,
            name=path.stem,
            category="media",
            first_seen="2026-12-27 10:04:00",
        )
        # a row a scan wrote while the copy was running keeps the watcher's earlier sighting
        db.upsert_file(self.state.connection, earlier)
        self.assertEqual(
            db.get_file_by_path(self.state.connection, path)["first_seen"],
            "2026-12-27 10:04:00",
        )
        # a later stamp never moves it
        db.upsert_file(
            self.state.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=16,
                name=path.stem,
                category="media",
                first_seen="2026-12-27 10:20:00",
            ),
        )
        self.assertEqual(
            db.get_file_by_path(self.state.connection, path)["first_seen"],
            "2026-12-27 10:04:00",
        )
        # a pre-migration NULL stays unknown, never filled from a stamp
        self.state.connection.execute(
            "UPDATE files SET first_seen = NULL WHERE path = ?", (str(path),)
        )
        self.state.connection.commit()
        db.upsert_file(self.state.connection, earlier)
        self.assertIsNone(db.get_file_by_path(self.state.connection, path)["first_seen"])

    def test_an_update_with_no_sighting_does_not_move_a_stored_future_stamp(self) -> None:
        path = self._movie("future.mkv")
        self.state.connection.execute(
            "UPDATE files SET first_seen = '2099-01-01 00:00:00' WHERE path = ?", (str(path),)
        )
        self.state.connection.commit()
        db.upsert_file(
            self.state.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=16,
                name=path.stem,
                category="media",
            ),
        )
        self.assertEqual(
            db.get_file_by_path(self.state.connection, path)["first_seen"],
            "2099-01-01 00:00:00",
        )

    def test_a_lowered_first_sighting_moves_both_library_etags(self) -> None:
        path = self._movie("lowered.mkv")
        self.state.connection.execute(
            "UPDATE files SET first_seen = '2026-12-28 10:10:00' WHERE path = ?", (str(path),)
        )
        self.state.connection.commit()
        snapshot = self.client.get("/api/snapshot")
        snapshot_etag = snapshot.json()["library_etag"]
        library = self.client.get("/api/library")
        library_etag = library.headers["etag"]

        # same mtime and size; only the sighting is corrected to the earlier one
        db.upsert_file(
            self.state.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=16,
                name=path.stem,
                category="media",
                first_seen="2026-12-28 10:04:00",
            ),
        )
        moved = self.client.get("/api/snapshot", headers={"If-None-Match": snapshot_etag}).json()
        self.assertIsNotNone(moved["library"], "the snapshot ETag must move on a first_seen update")
        self.assertEqual(
            next(row for row in moved["library"] if row["path"] == str(path))["first_seen"],
            "2026-12-28 10:04:00",
        )
        relisted = self.client.get("/api/library", headers={"If-None-Match": library_etag})
        self.assertEqual(relisted.status_code, 200)
        self.assertEqual(
            next(row for row in relisted.json() if row["path"] == str(path))["first_seen"],
            "2026-12-28 10:04:00",
        )

    def test_migration_adds_first_seen_as_unknown_for_existing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            old = db.connect(db_path)
            old.execute(
                "INSERT INTO files (path, mtime, size, name, category) "
                "VALUES ('/m/a.mkv', 1, 1, 'a', 'C')"
            )
            old.execute("ALTER TABLE files DROP COLUMN first_seen")
            old.execute("UPDATE schema_version SET version = 26")
            old.commit()
            old.close()

            migrated = db.connect(db_path)
            self.assertEqual(
                migrated.execute("SELECT version FROM schema_version").fetchone()["version"],
                db.SCHEMA_VERSION,
            )
            columns = {
                row["name"] for row in migrated.execute("PRAGMA table_info(files)").fetchall()
            }
            self.assertIn("first_seen", columns)
            existing = migrated.execute("SELECT first_seen FROM files").fetchone()
            self.assertIsNone(existing["first_seen"])
            db.upsert_file(
                migrated,
                db.MovieRecord(path=Path("/m/a.mkv"), mtime=2.0, size=2, name="a", category="C"),
            )
            still_unknown = migrated.execute("SELECT first_seen FROM files").fetchone()
            self.assertIsNone(still_unknown["first_seen"])
            db.upsert_file(
                migrated,
                db.MovieRecord(path=Path("/m/b.mkv"), mtime=1.0, size=1, name="b", category="C"),
            )
            new_row = migrated.execute(
                "SELECT first_seen FROM files WHERE path = '/m/b.mkv'"
            ).fetchone()
            self.assertIsNotNone(new_row["first_seen"])
            migrated.close()


class CopyingCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.out = self.root / "out"
        self.out.mkdir()
        app_module.state = AppState(self.root / "metadata.db")
        self.addCleanup(self._drop_state)
        self.state = app_module.state
        roots = mock.patch.object(app_module, "_allowed_roots", [self.media])
        roots.start()
        self.addCleanup(roots.stop)
        self.client = TestClient(fast_app)
        lock = mock.patch.object(watch_mod, "WATCH_LOCK_FILE", self.root / "watch.lock")
        lock.start()
        self.addCleanup(lock.stop)
        free = mock.patch.object(watch_mod, "disk_free_bytes", return_value=1 << 40)
        free.start()
        self.addCleanup(free.stop)

    def _drop_state(self) -> None:
        self.state.shutdown()
        app_module.state = None

    def statuses(self) -> tuple[Any, Any]:
        return (
            self.client.get("/api/status").json()["copying"],
            self.client.get("/api/snapshot").json()["status"]["copying"],
        )

    def test_the_watcher_names_a_file_it_is_waiting_for_while_it_is_copied(self) -> None:
        young = self.media / "young.mkv"
        young.write_bytes(b"x" * 16)
        stop = threading.Event()
        seen: list[tuple[Any, Any]] = []
        verdicts = [
            Stability(young_for=30.0, incomplete=None),
            Stability(young_for=30.0, incomplete=None),
            Stability(young_for=0.0, incomplete=None),
        ]

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses())
            if len(seen) == 3:
                stop.set()

        with (
            mock.patch.object(watch_mod, "check_stability", side_effect=verdicts),
            mock.patch.object(watch_mod, "decide", return_value=watch_mod.TOO_SHORT),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            # a second call (re-stamping on a later pass) exhausts the side effect
            mock.patch.object(watch_mod, "_now_stamp", side_effect=["2026-12-27 10:04:00"]),
        ):
            watch_mod.watch([self.media], self.out, stop_event=stop)

        first, snapshot = seen[0]
        self.assertEqual(first, snapshot)
        self.assertEqual([entry["path"] for entry in first], [str(young.resolve())])
        self.assertEqual(first[0]["first_seen"], "2026-12-27 10:04:00")
        # the first sighting stays across passes, and a settled file leaves the list
        self.assertEqual(seen[1], seen[0])
        self.assertEqual(seen[2], ([], []))
        # once the watcher stops it waits for nothing
        self.assertEqual(self.statuses(), ([], []))

    def test_the_first_sighting_survives_the_library_row(self) -> None:
        young = self.media / "arrives.mkv"
        young.write_bytes(b"x" * 16)
        stop = threading.Event()
        seen: list[Any] = []
        verdicts = [
            Stability(young_for=30.0, incomplete=None),
            Stability(young_for=0.0, incomplete=None),
        ]

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses())
            if len(seen) == 2:
                stop.set()

        with (
            mock.patch.object(watch_mod, "check_stability", side_effect=verdicts),
            mock.patch.object(watch_mod, "decide", return_value="encode"),
            mock.patch.object(watch_mod, "process_movie", side_effect=scan_data),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "_now_stamp", side_effect=["2026-12-27 10:04:00"]),
        ):
            watch_mod.watch(
                [self.media],
                self.out,
                db_file=self.state.db_file,
                stop_event=stop,
                submit=lambda movie: False,
            )

        self.assertEqual(seen[0][0][0]["first_seen"], "2026-12-27 10:04:00")
        row = db.get_file_by_path(self.state.connection, young.resolve())
        self.assertIsNotNone(row)
        self.assertEqual(row["first_seen"], "2026-12-27 10:04:00")

    def test_a_settled_file_leaves_the_copying_list_before_it_is_queued(self) -> None:
        young = self.media / "queued.mkv"
        young.write_bytes(b"x" * 16)
        stop = threading.Event()
        at_submit: list[dict[str, str]] = []
        seen: list[Any] = []
        verdicts = [
            Stability(young_for=30.0, incomplete=None),
            Stability(young_for=0.0, incomplete=None),
        ]

        def submit(movie: Path) -> bool:
            at_submit.append(dict(watch_mod.COPYING))
            return False

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses())
            if len(seen) == 2:
                stop.set()

        with (
            mock.patch.object(watch_mod, "check_stability", side_effect=verdicts),
            mock.patch.object(watch_mod, "decide", return_value="encode"),
            mock.patch.object(watch_mod, "process_movie", side_effect=scan_data),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "_now_stamp", side_effect=["2026-12-27 10:04:00"]),
        ):
            watch_mod.watch(
                [self.media],
                self.out,
                db_file=self.state.db_file,
                stop_event=stop,
                submit=submit,
            )

        self.assertEqual(seen[0][0][0]["first_seen"], "2026-12-27 10:04:00")
        # by the time the row is queued, the file is no longer in status.copying
        self.assertEqual(at_submit, [{}])
        row = db.get_file_by_path(self.state.connection, young.resolve())
        self.assertIsNotNone(row)
        self.assertEqual(row["first_seen"], "2026-12-27 10:04:00")

    def test_a_symlink_is_named_and_catalogued_by_its_resolved_path(self) -> None:
        target = self.media / ".hidden" / "real.mkv"
        target.parent.mkdir()
        target.write_bytes(b"x" * 16)
        link = self.media / "link.mkv"
        link.symlink_to(target)
        stop = threading.Event()
        seen: list[Any] = []
        verdicts = [
            Stability(young_for=30.0, incomplete=None),
            Stability(young_for=0.0, incomplete=None),
        ]

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(self.statuses())
            if len(seen) == 2:
                stop.set()

        with (
            mock.patch.object(watch_mod, "check_stability", side_effect=verdicts),
            mock.patch.object(watch_mod, "decide", return_value="encode"),
            mock.patch.object(watch_mod, "process_movie", side_effect=scan_data),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "_now_stamp", side_effect=["2026-12-27 10:04:00"]),
        ):
            watch_mod.watch(
                [self.media],
                self.out,
                db_file=self.state.db_file,
                stop_event=stop,
                submit=lambda movie: False,
            )

        resolved = str(target.resolve())
        self.assertEqual([entry["path"] for entry in seen[0][0]], [resolved])
        self.assertEqual(seen[0][0][0]["first_seen"], "2026-12-27 10:04:00")
        row = db.get_file_by_path(self.state.connection, target.resolve())
        self.assertIsNotNone(row)
        self.assertEqual(row["first_seen"], "2026-12-27 10:04:00")

    def test_a_settled_file_leaves_the_copying_list_even_when_its_row_write_fails(self) -> None:
        young = self.media / "failing.mkv"
        young.write_bytes(b"x" * 16)
        stop = threading.Event()
        at_submit: list[dict[str, str]] = []
        verdicts = [
            Stability(young_for=30.0, incomplete=None),
            Stability(young_for=0.0, incomplete=None),
        ]

        def submit(movie: Path) -> bool:
            at_submit.append(dict(watch_mod.COPYING))
            return False

        def between_passes(*args: object, **kwargs: object) -> None:
            if dict(watch_mod.COPYING) == {} and len(at_submit) == 1:
                stop.set()

        with (
            mock.patch.object(watch_mod, "check_stability", side_effect=verdicts),
            mock.patch.object(watch_mod, "decide", return_value="encode"),
            mock.patch.object(watch_mod, "process_movie", side_effect=scan_data),
            mock.patch.object(
                watch_mod.db,
                "upsert_file",
                side_effect=sqlite3.OperationalError("database or disk is full"),
            ),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "_now_stamp", side_effect=["2026-12-27 10:04:00"]),
        ):
            watch_mod.watch(
                [self.media],
                self.out,
                db_file=self.state.db_file,
                stop_event=stop,
                submit=submit,
            )

        # the row write failed, yet the settled file left the list before submit ran
        self.assertEqual(at_submit, [{}])
        self.assertEqual(self.statuses(), ([], []))

    def test_a_skipped_settled_file_leaves_the_copying_list_before_the_pass_ends(self) -> None:
        young = self.media / "short.mkv"
        young.write_bytes(b"x" * 16)
        stop = threading.Event()
        at_skip: list[dict[str, str]] = []
        verdicts = [
            Stability(young_for=30.0, incomplete=None),
            Stability(young_for=0.0, incomplete=None),
        ]

        def set_failure(*args: object, **kwargs: object) -> None:
            at_skip.append(dict(watch_mod.COPYING))

        def between_passes(*args: object, **kwargs: object) -> None:
            if at_skip:
                stop.set()

        with (
            mock.patch.object(watch_mod, "check_stability", side_effect=verdicts),
            mock.patch.object(watch_mod, "decide", return_value=watch_mod.TOO_SHORT),
            mock.patch.object(watch_mod, "_set_failure", side_effect=set_failure),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
            mock.patch.object(watch_mod, "_now_stamp", side_effect=["2026-12-27 10:04:00"]),
        ):
            watch_mod.watch([self.media], self.out, db_file=self.state.db_file, stop_event=stop)

        self.assertEqual(at_skip, [{}])
        self.assertEqual(self.statuses(), ([], []))

    def test_the_watcher_reports_when_it_last_finished_a_look(self) -> None:
        self.addCleanup(setattr, watch_mod, "WATCHER_LOOKED_AT", None)
        young = self.media / "looked.mkv"
        young.write_bytes(b"x" * 16)
        with (
            mock.patch.object(watch_mod, "pause_reason", return_value="paused by operator"),
            mock.patch.object(watch_mod, "_utc_stamp", return_value="2026-12-27 10:04:00"),
        ):
            watch_mod.watch([self.media], self.out, once=True)
        self.assertIsNone(watch_mod.WATCHER_LOOKED_AT)
        with (
            mock.patch.object(watch_mod, "_utc_stamp", return_value="2026-12-27 10:05:00"),
            mock.patch.object(watch_mod, "check_stability", return_value=Stability(0.0, None)),
            mock.patch.object(watch_mod, "decide", return_value=watch_mod.TOO_SHORT),
            mock.patch.object(watch_mod, "_set_failure"),
        ):
            watch_mod.watch([self.media], self.out, db_file=self.state.db_file, once=True)
        self.assertEqual(watch_mod.WATCHER_LOOKED_AT, "2026-12-27 10:05:00")

    def test_both_status_routes_carry_watcher_looked_at(self) -> None:
        with mock.patch.object(watch_mod, "WATCHER_LOOKED_AT", "2026-12-27 10:04:00"):
            status = self.client.get("/api/status").json()
            snapshot = self.client.get("/api/snapshot").json()
        self.assertEqual(status["watcher_looked_at"], "2026-12-27 10:04:00")
        self.assertEqual(snapshot["status"]["watcher_looked_at"], "2026-12-27 10:04:00")


if __name__ == "__main__":
    unittest.main()
