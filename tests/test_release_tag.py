"""The release-tag check (tools/release_tag.py) and the workflows around it.

The release job publishes whatever tag it is handed and moves `:latest` on
every run, so this check is the only thing between a mis-tagged or older-line
tag and every operator who follows `:latest`; and a pull request into a
`release/X.Y` maintenance branch gets CI only when the workflows list that
branch pattern (issue #842). These tests live in their own module so the
release-infrastructure commit stays one clean cherry-pick onto a release tag.
"""

import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from release_tag import refusal

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
BRANCHES_RE = re.compile(r"^\s*branches:\s*\[([^\]]*)\]", re.MULTILINE)


def _refs(*names: str) -> str:
    """`git ls-remote --tags --refs` output listing the given tag names."""
    return "".join(f"{'0' * 40}\trefs/tags/{name}\n" for name in names)


class TestRefusal(unittest.TestCase):
    def test_the_newest_release_naming_the_project_version_passes(self) -> None:
        self.assertIsNone(refusal("v0.8.0", "0.8.0", _refs("v0.6.1", "v0.7.0", "v0.8.0")))

    def test_versions_compare_as_numbers_not_text(self) -> None:
        self.assertIsNone(refusal("v0.10.0", "0.10.0", _refs("v0.9.0", "v0.10.0")))
        reason = refusal("v0.9.1", "0.9.1", _refs("v0.9.0", "v0.9.1", "v0.10.0"))
        self.assertIsNotNone(reason)
        self.assertIn("v0.10.0", str(reason))

    def test_an_older_line_is_refused(self) -> None:
        """A patch for a superseded line would move :latest backwards."""
        reason = refusal("v0.7.1", "0.7.1", _refs("v0.7.0", "v0.7.1", "v0.8.0"))
        self.assertIn("older than the newest release v0.8.0", str(reason))

    def test_a_tag_that_is_not_the_project_version_is_refused_naming_both(self) -> None:
        reason = refusal("v0.8.1", "0.8.0", _refs("v0.8.0", "v0.8.1"))
        self.assertIsNotNone(reason)
        self.assertIn("v0.8.1", str(reason))
        self.assertIn("0.8.0", str(reason))

    def test_a_tag_that_is_not_a_release_is_refused(self) -> None:
        for tag in ("v0.8.0rc1", "v0.8", "0.8.0", "v0.8.0-1", "v0.8.0 "):
            with self.subTest(tag=tag):
                self.assertIsNotNone(refusal(tag, tag.strip().removeprefix("v"), _refs(tag)))

    def test_an_empty_tag_list_is_a_refusal(self) -> None:
        """A failed `git ls-remote` yields no input; the check fails closed."""
        self.assertIsNotNone(refusal("v0.8.0", "0.8.0", ""))

    def test_pre_releases_and_other_refs_never_outrank_a_release(self) -> None:
        refs = _refs("v0.8.0", "v0.9.0rc1", "v1.0", "nightly", "v0.9.0-hotfix")
        self.assertIsNone(refusal("v0.8.0", "0.8.0", refs))


class TestMain(unittest.TestCase):
    def _run(self, tag: str, refs: str, pyproject: str | None) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            if pyproject is not None:
                (Path(tmp) / "pyproject.toml").write_text(pyproject, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(REPO / "tools" / "release_tag.py"), tag],
                input=refs,
                capture_output=True,
                text=True,
                cwd=tmp,
                timeout=60,
            )
        return result.returncode, result.stdout

    def test_a_publishable_tag_exits_zero(self) -> None:
        code, _ = self._run("v0.8.0", _refs("v0.7.0", "v0.8.0"), '[project]\nversion = "0.8.0"\n')
        self.assertEqual(code, 0)

    def test_a_refusal_is_a_github_error_and_exit_one(self) -> None:
        code, out = self._run("v0.7.0", _refs("v0.7.0", "v0.8.0"), '[project]\nversion = "0.8.0"\n')
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("::error::"), out)

    def test_a_missing_project_version_is_a_refusal(self) -> None:
        code, out = self._run("v0.8.0", _refs("v0.8.0"), None)
        self.assertEqual(code, 1)
        self.assertIn("no project version", out)


class TestTheReleaseJobChecksTheTagFirst(unittest.TestCase):
    def test_the_tag_check_runs_before_the_gate_and_every_publish_step(self) -> None:
        text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        check = text.index(
            "git ls-remote --tags --refs origin | uv run python tools/release_tag.py"
        )
        self.assertLess(check, text.index("tools/gate.sh --no-cov"))
        self.assertLess(
            text.index("tools/gate.sh --no-cov"), text.index("softprops/action-gh-release")
        )
        # without pipefail a failed ls-remote would still reach the tool; the
        # tool fails closed on empty input, and the step says so explicitly
        self.assertIn("set -o pipefail", text[text.rindex("run:", 0, check) : check])


class TestCiRunsOnMaintenanceBranches(unittest.TestCase):
    def test_every_branch_filter_covers_main_and_release_branches(self) -> None:
        for name in ("ci.yml", "codeql-analysis.yml"):
            with self.subTest(workflow=name):
                filters = BRANCHES_RE.findall((WORKFLOWS / name).read_text(encoding="utf-8"))
                self.assertGreaterEqual(len(filters), 2, "push and pull_request both filter")
                for branches in filters:
                    entries = {entry.strip().strip("'\"") for entry in branches.split(",")}
                    self.assertEqual(entries, {"main", "release/**"})


if __name__ == "__main__":
    unittest.main()
