"""The commands the new dashboard shows exist (issue #905)."""

import re
import unittest
from pathlib import Path

from shrinkray.__main__ import app

REPO = Path(__file__).resolve().parents[1]
NEXT = REPO / "ui" / "src" / "next"


def shown() -> str:
    """The source of the new pages, without its tests."""
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(NEXT.rglob("*.svelte")))


class CommandsOnScreenTest(unittest.TestCase):
    def test_every_shrinkray_command_is_one_the_cli_has(self) -> None:
        names = set(re.findall(r"docker exec (?:-it )?shrinkray shrinkray (\w+)", shown()))
        self.assertEqual(names, {"setup", "retained"})
        commands = {c.name or c.callback.__name__ for c in app.registered_commands if c.callback}
        self.assertLessEqual(names, commands)

    def test_the_key_is_read_from_where_the_image_writes_it(self) -> None:
        path = re.search(r"docker exec shrinkray cat (\S+?)[\"']", shown())
        assert path is not None
        dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
        self.assertRegex(dockerfile, rf"SHRINKRAY_TOKEN_FILE={re.escape(path.group(1))}\b")
