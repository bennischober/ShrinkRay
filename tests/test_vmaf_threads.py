"""The libvmaf thread count of a measurement (issue #916).

A fixed cap of 8 threads kept every VMAF measurement from using a larger
host's cores. The bound is the CPU count the process may use.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from shrinkray.tools import vmaf


class TestVmafThreadCount(unittest.TestCase):
    """The n_threads value measure_vmaf hands to ffmpeg, without running it."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workdir = Path(tmp.name)
        self.commands: list[list[str]] = []

    def _measure(self, cpus: int, exit_code: int = 0) -> float:
        """Measures against a stubbed runner; records the commands and returns the score."""

        def run(command: list[str], cwd: Path, **_kwargs: object) -> tuple[int, str]:
            self.commands.append(command)
            if exit_code == 0:
                (cwd / "vmaf.json").write_text(
                    '{"pooled_metrics": {"vmaf": {"mean": 93.5}}}', encoding="utf-8"
                )
            return exit_code, "Invalid argument"

        with (
            mock.patch.object(vmaf, "cpu_count", return_value=cpus),
            mock.patch.object(vmaf, "detect_vmaf_style", return_value=vmaf.VMAF_STYLE_MODERN),
            mock.patch.object(vmaf, "_run", side_effect=run),
        ):
            return vmaf.measure_vmaf(
                self.workdir / "distorted.mkv",
                self.workdir / "reference.mkv",
                self.workdir,
                recipe=vmaf.vmaf_recipe(),
            )

    def _threads(self, command: list[str]) -> str:
        """Returns the n_threads value in the command's filter graph."""
        graph = next(argument for argument in command if "libvmaf=" in argument)
        return graph.partition("n_threads=")[2].partition(":")[0].partition("[")[0]

    def test_every_usable_cpu_reaches_the_ffmpeg_command(self) -> None:
        score = self._measure(cpus=24)
        self.assertEqual([self._threads(command) for command in self.commands], ["24"])
        self.assertEqual(score, 93.5)

    def test_the_cpu_count_bounds_the_threads(self) -> None:
        """A container's CPU quota or pinning (cpu_count) still limits the measurement."""
        self._measure(cpus=2)
        self.assertEqual([self._threads(command) for command in self.commands], ["2"])

    def test_a_failure_above_eight_threads_is_raised_not_retried(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "libvmaf failed: Invalid argument"):
            self._measure(cpus=24, exit_code=1)
        self.assertEqual(len(self.commands), 1)


if __name__ == "__main__":
    unittest.main()
