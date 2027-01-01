"""Movie discovery and metadata scanning (the scan engine).

This module contains the scanning core used by the CLI (and the resident
app): finding movie files, extracting their metadata in parallel and
caching the results in the database. It has no presentation logic —
printing tables and writing output files belongs to the CLI layer.
"""

from __future__ import annotations

import fnmatch
import glob
import os
import sqlite3
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)

from shrinkray import db
from shrinkray.db import MovieRecord
from shrinkray.engine.crop import get_crop_summary, has_black_bars
from shrinkray.logger import log, log_error, log_warning
from shrinkray.replace import (
    STAGING_SUFFIX,
    is_staging_path,
    swap_behind_link,
    unchecked_link_reason,
)
from shrinkray.tools import process as resources
from shrinkray.tools.ffprobe import get_data

if TYPE_CHECKING:
    from shrinkray.config import Conf
    from shrinkray.engine.crop import CropSummary

UNCATEGORIZED = "Uncategorized"


def log_prune_result(result: db.PruneResult) -> None:
    """Logs the outcome of a disk/database reconciliation.

    A mass-flagging (implausibly large share of the scope flagged in one
    pass) gets a loud warning because it usually means an accident (renamed
    folder, detached drive) rather than deliberate deletions.

    Args:
        result (db.PruneResult): The reconcile outcome to report.
    """
    if result.pruned:
        log(
            f"Removed {result.pruned} movie(s) missing for {db.MISSING_GRACE} consecutive "
            f"scans and {db.MISSING_GRACE_DAYS} days (encode history deleted)."
        )
    if result.flagged:
        log(
            f"Flagged {result.flagged} movie(s) as missing "
            f"({result.missing_now} flagged in total) — their history is kept "
            f"until they have been missing for {db.MISSING_GRACE} consecutive scans "
            f"and {db.MISSING_GRACE_DAYS} days."
        )
    if result.recovered:
        log(f"Recovered {result.recovered} previously missing movie(s).")
    if result.mass:
        log_warning(
            f"Many movies ({result.flagged}) were flagged missing in one pass — "
            "if a whole folder was renamed or a drive was detached, re-scan the "
            "new path to recover the history."
        )


def get_name(filename: Path) -> str:
    """Determines the movie name from the file name.

    Multiple movies in one folder get their names from the file,
    otherwise the parent folder name is used (e.g. 'Movie (2020)' folders).

    Args:
        filename (Path): Path to the movie file.

    Returns:
        str: The movie name without extension.
    """
    if "title" in filename.name or "_t0" in filename.name:
        return filename.parent.name
    return filename.stem


def get_category(filename: Path, root: Path) -> str:
    """Determines the movie category from the folder structure.

    The category is the folder above the movie folder (relative to the root),
    e.g. 'Movies/Matrix/movie.mkv' => 'Movies'. If the file is not nested
    deep enough, 'Uncategorized' is used.

    Args:
        filename (Path): Path to the movie file.
        root (Path): The scan root directory.

    Returns:
        str: The category name.
    """
    try:
        relative = filename.parent.relative_to(root)
    except ValueError:
        # file is not inside the root (should not happen) => no category
        return UNCATEGORIZED

    parts = relative.parts
    if len(parts) == 0:
        # movie file directly in the root
        return UNCATEGORIZED
    if len(parts) == 1:
        # movie file in a folder directly under the root => use that folder
        return parts[0]
    return parts[0]


def _report_unreadable_folders(
    folders: list[Path], unreadable: list[Path] | None, *, report: bool = True
) -> None:
    """Sorts, deduplicates and logs the folders a listing could not read.

    The one place that settles a listing's unreadable folders (issue #935):
    callers that print the folder themselves (`plan`) pass `report=False` and
    get the unique folders collected in `unreadable` without a log line.

    Args:
        folders (list[Path]): The folders the walk or glob could not list or enter.
        unreadable (list[Path] | None): Extended with the unique folders when given.
        report (bool): Log each folder with `log_error`, default True.
    """
    unique = sorted(set(folders))
    if unreadable is not None:
        unreadable.extend(unique)
    if report:
        for folder in unique:
            log_error(unreadable_folder_message(folder))


def _unlisted_folders_note(folders: list[Path]) -> str:
    """The no-match error's hint when folders could not be listed or entered.

    Args:
        folders (list[Path]): The folders the pattern's probe could not list
            or enter.

    Returns:
        str: ``; N folder(s) could not be listed or entered, so films in them
            were not searched``, or an empty string when there are none.
    """
    unlisted = len(set(folders))
    if not unlisted:
        return ""
    return (
        f"; {unlisted} folder(s) could not be listed or entered, so films in them were not searched"
    )


