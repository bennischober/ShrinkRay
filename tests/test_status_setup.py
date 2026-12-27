"""The server's own facts the Settings page shows, as status fields (issue #924).

The version, the data folder and the output folder. Both `/api/status` and
`/api/snapshot` carry them.
"""

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient

import shrinkray.server.app as app_module
from shrinkray import __version__
from shrinkray import config as config_module
from shrinkray.config import reset_config
from shrinkray.server.app import AppState
from shrinkray.server.app import app as fast_app


class TestTheSetupFields(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(app_module.AUTH_TOKEN_ENV, None)
        self.addCleanup(self._drop_state)

    def _drop_state(self) -> None:
        if app_module.state is not None:
            app_module.state.shutdown()
        app_module.state = None

    def statuses(self, db_file: Path, output_folder: Path | None = None) -> list[dict[str, Any]]:
        """The status as both routes send it."""
        app_module.state = AppState(db_file, output_folder=output_folder)
        client = TestClient(fast_app)
        return [
            client.get("/api/status").json(),
            client.get("/api/snapshot").json()["status"],
        ]

    def test_the_version_is_the_packages(self) -> None:
        for status in self.statuses(self.root / "metadata.db"):
            self.assertEqual(status["version"], __version__)

    def test_the_data_folder_is_the_databases_folder(self) -> None:
        folder = self.root / "data Ünïcode"
        folder.mkdir()
        for status in self.statuses(folder / "metadata.db"):
            self.assertEqual(status["data_folder"], str(folder))

    def test_no_output_folder_means_in_place(self) -> None:
        for status in self.statuses(self.root / "metadata.db"):
            self.assertIn("output_folder", status)
            self.assertIsNone(status["output_folder"])

    def test_the_output_folder_is_the_one_this_start_validated(self) -> None:
        output = self.root / "out"
        for status in self.statuses(self.root / "metadata.db", output):
            self.assertEqual(status["output_folder"], str(output))

    @unittest.skipIf(os.name == "nt", "a POSIX file name need not be UTF-8")
    def test_a_folder_that_is_not_utf8_does_not_fail_the_status(self) -> None:
        output = self.root / os.fsdecode(b"out\xff")
        for status in self.statuses(self.root / "metadata.db", output):
            self.assertEqual(status["output_folder"], f"{self.root}{os.sep}out\\udcff")

    @unittest.skipIf(os.name == "nt", "a POSIX file name need not be UTF-8")
    def test_a_data_folder_that_is_not_utf8_does_not_fail_the_status(self) -> None:
        folder = self.root / os.fsdecode(b"data\xff")
        folder.mkdir()
        sent = f"{self.root}{os.sep}data\\udcff"
        for status in self.statuses(folder / "metadata.db"):
            self.assertEqual(status["data_folder"], sent)
            self.assertEqual(status["database"], f"{sent}{os.sep}metadata.db")

    @unittest.skipIf(os.name == "nt", "a POSIX file name need not be UTF-8")
    def test_a_config_that_was_not_applied_in_such_a_folder_is_reported(self) -> None:
        os.environ.pop(config_module.CONFIG_ENV_VAR, None)
        reset_config()
        self.addCleanup(reset_config)
        folder = self.root / os.fsdecode(b"data\xff")
        folder.mkdir()
        config_file = folder / "config.json"
        config_file.write_text("{}", encoding="utf-8")
        config_module.load_config(config_file=config_file)
        config_file.write_text("not json", encoding="utf-8")
        answers = self.statuses(folder / "metadata.db")
        answers.append(TestClient(fast_app).get("/api/config").json())
        for answer in answers:
            self.assertIn(
                f"data\\udcff{os.sep}config.json' was not applied", answer["config_error"]
            )


if __name__ == "__main__":
    unittest.main()
