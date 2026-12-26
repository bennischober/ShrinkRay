"""Why nothing is being converted, as fields of the status (issue #921).

Since when the instance is paused and by what, that the watcher waits for free
space and how much is left, and whether the server runs in a container. Both
`/api/status` and `/api/snapshot` carry them; a value the server does not know
is null.
"""

import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray.engine import pause
from shrinkray.engine import watch as watch_mod
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app

# 2026-01-02 03:04:05 UTC, and an hour later
EARLY = 1767323045
LATE = EARLY + 3600


class StatusCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(app_module.AUTH_TOKEN_ENV, None)
        app_module.state = AppState(self.root / "metadata.db")
        self.addCleanup(self._drop_state)
        self.client = TestClient(fast_app)

    def _drop_state(self) -> None:
        app_module.state.shutdown()
        app_module.state = None

    def statuses(self) -> list[dict[str, Any]]:
        """The status as both routes send it."""
        return [
            self.client.get("/api/status").json(),
            self.client.get("/api/snapshot").json()["status"],
        ]

    def assert_fields(self, **expected: object) -> None:
        for status in self.statuses():
            self.assertEqual({key: status[key] for key in expected}, expected)


class TestThePauseFields(StatusCase):
    def test_nothing_is_paused(self) -> None:
        self.assert_fields(paused=None, paused_by=None, paused_since=None)

    def test_the_operators_pause_says_since_when(self) -> None:
        pause.set_operator_paused(self.root, True)
        os.utime(self.root / pause.PAUSE_FLAG, (EARLY, EARLY))
        self.assert_fields(paused_by="operator", paused_since="2026-01-02 03:04:05")

    def test_pausing_again_keeps_the_first_time(self) -> None:
        pause.set_operator_paused(self.root, True)
        os.utime(self.root / pause.PAUSE_FLAG, (EARLY, EARLY))
        pause.set_operator_paused(self.root, True)
        self.assert_fields(paused_since="2026-01-02 03:04:05")

    def test_a_manual_encode_since_the_oldest_one_running(self) -> None:
        folder = self.root / pause.MANUAL_ENCODES
        folder.mkdir()
        for pid, started in ((111, LATE), (222, EARLY)):
            (folder / str(pid)).write_text("", encoding="ascii")
            os.utime(folder / str(pid), (started, started))
        with mock.patch.object(pause, "_marker_alive", return_value=True):
            self.assert_fields(paused_by="manual_encode", paused_since="2026-01-02 03:04:05")

    def test_an_unreadable_time_is_unknown(self) -> None:
        pause.set_operator_paused(self.root, True)
        with mock.patch.object(pause, "_modified", return_value=None):
            self.assert_fields(paused_by="operator", paused_since=None)


class TestTheWaitForSpace(StatusCase):
    def setUp(self) -> None:
        super().setUp()
        self.inbox = self.root / "in"
        self.inbox.mkdir()
        lock = mock.patch.object(watch_mod, "WATCH_LOCK_FILE", self.root / "watch.lock")
        lock.start()
        self.addCleanup(lock.stop)

    def watch_passes(self, free: list[int | None]) -> list[object]:
        """Runs one watch pass per reading; returns what each pass reported."""
        stop = threading.Event()
        seen: list[object] = []

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append([status["space_wait_free_bytes"] for status in self.statuses()])
            if len(seen) == len(free):
                stop.set()

        with (
            mock.patch.object(watch_mod, "disk_free_bytes", side_effect=free),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
        ):
            watch_mod.watch(
                [self.inbox], self.root / "out", db_file=self.root / "metadata.db", stop_event=stop
            )
        return seen

    def test_the_free_space_is_sent_only_while_the_watcher_waits(self) -> None:
        low = 600 * 1024**2
        self.assertEqual(
            self.watch_passes([low, 1 << 40, None]), [[low, low], [None, None], [None, None]]
        )

    def test_a_stopped_watcher_waits_for_nothing(self) -> None:
        self.watch_passes([0])
        self.assert_fields(space_wait_free_bytes=None)

    def test_a_paused_watcher_does_not_check_the_disk(self) -> None:
        stop = threading.Event()
        seen: list[object] = []

        def between_passes(*args: object, **kwargs: object) -> None:
            seen.append(watch_mod.SPACE_WAIT_FREE_BYTES)
            if len(seen) == 1:
                pause.set_operator_paused(self.root, True)
            else:
                stop.set()

        with (
            mock.patch.object(watch_mod, "disk_free_bytes", return_value=5),
            mock.patch.object(watch_mod, "_wait_or_stop", side_effect=between_passes),
        ):
            watch_mod.watch(
                [self.inbox], self.root / "out", db_file=self.root / "metadata.db", stop_event=stop
            )
        self.assertEqual(seen, [5, None])


class TestAWaitThatAPauseOrTheWindowOvertook(StatusCase):
    """The watcher's last look is older than what holds it back now."""

    def setUp(self) -> None:
        super().setUp()
        waiting = mock.patch.object(watch_mod, "SPACE_WAIT_FREE_BYTES", 5)
        waiting.start()
        self.addCleanup(waiting.stop)

    def test_a_pause_since_the_last_look_sends_no_wait(self) -> None:
        pause.set_operator_paused(self.root, True)
        self.assert_fields(paused_by="operator", space_wait_free_bytes=None)

    def test_a_window_closed_since_the_last_look_sends_no_wait(self) -> None:
        with mock.patch.object(app_module, "_encode_window_state", return_value="closed"):
            self.assert_fields(encode_window="closed", space_wait_free_bytes=None)


class TestTheContainerField(StatusCase):
    def test_a_marker_file_says_container(self) -> None:
        marker = self.root / ".dockerenv"
        marker.touch()
        with mock.patch.object(app_module, "_CONTAINER_MARKERS", (self.root / "no", marker)):
            self.assert_fields(in_container=True)

    def test_without_a_marker_it_is_unknown(self) -> None:
        with mock.patch.object(app_module, "_CONTAINER_MARKERS", (self.root / "no",)):
            self.assert_fields(in_container=None)


if __name__ == "__main__":
    unittest.main()