def resolve_input_paths(
    argument: str,
    extensions: list[str],
    exclude: Path | None = None,
    *,
    unreadable: list[Path] | None = None,
    warned: list[Path] | None = None,
    report: bool = True,
) -> tuple[Path, list[Path], bool]:
    """Resolves a CLI path argument to a category root and its movie files.

    The Mode A contract is "a file, a folder, or a glob". All three shapes are
    accepted here so no command has to care which one it was handed:

    - a **file** is one movie, and its parent folder is the category root;
    - a **directory** is walked recursively, and is its own category root;
    - a **glob** (any of `*`, `?`, `[`) is expanded recursively, and its
      category root is the pattern's leading literal directory.

    The glob shape exists because the shell does not expand a quoted pattern: on
    Windows a quoted `movies/*.mkv` reaches Python verbatim, so the CLI must do
    the matching itself. A pattern that matches nothing is an error, not an empty
    run - silently doing nothing is the failure mode this refuses.

    A folder the directory walk or glob could not list is logged (unless
    `report` is false) and, when `unreadable` is given, collected there
    (issues #935, #1039). A glob probes only the folders its pattern lists or
    enters: a folder that can be entered but not listed is not unreadable when
    the pattern only traverses it to a known literal name, while a `**` subtree
    is always listed (the probe's recursive walk does not follow directory
    symbolic links, unlike `glob`; issue #1061). `plan` passes `report=False` and
    prints the folders itself.

    Args:
        argument (str): The path, directory or glob pattern from the CLI.
        extensions (list[str]): Movie extensions, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude (e.g. the output dir).
        unreadable (list[Path] | None): Extended with the folders the walk or
            glob could not list or enter.
        warned (list[Path] | None): Extended with the folders that warned with
            a read error that is not a permission refusal.
        report (bool): Log each unreadable folder, default True.

    Returns:
        tuple[Path, list[Path], bool]: The category root, the resolved movie
            files (sorted and deduplicated), and whether the files were
            produced by WALKING a directory (True) instead of being
            enumerated by an explicit file/glob argument (False) - the
            database reconciliation keys on this (issue #453): a walked
            root's scan is the operator's full-library statement and
            reconciles the whole root scope; an enumerated list inspects
            exactly its files and reconciles only those rows.

    Raises:
        FileNotFoundError: If the path does not exist, cannot be read,
            or the glob matches no movie file.
    """
    if not any(char in argument for char in "*?"):
        path = Path(argument)
        mode, error = _stat_mode(path)
        if mode is not None and stat.S_ISREG(mode):
            # a single movie is one item: no walk, and no extension check -
            # the operator named the file explicitly; realpath: resolve()
            # raises on a link loop on older Python versions
            return Path(os.path.realpath(path.parent)), [Path(os.path.realpath(path))], False
        if mode is None or not stat.S_ISDIR(mode):
            # a literal path that does not exist or cannot be read, OR a
            # bracketed glob that happens to contain no * or ? (e.g.
            # 'movies/[2024] film.mkv'): only treat it as a pattern when it
            # has one to expand, else the error is the honest one (issue
            # #200: '[' is legal in a name)
            if not is_glob_argument(argument):
                if error is not None:
                    raise FileNotFoundError(
                        f"'{db.escaped_text(argument)}'{_link_target_note(path)} could not be read: "
                        f"{db.escaped_text(str(error))}"
                    )
                raise FileNotFoundError(f"'{argument}' does not exist")
            folders = _unreadable_in_pattern(
                argument, extensions, exclude, warned=warned, report=report
            )
            _report_unreadable_folders(folders, unreadable, report=report)
            skipped: list[OSError] = []
            bracketed = [
                Path(os.path.realpath(file))
                for file in _pattern_files(argument, extensions, exclude, skipped=skipped)
            ]
            if bracketed:
                return (
                    Path(os.path.realpath(literal_folder(argument))),
                    sorted(dict.fromkeys(bracketed)),
                    False,
                )
            reason = error if error is not None else (skipped[0] if skipped else None)
            note = _unlisted_folders_note(folders)
            if reason is not None:
                raise FileNotFoundError(
                    f"'{db.escaped_text(argument)}' could not be read: "
                    f"{db.escaped_text(str(reason))}{note}"
                )
            if note:
                raise FileNotFoundError(f"'{db.escaped_text(argument)}' could not be checked{note}")
            raise FileNotFoundError(f"'{argument}' does not exist")
        return (
            Path(os.path.realpath(path)),
            find_movies(
                path,
                extensions,
                exclude=exclude,
                unreadable=unreadable,
                warned=warned,
                report=report,
            ),
            True,
        )

    # a glob: expand it here, because a quoted pattern arrives unexpanded;
    # probe the folders its pattern traverses for the ones glob cannot list
    folders = _unreadable_in_pattern(argument, extensions, exclude, warned=warned, report=report)
    _report_unreadable_folders(folders, unreadable, report=report)
    matches = [
        Path(os.path.realpath(file)) for file in _pattern_files(argument, extensions, exclude)
    ]
    if not matches:
        suffixes = {"." + extension.lower().lstrip(".") for extension in extensions}
        message = f"'{argument}' matched no movie file (extensions: {', '.join(sorted(suffixes))})"
        raise FileNotFoundError(message + _unlisted_folders_note(folders))
    # the category root is the pattern's leading literal directory, so a glob
    # over one folder still groups its movies the way a directory scan would
    return Path(os.path.realpath(literal_folder(argument))), sorted(dict.fromkeys(matches)), False


def is_glob_argument(argument: str) -> bool:
    """Tells whether a CLI path argument is a glob pattern, not a file or folder.

    The shape rule `resolve_input_paths` applies (issue #839): an argument
    holding `*` or `?` is a pattern; one holding `[` is one only when it does
    not name an existing file or directory - a literal `[2024] film.mkv` is a
    file name (issue #200). os.path.isfile/isdir, not Path.is_file/is_dir: the
    latter raises for a path below a folder that may not be entered up to
    Python 3.13 (#898).

    Args:
        argument (str): The path or pattern from the CLI.

    Returns:
        bool: True for a glob pattern; False for a named file, an existing
            folder, or a literal path that does not exist.
    """
    if any(char in argument for char in "*?"):
        return True
    if "[" not in argument:
        return False
    return not os.path.isfile(argument) and not os.path.isdir(argument)


def _is_magic(segment: str) -> bool:
    """Whether one path segment holds a glob wildcard.

    Args:
        segment (str): One component of a path or pattern.

    Returns:
        bool: True when the segment contains `*`, `?` or `[`.
    """
    return any(char in segment for char in "*?[")


def _pattern_literal(pattern: str) -> tuple[Path, list[str]]:
    """The pattern's leading literal folder and its remaining segments.

    The leading folder is read from the pattern's path segments, not from a
    wildcard test on the joined path, so a wildcard character in one segment
    cannot climb past it. The last remaining segment is the basename.

    Args:
        pattern (str): The glob pattern from the CLI.

    Returns:
        tuple[Path, list[str]]: The folder before the first wildcard segment
            (`.` or the filesystem root when the pattern starts with one) and
            the segments from the first wildcard on; empty when the pattern
            has no wildcard, in which case the folder is the pattern's parent.
    """
    path = Path(pattern)
    anchor = Path(path.anchor) if path.anchor else Path(".")
    parts = list(path.parts)
    if path.anchor:
        parts = parts[len(anchor.parts) :]
    for index, segment in enumerate(parts):
        if _is_magic(segment):
            return anchor.joinpath(*parts[:index]), parts[index:]
    return anchor.joinpath(*parts[:-1]), []


def literal_folder(pattern: str) -> Path:
    """The leading folder of a glob pattern that holds no wildcard, as written.

    Args:
        pattern (str): The glob pattern from the CLI.

    Returns:
        Path: The pattern's leading folder with no wildcard character in it;
            a bare pattern such as ``*.mkv`` returns ``.``.
    """
    folder, _ = _pattern_literal(pattern)
    return folder


