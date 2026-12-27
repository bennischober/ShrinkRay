"""What the routes read from the disk when asked (issue #925).

Whether each original is still there and the version made from it is still in
the film's place, and whether a smaller version in an output folder is there.
"""

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import db, service
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app


class _Served(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.media = base / "media"
        self.media.mkdir()
        self.out = base / "out"
        self.out.mkdir()
        app_module.state = AppState(base / "test.db")
        self.addCleanup(self._drop_state)
        roots = patch.object(app_module, "_allowed_roots", [self.media])
        roots.start()
        self.addCleanup(roots.stop)
        self.connection = app_module.state.connection
        self.client = TestClient(fast_app)

    def _drop_state(self) -> None:
        app_module.state.shutdown()
        app_module.state = None

    def _film(self, name: str, size: int = 8) -> Path:
        path = self.media / name
        path.write_bytes(b"x" * size)
        db.upsert_file(
            self.connection,
            db.MovieRecord(
                path=path,
                mtime=path.stat().st_mtime,
                size=size,
                name=path.stem,
                category="media",
                width=1920,
                height=1080,
            ),
        )
        return path

    def _encode(self, film: Path, output: Path | None, **fields: Any) -> None:
        row = db.get_file_by_path(self.connection, film)
        assert row is not None
        db.add_encode(
            self.connection,
            row["id"],
            "VMAF>96",
            "svt_av1",
            16,
            8,
            50.0,
            source_file=str(film),
            output_file=None if output is None else str(output),
            **fields,
        )


def _refusing(refused: Path) -> Any:
    """`os.stat` that the system refuses for one path."""
    real = os.stat

    def refuse(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if str(path) == str(refused):
            raise PermissionError(13, "Permission denied")
        return real(path, *args, **kwargs)

    return patch("os.stat", refuse)


class TestRetainedOriginals(_Served):
    """`/api/retained` says what the disk holds, one row per original."""

    def _retain(self, film: Path, *, original: bool = True) -> Path:
        retained = film.with_name(film.name + ".shrinkray-original")
        if original:
            retained.write_bytes(b"o" * 16)
        db.add_retained(self.connection, film, retained, None, 16, 8)
        return retained

    def _rows(self) -> list[dict]:
        return self.client.get("/api/retained").json()

    def test_the_version_made_from_the_original_is_there(self) -> None:
        self._retain(self._film("a.mkv"))
        (row,) = self._rows()
        self.assertEqual((row["present"], row["new_version"]), (True, "there"))

    def test_a_deleted_original_and_a_missing_version(self) -> None:
        film = self._film("a.mkv")
        self._retain(film, original=False)
        film.unlink()
        (row,) = self._rows()
        self.assertEqual((row["present"], row["new_version"]), (False, "gone"))

    def test_another_file_in_the_films_place(self) -> None:
        film = self._film("a.mkv")
        self._retain(film)
        film.write_bytes(b"z" * 9)
        self.assertEqual(self._rows()[0]["new_version"], "other")
        film.unlink()
        film.mkdir()
        self.assertEqual(self._rows()[0]["new_version"], "other")

    def test_what_cannot_be_read_is_unknown(self) -> None:
        film = self._film("a.mkv")
        retained = self._retain(film)
        with _refusing(retained):
            self.assertIsNone(self._rows()[0]["present"])
        with _refusing(film):
            self.assertIsNone(self._rows()[0]["new_version"])

    def test_an_original_with_two_rows_is_sent_once(self) -> None:
        film = self._film("a.mkv")
        self._retain(film)
        db.add_retained(
            self.connection, film, film.with_name("a.mkv.shrinkray-original"), None, 16, 7
        )
        film.write_bytes(b"x" * 7)
        (row,) = self._rows()
        self.assertEqual(
            (row["size_after"], row["present"], row["new_version"]), (7, True, "there")
        )

    def test_a_file_set_aside_in_an_output_folder_has_no_version_made_from_it(self) -> None:
        film = self._film("a.mkv", size=20)
        target = self.out / "a.mkv"
        target.write_bytes(b"e" * 20)  # a file the database does not know
        partial = self.out / "a.partial.mkv"
        partial.write_bytes(b"n" * 3)
        service._replace_output(self.connection, film, partial, target)
        (row,) = self._rows()
        self.assertEqual((row["present"], row["new_version"]), (True, "other"))
        target.unlink()
        self.assertEqual(self._rows()[0]["new_version"], "gone")


class TestSmallerVersionElsewhere(_Served):
    """A conversion into another folder: where it is and whether it is there."""

    def _history(self, film: Path) -> dict:
        body = self.client.get("/api/movie", params={"path": str(film)}).json()
        return body["history"][-1]

    def _state(self, film: Path) -> str | None:
        return self._history(film)["output_state"]

    def _listed(self) -> list[str | None]:
        return [
            self.client.get("/api/library").json()[0]["encode"]["output_elsewhere"],
            self.client.get("/api/snapshot").json()["library"][0]["encode"]["output_elsewhere"],
        ]

    def test_there_replaced_by_another_file_gone_and_unreadable(self) -> None:
        film = self._film("a.mkv", 16)
        output = self.out / "a.mkv"
        output.write_bytes(b"s" * 8)
        self._encode(film, output)
        self.assertEqual(self._listed(), [str(output)] * 2)
        self.assertEqual(self._state(film), "there")
        with _refusing(output):
            self.assertIsNone(self._state(film))
        output.write_bytes(b"s" * 3)
        self.assertEqual(self._state(film), "other")
        output.unlink()
        self.assertEqual(self._state(film), "gone")

    def test_a_replacement_in_place_is_nowhere_else(self) -> None:
        film = self._film("a.mkv")
        self._encode(film, film)
        self.assertEqual(self._listed(), [None, None])
        self.assertIsNone(self._state(film))

    def test_an_old_in_place_run_left_nothing_in_another_folder(self) -> None:
        (self.media / "sub").mkdir()
        film = self._film("sub/a.mkv")
        # up to 0.4.0 an in-place run recorded its temporary folder (#232)
        self._encode(film, self.media / ".shrinkray-ab12cd34" / "a.mkv")
        self.assertEqual(self._listed(), [None, None])
        self.assertIsNone(self._history(film)["output_elsewhere"])
        self.assertIsNone(self._state(film))

    def test_an_output_folder_may_be_named_like_a_temporary_one(self) -> None:
        film = self._film("a.mkv", 16)
        output = self.out / ".shrinkray-small" / "a.mkv"
        self._encode(film, output)
        self.assertEqual(self._listed(), [str(output)] * 2)
        self.assertEqual(self._history(film)["output_elsewhere"], str(output))
        self.assertEqual(self._state(film), "gone")

    def test_a_discarded_encode_has_no_smaller_version(self) -> None:
        film = self._film("a.mkv", 16)
        self._encode(film, None, outcome="discarded")
        self.assertEqual(self._listed(), [None, None])
        self.assertIsNone(self._state(film))


if __name__ == "__main__":
    unittest.main()
