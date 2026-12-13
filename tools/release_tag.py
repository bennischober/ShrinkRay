"""Refuses a release tag the release job must not publish.

The release job publishes whatever tag it is handed: the wheel's version comes
from pyproject.toml, the GitHub release and the image tag from the git tag,
and the image's `:latest` and the GitHub "Latest" release move on every run.
A tag that names another version than pyproject.toml would publish artifacts
that misreport what they are; a tag below the newest release (an older line -
SECURITY.md maintains only the latest) would move `:latest` backwards for
every operator who follows it (issue #842). The release job runs this check
before the gate, the build and every publish step, so a refused tag publishes
nothing.

Usage:
    git ls-remote --tags --refs origin | python tools/release_tag.py <tag>
        [--pyproject pyproject.toml]

Reads the remote's tag refs from stdin ("<sha>\\trefs/tags/<name>" lines).
Exits 0 when the tag may publish; prints a GitHub "::error::" line and exits 1
otherwise. An empty tag list is a refusal, not a pass: without it the
newest-release check cannot be made.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# a release is tagged exactly vMAJOR.MINOR.PATCH; v0.8 or v0.8.0rc1 is not a
# release this job publishes, and never outranks one
_RELEASE_TAG_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
# the reading tests/test_docs_alignment.py uses: tomllib is 3.11+, and the
# minimum supported Python is 3.10
_PROJECT_VERSION_RE = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)


def _release(name: str) -> tuple[int, int, int] | None:
    match = _RELEASE_TAG_RE.fullmatch(name)
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def refusal(tag: str, version: str, remote_refs: str) -> str | None:
    """Returns why the tag must not publish, or None when it may.

    Args:
        tag (str): The pushed tag, e.g. "v0.8.0".
        version (str): The project version from pyproject.toml, e.g. "0.8.0".
        remote_refs (str): `git ls-remote --tags --refs` output of the remote.

    Returns:
        str | None: The refusal reason, or None when the tag is a release
            tag, names the project version and is the newest release.
    """
    pushed = _release(tag)
    if pushed is None:
        return f"'{tag}' is not a release tag: a release is tagged vMAJOR.MINOR.PATCH"
    if tag != f"v{version}":
        return (
            f"the tag '{tag}' does not name the project version {version} (pyproject.toml):"
            " the release PR bumps the version, and the tag goes on its merge commit"
        )
    names = [
        line.split("\t", 1)[1].removeprefix("refs/tags/")
        for line in remote_refs.splitlines()
        if "\t" in line
    ]
    if tag not in names:
        return f"'{tag}' is not in the remote's tag list, so it cannot be checked against the newest release"
    newest = max(release for release in map(_release, names) if release is not None)
    if newest > pushed:
        return (
            f"'{tag}' is older than the newest release v{'.'.join(map(str, newest))}:"
            " only the latest release line is published (SECURITY.md), and this tag would"
            " move :latest backwards"
        )
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("tag", help="the pushed tag, e.g. v0.8.0")
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=Path("pyproject.toml"),
        help="the project file (default: pyproject.toml in the working directory)",
    )
    args = parser.parse_args()

    text = args.pyproject.read_text(encoding="utf-8") if args.pyproject.is_file() else ""
    version = _PROJECT_VERSION_RE.search(text)
    if version is None:
        print(f"::error::no project version found in {args.pyproject}")
        return 1
    reason = refusal(args.tag, version[1], sys.stdin.read())
    if reason is not None:
        print(f"::error::{reason}")
        return 1
    print(f"{args.tag} names the project version and is the newest release")
    return 0


if __name__ == "__main__":
    sys.exit(main())