def _unreadable_in_pattern(
    pattern: str,
    extensions: list[str],
    exclude: Path | None,
    *,
    warned: list[Path] | None = None,
    report: bool = True,
) -> list[Path]:
    """The folders a glob pattern's own directories could not list or enter.

    `glob.glob` swallows the `PermissionError` of a folder it cannot list, so a
    pattern through such a folder matched nothing and said nothing (issue
    #935). Only the folders the pattern reaches from its leading literal folder
    down are probed (issue #1039): a folder is listed (and entered) when the
    next part of the pattern is a wildcard (including `**`), or when it lies in
    a `**` subtree; when the next part is a known literal name the folder is
    only checked for entry, so an enterable-not-listable (`0311`) folder whose
    next part is `*.mkv` is reported for `*/sub/*.mkv`, while `*/film.mkv` and
    `*/sub/film.mkv` only enter it.
    A `**` subtree is always listed to find films at any depth, so such a
    folder under `**` is reported even when the glob resolves a film through
    it. The recursive subtree is walked by `discover_movie_files` (`os.walk`),
    which does not follow directory symbolic links, while `glob`'s `**` does;
    a folder inside a symlinked subtree is therefore not probed (issue #1061).
    A folder that fails with a non-permission read error is logged as a
    warning and collected in `warned` when given.

    Args:
        pattern (str): The glob pattern from the CLI.
        extensions (list[str]): Movie extensions, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude (e.g. the output dir).
        warned (list[Path] | None): When given, extended with the folders that
            warned with a read error that is not a permission refusal.
        report (bool): Log each non-permission read error, default True.

    Returns:
        list[Path]: The folders the pattern's directories could not list or
            enter; only folders, never the files inside one.
    """
    literal, remaining = _pattern_literal(pattern)
    unreadable_folders: list[Path] = []
    other_errors: list[str] = []
    excluded = Path(os.path.realpath(exclude)) if exclude is not None else None

    def in_excluded(folder: Path) -> bool:
        return excluded is not None and _is_within(Path(os.path.realpath(folder)), excluded)

    def record_other(folder: Path, error: OSError) -> None:
        if warned is not None:
            warned.append(folder)
        other_errors.append(_other_read_error_message(folder, error))

    def probe(folder: Path, *, list_entries: bool) -> list[os.DirEntry[str]] | None:
        """Checks one folder; records why it cannot be used, and returns its entries if listed."""
        if in_excluded(folder):
            return None
        try:
            info = os.stat(folder)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except PermissionError:
            unreadable_folders.append(folder)
            return None
        except OSError as error:
            record_other(folder, error)
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        if not os.access(folder, os.X_OK):
            unreadable_folders.append(folder)
            return None
        if not list_entries:
            return []
        try:
            with os.scandir(folder) as entries:
                return list(entries)
        except PermissionError:
            unreadable_folders.append(folder)
            return None
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            record_other(folder, error)
            return None

    recursive_at = next((index for index, part in enumerate(remaining) if part == "**"), None)
    directory_segments = remaining[:recursive_at] if recursive_at is not None else remaining[:-1]
    level: list[Path] = [literal]
    for segment in directory_segments:
        magic = _is_magic(segment)
        next_level: list[Path] = []
        for folder in level:
            if not magic:
                # a literal directory segment only traverses this folder -
                # glob never lists it to join a known child name
                if probe(folder, list_entries=False) is None:
                    continue
                next_level.append(folder / segment)
                continue
            entries = probe(folder, list_entries=True)
            if entries is None:
                continue
            for entry in entries:
                name = entry.name
                if name.startswith(".") and not segment.startswith("."):
                    continue
                if not fnmatch.fnmatch(name, segment):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                next_level.append(folder / name)
        level = next_level
    if recursive_at is not None:
        for folder in level:
            if probe(folder, list_entries=True) is None:
                continue
            _, folders = discover_movie_files(
                folder, extensions, exclude, errors=other_errors, warned=warned
            )
            unreadable_folders.extend(folders)
    else:
        list_final = bool(remaining) and _is_magic(remaining[-1])
        for folder in level:
            probe(folder, list_entries=list_final)
    if report:
        for message in sorted(set(other_errors)):
            log_warning(message)
    return unreadable_folders


def interrupted_sources(
    argument: str, extensions: list[str], exclude: Path | None = None
) -> tuple[list[Path], set[str]]:
    """The movie files a folder or glob reaches whose swap left a staging copy.

    A swap a crash interrupted leaves the source's path empty, so a glob
    cannot match the source itself. Its staging copy is on disk under the
    source's name plus a suffix, so globbing for that asks the same question
    with `glob`'s own rules for links, hidden names and `**` (issue #839).

    A file the library holds as a link is swapped where the link leads: the
    staging copy is there, and the link in the library dangles. Those are
    found by their link, for both shapes, and a link that cannot be inspected
    (no permission, a loop) is warned about once. A folder's other sources are
    not listed: the recovery walk finds them itself.

    Args:
        argument (str): The existing folder or the glob pattern from the CLI.
        extensions (list[str]): Movie extensions, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude (e.g. the output dir).

    Returns:
        tuple[list[Path], set[str]]: The sources (present or not), in their
            resolved folders, and the canonical link paths (resolved parent,
            link name not followed) whose swap could not be checked (already
            warned about), so the recovery walk does not report the same link
            a second time.
    """
    sources: set[Path] = set()
    unchecked: set[str] = set()
    if is_glob_argument(argument):
        links = _pattern_files(argument, extensions, exclude, wanted=_is_dangling_link)
        # a closing `**` matches files at any depth; with a suffix appended it
        # would be an ordinary `*`. Asked of the text: Path drops a trailing
        # slash, and `**/` matches folders only
        closing = os.path.basename(argument) == "**"
        pattern = os.path.join(argument, "*") if closing else argument
        # one that cannot be inspected counts: its folder's recovery reports it
        staged = _pattern_files(
            pattern,
            extensions,
            exclude,
            suffix=STAGING_SUFFIX,
            wanted=lambda path: not os.path.isdir(path),
        )
        sources.update(Path(os.path.realpath(source.parent)) / source.name for source in staged)
    else:
        # the listing logs a non-permission read error once, while this walk
        # only asks for staging sources
        found = _walk_movies(Path(argument), extensions, exclude, errors=[])
        links = [path for path in found if _is_dangling_link(path)]
    for link in links:
        try:
            target = swap_behind_link(link)
        except (OSError, RuntimeError):  # resolve: RuntimeError on a loop
            # a link that cannot be followed says nothing about a swap: the
            # resolution names it once in a warning and the other files go on;
            # remember it so the recovery walk does not report it again
            unchecked.add(str(Path(os.path.realpath(link.parent)) / link.name))
            continue
        if target is not None:
            sources.add(target)
    return sorted(sources), unchecked


def _is_dangling_link(path: Path) -> bool:
    """Tells whether a path is a symbolic link that leads to no file it can see."""
    return os.path.islink(path) and not os.path.exists(path)


def _stat_mode(path: Path) -> tuple[int | None, OSError | None]:
    """The mode of a path, or why it could not be inspected.

    Explicit stat, not Path.is_file/is_dir: up to Python 3.13 pathlib raises
    PermissionError for a path below a folder that may not be entered, from
    3.14 it says False without naming the reason (#898).

    Args:
        path (Path): The path to stat.

    Returns:
        tuple[int | None, OSError | None]: The st_mode, or None when the path
            is missing or not a directory along the way; the OSError when the
            path exists but cannot be inspected (no permission, a link loop).
    """
    try:
        return path.stat().st_mode, None
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except OSError as error:
        return None, error


def _link_target_note(path: Path) -> str:
    """The immediate target of a symbolic link, for a diagnostic (#898).

    readlink, not realpath: a link loop's realpath is the link itself, while
    readlink names the target the link points at, as `ls -l` shows it.

    Args:
        path (Path): The path that may be a symbolic link.

    Returns:
        str: `` (target '<escaped target>')`` for a link; an empty string for
            any other path.
    """
    try:
        target = os.readlink(path)
    except OSError:
        return ""
    return f" (target '{db.escaped_text(target)}')"


