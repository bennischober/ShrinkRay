#!/usr/bin/env python3
"""Ground truth for a media folder, taken without asking ShrinkRay anything.

A snapshot records what is on disk (every file's size, identity and a content
fingerprint), what ffprobe says each video is, and what the database holds.
Two snapshots diffed answer the questions the product's own output cannot be
trusted to answer about itself: were a source's bytes kept, did the set of
files change, what was left behind after an interruption.

    truth.py snap DIR [--db FILE]        JSON on stdout
    truth.py diff BEFORE.json AFTER.json a readable list; exits 1 when a
                                         source's bytes have no home of their
                                         own (ALARM) or a media path is GONE
                  [--all]                also name every untouched file

Standard library only, so it also runs inside the container
(`docker exec -i <container> python - snap /media < truth.py`), where it sees
the files and the live database exactly as the product does.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

MEDIA_SUFFIXES = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}
SIDECAR_SUFFIX = ".shrinkray-original"
EDGE = 4 * 1024 * 1024  # bytes hashed at each end of a large file
FULL_HASH_BELOW = 256 * 1024 * 1024
ROW_CAP = 5000


def fingerprint(path: Path, size: int) -> tuple[str, str]:
    """A content fingerprint and how strong it is.

    Files under 256 MiB are hashed whole ("full"). Larger ones get the size
    plus both ends ("edges"): cheap on a 30 GB film, and enough to tell an
    untouched source from a re-encode or a truncation - but not proof that
    every byte in the middle is the same, so the diff says which kind it used.
    """
    digest = hashlib.sha256()
    digest.update(str(size).encode())
    with path.open("rb") as handle:
        if size < FULL_HASH_BELOW:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
            return digest.hexdigest(), "full"
        digest.update(handle.read(EDGE))
        handle.seek(-EDGE, os.SEEK_END)
        digest.update(handle.read(EDGE))
    return digest.hexdigest(), "edges"


def kind_of(name: str) -> str:
    if name.endswith(SIDECAR_SUFFIX):
        return "retained-original"
    if Path(name).suffix.lower() in MEDIA_SUFFIXES:
        return "media"
    return "other"


def probe(path: Path) -> dict[str, Any] | None:
    """What ffprobe reports, reduced to the facts a claim is checked against."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        raw = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                "-show_chapters",
                "-i",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"error": str(error)}
    if raw.returncode != 0:
        return {"error": raw.stderr.strip()[:300]}
    data = json.loads(raw.stdout or "{}")
    streams = data.get("streams", [])
    video = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
        ),
        {},
    )
    return {
        "container": data.get("format", {}).get("format_name"),
        "duration": float(data.get("format", {}).get("duration") or 0),
        "video": {
            "codec": video.get("codec_name"),
            "width": video.get("width"),
            "height": video.get("height"),
            "pix_fmt": video.get("pix_fmt"),
            "transfer": video.get("color_transfer"),
        },
        # every track as codec/detail/language/title/flags, in file order, so
        # that a source and its output compare stream by stream
        "audio": [
            track(s, f"{s.get('channels')}ch") for s in streams if s.get("codec_type") == "audio"
        ],
        "subtitles": [track(s, "sub") for s in streams if s.get("codec_type") == "subtitle"],
        "attachments": [
            s.get("tags", {}).get("filename") or s.get("codec_name") or "?"
            for s in streams
            if s.get("codec_type") == "attachment" or s.get("disposition", {}).get("attached_pic")
        ],
        "chapters": [
            chapter.get("tags", {}).get("title", "?") for chapter in data.get("chapters", [])
        ],
    }


def track(stream: dict[str, Any], detail: str) -> str:
    """One audio or subtitle stream as the facts a remux must keep."""
    tags = stream.get("tags", {})
    flags = [name for name in ("default", "forced") if stream.get("disposition", {}).get(name)]
    return "/".join(
        [
            stream.get("codec_name") or "?",
            detail,
            tags.get("language", "?"),
            tags.get("title", "-"),
            "+".join(flags) or "-",
        ]
    )


def dump_database(db: Path) -> dict[str, Any]:
    """Every table's row count and rows (capped), read-only."""
    result: dict[str, Any] = {"path": str(db), "tables": {}}
    try:
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        connection.row_factory = sqlite3.Row
        result["user_version"] = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        for table in tables:
            # S608 on the two statements below: a table name cannot be a bound
            # parameter. These come from the database's own catalogue, are
            # quoted as identifiers, and the connection is read-only.
            quoted = '"' + table.replace('"', '""') + '"'
            count = connection.execute("SELECT COUNT(*) FROM " + quoted).fetchone()[0]  # noqa: S608
            rows = [
                {
                    key: (f"<{len(value)} bytes>" if isinstance(value, bytes) else value)
                    for key, value in dict(row).items()
                }
                for row in connection.execute(
                    "SELECT * FROM " + quoted + " LIMIT ?",  # noqa: S608
                    (ROW_CAP,),
                )
            ]
            result["tables"][table] = {"count": count, "rows": rows}
        connection.close()
    except sqlite3.Error as error:
        result["error"] = str(error)
    return result


