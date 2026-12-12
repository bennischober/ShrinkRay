#!/usr/bin/env python3
"""Checks text that is about to be posted publicly for things that must stay local.

An issue, a comment and a report on a tracking issue are public and permanent.
The sweep handles real media, tokens of live instances and paths on someone's
machine, and none of that belongs in them: media is described by its
properties ("a 29 GiB 1080p h264 film with letterbox bars"), never by title or
file name.

    leakcheck.py --media DIR [--media DIR]... [--secret-file FILE]... DRAFT...
                                                       (DRAFT "-" is stdin)

--media is required (the repository's test_media, plus any other folder real
media came from): without it there would be nothing to check names against.

It reports, per draft:
  - a media file or folder name (or two consecutive words of one) from DIR.
    Only folders named _sweep (the sweep's own workspaces) or synthetic
    (generated fixtures) are skipped; any other folder, an underscore one
    included, may hold the operator's real media.
  - the content of a secret file (an instance's token)
  - an e-mail address, a home-directory path, the repository's local path
  - the local user name, group name and host name, and git's user.name

Exits 1 on any hit. A hit is a reason to rewrite the sentence, not to tune this
script. It cannot recognise a title it has never seen, so read the draft too.
"""

from __future__ import annotations

import argparse
import getpass
import itertools
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

MEDIA_SUFFIXES = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}
# Words every release name shares; matching on them would flag every draft.
TECHNICAL = re.compile(
    r"^(\d+p?|\d{4}|[hx]\.?26[45]|hevc|avc|av1|vp9|web-?dl|webrip|bluray|blu-ray|remux|uhd|hdr\d*|sdr|dv|"
    r"truehd|atmos|dts(-?hd)?|ma|aac|ac3|e-?ac3|flac|opus|\d\.\d|en|de|fr|es|it|ja|multi|proper|repack|"
    r"the|a|an|of|and|in|to|for|on|at|is|film|movie|media|original|shrinkray|sample|test|synthetic)$",
    re.IGNORECASE,
)
# Folder words that organise a library rather than name a title. A phrase made
# only of these (and technical words) identifies nothing.
COMMON = {
    "real",
    "serve",
    "data",
    "files",
    "films",
    "movies",
    "library",
    "output",
    "scratch",
    "tmp",
    "temp",
    "new",
    "old",
    "encodes",
    "skips",
    "gates",
    "broken",
    "names",
    "hostile",
    "many",
    "shelf",
    "title",
    "season",
    "episode",
    "series",
    "extras",
    "featurettes",
    "specials",
    "collection",
    "disc",
    "part",
}


# Ordinary prose words that never name a film on their own. They are dropped
# only as single-word phrases: in a pair or a whole name they still count.
ORDINARY = {
    "that",
    "this",
    "with",
    "from",
    "what",
    "when",
    "where",
    "which",
    "while",
    "your",
    "have",
    "will",
    "into",
    "than",
    "then",
    "them",
    "they",
    "there",
    "their",
    "these",
    "those",
    "about",
    "after",
    "before",
    "over",
    "under",
    "only",
    "also",
    "just",
    "more",
    "most",
    "some",
    "such",
    "each",
    "every",
    "other",
    "would",
    "could",
    "should",
    "been",
    "were",
    "being",
    "does",
    "done",
    "disk",
    "drive",
    "file",
    "files",
    "folder",
    "video",
    "audio",
    "track",
    "tracks",
    "frame",
    "frames",
    "size",
    "time",
    "last",
    "first",
    "next",
    "same",
    "both",
    "here",
    "very",
    "much",
    "many",
    "like",
    "make",
    "made",
    "upon",
}


def distinctive_words(name: str) -> list[str]:
    return [
        word
        for word in words(name)
        if len(word) >= 2 and not TECHNICAL.match(word) and word.lower() not in COMMON
    ]


def words(name: str) -> list[str]:
    # any script's letters and digits: a title in Cyrillic or CJK is a title too
    return [word for word in re.split(r"[\W_]+", name) if word]


GENERATED = {"_sweep", "synthetic"}