def _warn_uninspectable(path: Path, error: OSError) -> None:
    """Names a path that could not be read, with its link's target (#898).

    The path and target are escaped so a name cannot forge a log line or
    send a terminal sequence; the target tells the user which folder to check
    when the link sits in a readable library.

    Args:
        path (Path): The path that could not be read.
        error (OSError): The error raised while inspecting it.
    """
    log_warning(
        f"skipped '{db.escaped_text(str(path))}'{_link_target_note(path)}: could not be read: "
        f"{db.escaped_text(str(error))}; {db.escaped_text(unchecked_link_reason(error))}"
    )


def _is_file(path: Path, skipped: list[OSError] | None = None) -> bool:
    """Tells whether a glob match is a file, naming one it cannot inspect.

    Path.is_file raises for a link into a folder that may not be entered up to
    Python 3.13 and skips it silently on newer versions; stat is asked here on
    every version, and a link that cannot be followed (no permission, a loop)
    is named in a warning and passed over so the other matches go on (#898).

    Args:
        path (Path): The matched path.
        skipped (list[OSError] | None): Collects the error of a match that
            could not be inspected, so the caller can tell an unreadable match
            from a missing one (#898).

    Returns:
        bool: True for a regular file; False when it is missing, a directory,
            a dangling link, or cannot be inspected (warned).
    """
    mode, error = _stat_mode(path)
    if error is not None:
        _warn_uninspectable(path, error)
        if skipped is not None:
            skipped.append(error)
        return False
    return mode is not None and stat.S_ISREG(mode)


def _pattern_files(
    pattern: str,
    extensions: list[str],
    exclude: Path | None,
    suffix: str = "",
    wanted: Callable[[Path], bool] | None = None,
    skipped: list[OSError] | None = None,
) -> list[Path]:
    """The movie files a glob pattern matches, as the library shows them.

    A pattern whose only wildcard is a bracket names its files explicitly, so
    neither the extensions nor `exclude` apply to it (issue #200).

    Args:
        pattern (str): The glob pattern from the CLI.
        extensions (list[str]): Movie extensions, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude (e.g. the output dir).
        suffix (str): Match the files that carry this suffix after the movie's
            name instead, and return the movie paths without it.
        wanted (Callable[[Path], bool] | None): Which of the matched paths
            count; None checks for a regular file and warns about one it
            cannot inspect (#898).
        skipped (list[OSError] | None): Collects the errors of matches the
            default check could not inspect, so the caller can tell an
            unreadable match from a missing one (#898).

    Returns:
        list[Path]: The matching paths; links in them are not followed.
    """
    wildcards = any(char in pattern for char in "*?")
    raw = glob.glob(pattern + suffix, recursive=True)
    if wildcards:
        # the extension filter runs before `wanted`, so a non-movie match is
        # never reported as one the scan could not inspect
        suffixes = {"." + extension.lower().lstrip(".") for extension in extensions}
        raw = [
            match for match in raw if Path(match.removesuffix(suffix)).suffix.lower() in suffixes
        ]

    def default_check(match: Path) -> bool:
        return _is_file(match, skipped)

    check = wanted if wanted is not None else default_check
    files = [Path(match.removesuffix(suffix)) for match in raw if check(Path(match))]
    if not wildcards:
        return files
    # realpath: resolve() raises on a link loop on older Python versions
    excluded = Path(os.path.realpath(exclude)) if exclude is not None else None
    return [
        file
        for file in files
        if not (excluded is not None and _is_within(Path(os.path.realpath(file)), excluded))
    ]


def linked_sources(
    argument: str,
    root: Path,
    movies: list[Path],
    extensions: list[str],
    exclude: Path | None = None,
) -> dict[Path, Path]:
    """Finds where the library shows the movies it holds only as links.

    The scan hands on real paths. A file reached through a symbolic link can
    lie outside `root` then, or in a folder of it the scan ignores, so its
    place in the library is only known from the path it was found at.

    Args:
        argument (str): The file, folder or glob pattern from the CLI.
        root (Path): Its category root (see resolve_input_paths).
        movies (list[Path]): The resolved movie files.
        extensions (list[str]): The extensions the scan used.
        exclude (Path | None): The directory the scan excluded.

    Returns:
        dict[Path, Path]: The real path of each such movie, mapped to its
            path below `root` (the first in sorted order, when several links
            lead to one file). A movie found at its real path is not listed.
            When the link has another extension than its file, the file's is
            appended, since the encode's container follows from it: `film.mkv`
            becomes `film.mkv.mp4`, not the `film.mp4` another file may have.
    """
    named = None if any(char in argument for char in "*?") else Path(argument)
    if named is not None and os.path.isdir(named):
        base = named
        found = _walk_movies(base, extensions, exclude)
    elif named is not None and os.path.isfile(named):
        base, found = named.parent, [named]
    else:
        base = literal_folder(argument)
        # quiet: resolve_input_paths has already named an un-followable link
        found = _pattern_files(argument, extensions, exclude, wanted=os.path.isfile)
    shown = sorted(path.relative_to(base) for path in found)
    linked = set(movies) - {root / place for place in shown}
    places: dict[Path, Path] = {}
    for place in shown:
        real = _resolved_movie(base / place, warn=False)
        if real is not None and real in linked:
            same = place.suffix.lower() == real.suffix.lower()
            places.setdefault(real, place if same else place.with_name(place.name + real.suffix))
    return places


def _is_within(path: Path, directory: Path) -> bool:
    """Reports whether a path sits inside a directory.

    Args:
        path (Path): The path to test.
        directory (Path): The directory to test against.

    Returns:
        bool: True when path is inside directory.
    """
    try:
        path.relative_to(directory)
    except ValueError:
        return False
    return True


def unreadable_folder_message(folder: Path) -> str:
    """The one wording for a library folder a walk or glob could not list or enter (issue #935).

    The folder name is escaped with `db.escaped_text`: a name with a newline or
    a terminal escape must not forge a log line or reach the terminal raw.

    Args:
        folder (Path): The folder that could not be listed or entered.

    Returns:
        str: The operator-facing message naming the folder.
    """
    name = db.escaped_text(str(folder))
    return (
        f"Cannot list the folder '{name}': what it holds is unknown => "
        "check that it is there and that ShrinkRay may enter and read it."
    )


def _other_read_error_message(folder: Path, error: OSError) -> str:
    """The warning wording for a folder read error that is not a permission refusal.

    Args:
        folder (Path): The folder whose listing failed.
        error (OSError): The failure.

    Returns:
        str: The operator-facing warning, with control characters escaped.
    """
    return (
        f"Cannot list the folder '{db.escaped_text(str(folder))}': "
        f"{db.escaped_text(error.strerror or str(error))}"
    )