def snap(root: Path, db: Path | None) -> dict[str, Any]:
    files: dict[str, Any] = {}
    errors: list[str] = []
    if shutil.which("ffprobe") is None:
        # still a valid snapshot of bytes and identity, but streams cannot be
        # compared from it; diff says so per file
        print("truth.py: no ffprobe on PATH - this snapshot records no streams", file=sys.stderr)
        errors.append("no ffprobe on PATH: streams were not recorded")
    for current, _dirs, names in os.walk(root):
        for name in sorted(names):
            path = Path(current) / name
            relative = path.relative_to(root).as_posix()
            try:
                stat = path.stat()
                digest, strength = fingerprint(path, stat.st_size)
            except OSError as error:
                errors.append(f"{relative}: {error}")
                continue
            kind = kind_of(name)
            files[relative] = {
                "kind": kind,
                "size": stat.st_size,
                "mtime": int(stat.st_mtime),
                "inode": stat.st_ino,
                "links": stat.st_nlink,
                "owner": f"{stat.st_uid}:{stat.st_gid}",
                "mode": oct(stat.st_mode & 0o7777),
                "fingerprint": digest,
                "fingerprint_kind": strength,
                "probe": probe(path) if kind != "other" else None,
            }
    empty_dirs = sorted(
        Path(current).relative_to(root).as_posix()
        for current, dirs, names in os.walk(root)
        if not dirs and not names and Path(current) != root
    )
    return {
        "taken": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        # inode numbers and owners of a bind mount can differ between the host
        # and a container on some setups; diff warns when two views are mixed
        "view": "container" if Path("/.dockerenv").exists() else "host",
        "root": str(root),
        "files": files,
        "empty_dirs": empty_dirs,
        "errors": errors,
        "db": dump_database(db) if db else None,
    }


def gib(size: int) -> str:
    return f"{size / 1024**3:.3f} GiB" if size >= 1024**3 else f"{size / 1024**2:.2f} MiB"


# ISO 639-2 has two codes for some languages; a remux may swap one for the
# other, which is the same language and not worth a line.
SAME_LANGUAGE = {
    "ger": "deu",
    "fre": "fra",
    "dut": "nld",
    "chi": "zho",
    "cze": "ces",
    "gre": "ell",
    "per": "fas",
}


def stream_changes(source: dict[str, Any], output: dict[str, Any]) -> list[str]:
    """What a re-encode changed besides the video: every difference is a question.

    Audio, subtitles, attachments and chapters are copied, so their list must
    come out as it went in. Duration may differ by a frame or two.
    """
    changes: list[str] = []

    def normal(entry: str) -> str:
        parts = entry.split("/")
        if len(parts) > 2:
            parts[2] = SAME_LANGUAGE.get(parts[2], parts[2])
        return "/".join(parts)

    for kind in ("audio", "subtitles", "attachments", "chapters"):
        before, after = source.get(kind, []), output.get(kind, [])
        if isinstance(before, int) or isinstance(after, int):  # snapshots from an older truth.py
            before, after = [before], [after]
        if [normal(str(x)) for x in before] != [normal(str(x)) for x in after]:
            changes.append(f"CHANGED {kind}: {before} -> {after}")
    gap = abs(float(source.get("duration") or 0) - float(output.get("duration") or 0))
    if gap > 0.1:
        changes.append(f"CHANGED duration by {gap:.2f} s")
    # pix_fmt is None for a file without a video stream - a broken output is
    # exactly what this has to report, not crash on
    if ((source.get("video") or {}).get("pix_fmt") or "").endswith("10le") and not (
        ((output.get("video") or {}).get("pix_fmt") or "").endswith("10le")
    ):
        changes.append("CHANGED bit depth: a 10-bit source came out 8-bit")
    return changes