def media_phrases(directories: list[Path]) -> dict[str, str]:
    """Phrases that identify a media file, mapped to a redacted description of their source."""
    phrases: dict[str, str] = {}
    for directory in directories:
        for path in directory.rglob("*"):
            # only the sweep's own folder and the generated fixtures are not
            # the operator's; any other folder, an underscore one included,
            # may hold real media
            parts = path.relative_to(directory).parts
            if any(part in GENERATED for part in parts):
                continue
            name = path.name.removesuffix(".shrinkray-original")
            if path.is_file() and Path(name).suffix.lower() not in MEDIA_SUFFIXES:
                continue
            stem = Path(name).stem if path.is_file() else name
            source = f"a {'file' if path.is_file() else 'folder'} name under {directory.name}/"
            distinctive = distinctive_words(stem)
            if not distinctive:
                continue
            if len(stem) >= 6:
                phrases[" ".join(words(stem)).lower()] = source
            for first, second in itertools.pairwise(distinctive):
                phrases[f"{first} {second}".lower()] = source
            # A single word is enough to name a film ("<Title> (1995)"). Four
            # letters is the floor because shorter words collide with ordinary
            # prose; outside the ASCII range two letters already carry a name.
            # A false hit costs one look at the draft; a miss publishes a title.
            for word in distinctive:
                if word.lower() in ORDINARY:
                    continue
                if len(word) >= 4 or (len(word) >= 2 and not word.isascii()):
                    phrases[word.lower()] = source
    return phrases


def local_group() -> str:
    try:
        import grp

        return grp.getgrgid(os.getgid()).gr_name
    except (ImportError, KeyError):  # no grp on Windows; an unnamed gid
        return ""


def git_config(key: str) -> str:
    return subprocess.run(
        ["git", "config", "--get", key], capture_output=True, text=True, check=False
    ).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--media", type=Path, action="append", default=[])
    parser.add_argument("--secret-file", type=Path, action="append", default=[])
    parser.add_argument("drafts", type=Path, nargs="+")
    args = parser.parse_args()

    # a missing, mistyped or relative --media would otherwise check against
    # nothing and still say "clean"
    if not args.media:
        sys.exit(
            "leakcheck.py: give --media <absolute path of test_media> (and any other folder real media came from)"
        )
    missing = [str(directory) for directory in args.media if not directory.is_dir()]
    if missing:
        sys.exit(
            f"leakcheck.py: --media folder not found: {', '.join(missing)} (give an absolute path)"
        )
    phrases = media_phrases(args.media)
    secrets = []
    # like --media: a mistyped path would check for nothing and still say "clean"
    missing_secrets = [str(path) for path in args.secret_file if not path.is_file()]
    if missing_secrets:
        sys.exit(f"leakcheck.py: --secret-file not found: {', '.join(missing_secrets)}")
    for path in args.secret_file:
        text = path.read_text().strip()
        if len(text) >= 8:
            secrets.append(text)
    repo = subprocess.run(
        ["git", "-C", str(Path(__file__).parent), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    patterns = {
        "an e-mail address": re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),
        "a home-directory path": re.compile(r"(/home/|/Users/|[A-Za-z]:\\Users\\)[^\s/\\]+"),
        "a drive-letter path": re.compile(r"\b[A-Za-z]:\\[^\s`]+"),
    }
    # who and where this runs: an `ls -l` or `stat` line from an ownership
    # check prints the login and group, a prompt or log the host name
    for label, value in (
        ("the local user name", getpass.getuser()),
        ("the local group name", local_group()),
        ("the host name", socket.gethostname().split(".")[0]),
        ("the git user name", git_config("user.name")),
    ):
        if value and len(value) >= 3:
            patterns[label] = re.compile(rf"(?<![\w-]){re.escape(value)}(?![\w-])", re.IGNORECASE)
    # noreply addresses are attribution, not personal data
    allowed_mail = re.compile(r"noreply@|@users\.noreply\.github\.com|@example\.(com|org)")

    hits = 0
    for draft in args.drafts:
        # "-" reads standard input: text that was never a file (a report
        # returned as a message) is checked the same way
        text = sys.stdin.read() if str(draft) == "-" else draft.read_text(encoding="utf-8")
        found: list[str] = []
        for number, line in enumerate(text.splitlines(), start=1):
            # whole words only: "that s" from a name with an apostrophe must not
            # match inside "says that something"
            flat = f" {' '.join(words(line)).lower()} "
            for phrase, source in phrases.items():
                if f" {phrase} " in flat:
                    found.append(f'line {number}: "{phrase}" is {source}')
        for secret in secrets:
            if secret in text:
                found.append("a secret file's content (a token)")
        if repo and (repo in text or str(Path(repo).parent) in text):
            found.append("the repository's local path")
        for label, pattern in patterns.items():
            for match in pattern.finditer(text):
                if label == "an e-mail address" and allowed_mail.search(match.group()):
                    continue
                found.append(f"{label}: {match.group()[:40]}")
        for line in sorted(set(found)):
            hits += 1
            print(f"{draft.name}: {line}")
    if hits:
        print(f"\n{hits} hit(s). Rewrite the sentences; describe media by its properties.")
        return 1
    print(
        f"clean: {len(args.drafts)} draft(s), checked against {len(phrases)} media phrases and {len(secrets)} secret(s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