def discover_movie_files(
    root: Path,
    extensions: list[str],
    exclude: Path | None = None,
    *,
    errors: list[str] | None = None,
    warned: list[Path] | None = None,
) -> tuple[list[Path], list[Path]]:
    """The movie files below a folder and the folders the walk could not list.

    One walk for the scanner and the watcher (issue #935): a folder that cannot
    be listed or entered is reported instead of silently dropped (the old
    `Path.glob`/`Path.rglob` swallowed the `PermissionError`). Dot-directories
    below `root` are not library content (issue #439); a dot-FILE is. The
    staging directory and the swap's siblings are never library movies
    (issue #237), scoped to the walk root (issue #286).

    A folder that is listable without the right to enter it is reported and not
    descended into: nothing below it can be read. A folder that fails with a
    non-permission read error is logged as a warning (or collected in `errors`
    when given) and not reported as unreadable. The walk root itself being
    missing or not a folder is unreadable too (a watched root that vanished);
    a subfolder that vanished between listing and descending is skipped.

    Args:
        root (Path): Root directory to search in.
        extensions (list[str]): Extensions to search for, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude from the search (e.g. the
            output directory of an encode run).
        errors (list[str] | None): When given, extended with the warning
            messages for read errors that are not a permission refusal instead
            of logging them.
        warned (list[Path] | None): When given, extended with the folders
            whose read error was a warning rather than a permission refusal.

    Returns:
        tuple[list[Path], list[Path]]: Paths below `root` as given (directory
            links in them are not followed), and the folders under `root` that
            could not be listed or entered.
    """
    # glob is case sensitive on linux => check both cases; on windows the
    # filesystem is case-insensitive (any mix of cases matches)
    lowered: set[str] = set()
    suffixes: set[str] = set()
    for extension in extensions:
        suffix = "." + extension.lower().lstrip(".")
        lowered.add(suffix)
        suffixes.add(suffix)
        suffixes.add(suffix.upper())
    windows = os.name == "nt"
    search = lowered if windows else suffixes
    excluded = Path(os.path.realpath(exclude)) if exclude is not None else None
    movies: list[Path] = []
    unreadable: list[Path] = []

    def refused(error: OSError) -> None:
        path = Path(error.filename or root)
        if isinstance(error, PermissionError):
            unreadable.append(path)
        elif isinstance(error, (FileNotFoundError, NotADirectoryError)):
            if path == root:
                # the walk root itself is gone or not a folder: it cannot be
                # listed, so the library was not looked through
                unreadable.append(path)
            # else: a folder that vanished between listing and descending left
            # nothing unread behind (issue #935 review)
        else:
            # another read error is still reported, with its own reason rather
            # than as a permission problem
            if warned is not None:
                warned.append(path)
            message = _other_read_error_message(path, error)
            if errors is not None:
                errors.append(message)
            else:
                log_warning(message)

    for folder, subfolders, names in os.walk(root, onerror=refused):
        here = Path(folder)
        if not os.access(here, os.X_OK) and os.path.isdir(here):
            # listable without the right to enter it: its files cannot be read,
            # and nothing below it can be listed or entered either
            unreadable.append(here)
            subfolders[:] = []
            continue
        # a dot-DIRECTORY inside the scan root is not library content (issue
        # #439): backups, media-server previews, a .git checkout - the same
        # convention every organizing tool uses. A path-SEGMENT rule, not a
        # name rule: a dot-FILE is still a library file, and an explicit user
        # ask (Mode A) is never second-guessed (this filter runs in the WALK only).
        kept: list[str] = []
        for name in sorted(subfolders):
            if name.startswith("."):
                continue
            if excluded is not None:
                try:
                    # realpath: resolve() raises on a link loop on older versions
                    Path(os.path.realpath(here / name)).relative_to(excluded)
                    continue  # an excluded subtree is not walked (and not reported)
                except ValueError:
                    pass
            kept.append(name)
        subfolders[:] = kept
        for name in sorted(names):
            checked = name.lower() if windows else name
            if not any(checked.endswith(suffix) for suffix in search):
                continue
            candidate = here / name
            if excluded is not None:
                try:
                    # realpath: resolve() raises on a link loop on older versions
                    Path(os.path.realpath(candidate)).relative_to(excluded)
                    continue  # inside the excluded directory
                except ValueError:
                    pass
            if is_staging_path(candidate, root):
                continue
            movies.append(candidate)
    return movies, unreadable


def find_movies(
    root: Path,
    extensions: list[str],
    exclude: Path | None = None,
    *,
    unreadable: list[Path] | None = None,
    warned: list[Path] | None = None,
    report: bool = True,
) -> list[Path]:
    """Finds all movie files with the given extensions recursively.

    A folder that cannot be listed is reported with `log_error` unless the
    caller reports it itself (`report=False`), and collected in `unreadable`
    when given (issue #935). Another read error is logged as a warning only
    when `report` is true.

    Args:
        root (Path): Root directory to search in.
        extensions (list[str]): Extensions to search for, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude from the search (e.g. the
            output directory of an encode run).
        unreadable (list[Path] | None): Extended with the folders the walk
            could not list or enter.
        warned (list[Path] | None): Extended with the folders that warned with
            a read error that is not a permission refusal.
        report (bool): Log each unreadable folder and other read error, default True.

    Returns:
        list[Path]: List of movie files.
    """
    # absolute paths: the db cache is keyed by absolute path, so a relative scan
    # root must not produce relative cache misses.
    # sorted(): os.walk order is filesystem-dependent (alphabetical on NTFS,
    # hash order on ext4) => sort for deterministic output on every platform
    folders: list[Path] = []
    other_errors: list[str] = []
    found = _walk_movies(
        root, extensions, exclude, unreadable=folders, errors=other_errors, warned=warned
    )
    _report_unreadable_folders(folders, unreadable, report=report)
    if report:
        for message in sorted(set(other_errors)):
            log_warning(message)
    # dedupe before resolving: on Windows both extension globs find the same
    # path, and one bad link must be named once (#898)
    resolved = (_resolved_movie(movie, warn=True) for movie in dict.fromkeys(found))
    return sorted(dict.fromkeys(movie for movie in resolved if movie is not None))


def _resolved_movie(path: Path, *, warn: bool) -> Path | None:
    """Resolves one library candidate through its links, passing over a bad one.

    A link that cannot be followed fails the stat here on every Python
    version. A link that points at itself (a loop) raises from Path.resolve
    up to Python 3.12 and resolves to itself from 3.13; a link into a folder
    that may not be entered fails stat() on every version, and Path.is_file
    and Path.exists raise for it up to 3.13. The stat is asked here so all
    versions pass the link over the same way (#898). A dangling link still
    resolves to where it leads, as the swap recovery needs its target.

    Args:
        path (Path): The candidate as the library shows it.
        warn (bool): Name a path that cannot be inspected in a warning; False
            when another pass over the same path has already named it.

    Returns:
        Path | None: The real path, or None when the path cannot be inspected.
    """
    _, error = _stat_mode(path)
    if error is not None:
        if warn:
            _warn_uninspectable(path, error)
        return None
    # realpath: resolve() raises on a link loop on older Python versions
    return Path(os.path.realpath(path))