def own_home(
    path: str,
    entry: dict[str, Any],
    candidates: list[str],
    old: dict[str, Any],
    new: dict[str, Any],
    claimed: set[str],
) -> str | None:
    """Where a changed source's bytes went, or None when they went nowhere of its own.

    Only two places count: its own retained original (path + the sidecar
    suffix), or a path that did not exist before (a rename). A file that held
    the same bytes before the run - a copy, or another hard link to the same
    inode - is not this source surviving: the staged library has many such
    twins, and counting them would hide a lost source. Another source's
    sidecar, or a new path already credited to another source, does not count
    either.
    """
    if path + SIDECAR_SUFFIX in candidates and path + SIDECAR_SUFFIX not in claimed:
        return path + SIDECAR_SUFFIX
    fresh = [
        candidate
        for candidate in candidates
        if candidate not in old
        and candidate not in claimed
        and not candidate.endswith(SIDECAR_SUFFIX)
    ]
    same_inode = [candidate for candidate in fresh if new[candidate]["inode"] == entry["inode"]]
    return (same_inode or fresh or [None])[0]


def diff(before: dict[str, Any], after: dict[str, Any], show_all: bool = False) -> int:
    old, new = before["files"], after["files"]
    # Several files can hold the same bytes (a copy under another name), so a
    # fingerprint maps to every path that carries it.
    by_print: dict[str, list[str]] = {}
    for path, entry in new.items():
        by_print.setdefault(entry["fingerprint"], []).append(path)
    alarms = 0
    claimed: set[str] = set()
    edges_only = 0

    print(
        f"before {before['taken']}  ->  after {after['taken']}   ({len(old)} -> {len(new)} files)\n"
    )
    views = (before.get("view", "unknown"), after.get("view", "unknown"))
    if views[0] != views[1]:
        print(
            f"NOTE: before was taken in the {views[0]} view, after in the {views[1]} view. On some setups a"
            " bind mount reports other inode numbers or owners inside a container: before trusting a"
            " 'DIFFERENT inode' or owner/mode line, stat one untouched file from both sides.\n"
        )

    print("Sources (hard invariant 1: a source's bytes are never lost)")
    untouched = 0
    for path, entry in sorted(old.items()):
        if entry["kind"] == "other":
            continue
        strength = entry["fingerprint_kind"]
        current = new.get(path)
        if current and current["fingerprint"] == entry["fingerprint"]:
            if strength == "edges" and current["mtime"] != entry["mtime"]:
                # Only the size and both ends were hashed: a file rewritten in
                # place with the same ends would look untouched. A changed
                # mtime is the sign; the middle has to be compared by hand.
                alarms += 1
                print(
                    f"  REWRITTEN?     {path}: same size and ends ({gib(entry['size'])}, edges hash) but"
                    " its mtime changed - compare the whole file before calling it untouched"
                )
                continue
            untouched += 1
            edges_only += strength == "edges"
            if show_all:
                print(f"  untouched      {path} ({strength} hash)")
        elif (
            path.endswith(SIDECAR_SUFFIX)
            and (restored := path.removesuffix(SIDECAR_SUFFIX)) in new
            and new[restored]["fingerprint"] == entry["fingerprint"]
        ):
            # `retained` recover: the original went back to its own path, which
            # held the encode before - own_home() does not accept a path that
            # existed before, so this case is named here
            claimed.add(restored)
            same_file = (
                "same inode, renamed"
                if new[restored]["inode"] == entry["inode"]
                else "DIFFERENT inode: copied, not renamed"
            )
            print(
                f"  recovered      {path}\n                 bytes back at {restored} ({same_file}, {strength} hash)"
            )
        elif (
            current
            and path + SIDECAR_SUFFIX in old
            and path + SIDECAR_SUFFIX not in new
            and current["fingerprint"] == old[path + SIDECAR_SUFFIX]["fingerprint"]
            and ((entry.get("probe") or {}).get("video") or {}).get("codec") == "av1"
        ):
            # the encode that stood here gave way to its retained original. Only
            # when the bytes that went were shown to be ShrinkRay's output (AV1,
            # invariant 6) and the sidecar is gone: a restore over a live source
            # destroys that source, and must stay an ALARM
            print(
                f"  recovered      {path}: its retained original is back at this path; the encode"
                f" that stood here ({gib(entry['size'])}) is gone, as a recover intends"
            )
        elif home := own_home(
            path, entry, by_print.get(entry["fingerprint"], []), old, new, claimed
        ):
            claimed.add(home)
            same_file = (
                "same inode, renamed"
                if new[home]["inode"] == entry["inode"]
                else "DIFFERENT inode: copied, not renamed"
            )
            replaced = ""
            if current:
                video = (current.get("probe") or {}).get("video", {})
                replaced = f"; path now holds {gib(current['size'])} {video.get('codec')} {video.get('width')}x{video.get('height')}"
            print(
                f"  kept aside     {path}\n                 bytes now at {home} ({same_file}, {strength} hash){replaced}"
            )
            if current:
                # The source's streams are read from its retained original in
                # the same snapshot as the output - the same ffprobe described
                # both. A "before" taken on a host without ffprobe has none.
                source_probe = new[home].get("probe") or entry.get("probe")
                if source_probe and current.get("probe"):
                    for line in stream_changes(source_probe, current["probe"]):
                        print(f"                 {line}")
                else:
                    print(
                        "                 STREAMS NOT COMPARED: no ffprobe data for the source or the"
                        " output (snapshot taken where ffprobe is missing) - compare them by hand"
                    )
        else:
            alarms += 1
            elsewhere = by_print.get(entry["fingerprint"], [])
            if path + SIDECAR_SUFFIX in old:
                print(
                    f"  ALARM          {path}: a retained original stood beside it, and the bytes"
                    " here were not shown to be its AV1 encode - a restore over a live source"
                    " destroys it; compare by hand before calling this a recover"
                )
            print(
                f"  ALARM          {path}: its bytes ({gib(entry['size'])}) have no home of their own"
                + (
                    f" - identical bytes exist only at {len(elsewhere)} path(s) that held them"
                    " before or belong to another source, which is not this source surviving"
                    if elsewhere
                    else ""
                )
            )
    print(
        f"  {untouched} file(s) untouched, same bytes at the same path"
        + (f" ({edges_only} of them by size, ends and mtime only)" if edges_only else "")
        + ("" if show_all else " (--all names them)")
    )

    print("\nSet of files (hard invariant 2: bytes change, the set of files does not)")
    old_media = {p for p, e in old.items() if e["kind"] == "media"}
    new_media = {p for p, e in new.items() if e["kind"] == "media"}
    for path in sorted(old_media - new_media):
        alarms += 1
        print(f"  GONE           {path}")
    for path in sorted(new_media - old_media):
        print(f"  NEW MEDIA FILE {path} ({gib(new[path]['size'])})")
    if old_media == new_media:
        print("  the same media paths before and after")

    print("\nEverything else that appeared, vanished or changed")
    quiet = True
    for path in sorted(set(new) - set(old)):
        if new[path]["kind"] != "media":
            quiet = False
            print(f"  + {new[path]['kind']:<17} {path} ({gib(new[path]['size'])})")
    for path in sorted(set(old) - set(new)):
        if old[path]["kind"] != "media":
            quiet = False
            print(f"  - {old[path]['kind']:<17} {path}")
    for path in sorted(set(old) & set(new)):
        if old[path]["kind"] == "other" and old[path]["fingerprint"] != new[path]["fingerprint"]:
            quiet = False
            print(
                f"  ~ changed           {path} ({gib(old[path]['size'])} -> {gib(new[path]['size'])})"
            )
        if old[path]["owner"] != new[path]["owner"] or old[path]["mode"] != new[path]["mode"]:
            quiet = False
            print(
                f"  ~ owner/mode        {path} {old[path]['owner']} {old[path]['mode']} -> {new[path]['owner']} {new[path]['mode']}"
            )
    for directory in sorted(set(after.get("empty_dirs", [])) - set(before.get("empty_dirs", []))):
        quiet = False
        print(f"  + empty folder      {directory}")
    if quiet:
        print("  nothing")

    if before.get("db") and after.get("db"):
        print("\nDatabase rows per table")
        tables = sorted(set(before["db"]["tables"]) | set(after["db"]["tables"]))
        for table in tables:
            was = before["db"]["tables"].get(table, {}).get("count", "-")
            now = after["db"]["tables"].get(table, {}).get("count", "-")
            if was != now:
                print(f"  {table}: {was} -> {now}")
    for label, snapshot in (("before", before), ("after", after)):
        for error in snapshot.get("errors", []):
            print(f"\n  unreadable in the {label} snapshot: {error}")
        db_error = (snapshot.get("db") or {}).get("error")
        if db_error:
            # an unreadable database is what a kill mid-write can leave behind;
            # an empty table comparison must never read as "no change"
            alarms += 1
            print(f"\n  DATABASE UNREADABLE in the {label} snapshot: {db_error}")
    return 1 if alarms else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    snap_parser = commands.add_parser("snap")
    snap_parser.add_argument("directory", type=Path)
    snap_parser.add_argument("--db", type=Path)
    diff_parser = commands.add_parser("diff")
    diff_parser.add_argument("before", type=Path)
    diff_parser.add_argument("after", type=Path)
    diff_parser.add_argument("--all", action="store_true")
    args = parser.parse_args()
    if args.command == "snap":
        json.dump(snap(args.directory.resolve(), args.db), sys.stdout, indent=1)
        return 0
    return diff(json.loads(args.before.read_text()), json.loads(args.after.read_text()), args.all)


if __name__ == "__main__":
    sys.exit(main())
