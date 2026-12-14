"""Tests for the Replaced sentence's size (issue #430).

After a successful in-place swap the console sentence names the retained
original with a size in GB - and it named the NEW file's size (the outcome's
size_after), so on 29.05 GB -> 14.80 GB the operator read "the original is
retained ... (14.80 GB)" while the retained file held 29.05 GB. The sentence
exists to tell the operator what they keep; it must report size_before.
"""

import io
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shrinkray import db, replace
from shrinkray.__main__ import _swap_into_place
from shrinkray.service import SwapOutcome


class TestReplacedSentenceSize(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "movie.mkv"
        self.source.write_bytes(b"ORIGINAL" * 100)  # 800 bytes
        self.output = self.root / "enc" / "movie.mkv"
        self.output.parent.mkdir()
        self.output.write_bytes(b"NEW" * 100)  # 300 bytes: smaller, swap passes
        self.connection = db.connect(self.root / "metadata.db")

    def tearDown(self) -> None:
        self.connection.close()
        self.tmp.cleanup()

    def test_the_sentence_reports_the_originals_size(self) -> None:
        """A real swap's Replaced sentence prints and names the retained
        original file. (The GB number itself is pinned by the faked-outcome
        test below: at 800 vs 300 bytes both candidates round to 0.00 GB.)
        """
        with patch("shrinkray.__main__.console") as fake_console:
            _swap_into_place(self.connection, self.source, self.output)
        text = "".join(str(call.args[0]) for call in fake_console.print.call_args_list)
        # 800 bytes round to 0.00 GB either way; the faked-outcome test below
        # pins the number at the issue's magnitudes, this one pins that a real
        # swap's sentence prints at all and names the retained file
        self.assertIn("retained at", text)
        self.assertIn("movie.mkv" + replace.RETAINED_SUFFIX, text)

    def test_the_sentence_is_pinned_on_a_faked_outcome(self) -> None:
        """The issue's shape at readable magnitudes: a faked outcome with
        size_before=29.05 GB and size_after=14.80 GB must print 29.05.
        """
        outcome = SwapOutcome(
            replaced=True,
            retained_path=self.source.parent / (self.source.name + replace.RETAINED_SUFFIX),
            size_before=31_191_098_366,
            size_after=15_895_993_964,
        )
        with (
            patch("shrinkray.__main__.console") as fake_console,
            patch("shrinkray.service.swap_encode_into_place", return_value=outcome) as fake_swap,
        ):
            _swap_into_place(self.connection, self.source, self.output)
        fake_swap.assert_called_once()
        text = "".join(str(call.args[0]) for call in fake_console.print.call_args_list)
        self.assertIn("29.05 GB", text)
        self.assertNotIn("14.80 GB", text)

    def _staged_bracketed_layout(self, name: str) -> None:
        """Stages a real swap layout whose source carries the given name."""
        self.source = self.root / name
        self.source.write_bytes(b"ORIGINAL" * 100)  # 800 bytes
        self.output = self.root / "enc" / name
        self.output.parent.mkdir(exist_ok=True)
        self.output.write_bytes(b"NEW" * 100)  # 300 bytes: smaller, swap passes

    def _swapped_output(self) -> str:
        """Runs the swap under a colour-capable console, returns its output.

        force_terminal with a standard colour system: the sentence is a styled
        line, so the green tag must survive as ANSI - and NO_COLOR=1 in this
        environment would otherwise suppress it.
        """
        from rich.console import Console

        out = io.StringIO()
        with patch(
            "shrinkray.__main__.console",
            Console(file=out, force_terminal=True, color_system="standard", no_color=False),
        ):
            _swap_into_place(self.connection, self.source, self.output)
        return out.getvalue()

    def test_a_bracketed_name_prints_verbatim_and_the_style_survives(self) -> None:
        """Issue #838: the sentence is a styled line - the bracketed name is
        data, the [green] tag is style. Markup parsing used to drop the
        lowercase bracket segment; a markup=False cheat would print the
        literal tag instead."""
        self._staged_bracketed_layout("film [x265].mkv")
        raw = self._swapped_output()
        plain = re.compile(r"\x1b\[[0-9;]*m").sub("", raw)
        self.assertIn(
            "Replaced 'film [x265].mkv': the original is retained at "
            "'film [x265].mkv.shrinkray-original' (0.00 GB); delete it when "
            "you are satisfied (see `shrinkray retained list`).",
            plain,
        )
        self.assertNotIn("[green]", raw, "a markup=False cheat prints the literal tag")
        self.assertIn("\x1b[32m", raw, "the green styling did not survive")

    @unittest.skipIf(sys.platform == "win32", "a colon is not legal in a Windows file name")
    def test_an_emoji_code_in_the_name_prints_verbatim(self) -> None:
        """Issue #838: Rich replaced `:cd:` with the disc emoji, so the
        printed sentence named a file that does not exist."""
        self._staged_bracketed_layout("film :cd:.mkv")
        raw = self._swapped_output()
        plain = re.compile(r"\x1b\[[0-9;]*m").sub("", raw)
        self.assertIn("Replaced 'film :cd:.mkv':", plain)
        self.assertIn("'film :cd:.mkv.shrinkray-original'", plain)


if __name__ == "__main__":
    unittest.main()