def _walk_movies(
    root: Path,
    extensions: list[str],
    exclude: Path | None,
    *,
    unreadable: list[Path] | None = None,
    errors: list[str] | None = None,
    warned: list[Path] | None = None,
) -> list[Path]:
    """The movie files below a folder, as the library shows them.

    Args:
        root (Path): Root directory to search in.
        extensions (list[str]): Extensions to search for.
        exclude (Path | None): Directory to exclude from the search.
        unreadable (list[Path] | None): Extended with the folders the walk
            could not list or enter.
        errors (list[str] | None): When given, extended with the warning
            messages for read errors that are not a permission refusal.
        warned (list[Path] | None): When given, extended with the folders that
            warned with a read error that is not a permission refusal.

    Returns:
        list[Path]: Paths below `root` as given; directory links in them are
            not followed.
    """
    movies, folders = discover_movie_files(root, extensions, exclude, errors=errors, warned=warned)
    if unreadable is not None:
        unreadable.extend(folders)
    return movies


def movie_record_from_data(filename: Path, data: dict) -> MovieRecord:
    """Converts the get_data output into a database record.

    Args:
        filename (Path): Path to the movie file.
        data (dict): The metadata dictionary from get_data.

    Returns:
        MovieRecord: The record for the database.
    """
    stat = filename.stat()
    return MovieRecord(
        path=filename.resolve(),
        mtime=stat.st_mtime,
        size=stat.st_size,
        hash=data.get("hash"),
        name=data["name"],
        category=data["category"],
        duration=data["duration"],
        duration_raw=data["duration_raw"],
        fps=data["fps"],
        codec=data["codec"],
        bitrate=data["bitrate"],
        aspect_ratio=data["aspect_ratio"],
        width=data["dimensions"]["width"],
        height=data["dimensions"]["height"],
        crop=data["crop"],
        hdr=int(data["hdr"]),
        other_codecs=data["other_codecs"],
        audio_languages=data["audio_languages"],
    )


def record_from_cache(row: sqlite3.Row) -> dict:
    """Converts a cached database row into the movie data dictionary used by the output.

    Size and compression rate are recomputed from the row data since they
    are derived values that are not stored in the database.

    Args:
        row (sqlite3.Row): The cached file row.

    Returns:
        dict: The movie data dictionary.
    """
    size = convert_unit(row["size"], SIZE_UNIT.GB)

    # it's not really the compression rate, it's rather size/time
    compression_rate: float = 0.0
    if row["duration_raw"] is not None:
        compression_rate = round(size / (row["duration_raw"] / 3600), 2)
    elif row["duration"] is not None:
        compression_rate = round(size / (timestr_to_int(row["duration"]) / 3600), 2)

    # fps comes back as float from the database => '25' instead of '25.0'
    fps = row["fps"]
    if fps is not None and float(fps).is_integer():
        fps = int(fps)

    return {
        "name": row["name"],
        "category": row["category"],
        "duration": row["duration"],
        "duration_raw": row["duration_raw"],
        "fps": fps,
        "codec": row["codec"],
        "bitrate": row["bitrate"],
        "aspect_ratio": row["aspect_ratio"],
        "dimensions": {"width": row["width"], "height": row["height"]},
        "crop": row["crop"],
        "hdr": bool(row["hdr"]),
        "other_codecs": row["other_codecs"],
        "audio_languages": row["audio_languages"],
        # the row IS the file's stored data: a cache-hit write-back must not
        # null the stored hash (issue #573) - the upsert would otherwise
        # overwrite it with data.get("hash") => None
        "hash": row["hash"],
        "size": size,
        "compression_rate": compression_rate,
    }


def process_movie(
    filename: Path,
    root: Path,
    config: Conf,
    compute_hash: bool = False,
    db_file: Path | None = None,
    *,
    settled: bool = False,
) -> tuple[dict | None, str | None]:
    """Collects the metadata of a single movie file.

    Args:
        filename (Path): Path to the movie file.
        root (Path): The scan root directory (for the category).
        config (Conf): The config settings.
        compute_hash (bool): Compute a fast content hash of the file.
        db_file (Path | None): The database file, read to project an existing
            timeline crop summary into the flag (issue #181). The expensive
            timeline pass is never run here.
        settled (bool): The caller knows that the file is complete, although
            it is younger than the completeness witness accepts: the output a
            swap has just placed (issue #780).

    Returns:
        tuple: The movie data dictionary (or None on error) and an error
            message (or None on success).
    """
    name = get_name(filename)
    category = get_category(filename, root)

    # the completeness witness (issue #738): the scan's own ffprobe must not
    # run on a file a copy is still writing - a torn probe is exactly the cost
    # #437's witness exists to prevent, and the scan is the FIRST probe every
    # path runs. An unsettled file is catalogued from the stat() alone: the row
    # carries no codec, so `is_unchanged` treats it as changed and the next
    # pass re-probes it; the entry point's own witness (#586/#587) still reports
    # the wait. (Function-local import: watch.py imports process_movie.)
    from shrinkray.engine.watch import check_stability

    try:
        stability = None if settled else check_stability(filename)
    except OSError:
        # unreadable mid-scan (vanished, permission): the probe below reports
        # the real error, as it always has
        stability = None
    if stability is not None and not stability.settled:
        # `dict`, not a tighter shape: get_data itself returns an untyped dict,
        # and a joined union of the two branches' value types breaks every
        # downstream access (mypy: the compression_rate division, the crop
        # summary's bit_depth, get_other_codecs)
        ret: dict = {
            "codec": None,
            # the record's fields are comma-separated STRINGS (MovieRecord:
            # other_codecs str, audio_languages str) - the probed flow converts
            # via get_other_codecs/get_audio_languages; the stat-only row writes
            # the empty string
            "other_codecs": "",
            "bitrate": None,
            "duration": None,
            "duration_raw": None,
            "fps": None,
            "aspect_ratio": "0x0",
            "dimensions": {"width": None, "height": None},
            "audio_languages": "",
            # the record mapping writes int(hdr); 0 is the column's no-value,
            # display-only for a file no path will decide on (the witnesses
            # hold it back), and the next pass's re-probe overwrites it
            "hdr": 0,
            "bit_depth": None,
            "crop": None,
            "name": name,
            "category": category,
            "size": convert_unit(os.path.getsize(filename), SIZE_UNIT.GB),
            "compression_rate": 0.0,
            # a torn file's hash is a torn identity: hashed on the settled pass
            "hash": None,
        }
        return ret, None

    try:
        ret = get_data(filename, config)
    except Exception as e:
        # move errors to the caller and show them at the end
        return None, f"A reading error occured in '{name}' at '{filename}'. Exception: {e}"

    file_hash = db.compute_hash(filename) if compute_hash else None

    size = convert_unit(os.path.getsize(filename), SIZE_UNIT.GB)

    # it's not really the compression rate, it's rather size/time
    compression_rate: float = 0.0
    if ret["duration_raw"] is not None:
        compression_rate = round(size / (ret["duration_raw"] / 3600), 2)
    elif ret["duration"] is not None:
        compression_rate = round(size / (timestr_to_int(ret["duration"]) / 3600), 2)

    # check for cropping: the 1/0 flag stays a CHEAP separate measurement
    # (a 10-frame probe, never the keyframe timeline pass — scan of a whole
    # library must stay fast). When the timeline detector has already cached
    # a summary for this exact file version, its bars are the better source
    # and the flag is their projection (issue #181); the report explains any
    # disagreement with the plan's crop.
    ret["crop"] = None
    summary: CropSummary | None = None
    if db_file is not None:
        try:
            connection = db.connect(db_file)
            try:
                summary = get_crop_summary(connection, filename, bit_depth=ret.get("bit_depth"))
            finally:
                connection.close()
        except (OSError, RuntimeError, sqlite3.Error):
            summary = None
    else:
        summary = None
    if summary is not None:
        ret["crop"] = summary.flag
    if ret["crop"] is None:
        ret["crop"] = has_black_bars(
            filename,
            ret["dimensions"],
            min_width=config.black_bar_min_width,
            min_height=config.black_bar_min_height,
            bit_depth=ret.get("bit_depth"),
        )

    # add additional data to dictionary
    ret["name"] = name
    ret["category"] = category
    ret["size"] = size
    ret["compression_rate"] = compression_rate  # is SIZE/TIME
    ret["other_codecs"] = get_other_codecs(ret["other_codecs"])
    ret["hash"] = file_hash

    return ret, None


