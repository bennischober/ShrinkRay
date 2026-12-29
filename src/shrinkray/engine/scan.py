"""Movie discovery and metadata scanning (the scan engine).

This module contains the scanning core used by the CLI (and the resident
app): finding movie files, extracting their metadata in parallel and
caching the results in the database. It has no presentation logic —
printing tables and writing output files belongs to the CLI layer.
"""

from __future__ import annotations

import contextlib
import fnmatch
import glob
import os
import sqlite3
from collections.abc import Callable, Iterator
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
    staging_only,
    swap_interrupted,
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


def _report_unreadable_folders(folders: list[Path], unreadable: list[Path] | None) -> None:
    """Logs the folders a listing could not read and collects them for the caller.

    Args:
        folders (list[Path]): The folders the walk or glob could not list.
        unreadable (list[Path] | None): Extended with the unique folders when given.
    """
    unique = sorted(set(folders))
    if unreadable is not None:
        unreadable.extend(unique)
    for folder in unique:
        log_error(unreadable_folder_message(folder))


def resolve_input_paths(
    argument: str,
    extensions: list[str],
    exclude: Path | None = None,
    *,
    unreadable: list[Path] | None = None,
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

    A folder the directory walk or the glob could not list is logged and, when
    `unreadable` is given, collected there (issue #935).

    Args:
        argument (str): The path, directory or glob pattern from the CLI.
        extensions (list[str]): Movie extensions, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude (e.g. the output dir).
        unreadable (list[Path] | None): Extended with the folders the walk or
            glob could not list or enter.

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
        FileNotFoundError: If the path does not exist, or the glob matches
            no movie file.
    """
    if not any(char in argument for char in "*?"):
        path = Path(argument)
        if path.is_file():
            # a single movie is one item: no walk, and no extension check -
            # the operator named the file explicitly
            return path.parent.resolve(), [path.resolve()], False
        if not path.is_dir():
            # a literal path that does not exist, OR a bracketed glob that
            # happens to contain no * or ? (e.g. 'movies/[2024] film.mkv'):
            # only treat it as a pattern when it has one to expand, else the
            # error is the honest one (issue #200: '[' is legal in a name)
            if not is_glob_argument(argument):
                raise FileNotFoundError(f"'{argument}' does not exist")
            folders: list[Path] = []
            bracketed = [
                file.resolve()
                for file in _pattern_files(argument, extensions, exclude, unreadable=folders)
            ]
            _report_unreadable_folders(folders, unreadable)
            if bracketed:
                return (
                    literal_folder(argument).resolve(),
                    sorted(dict.fromkeys(bracketed)),
                    False,
                )
            raise FileNotFoundError(f"'{argument}' does not exist")
        found_folders: list[Path] = []
        movies = find_movies(
            path,
            extensions,
            exclude=exclude,
            unreadable=found_folders,
            report=False,
        )
        _report_unreadable_folders(found_folders, unreadable)
        return path.resolve(), movies, True

    # a glob: expand it here, because a quoted pattern arrives unexpanded
    folders = []
    matches = [
        file.resolve() for file in _pattern_files(argument, extensions, exclude, unreadable=folders)
    ]
    _report_unreadable_folders(folders, unreadable)
    if not matches:
        suffixes = {"." + extension.lower().lstrip(".") for extension in extensions}
        raise FileNotFoundError(
            f"'{argument}' matched no movie file (extensions: {', '.join(sorted(suffixes))})"
        )
    # the category root is the pattern's leading literal directory, so a glob
    # over one folder still groups its movies the way a directory scan would
    return literal_folder(argument).resolve(), sorted(dict.fromkeys(matches)), False


def is_glob_argument(argument: str) -> bool:
    """Tells whether a CLI path argument is a glob pattern, not a file or folder.

    The shape rule `resolve_input_paths` applies (issue #839): an argument
    holding `*` or `?` is a pattern; one holding `[` is one only when it does
    not name an existing file or directory - a literal `[2024] film.mkv` is a
    file name (issue #200).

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
    path = Path(argument)
    return not path.is_file() and not path.is_dir()


def literal_folder(pattern: str) -> Path:
    """The leading folder of a glob pattern that holds no wildcard, as written.

    Args:
        pattern (str): The glob pattern from the CLI.

    Returns:
        Path: The pattern's leading folder with no wildcard character in it;
            a bare pattern such as ``*.mkv`` returns ``.``.
    """
    folder = Path(pattern).parent
    while any(char in str(folder) for char in "*?["):
        folder = folder.parent
    return folder


def interrupted_sources(
    argument: str, extensions: list[str], exclude: Path | None = None
) -> list[Path]:
    """The movie files a folder or glob reaches whose swap left a staging copy.

    A swap a crash interrupted leaves the source's path empty, so a glob
    cannot match the source itself. Its staging copy is on disk under the
    source's name plus a suffix, so globbing for that asks the same question
    with `glob`'s own rules for links, hidden names and `**` (issue #839).

    A file the library holds as a link is swapped where the link leads: the
    staging copy is there, and the link in the library dangles. Those are
    found by their link, for both shapes. A folder's other sources are not
    listed: the recovery walk finds them itself.

    Args:
        argument (str): The existing folder or the glob pattern from the CLI.
        extensions (list[str]): Movie extensions, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude (e.g. the output dir).

    Returns:
        list[Path]: The sources (present or not), in their resolved folders.
    """
    sources: set[Path] = set()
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
        sources.update(source.parent.resolve() / source.name for source in staged)
    else:
        found = _walk_movies(Path(argument), extensions, exclude)
        links = [path for path in found if _is_dangling_link(path)]
    sources.update(target for link in links if (target := _swap_behind_link(link)) is not None)
    return sorted(sources)


def _swap_behind_link(link: Path) -> Path | None:
    """Finds the interrupted swap a dangling link leads to.

    A link that cannot be followed (no permission, a loop) says nothing about
    a swap: it is named in a warning, and the other files go on.

    Args:
        link (Path): A link that leads to no file (`_is_dangling_link`).

    Returns:
        Path | None: The source with an empty path, or None when no
            interrupted swap is known there.
    """
    try:
        # stat, not exists: it tells a missing target from one that cannot be
        # inspected on every Python version
        with contextlib.suppress(FileNotFoundError):
            link.stat()
        target = link.resolve()
        interrupted = swap_interrupted(target) or staging_only(target)
    except (OSError, RuntimeError) as error:  # resolve: RuntimeError on a loop
        log_warning(f"'{link}' was not checked for an interrupted swap: {error}")
        return None
    return target if interrupted else None


def _is_dangling_link(path: Path) -> bool:
    """Tells whether a path is a symbolic link that leads to no file it can see."""
    return os.path.islink(path) and not os.path.exists(path)


def _glob_join(folder: str, name: str) -> str:
    """Joins a glob's folder and entry without a stray separator at the root."""
    if not folder or not name:
        return folder or name
    return os.path.join(folder, name)


def _glob_names(
    folder: str,
    dironly: bool,
    unreadable: list[Path] | None,
    exclude: Path | None,
) -> list[str]:
    """Lists one folder for the glob walk and records a refused one (issue #935).

    `glob.glob` swallows every OSError from a folder it cannot list, so a glob
    argument hid a library folder the user may not read. This mirrors the
    standard library's matching rules but keeps the refusal: a PermissionError
    is collected in `unreadable`, unless the folder is inside `exclude`.
    """

    def record() -> None:
        if unreadable is not None:
            here = Path(folder) if folder else Path(os.curdir)
            if exclude is None or not _is_within(Path(os.path.realpath(here)), exclude):
                unreadable.append(here)

    names: list[str] = []
    try:
        with os.scandir(folder or os.curdir) as entries:
            for entry in entries:
                try:
                    if dironly and not entry.is_dir():
                        continue
                except OSError:
                    continue
                names.append(entry.name)
    except PermissionError:
        record()
        return []
    except OSError:
        return []
    if not os.access(folder or os.curdir, os.X_OK):
        # listable without the right to enter it: its files cannot be read
        record()
    return names


def _glob1(
    folder: str,
    pattern: str,
    dironly: bool,
    unreadable: list[Path] | None,
    exclude: Path | None,
) -> list[str]:
    """Matches one path segment with `fnmatch`, as `glob.glob` does."""
    names = _glob_names(folder, dironly, unreadable, exclude)
    if not pattern.startswith("."):
        names = [name for name in names if not name.startswith(".")]
    return fnmatch.filter(names, pattern)


def _glob0(folder: str, basename: str) -> list[str]:
    """Handles a literal last segment: only existence, never a listing."""
    if basename:
        if os.path.lexists(_glob_join(folder, basename)):
            return [basename]
    elif os.path.isdir(folder):
        return [basename]
    return []


def _rlistdir(
    folder: str,
    dironly: bool,
    unreadable: list[Path] | None,
    exclude: Path | None,
) -> Iterator[str]:
    """Recursively yields the non-hidden entries of `folder` for `**`."""
    for name in _glob_names(folder, dironly, unreadable, exclude):
        if name.startswith("."):
            continue
        yield name
        path = _glob_join(folder, name)
        for deeper in _rlistdir(path, dironly, unreadable, exclude):
            yield _glob_join(name, deeper)


def _glob2(
    folder: str,
    dironly: bool,
    unreadable: list[Path] | None,
    exclude: Path | None,
) -> Iterator[str]:
    """Yields `**` matches in `folder`: the folder itself and every descendant."""
    if not folder or os.path.isdir(folder):
        yield ""
    yield from _rlistdir(folder, dironly, unreadable, exclude)


def _iglob_paths(
    pathname: str,
    recursive: bool,
    dironly: bool,
    unreadable: list[Path] | None,
    exclude: Path | None,
) -> Iterator[str]:
    """The standard library's recursive glob walk with refusals recorded."""
    dirname, basename = os.path.split(pathname)
    if not glob.has_magic(pathname):
        if basename:
            if os.path.lexists(pathname):
                yield pathname
        elif os.path.isdir(dirname or pathname):
            yield pathname
        return
    if not dirname:
        if recursive and basename == "**":
            yield from _glob2("", dironly, unreadable, exclude)
        else:
            yield from _glob1("", basename, dironly, unreadable, exclude)
        return
    if dirname != pathname and glob.has_magic(dirname):
        dirs = list(_iglob_paths(dirname, recursive, True, unreadable, exclude))
    else:
        dirs = [dirname]

    def in_dir(folder: str) -> Iterator[str]:
        if glob.has_magic(basename):
            if recursive and basename == "**":
                yield from _glob2(folder, dironly, unreadable, exclude)
            else:
                yield from _glob1(folder, basename, dironly, unreadable, exclude)
        else:
            yield from _glob0(folder, basename)

    for directory in dirs:
        for name in in_dir(directory):
            yield os.path.join(directory, name)


def _pattern_files(
    pattern: str,
    extensions: list[str],
    exclude: Path | None,
    suffix: str = "",
    wanted: Callable[[Path], bool] = Path.is_file,
    *,
    unreadable: list[Path] | None = None,
) -> list[Path]:
    """The movie files a glob pattern matches, as the library shows them.

    A pattern whose only wildcard is a bracket names its files explicitly, so
    neither the extensions nor `exclude` apply to it (issue #200). A folder the
    pattern could not list is collected in `unreadable` when given (issue #935).

    Args:
        pattern (str): The glob pattern from the CLI.
        extensions (list[str]): Movie extensions, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude (e.g. the output dir).
        suffix (str): Match the files that carry this suffix after the movie's
            name instead, and return the movie paths without it.
        wanted (Callable[[Path], bool]): Which of the matched paths count.
        unreadable (list[Path] | None): Extended with the folders the glob
            could not list or enter.

    Returns:
        list[Path]: The matching paths; links in them are not followed.
    """
    excluded = exclude.resolve() if exclude is not None else None
    files = [
        Path(match.removesuffix(suffix))
        for match in _iglob_paths(pattern + suffix, True, False, unreadable, excluded)
        if wanted(Path(match))
    ]
    if not any(char in pattern for char in "*?"):
        return files
    suffixes = {"." + extension.lower().lstrip(".") for extension in extensions}
    return [
        file
        for file in files
        if file.suffix.lower() in suffixes
        # realpath: resolve() raises on a link loop on older Python versions
        and not (excluded is not None and _is_within(Path(os.path.realpath(file)), excluded))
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
    if named is not None and named.is_dir():
        base = named
        found = _walk_movies(base, extensions, exclude)
    elif named is not None and named.is_file():
        base, found = named.parent, [named]
    else:
        base = literal_folder(argument)
        found = _pattern_files(argument, extensions, exclude)
    shown = sorted(path.relative_to(base) for path in found)
    linked = set(movies) - {root / place for place in shown}
    places: dict[Path, Path] = {}
    for place in shown:
        real = (base / place).resolve()
        if real in linked:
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
    """The one wording for a library folder a walk could not list (issue #935).

    The folder name is escaped with `db.escaped_text`: a name with a newline or
    a terminal escape must not forge a log line or reach the terminal raw.

    Args:
        folder (Path): The folder that could not be listed or entered.

    Returns:
        str: The operator-facing message naming the folder.
    """
    name = db.escaped_text(str(folder))
    return f"Cannot read the folder '{name}': what it holds is unknown => check its permissions."


def discover_movie_files(
    root: Path, extensions: list[str], exclude: Path | None = None
) -> tuple[list[Path], list[Path]]:
    """The movie files below a folder and the folders the walk could not list.

    One walk for the scanner and the watcher (issue #935): a folder that cannot
    be listed or entered is reported instead of silently dropped (the old
    `Path.glob`/`Path.rglob` swallowed the `PermissionError`). Dot-directories
    below `root` are not library content (issue #439); a dot-FILE is. The
    staging directory and the swap's siblings are never library movies
    (issue #237), scoped to the walk root (issue #286).

    Args:
        root (Path): Root directory to search in.
        extensions (list[str]): Extensions to search for, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude from the search (e.g. the
            output directory of an encode run).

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
    excluded = exclude.resolve() if exclude is not None else None
    movies: list[Path] = []
    unreadable: list[Path] = []

    def refused(error: OSError) -> None:
        path = Path(error.filename or root)
        if isinstance(error, PermissionError):
            unreadable.append(path)
        elif isinstance(error, (FileNotFoundError, NotADirectoryError)):
            # a folder that vanished between listing and descending, or a path
            # that is not a folder: nothing was left unread (issue #935 review)
            return
        else:
            # another read error is still reported, with its own reason rather
            # than as a permission problem
            log_warning(
                f"Cannot list the folder '{db.escaped_text(str(path))}': "
                f"{db.escaped_text(error.strerror or str(error))}"
            )

    for folder, subfolders, names in os.walk(root, onerror=refused):
        here = Path(folder)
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
                    (here / name).resolve().relative_to(excluded)
                    continue  # an excluded subtree is not walked (and not reported)
                except ValueError:
                    pass
            kept.append(name)
        subfolders[:] = kept
        if not os.access(here, os.X_OK) and here.is_dir():
            # listable without the right to enter it: its files cannot be read
            unreadable.append(here)
        for name in sorted(names):
            checked = name.lower() if windows else name
            if not any(checked.endswith(suffix) for suffix in search):
                continue
            candidate = here / name
            if excluded is not None:
                try:
                    candidate.resolve().relative_to(excluded)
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
    report: bool = True,
) -> list[Path]:
    """Finds all movie files with the given extensions recursively.

    A folder that cannot be listed is reported with `log_error` unless the
    caller reports it itself (`report=False`), and collected in `unreadable`
    when given (issue #935).

    Args:
        root (Path): Root directory to search in.
        extensions (list[str]): Extensions to search for, e.g. ['.mkv', '.mp4'].
        exclude (Path | None): Directory to exclude from the search (e.g. the
            output directory of an encode run).
        unreadable (list[Path] | None): Extended with the folders the walk
            could not list or enter.
        report (bool): Log each unreadable folder, default True.

    Returns:
        list[Path]: List of movie files.
    """
    # absolute paths: the db cache is keyed by absolute path, so a relative scan
    # root must not produce relative cache misses.
    # sorted(): os.walk order is filesystem-dependent (alphabetical on NTFS,
    # hash order on ext4) => sort for deterministic output on every platform
    folders: list[Path] = []
    found = _walk_movies(root, extensions, exclude, unreadable=folders)
    if unreadable is not None:
        unreadable.extend(folders)
    if report:
        for folder in sorted(set(folders)):
            log_error(unreadable_folder_message(folder))
    return sorted(dict.fromkeys(movie.resolve() for movie in found))


def _walk_movies(
    root: Path,
    extensions: list[str],
    exclude: Path | None,
    *,
    unreadable: list[Path] | None = None,
) -> list[Path]:
    """The movie files below a folder, as the library shows them.

    Args:
        root (Path): Root directory to search in.
        extensions (list[str]): Extensions to search for.
        exclude (Path | None): Directory to exclude from the search.
        unreadable (list[Path] | None): Extended with the folders the walk
            could not list or enter.

    Returns:
        list[Path]: Paths below `root` as given; directory links in them are
            not followed.
    """
    movies, folders = discover_movie_files(root, extensions, exclude)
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
    # carries no duration, so `is_unchanged` treats it as changed and the next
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
    unreadable_errors = [unreadable_folder_message(folder) for folder in sorted(set(unreadable))]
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
        excluded_dirs = {
            str(candidate)
            for candidate in root.resolve().rglob("*")
            if candidate.is_dir()
            and candidate.name.startswith(".")
            and candidate != root.resolve()
            and not is_staging_path(candidate, root.resolve())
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
        existing = {str(m.resolve()) for m in movies if m.exists()}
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
