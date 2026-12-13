"""The container's shipped config parses and covers the common containers
(issue #204, hygiene rework 2026-10-25): the image's config.json must let a
`.mp4` library scan out of the box, not just `.mkv`. The config is a tracked
file (container-config.json) COPYed into the image, and the Dockerfile must
actually COPY it - a file that exists but never ships fails the test too.

The repository's own config.json is the opposite case (issue #771): a native
install run from the clone loads it, so it must carry the documented `.mkv`
default, not the container's wider list.
"""

import json
import unittest
from pathlib import Path

from shrinkray.config import DEFAULT_EXTENSIONS

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "container-config.json"
DOCKERFILE = ROOT / "Dockerfile"
REPOSITORY_CONFIG_FILE = ROOT / "config.json"


class TestContainerConfig(unittest.TestCase):
    def test_the_shipped_config_sets_the_common_extensions(self) -> None:
        """The tracked config.json parses, enables auto_backlog, and its
        file.extensions include .mkv AND .mp4 (the issue's report: a
        container that only saw .mkv)."""
        self.assertTrue(CONFIG_FILE.is_file(), "container-config.json is missing")
        baked = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertTrue(baked["app"]["auto_backlog"])
        extensions = baked["file"]["extensions"]
        self.assertIn(".mkv", extensions)
        self.assertIn(".mp4", extensions)
        self.assertIn(".avi", extensions)
        self.assertIn(".mov", extensions)

    def test_the_dockerfile_copies_the_tracked_config(self) -> None:
        """The image must actually ship the file: a COPY line for it must
        exist (the old printf baked the JSON into a RUN layer)."""
        content = DOCKERFILE.read_text(encoding="utf-8")
        self.assertIn("COPY container-config.json /app/config.json", content)
        self.assertNotIn("RUN printf", content, "a printf-baked config survived in the Dockerfile")

    def test_the_entrypoint_passes_no_config_flag(self) -> None:
        """Issue #236 part 3: the entrypoint's explicit --config overrode the
        operator's SHRINKRAY_CONFIG mount (an explicit file wins the
        resolution order), so the mounted config was silently dead. The
        entrypoint passes none; the env var decides."""
        content = DOCKERFILE.read_text(encoding="utf-8")
        # since issue #242 the server's argv is ENTRYPOINT + CMD of the runtime
        # stage; a --config in either one would pin the path again
        runtime = content.split("FROM runtime AS dev")[0]
        argv = [ln for ln in runtime.splitlines() if ln.startswith(("ENTRYPOINT", "CMD"))]
        self.assertEqual(len(argv), 2)
        for line in argv:
            self.assertNotIn("--config", line, "the server's command pins a config path again")

    def test_the_two_argument_sets_resolve_differently_and_correctly(self) -> None:
        """The issue's required test: resolve_config_path under the compose
        argument set (no --config, SHRINKRAY_CONFIG set) resolves the MOUNT;
        under the bare docker-run set (no env) it resolves the BAKED file."""
        import os
        from unittest.mock import patch

        from shrinkray.config import CONFIG_ENV_VAR, resolve_config_path

        with patch.dict(os.environ, {CONFIG_ENV_VAR: "/data/config.json"}):
            self.assertEqual(resolve_config_path(config_file=None), Path("/data/config.json"))
        with patch.dict(os.environ, {}, clear=True):
            # the bare run: no env, no db_dir -> ./config.json, and the
            # container's WORKDIR is /app (the baked file's home)
            self.assertEqual(resolve_config_path(config_file=None), Path("config.json"))


class TestRepositoryConfig(unittest.TestCase):
    def test_the_repository_config_keeps_the_documented_extensions(self) -> None:
        """The tracked ./config.json lists exactly the code default, and that
        default is the `.mkv` the README documents (issue #771: the clone's
        16-entry list silently widened a native install's scan)."""
        tracked = json.loads(REPOSITORY_CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertEqual(tracked["file"]["extensions"], DEFAULT_EXTENSIONS)
        self.assertEqual(DEFAULT_EXTENSIONS, [".mkv"])


if __name__ == "__main__":
    unittest.main()