def scan_movies(
    root: Path,
    config: Conf,
    workers: int | None = None,
    connection: sqlite3.Connection | None = None,
    rescan: bool = False,
    compute_hash: bool = False,
    exclude: Path | None = None,
    on_movie: Callable[[int, dict | None, str | None], None] | None = None,
    files: list[Path] | None = None,
    walked: bool | None = None,
    db_file: Path | None = None,
) -> tuple[dict, list[Path], list[str]]:
    """Scans the root directory for movies and collects their metadata.

    The movies are processed in parallel (thread pool) since the per-movie
    work consists of ffprobe/cropdetect subprocess calls. Results are
    collected by index => the output order stays deterministic.

    If a database connection is given, unchanged files (mtime + size) are
    taken from the cache instead of being probed again, and all results are
    written back to the database. A file whose path is not valid UTF-8 is not
    probed or recorded: its escaped message is returned in the error list and
    the file stays in the returned movie list, so the entry points report it.

    Args:
        root (Path): Root directory to search in.
        config (Conf): The config settings.
        workers (int | None): Number of parallel workers. Defaults to
            min(8, cpu count).
        connection (sqlite3.Connection | None): Database connection for the
            scan cache.
        rescan (bool): Re-probe all files even if they are cached.
        compute_hash (bool): Compute a fast content hash for new/changed files.
        exclude (Path | None): Directory to exclude (e.g. the encode output).
        on_movie (callable | None): Called as on_movie(index, data, error)
            after each movie completes, for progressive UI updates.
        files (list[Path] | None): The movie list to scan instead of
            walking the root - a named file or a glob's matches (resolved
            by resolve_input_paths, `walked=False`), or the WALKED result
            of a directory argument (resolved by resolve_input_paths,
            `walked=True`); when given, the root is not re-walked here
            (issue #197: a one-file command must touch exactly that file,
            not its folder) - what the list represents is `walked`'s
            business (see below).
        walked (bool | None): Whether `files` was produced by WALKING the root
            (a directory argument) rather than enumerated explicitly (a file
            or glob argument); None (the default) means no `files` list was
            given either - the two are supplied together or not at all (a
            half-supplied pair raises ValueError, see Raises). The database
            reconciliation keys on this (issue #453): a walked root's scan
            is the operator's full-library statement and reconciles the
            whole root scope; an enumerated list inspects exactly its files
            and reconciles only those rows, never the rest of the scope.
        db_file (Path | None): The database file, read per movie to project
            an existing timeline crop summary into the flag (issue #181);
            never used to run the expensive pass from scan.

    Returns:
        tuple: Movies by category, all found movies and error messages.

    Raises:
        ValueError: If `walked` is given without `files`, or `files` is
            given without `walked` - a caller supplying a walk's result
            while omitting the flag would silently stop flagging deletions,
            so the half-supplied pair is refused instead of reconciling the
            wrong scope.
    """
    if (files is None) != (walked is None):
        raise ValueError(
            "scan_movies requires `files` and `walked` together (or neither): "
            f"files={files!r}, walked={walked!r}"
        )
    movies_by_category: dict[str, list[dict]] = {}

    # search for movie files with the configured extensions, recursive
    unreadable: list[Path] = []
    movies = (
        files
        if files is not None
        else find_movies(root, config.extensions, exclude=exclude, unreadable=unreadable)
    )
    # find_movies already settled the list (sorted, one entry per folder)
    unreadable_errors = [unreadable_folder_message(folder) for folder in unreadable]
    # the implicit walk's reconcile carries the dot-directories the
    # discovery skipped (issue #439): the walk did not look there, so the
    # reconcile has no opinion about those rows either way - their
    # missing/recovery fields stay exactly as they are. Computed BEFORE the
    # empty-walk early return: the empty-walk branch reconciles too, and it
    # is exactly the shape where every visible file is gone (moved library,
    # detached mount) while the hidden rows remain - the maintainer's
    # correction applies there just the same (measured: without it the
    # hidden rows are bumped then hard-deleted after the grace).
    excluded_dirs: set[str] = set()
    if connection is not None and not (files is not None and not walked):
        resolved_root = Path(os.path.realpath(root))
        excluded_dirs = {
            str(candidate)
            for candidate in resolved_root.rglob("*")
            if candidate.name.startswith(".")
            and os.path.isdir(candidate)
            and candidate != resolved_root
            and not is_staging_path(candidate, resolved_root)
        }
    if not movies:
        # nothing found: the folder may have been emptied or renamed — the
        # database still needs to reconcile (flagging, not deleting, thanks
        # to the grace period) before the early return. An ENUMERATED list
        # that resolved to nothing reconciles exactly nothing (issue #453):
        # an empty enumeration is not an opinion about the scope. A WALKED
        # root that genuinely found nothing reconciles the scope.
        if connection is not None:
            if files is not None and not walked:
                prune = db.prune_missing(connection, set(), only=set())
            else:
                prune = db.prune_missing(
                    connection, set(), scope=str(root), except_paths=excluded_dirs
                )
            log_prune_result(prune)
        log_warning(f"No movie files found in '{root}' with extensions {config.extensions}!")
        return movies_by_category, movies, unreadable_errors

    error_messages: list[str | None] = [None] * len(movies)
    results: list[dict | None] = [None] * len(movies)

    def scan_one(filename: Path) -> tuple[dict | None, str | None]:
        """Probes one file; with a database, a name sqlite cannot hold is reported."""
        if connection is not None and not db.is_storable_path(filename):
            return None, db.unstorable_message(filename)
        return process_movie(
            filename,
            root,
            config,
            compute_hash=compute_hash,
            db_file=db_file,
        )

    # cache lookup => which files can be taken from the database?
    cached: dict[str, object] = {}
    if connection is not None and not rescan:
        cache = db.get_cached_records(connection)
        for index, filename in enumerate(movies):
            row = cache.get(str(filename))
            if row is None:
                continue
            try:
                unchanged = db.is_unchanged(row, filename)
            except FileNotFoundError:
                # a file removed between the enumeration and this stat - an
                # encode's rename-swap, the watcher, an operator deleting
                # while a glob scan's cache pass is running - is
                # reconciliation's business, not a scan crash (issue #453):
                # the row is left out of the cache, the scan proceeds, and
                # the reconcile pass flags it with the grace period
                continue
            if unchanged:
                results[index] = record_from_cache(row)
                cached[str(filename)] = row
                if on_movie is not None:
                    on_movie(index, results[index], None)

    to_scan = [filename for index, filename in enumerate(movies) if results[index] is None]

    with create_movie_progress() as progress:
        task = progress.add_task("Scanning movies", total=len(movies))
        progress.advance(task, advance=len(cached))
        if cached:
            log(f"{len(cached)} movies taken from the cache.")

        if not to_scan:
            pass  # everything cached
        elif workers == 1:
            # sequential fallback => no thread pool overhead
            for index, filename in enumerate(movies):
                if results[index] is not None:
                    continue
                results[index], error_messages[index] = scan_one(filename)
                if on_movie is not None:
                    on_movie(index, results[index], error_messages[index])
                progress.advance(task)
        else:
            if workers is None:
                workers = min(8, resources.cpu_count())
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(scan_one, filename): index
                    for index, filename in enumerate(movies)
                    if results[index] is None
                }
                for future, index in futures.items():
                    results[index], error_messages[index] = future.result()
                    if on_movie is not None:
                        on_movie(index, results[index], error_messages[index])
                    progress.advance(task)

    # collect in file order => deterministic output
    error_list = [error for error in error_messages if error is not None]
    error_list.extend(unreadable_errors)
    for result in results:
        if result is None:
            continue
        movies_by_category.setdefault(result["category"], []).append(result)

    # write back to the database
    if connection is not None:
        for index, result in enumerate(results):
            if result is None:
                continue
            record = movie_record_from_data(movies[index], result)
            db.upsert_file(connection, record)
        # reconcile with disk: flag files that vanished (grace period before
        # deletion), recover reappeared ones. A WALKED root's scan is the
        # operator's full-library statement: it reconciles the rows inside
        # the scanned root (other roots in the database keep their history).
        # An ENUMERATED list (a named file, a glob) inspects exactly its
        # files (issue #453): existing = the enumerated files still on disk
        # (an enumerated file that vanished is exactly what reconciliation
        # flags); only = the full enumeration - a row the scan did not
        # enumerate is never flagged or deleted, the scan has no opinion
        # about the rest of the scope. The walked branch consumes the same
        # on-disk-filtered set: its walk list was built before the scan's
        # probes ran, so a file removed DURING the scan would otherwise stay
        # in existing_paths and the reconcile would RESET its grace counter
        # instead of flagging the deletion.
        # os.path.exists and realpath: a file that cannot be inspected (a
        # folder may not be entered, a link loop) must not end the scan on
        # older Python versions (#898)
        existing = {os.path.realpath(m) for m in movies if os.path.exists(m)}
        if files is not None and not walked:
            prune = db.prune_missing(
                connection,
                existing,
                only={str(m) for m in movies},
            )
        else:
            # the excluded set was computed before the early return above
            # (the same dot-directories the discovery skipped, issue #439):
            # rows inside them keep their missing/recovery fields untouched
            # - the walk did not look there, so the reconcile has no
            # opinion either way (finding 9's note: the predicate receives
            # the resolved root, so a relative scan root cannot let a
            # staging directory into the set)
            prune = db.prune_missing(
                connection, existing, scope=str(root), except_paths=excluded_dirs
            )
        log_prune_result(prune)

    return movies_by_category, movies, error_list


class SIZE_UNIT(Enum):
    BYTES = 1
    KB = 2
    MB = 3
    GB = 4


def convert_unit(size_in_bytes: int, unit: SIZE_UNIT) -> float:
    """Convert the size from bytes to other units like KB, MB or GB"""
    if unit == SIZE_UNIT.KB:
        return round(size_in_bytes / 1024, 2)
    elif unit == SIZE_UNIT.MB:
        return round(size_in_bytes / (1024 * 1024), 2)
    elif unit == SIZE_UNIT.GB:
        return round(size_in_bytes / (1024 * 1024 * 1024), 2)
    else:
        return size_in_bytes


def human_size(size_in_bytes: int) -> str:
    """Renders a byte count in the largest unit that keeps it readable.

    convert_unit converts to a unit the caller passes; this wrapper chooses
    it (issue #790: a sub-5 MB original read "0.00 GB").

    Args:
        size_in_bytes (int): The size in bytes.

    Returns:
        str: The size with its unit, e.g. "800 B", "2.00 MB", "3.00 GB".
    """
    if size_in_bytes < 1024:
        return f"{convert_unit(size_in_bytes, SIZE_UNIT.BYTES)} B"
    if size_in_bytes < 1024**2:
        return f"{convert_unit(size_in_bytes, SIZE_UNIT.KB):.2f} KB"
    if size_in_bytes < 1024**3:
        return f"{convert_unit(size_in_bytes, SIZE_UNIT.MB):.2f} MB"
    return f"{convert_unit(size_in_bytes, SIZE_UNIT.GB):.2f} GB"


def timestr_to_int(time: str | None) -> int:
    """Converts a 'HH:MM:SS' string into seconds.

    Args:
        time (str): The time as 'HH:MM:SS' string.

    Returns:
        int: The time in seconds, 0 if the string is invalid.
    """
    if not time:
        return 0
    parts = time.split(":")
    if len(parts) < 2:
        return 0

    try:
        hours = int(parts[0]) * 3600
        minutes = int(parts[1]) * 60
        seconds = int(float(parts[2]))
        return hours + minutes + seconds
    except ValueError:
        return 0


def get_other_codecs(other_codecs: list[dict[str, Any]]) -> str:
    """Converts the other codecs list into a comma separated string of codec names.

    Args:
        other_codecs (list): List of codec dictionaries.

    Returns:
        str: Comma separated codec names, e.g. 'aac, subrip'.
    """
    return ", ".join(codec["name"] for codec in other_codecs)


def create_movie_progress() -> Progress:
    """Creates the rich progress bar used while scanning movies.

    Returns:
        Progress: The progress bar.
    """
    return Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
    )
