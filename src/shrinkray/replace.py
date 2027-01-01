"""Swap a verified encode into the source's place, retaining the original.

ShrinkRay changes a file's bytes, never its identity: the path, the filename
and the set of files stay as they are. That is why the swap happens in this
module and not by writing into a second output directory - a library only gets
smaller when the verified output takes the original's place.

The library is sacred, so this module has no code path that deletes a source.
A swapped original is renamed aside and retained; the operator deletes it
manually when they are satisfied. The one `unlink` in this module (`_discard`)
removes a temporary file this module or its caller created (a staging copy, the
in-flight restore marker or the run's refused in-place output), never a source.

The swap is deliberately small and serial:

1. `stage` puts the encoded output next to the source, under a temp name: a
   rename on the same filesystem in place, a copy across filesystems or for
   the two-folder `--replace` form.
2. `swap` renames the source aside (the retained name), then renames the
   staged file into the source's path.

Both renames are same-directory `os.replace`/`os.rename` calls, so each one is
atomic on any POSIX or Windows filesystem. Between the two renames the source
path holds neither file - that window is what `recover` resolves: a crash
there leaves the original retained beside the empty source path, and recovery
renames it back.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shlex
import shutil
import stat
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

from shrinkray.logger import log_error

# the suffix of a retained original. Fixed, not configurable: it works on any
# mount, needs no configuration and is impossible to get wrong. The leading dot
# keeps it out of the way in a file listing, and ".shrinkray-" makes clear what
# put it there.
RETAINED_SUFFIX = ".shrinkray-original"

# the suffix of the in-flight copy next to the source. Distinct from the
# retained suffix so recovery can tell "staging was interrupted" from "the swap
# already happened".
STAGING_SUFFIX = ".shrinkray-staging"

# the suffix of the smaller version that `restore_original` puts aside when the
# operator restores a retained original (issue #776). A restore never deletes
# the file in the source's place: it keeps that file under this sibling name,
# distinct from the retained original it replaces.
RESTORE_ASIDE_SUFFIX = ".shrinkray-previous"

# the suffix of the in-flight restore marker: `restore_original` writes this
# sibling empty file before its two renames and removes it afterwards. A marker
# beside an empty source path with its retained original and restore aside is
# how recovery tells a restore stopped between its renames from an old aside
# left beside a later re-encode's retained original (issue #1034), without
# relying on filesystem timestamps (Windows exposes creation time as ctime and
# does not advance it on rename; some mounts behave the same).
RESTORE_MARKER_SUFFIX = ".shrinkray-restore"

# the name prefix of the in-place working directory created inside the library.
# One constant for the sites that create it and the predicate that recognises
# it (issues #237, #286), so the two cannot drift apart.
STAGING_DIR_PREFIX = ".shrinkray-"


class SwapError(RuntimeError):
    """A swap was refused or failed; the source is untouched."""


class RestoreError(RuntimeError):
    """Restoring a retained original was refused or failed.

    A failed restore puts the file that stood in the source's place back, so
    the library is left as it was found.
    """


@dataclass(frozen=True)
class SwapResult:
    """The outcome of a completed swap.

    Attributes:
        source_path: The path that now holds the encoded file.
        retained_path: Where the original was moved.
        size_before: The original's size in bytes.
        size_after: The new file's size in bytes.
    """

    source_path: Path
    retained_path: Path
    size_before: int
    size_after: int


def is_staging_path(path: Path, root: Path) -> bool:
    """Decides whether a path lives inside a staging directory or is a
    staging/retained sibling.

    The in-place working directory is created INSIDE the library (the swap's
    renames must stay same-filesystem), and the encode it holds is named like
    the movie it will become - so a scan or a watcher pass that does not skip
    it treats an in-flight or crashed run's output as a library movie
    (issue #237). The four suffixes cover the swap's own siblings (retained
    and staging), the restore aside (`.shrinkray-previous`, the smaller
    version a restore keeps) and the in-flight restore marker
    (`.shrinkray-restore`); the prefix covers the working directory. One
    predicate, shared by both walkers
    (`engine.scan.find_movies`, `engine.watch.find_new_movies`), so the two
    scans cannot drift apart again.

    The `.shrinkray-*` prefix check is scoped to the WALK ROOT (issue #286):
    only folders BELOW the root mark staging state. A library that lives
    below a folder named `.shrinkray-archive` (an ancestor above the root) is
    a library, not working state, and must stay visible. The root is
    required, so no caller can fall back to the absolute-path check that hid
    such a library.

    Args:
        path (Path): The candidate path.
        root (Path): The walk root; staging folders are recognised only
            BELOW it.

    Returns:
        bool: True when the path is ShrinkRay's own working state, never a
            library movie.
    """
    if path.name.endswith(
        (RETAINED_SUFFIX, STAGING_SUFFIX, RESTORE_ASIDE_SUFFIX, RESTORE_MARKER_SUFFIX)
    ):
        return True
    try:
        relative = path.relative_to(root)
    except ValueError:
        # not below the root: the root-scoped check cannot apply; the
        # sibling-suffix check above already ran
        return False
    return any(part.startswith(STAGING_DIR_PREFIX) for part in relative.parts)


def retained_path_for(source: Path) -> Path:
    """Returns the name a source's original is retained under.

    Args:
        source (Path): The library file.

    Returns:
        Path: The retained sibling path (source name + RETAINED_SUFFIX).
    """
    return source.with_name(source.name + RETAINED_SUFFIX)


def staging_path_for(source: Path) -> Path:
    """Returns the temp name the encoded output is staged under.

    The staging file lives in the source's own directory so the final rename is
    same-filesystem (an atomic rename, never a copy that could be interrupted
    half-way).

    Args:
        source (Path): The library file.

    Returns:
        Path: The staging sibling path (source name + STAGING_SUFFIX).
    """
    return source.with_name(source.name + STAGING_SUFFIX)


def restore_aside_path_for(source: Path) -> Path:
    """Returns the name the displaced file is kept under when an original is restored.

    Args:
        source (Path): The library file.

    Returns:
        Path: The sibling path for the file that stood in the source's place.
    """
    return source.with_name(source.name + RESTORE_ASIDE_SUFFIX)


def restore_marker_path_for(source: Path) -> Path:
    """Returns the name of the in-flight restore marker beside a source.

    Args:
        source (Path): The library file.

    Returns:
        Path: The sibling path `restore_original` writes while its renames run.
    """
    return source.with_name(source.name + RESTORE_MARKER_SUFFIX)


def resolve_restore_paths(path: Path) -> tuple[Path, Path]:
    """Accepts either the library file or its retained name for a restore.

    A library file held as a symbolic link is restored where the link leads:
    the scan and swap put the original beside the target (issue #896), so the
    source is the target path and its retained original is the target's
    sibling.

    Args:
        path (Path): The film's path or its `.shrinkray-original` sibling.

    Returns:
        tuple[Path, Path]: The resolved source path and its retained original
            path.

    Raises:
        RestoreError: The path is only a suffix, naming no file, or the film's
            symbolic link cannot be resolved.
    """
    if path.name.endswith(RETAINED_SUFFIX):
        name = path.name[: -len(RETAINED_SUFFIX)]
        if not name:
            raise RestoreError(f"'{path}' names no film to restore")
        film = path.with_name(name)
        try:
            source = swap_source_for(film)
        except (OSError, RuntimeError) as error:
            raise RestoreError(f"cannot resolve '{film}': {error}") from error
        return source, retained_path_for(source)
    try:
        source = swap_source_for(path)
    except (OSError, RuntimeError) as error:
        raise RestoreError(f"cannot resolve '{path}': {error}") from error
    return source, retained_path_for(source)


def swap_source_for(path: Path) -> Path:
    """Returns the path whose swap state belongs to a library path.

    A movie the library holds as a symbolic link is encoded at the file the
    link leads to (the scan resolves links), so the swap renames its siblings
    beside that target, not beside the link. Any other path is returned
    unchanged.

    Args:
        path (Path): A library path, as named by the operator or found in a folder.

    Returns:
        Path: The link's target for a symbolic link; `path` otherwise.

    Raises:
        OSError: The link could not be resolved.
        RuntimeError: The link leads to itself (Python before 3.13).
    """
    if not path.is_symlink():
        return path
    # stat first, as in `swap_behind_link`: from Python 3.13 `resolve()`
    # returns the loop's own path instead of raising, so the link loop must be
    # caught here to be reported as uninspectable rather than as missing
    with contextlib.suppress(FileNotFoundError):
        path.stat()
    return path.resolve()


def stage(output: Path, source: Path, *, move: bool = True) -> Path:
    """Puts a verified output next to its source, under the staging name.

    With `move` (the default, the in-place case: the working folder lies
    inside the library) and on the same filesystem the output is renamed, so
    the swap needs no second copy of the new version and cannot run out of
    space after the encode (issue #915). Across filesystems a rename is
    impossible (`EXDEV`) and the output is copied instead. `move=False` forces
    the copy (the two-folder `--replace` form keeps the output in its folder as
    the last copy while the swap runs). On the copy path the caller's output
    file stays where it is until the swap succeeds, so a failed copy cannot
    lose the encode. On the rename path the inode keeps the group and default
    ACL of the working folder it was created in, not those of the film's
    folder. Either way the file is flushed to disk before the swap proceeds
    (`os.fsync`): the kernel may still hold it in a write-back cache. The
    output must be a regular file, never a symlink that a rename would place
    into the library.

    Args:
        output (Path): The verified encoded file.
        source (Path): The library file the output will replace.
        move (bool): Whether the output may be renamed into place (True) or
            must be copied (False).

    Returns:
        Path: The staged copy's path.

    Raises:
        SwapError: If staging fails, the output is not a regular file, or the
            staged file is not the expected size.
    """
    staged = staging_path_for(source)
    try:
        info = output.lstat()
    except OSError as error:
        raise SwapError(f"could not stage the output next to the source: {error}") from error
    if not stat.S_ISREG(info.st_mode):
        raise SwapError(
            f"could not stage the output next to the source: '{output}' is not a regular file"
        )
    expected = info.st_size
    moving = move
    try:
        if moving:
            # flush the encode itself before its name can change: a rename
            # does not write the data back, so a power loss must not leave a
            # cut-off file
            with output.open("r+b") as handle:
                os.fsync(handle.fileno())
            try:
                os.replace(output, staged)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                moving = False
            else:
                # the rename moves the directory entry itself: check what
                # landed under the staging name, not only what was there before
                if not stat.S_ISREG(os.lstat(staged).st_mode):
                    _discard(staged)
                    raise SwapError(
                        "could not stage the output next to the source: "
                        f"'{output}' is not a regular file"
                    )
        if not moving:
            with output.open("rb") as src, staged.open("wb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
    except OSError as error:
        _discard(staged)
        raise SwapError(f"could not stage the output next to the source: {error}") from error
    actual = staged.stat().st_size if staged.exists() else -1
    if actual != expected:
        _discard(staged)
        raise SwapError(f"staged copy is {actual} bytes, expected {expected}")
    return staged


def swap(source: Path, staged: Path) -> Path:
    """Moves the original aside and the staged file into the source's path.

    Two same-directory renames, in this order:

    1. source -> retained name
    2. staged -> source

    A crash between them leaves the original under its retained name and the
    new file staged; `recover` resolves that state. A crash before the first
    rename leaves the source untouched. Between the two renames the source
    path holds neither file - that window is what `recover` exists to close.

    Args:
        source (Path): The library file to replace.
        staged (Path): The staged copy of the verified output.

    Returns:
        Path: The retained original's path.

    Raises:
        SwapError: If a rename fails. The source is restored when the first
            rename succeeded and the second did not.
    """
    retained = retained_path_for(source)
    if retained.exists():
        # a previous swap's original is still there: never overwrite it, the
        # operator has not reclaimed that space yet and it is their only copy
        raise SwapError(
            f"'{retained.name}' already exists; move or delete the retained "
            "original before swapping again"
        )
    # a marker left by a restore that crashed after its second rename would
    # otherwise make a later retained original and old aside look like an
    # interrupted restore (issue #1034); the folder slot serializes swap and
    # restore, so a marker beside a present source is orphaned (an absent
    # source keeps its marker for recovery, and the rename below fails)
    if os.path.exists(source) and not _discard_restore_marker(source):
        raise SwapError(
            f"'{restore_marker_path_for(source).name}' could not be removed; move or "
            "delete it before swapping again"
        )
    try:
        os.rename(source, retained)
    except OSError as error:
        raise SwapError(f"could not move the original aside: {error}") from error
    try:
        os.rename(staged, source)
    except OSError as error:
        # put the original back: the source path must never be left empty
        try:
            os.rename(retained, source)
        except OSError as restore_error:
            log_error(
                f"swap left '{source.name}' missing: restore failed "
                f"({restore_error}); the original is at '{retained}'"
            )
            raise SwapError(
                f"could not move the new file into place ({error}); the original is at '{retained}'"
            ) from error
        raise SwapError(f"could not move the new file into place: {error}") from error
    return retained


def _discard(
    path: Path,
    *,
    on_error: Callable[[OSError], None] | None = None,
) -> bool:
    """Removes a temporary file this module or its caller created for a swap or a restore.

    Never a source: only a staging path, the in-flight restore marker or the
    run's own refused in-place output.

    Args:
        path (Path): The temporary file to remove.
        on_error (Callable[[OSError], None] | None): Called with the error
            instead of logging it when the file cannot be removed (the caller
            words its own message).

    Returns:
        bool: True when the file is gone; False when it could not be removed
        (the error is logged, or passed to `on_error`). `stage` raises its own
        error either way; `recover` must not report a discard that did not
        happen.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        if on_error is None:
            log_error(f"could not remove the temporary file '{path}': {error}")
        else:
            on_error(error)
        return False
    return True


def _discard_restore_marker(source: Path) -> bool:
    """Removes a restore's in-flight marker if one is left beside a source.

    The marker only qualifies an interrupted restore while the restore is
    stopped between its renames; once the source is back (or a later swap
    starts), a marker left by a crash after the second rename would make a
    later retained original and old aside look like one (issue #1034).

    Args:
        source (Path): The library file.

    Returns:
        bool: True when no marker remains; False when it could not be removed
            (the error is logged).
    """
    return _discard(restore_marker_path_for(source))


def _marker_left_message(source: Path, *, restored: bool) -> str:
    """Words a restore marker that could not be removed (the error is logged above).

    Args:
        source (Path): The library file.
        restored (bool): Whether the original was just put back at the source
            path.

    Returns:
        str: The message the caller raises.
    """
    marker = restore_marker_path_for(source)
    if restored:
        return (
            f"the original was restored, but the restore marker '{marker}' could "
            "not be removed (logged above)"
        )
    return f"the restore marker '{marker}' could not be removed (logged above)"


def discard_refused_output(source: Path, output: Path, staged: Path | None = None) -> None:
    """Releases a declined in-place swap's encode so it does not hold space (issue #915).

    While the source stands the refused encode has no value left: the staging
    file `stage` made beside the source (whether it moved the output there on
    one filesystem or copied it) and the encode in the run's working folder
    are discarded, so the films after it get the space. The source is never
    touched.

    When the source vanished before the swap the encode may be its last copy:
    the staging file and the output are left alone. Beside the empty path
    `recover` either restores the retained original (a restore failed) or
    refuses to discard a staging-only copy (`StagingOnly`, issue #774 round 7).

    Args:
        source (Path): The library file the swap was for.
        output (Path): The verified encoded file.
        staged (Path | None): The staging file `stage` returned, or None when
            staging itself failed.
    """
    try:
        present = source.exists()
    except OSError:
        return
    if not present:
        return  # the encode may be the last copy of a vanished source
    if staged is not None and staged != output:
        _discard(staged)
    _discard(output)


class StagingOnly(RuntimeError):
    """The source path is empty and only its staging copy remains.

    Recovery never decides this state: the staging copy may be the file's only
    content. The message is `staging_only_reason`'s, telling the operator what
    to inspect and rename by hand.
    """


def _stat_or_missing(path: Path) -> os.stat_result | None:
    """Returns a path's stat, or None when it is missing or uninspectable as absent.

    Args:
        path (Path): The path to inspect.

    Returns:
        os.stat_result | None: The stat, or None when the path is missing, is
        a link that leads nowhere, or has a name too long for the filesystem
        to hold; other errors propagate.

    Raises:
        OSError: The path exists but cannot be inspected.
    """
    try:
        return path.stat()
    except OSError as error:
        # too long: the retained suffix is one byte longer than the staging
        # one, so a staging copy can exist where no original can be retained
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
            return None
        raise


def _is_present(path: Path) -> bool:
    """Tells whether a path holds a file, or raises when that cannot be read.

    `Path.exists` answers differently by Python version: up to 3.13 it raises
    for a file in a folder that may not be entered, from 3.14 it says False.
    Recovery must not take "cannot be read" for "empty" on any of them.

    Args:
        path (Path): The path to inspect.

    Returns:
        bool: True when it exists; False when it is missing, is a link that
        leads nowhere, or has a name too long for the filesystem to hold.

    Raises:
        OSError: The path cannot be inspected.
    """
    return _stat_or_missing(path) is not None


def _is_regular_file(path: Path) -> bool:
    """Tells whether a path itself holds a regular file, or raises when that cannot be read.

    Inspected with `os.lstat` like the restore's other file inputs, so a
    symbolic link at the path is not taken for the regular file it leads to
    (the restore marker is only ever created as one).

    Args:
        path (Path): The path to inspect.

    Returns:
        bool: True when the path is a regular file; False when it is missing,
        a symbolic link, too long for the filesystem, or another kind of entry
        such as a directory.

    Raises:
        OSError: The path cannot be inspected.
    """
    try:
        info = os.lstat(path)
    except OSError as error:
        # too long: no restore marker can exist at this name
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
            return False
        raise
    return stat.S_ISREG(info.st_mode)


def _presence(sources: list[Path]) -> dict[Path, bool | OSError]:
    """Looks at each source's path, keeping an error as that source's answer.

    Args:
        sources (list[Path]): The sources of one folder.

    Returns:
        dict[Path, bool | OSError]: Whether each holds a file, or why that
            could not be read.
    """
    found: dict[Path, bool | OSError] = {}
    for source in sources:
        try:
            found[source] = _is_present(source)
        except OSError as error:
            found[source] = error
    return found


def swap_interrupted(source: Path) -> bool:
    """Tells whether a source is in the between-the-renames state.

    Args:
        source (Path): The library file.

    Returns:
        bool: True when its path is empty while its retained original and
        its staging copy are both beside it - the state `recover` restores.
    """
    # os.path.exists for the retained name: up to Python 3.13 Path.exists
    # raises for one too long for the filesystem (`_is_present`)
    return (
        not source.exists()
        and os.path.exists(retained_path_for(source))
        and staging_path_for(source).exists()
    )


def swap_leftover(source: Path) -> bool:
    """Tells whether a kept original or a staging copy stands beside a source.

    Args:
        source (Path): The library file.

    Returns:
        bool: True when a source whose path is empty may still be put back.
    """
    return os.path.lexists(retained_path_for(source)) or os.path.lexists(staging_path_for(source))


def place_is_empty(source: Path) -> bool | None:
    """Tells whether a source's place is empty now, where the disk can say it.

    Args:
        source (Path): The library file.

    Returns:
        bool | None: False when something stands there; True when nothing does
            and its original or a staging copy is beside it. None otherwise: a
            folder that is gone or unreadable looks like a file that is.
    """
    try:
        source.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return True if swap_leftover(source) else None
    except OSError:
        return None
    return False


def staging_only(source: Path) -> bool:
    """Tells whether a source's path is empty with only its staging copy left.

    Args:
        source (Path): The library file.

    Returns:
        bool: True for the state recovery never decides (`StagingOnly`).
    """
    return (
        not source.exists()
        and staging_path_for(source).exists()
        # os.path.exists: as in `swap_interrupted`
        and not os.path.exists(retained_path_for(source))
    )


def staging_only_reason(source: Path) -> str:
    """Words the staging-only state for the operator (one wording everywhere).

    Args:
        source (Path): The library file whose path is empty.

    Returns:
        str: What remains, why it is left alone, and the manual step.
    """
    return (
        "the source path is empty and only a staging copy remains; it may be the "
        f"file's only content - inspect '{staging_path_for(source)}' and rename it to "
        f"'{source}' by hand if complete"
    )


def restore_interrupted(source: Path) -> bool:
    """Tells whether a restore stopped between its two renames.

    A staging copy beside the retained original means `recover` takes the
    interrupted-swap branch first (restores the original and discards the
    staging copy), whatever an older restore-aside file says, so the state is
    not a restore interrupted between its renames (issue #776 review). The
    state is only an interrupted restore when `restore_original`'s in-flight
    marker is still beside it (issue #1034): an old aside left beside a later
    re-encode's retained original has no marker and is not taken for one. The
    marker counts only as a regular file (it is only ever created as one), so
    a directory at that name is not taken for one either.

    Args:
        source (Path): The library file.

    Returns:
        bool: True when its path is empty while the in-flight restore marker,
            its retained original and the smaller version put aside by
            `restore_original` are all beside it, and no staging copy is
            present.

    Raises:
        OSError: A sibling exists but cannot be inspected.
    """
    return (
        _is_regular_file(restore_marker_path_for(source))
        and not _is_present(source)
        and not _is_present(staging_path_for(source))
        and _is_present(retained_path_for(source))
        and _is_present(restore_aside_path_for(source))
    )


def _regular_or_missing(path: Path, *, what: str) -> os.stat_result | None:
    """Returns a regular file's lstat, None when absent, refusing other kinds.

    Args:
        path (Path): The path to inspect.
        what (str): The role in the restore, for the error message.

    Returns:
        os.stat_result | None: The lstat, or None when the path is missing.

    Raises:
        RestoreError: The path is a folder, a symbolic link or another
            non-regular kind, or cannot be inspected.
    """
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise RestoreError(f"could not inspect {what} '{path}': {error}") from error
    if not stat.S_ISREG(info.st_mode):
        raise RestoreError(f"{what} '{path}' is not a regular file; refusing to restore it")
    return info


def retained_recover_command(folder: Path, *, windows: bool = os.name == "nt") -> str:
    """Spells the `retained recover` command for one folder, ready to paste.

    A library path carries anything a file name may (`$`, a backtick, quotes,
    spaces), and a command wrapped in plain double quotes expands `$` and
    backticks in a POSIX shell and in PowerShell, so the operator would run
    it against another folder (issue #774 round 10).

    Args:
        folder (Path): The folder to recover.
        windows (bool): Quote for PowerShell (single quotes, every embedded
            single-quote character doubled) instead of a POSIX shell
            (`shlex.quote`); the host's shell by default.

    Returns:
        str: The full command line.
    """
    return f"shrinkray retained recover --dir {_shell_quoted(folder, windows=windows)}"


def retained_restore_command(path: Path, *, windows: bool = os.name == "nt") -> str:
    """Spells the `retained restore` command for one film, ready to paste.

    Like `retained_recover_command`, the path is quoted for the host's shell:
    a film name can carry quotes, spaces, `;`, `#` or a dollar sign, and an
    unquoted suggestion would break or run something else when pasted (issue
    #776 review).

    Args:
        path (Path): The film's path.
        windows (bool): Quote for PowerShell instead of a POSIX shell; the
            host's shell by default.

    Returns:
        str: The full command line.
    """
    return f"shrinkray retained restore {_shell_quoted(path, windows=windows)}"


_POWERSHELL_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def _shell_quoted(path: Path, *, windows: bool) -> str:
    """Quotes one path as a single literal shell argument.

    Args:
        path (Path): The path.
        windows (bool): PowerShell single quotes instead of `shlex.quote`.

    Returns:
        str: The quoted argument.
    """
    text = str(path)
    if not windows:
        return shlex.quote(text)
    # PowerShell ends a single-quoted string at any of these five quote
    # characters, not only `'`, and reads each one doubled as itself; a name
    # with a typographic apostrophe otherwise broke the command (#774 round 17)
    for quote in _POWERSHELL_SINGLE_QUOTES:
        text = text.replace(quote, quote * 2)
    return f"'{text}'"


def check_restore(source: Path, *, expected: os.stat_result | None = None) -> os.stat_result:
    """Checks that a restore may run and returns the retained original's stat.

    Nothing is renamed or recorded. Refuses a missing or non-regular retained
    original, a retained original whose size or mtime no longer matches the
    stat recorded for the restore (`expected`), a source path holding
    something other than a regular file, and an occupied aside name while a
    source is present, so a refused restore never changes a file or the kept
    record; called before the folder is claimed, it refuses without creating a
    missing parent folder (issue #776 review).

    Args:
        source (Path): The resolved library file.
        expected (os.stat_result | None): The retained original's stat when the
            restore's kept record was written, or None when no identity was
            recorded.

    Returns:
        os.stat_result: The retained original's lstat (size and mtime).

    Raises:
        RestoreError: The restore cannot run; the source is untouched.
    """
    retained = retained_path_for(source)
    original = _regular_or_missing(retained, what="the retained original")
    if original is None:
        raise RestoreError(f"no retained original at '{retained}'")
    if expected is not None and (
        original.st_size != expected.st_size or original.st_mtime != expected.st_mtime
    ):
        raise RestoreError(
            f"the retained original '{retained}' changed while the restore was starting; "
            "nothing was changed. Check that nothing else is writing it, then run "
            f"{retained_restore_command(source)} again to restore its current contents."
        )
    if _regular_or_missing(source, what="the file at the source path") is not None:
        aside = restore_aside_path_for(source)
        if _is_present(aside):
            raise RestoreError(
                f"'{aside.name}' already exists; move or delete it before restoring '{source.name}'"
            )
    return original


def _write_restore_marker(source: Path) -> None:
    """Records beside a source that its restore is about to rename it.

    The empty marker exists before the first rename and stays until the
    restore completes or rolls back, so a crash between the renames is
    recognisable without filesystem timestamps (issue #1034). Like the rest
    of this module's working files and renames, its directory entry is not
    fsynced: after a power cut on a filesystem that does not order metadata
    writes the marker can be lost while a rename persists, leaving `source
    missing with its original retained`, which `shrinkray retained restore`
    completes.

    Args:
        source (Path): The resolved library file.

    Raises:
        RestoreError: The marker could not be created; the source is untouched.
    """
    marker = restore_marker_path_for(source)
    failures: list[OSError] = []
    if not _discard(marker, on_error=failures.append):
        error = failures[0]
        cause = error.strerror or str(error)
        if error.errno in (errno.EISDIR, errno.ENOTEMPTY):
            raise RestoreError(
                f"could not start the restore: '{marker}' is in the way ({cause}); "
                "move it away and try again"
            )
        raise RestoreError(
            f"could not start the restore: the restore marker '{marker}' could not be "
            f"removed ({cause}); remove it and try again"
        )
    try:
        # O_EXCL: a link or file that appears where the marker goes is refused,
        # never opened and truncated (a crash-left marker was removed above)
        descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as error:
        cause = error.strerror or str(error)
        if error.errno == errno.ENOSPC:
            raise RestoreError(
                f"could not start the restore: the restore marker '{marker}' could not be "
                f"written ({cause}); free some space and try again"
            ) from error
        if error.errno == errno.EEXIST:
            raise RestoreError(
                f"could not start the restore: '{marker}' is in the way ({cause}); "
                "move it away and try again"
            ) from error
        raise RestoreError(
            f"could not start the restore: the restore marker '{marker}' could not be "
            f"written ({cause})"
        ) from error
    os.close(descriptor)


def restore_original(source: Path, *, expected: os.stat_result | None = None) -> Path | None:
    """Puts the retained original back, keeping the displaced file beside it.

    Never deletes a source file: a file in the source's place is renamed to
    `restore_aside_path_for(source)` before the retained original takes the
    path. Before the renames the restore writes its in-flight marker
    (`restore_marker_path_for`), so a crash between the two renames leaves
    `restore_interrupted(source)` - `recover` (and a repeated restore)
    completes it. The marker is removed when the restore finishes or rolls
    back. A refused second rename puts the displaced file back and raises.

    The validation runs here, next to the renames, every time: a caller's
    earlier check cannot see a file that appears in the meantime (the aside
    name, a non-regular retained original, or one whose size or mtime no
    longer matches `expected`, the stat its kept record was written for),
    and `os.rename(source, aside)` would overwrite a file at the aside name
    on POSIX (issue #776 review, #1038).

    Args:
        source (Path): The resolved library file.
        expected (os.stat_result | None): The retained original's stat when
            the restore's kept record was written, or None when no identity
            was recorded.

    Returns:
        Path | None: Where the displaced file was kept, or None when the source
            path was already empty.

    Raises:
        RestoreError: No regular retained original exists, the source or
            retained path is not a regular file, the retained original
            changed after its keep record was written, the aside name is
            occupied, the restore marker cannot be created or removed, or a
            rename failed. The source is left as it was found, except that the
            original may have been put back when only the marker cleanup
            failed.
    """
    check_restore(source, expected=expected)
    retained = retained_path_for(source)
    aside = restore_aside_path_for(source)
    aside_exists = _is_present(aside)
    if not _is_present(source):
        try:
            os.rename(retained, source)
        except OSError as error:
            raise RestoreError(f"could not put the original back: {error}") from error
        if not _discard_restore_marker(source):
            raise RestoreError(_marker_left_message(source, restored=True))
        return aside if aside_exists else None
    _write_restore_marker(source)
    try:
        os.rename(source, aside)
    except OSError as error:
        if not _discard_restore_marker(source):
            raise RestoreError(
                f"could not move '{source.name}' aside: {error}; "
                f"{_marker_left_message(source, restored=False)}"
            ) from error
        raise RestoreError(f"could not move '{source.name}' aside: {error}") from error
    try:
        os.rename(retained, source)
    except OSError as error:
        try:
            os.rename(aside, source)
        except OSError as restore_error:
            # lazy: db imports this module for its swap helpers
            from shrinkray.db import escaped_text

            log_error(
                f"restore left '{escaped_text(source.name)}' missing: putting it back failed "
                f"({escaped_text(str(restore_error))}); it is at '{escaped_text(str(aside))}' "
                f"and the original at '{escaped_text(str(retained))}'"
            )
            raise RestoreError(
                f"could not put the original back ({error}); the file that was in its "
                f"place is at '{aside}' and the original at '{retained}'"
            ) from error
        if not _discard_restore_marker(source):
            raise RestoreError(
                f"could not put the original back: {error}; "
                f"{_marker_left_message(source, restored=False)}"
            ) from error
        raise RestoreError(f"could not put the original back: {error}") from error
    if not _discard_restore_marker(source):
        raise RestoreError(_marker_left_message(source, restored=True))
    return aside


def swap_behind_link(link: Path) -> Path | None:
    """Finds the swap state a symbolic link leads to.

    Args:
        link (Path): A symbolic link to a file.

    Returns:
        Path | None: The source whose folder holds a staging copy - an
            interrupted swap, a staging-only state, or an orphaned staging
            copy beside a present source - or None when no swap state is
            known there.

    Raises:
        OSError: The link or its target could not be inspected.
        RuntimeError: The link leads to itself (Python before 3.13).
    """
    # stat, not exists: it tells a missing target from one that cannot be
    # inspected on every Python version
    with contextlib.suppress(FileNotFoundError):
        link.stat()
    target = link.resolve()
    # `_is_present`, not `Path.exists`: the staging name can exceed NAME_MAX
    # when the target's name is near the limit, and up to Python 3.13
    # `Path.exists` raises ENAMETOOLONG there
    return target if _is_present(staging_path_for(target)) else None


def unchecked_link_reason(error: OSError | RuntimeError) -> str:
    """Words why a symbolic link could not be checked for an interrupted swap.

    The caller names the link path; the reason does not repeat it and says
    what the operator can do about it.

    Args:
        error (OSError | RuntimeError): What inspecting the link raised.

    Returns:
        str: The reason after the link path, ending with the manual step.
    """
    if isinstance(error, RuntimeError) or (
        isinstance(error, OSError) and error.errno == errno.ELOOP
    ):
        why = "the link leads to itself"
    elif isinstance(error, OSError) and error.errno in (errno.EACCES, errno.EPERM):
        why = "permission denied reaching its target"
    else:
        why = (error.strerror if isinstance(error, OSError) else None) or (
            "the link could not be inspected"
        )
    return (
        f"was not checked for an interrupted swap: {why}; "
        "fix the link or its target folder's permissions, or remove the link, "
        "and run recovery again"
    )


def _unchecked_entry_reason(error: OSError) -> str:
    """Words why an entry whose kind could not be read was not checked.

    On a filesystem that does not report the entry kind, `DirEntry.is_dir`
    and `DirEntry.is_symlink` stat, so a folder that can be listed but not
    searched raises for every entry. The entry is not known to be a link, so
    the reason does not call it one and points at the folder's permissions.

    Args:
        error (OSError): What reading the entry's kind raised.

    Returns:
        str: The reason after the entry path, ending with the manual step.
    """
    why = error.strerror or "could not inspect the entry"
    return (
        f"was not checked for an interrupted swap: could not inspect the entry ({why}); "
        "check the folder's permissions and run recovery again"
    )


def recover(source: Path) -> str:
    """Resolves an interrupted swap in one source's directory.

    The states a crash can leave, and what each means:

    - source present, no staging: nothing happened (including a completed
      restore whose displaced file is kept beside it); an orphaned in-flight
      restore marker beside the source is removed.
    - source present AND retained present: the swap never started (or a
      previous one completed and the operator kept the original).
    - source absent, retained present, staging present: the first rename
      succeeded and the second did not. Restore the original: an interrupted
      swap must not lose a source, and the staged file was never verified
      as being in place.
    - source absent, retained present, aside present with the in-flight
      restore marker: a restore stopped between its two renames. Put the
      original back, remove the marker and keep the aside file (it is the
      displaced smaller version, never discarded).
    - source absent, retained present, aside present without the marker: the
      aside is left from an earlier restore and the retained original from a
      later re-encode whose new file is gone (issue #1034). It is reported
      like the missing-source state below; the original is not renamed back
      over a deliberate delete.
    - source absent, retained present, no staging: the second rename
      succeeded but the ledger row is missing. Report it so the caller can
      record it; the library is consistent either way.
    - staging present, no source, no retained: never left by ShrinkRay's
      own swap (`stage` runs only while the source exists, and `swap`'s
      first rename creates the retained original), so something outside
      removed a file - most likely the retained original, deleted after a
      crash between the renames. The staging copy is then the complete,
      size-verified encode and possibly the only bytes left for that path:
      it is never discarded (`StagingOnly`, issue #774 round 7).
    - a restore marker alone, or beside a present source: an orphan from a
      restore that crashed before its first rename or after its second, or
      before removing the marker; the marker is removed and reported.

    Args:
        source (Path): The library file.

    Returns:
        str: A short description of the state found ("clean" when the
        directory holds no interrupted swap).

    Raises:
        OSError: The files could not be inspected, a rename failed (the
            message names the rename to do by hand), or the restore marker or
            staging copy could not be removed (the message says whether the
            original was restored first).
        StagingOnly: The source path is empty and only a staging copy
            remains; nothing was touched.
    """
    retained = retained_path_for(source)
    staged = staging_path_for(source)
    aside = restore_aside_path_for(source)
    source_exists = _is_present(source)
    retained_exists = _is_present(retained)
    staged_exists = _is_present(staged)
    aside_exists = _is_present(aside)
    marker_exists = _is_present(restore_marker_path_for(source))
    # a marker beside a present source is an orphan from a restore that
    # finished before removing it (or never reached its first rename)
    if source_exists and marker_exists and not _discard_restore_marker(source):
        raise OSError(_marker_left_message(source, restored=False))
    if source_exists and not staged_exists:
        if marker_exists:
            return "discarded an orphaned restore marker"
        return "clean"
    if source_exists and staged_exists:
        if not _discard(staged):
            raise OSError(f"the staging copy '{staged}' could not be removed (logged above)")
        return "discarded an orphaned staging copy"
    if retained_exists and staged_exists:
        try:
            os.rename(retained, source)
        except OSError as error:
            # the one step that puts the file back: name it, so the operator
            # can do it by hand when it is refused (issue #774 round 24)
            raise OSError(f"{error}; rename '{retained}' back to '{source}' by hand") from error
        if not _discard_restore_marker(source):
            raise OSError(_marker_left_message(source, restored=True))
        if not _discard(staged):
            raise OSError(
                f"original restored, but the staging copy '{staged}' could not be "
                "removed (logged above)"
            )
        return "restored the original"
    if retained_exists and aside_exists and restore_interrupted(source):
        try:
            os.rename(retained, source)
        except OSError as error:
            raise OSError(f"{error}; rename '{retained}' back to '{source}' by hand") from error
        if not _discard_restore_marker(source):
            raise OSError(_marker_left_message(source, restored=True))
        return "restored the original"
    if staged_exists:
        if not _discard_restore_marker(source):
            raise OSError(_marker_left_message(source, restored=False))
        raise StagingOnly(staging_only_reason(source))
    if retained_exists:
        if not _discard_restore_marker(source):
            raise OSError(_marker_left_message(source, restored=False))
        return "source missing with its original retained"
    if not _discard_restore_marker(source):
        raise OSError(_marker_left_message(source, restored=False))
    if marker_exists:
        return "discarded an orphaned restore marker"
    return "clean"


@dataclass(frozen=True)
class ClaimRefused:
    """Why a folder's encode slot could not be held for its recovery.

    Attributes:
        reason: The lock module's message (names a live holder when there
            is one).
        live_holder: True when a running encoder holds the slot and will
            release it; False when the slot cannot be taken here at all (the
            lock cannot be created or inspected), so waiting cannot help.
    """

    reason: str
    live_holder: bool


# holds one folder's encode slot around the recovery of its swaps, yielding
# None when held or why it could not be (`engine.lock.try_encode_slot`;
# passed in because this module sits below the engine and may not import it)
FolderClaim = Callable[[Path], AbstractContextManager[ClaimRefused | None]]


@dataclass(frozen=True)
class RecoveryReport:
    """What one recovery pass did, and what it left alone and why.

    Attributes:
        resolved: source path => what recovery did for it ("restored the
            original", "discarded an orphaned staging copy").
        held: folder path => the live encoder holding its slot; its swaps
            were left untouched, and that holder recovers them when it takes
            the slot next (`engine.lock.guard_encodes`).
        held_staged: folder path => the staging file names a retry is limited
            to when the folder was listed for a file link outside the walked
            tree only; a held folder absent here is retried as a whole.
        failed: source path => what stopped its recovery (a refused rename,
            named as the step to do by hand; a staging copy that could not be
            removed; a folder whose slot cannot be taken at all; a file
            that could not be inspected).
        unreadable: folder path => why it could not be listed; the walk went
            on past it, and a swap inside it was not seen.
        unchecked: entry path => why it could not be inspected or resolved and
            checked for an interrupted swap (a link that cannot be followed,
            or an entry whose kind could not be read); its target's state is
            unknown.
        outside: source path => why it was left alone without being written (a
            linked target whose folder is outside the allowed roots the caller
            passed); the operator restores it by naming its folder.
        restored: the sources whose path was empty before the recovery and
            holds a file after it.
        left_empty: the sources whose path is still empty after the pass,
            whichever of the outcomes above says why. One that could not be
            inspected is not known to be empty and is in `failed` only.
    """

    resolved: dict[str, str] = field(default_factory=dict)
    held: dict[str, str] = field(default_factory=dict)
    held_staged: dict[str, list[str]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    unreadable: dict[str, str] = field(default_factory=dict)
    unchecked: dict[str, str] = field(default_factory=dict)
    outside: dict[str, str] = field(default_factory=dict)
    restored: list[Path] = field(default_factory=list)
    left_empty: list[Path] = field(default_factory=list)


def _sources_for(folder: Path, names: list[str]) -> list[Path]:
    """Maps staging, restore-aside and restore-marker siblings to their source files, once each.

    Args:
        folder (Path): The folder holding the siblings.
        names (list[str]): Their file names.

    Returns:
        list[Path]: Each source path once, in the order first named.
    """
    sources: list[Path] = []
    for name in names:
        if name.endswith(STAGING_SUFFIX):
            source = folder / name[: -len(STAGING_SUFFIX)]
        elif name.endswith(RESTORE_ASIDE_SUFFIX):
            source = folder / name[: -len(RESTORE_ASIDE_SUFFIX)]
        elif name.endswith(RESTORE_MARKER_SUFFIX):
            source = folder / name[: -len(RESTORE_MARKER_SUFFIX)]
        else:
            continue
        if source not in sources:
            sources.append(source)
    return sources


def _recover_staged(folder: Path, staged_names: list[str], report: RecoveryReport) -> None:
    """Recovers the swaps of one folder whose slot the caller holds.

    Args:
        folder (Path): The folder.
        staged_names (list[str]): Its staging, restore-aside or restore-marker
            sibling names.
        report (RecoveryReport): Where each outcome is recorded.
    """
    for source in _sources_for(folder, staged_names):
        try:
            outcome = recover(source)
        except StagingOnly as refusal:
            report.failed[str(source)] = f"left alone: {refusal}"
            continue
        except OSError as error:
            report.failed[str(source)] = f"recovery stopped: {error}"
            continue
        if outcome != "clean":
            report.resolved[str(source)] = outcome


def _is_recovery_sibling(folder: Path, name: str) -> bool:
    """Whether a file name marks work `recover` must resolve.

    A staging file and a restore marker always do: a marker either qualifies
    an interrupted restore or is left orphaned beside a present source by a
    restore that crashed after its second rename, and `recover` removes it
    (issue #1034). A restore-aside sibling marks work only for an interrupted
    restore (its source path is empty and the original is still retained): a
    completed restore keeps that sibling beside a present source and needs no
    recovery walk (issue #776).

    Args:
        folder (Path): The folder holding the file.
        name (str): The file name.

    Returns:
        bool: True when recovery has work for it.
    """
    if name.endswith((STAGING_SUFFIX, RESTORE_MARKER_SUFFIX)):
        return True
    if name.endswith(RESTORE_ASIDE_SUFFIX):
        return restore_interrupted(folder / name[: -len(RESTORE_ASIDE_SUFFIX)])
    return False


def _staged_names_in(folder: Path, report: RecoveryReport) -> list[str]:
    """Lists the recovery siblings directly in one folder that need recovery.

    An entry whose kind or recovery state cannot be inspected is recorded in
    `report.unchecked` and the folder's other siblings are still listed
    (issue #1034 review).

    Args:
        folder (Path): The folder (not walked below).
        report (RecoveryReport): Where an uninspectable entry is recorded.

    Returns:
        list[str]: The staging, restore-marker and interrupted-restore file
        names, sorted.

    Raises:
        OSError: The folder cannot be listed.
    """
    names: list[str] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.endswith(
                (STAGING_SUFFIX, RESTORE_ASIDE_SUFFIX, RESTORE_MARKER_SUFFIX)
            ):
                continue
            try:
                is_dir = entry.is_dir()
            except OSError as error:
                try:
                    is_link = entry.is_symlink()
                except OSError:
                    is_link = False
                report.unchecked[str(folder / entry.name)] = (
                    unchecked_link_reason(error) if is_link else _unchecked_entry_reason(error)
                )
                continue
            if is_dir:
                continue
            try:
                if not _is_recovery_sibling(folder, entry.name):
                    continue
            except OSError as error:
                report.unchecked[str(folder / entry.name)] = _unchecked_entry_reason(error)
                continue
            names.append(entry.name)
    return sorted(names)


def recover_folder(folder: Path) -> RecoveryReport:
    """Resolves the interrupted swaps directly in one folder (not below it).

    The caller must hold the folder's encode slot: `engine.lock.guard_encodes`
    calls this on taking it, so whichever run takes a folder next - the
    watcher reclaiming a crashed run's stale lock for another file there, a
    job, a CLI encode - first puts back what the crash left (issue #774
    round 4, finding 1), before it stages anything of its own.

    Args:
        folder (Path): The folder whose slot the caller holds.

    Returns:
        RecoveryReport: What was resolved and failed, by full path; a folder
        that cannot be listed is in `unreadable`.
    """
    report = RecoveryReport()
    try:
        names = _staged_names_in(folder, report)
    except OSError as error:
        report.unreadable[str(folder)] = f"could not be read: {error}"
        return report
    _recover_staged(folder, names, report)
    return report


def recover_directory(
    directory: Path,
    *,
    claim_folder: FolderClaim,
    allowed_roots: Sequence[Path] | None = None,
) -> RecoveryReport:
    """Resolves every interrupted swap under one directory.

    Walks the tree recursively (issue #774): a library is one folder per
    title, so a walk of the root's own files alone would leave every
    interrupted swap below it unresolved - exactly the state boot recovery
    exists to repair. The walk applies the scan's dot-directory rule (issue
    #439, `engine.scan.find_movies`), scoped to the walk root: a dot-directory
    below the root (a snapshot, a backup, ShrinkRay's own `.shrinkray-*`
    working directory) is never entered, because no discovery-driven swap
    happens inside one. A swap there (an explicitly named one-shot file) is
    recovered by naming that folder itself as the directory.

    A file held as a symbolic link is recovered where the link leads (issue
    #896): the swap's siblings are beside the target, so the target's folder
    is claimed and the linked source recovered there, even when the target
    lies outside the walk or in a dot-directory the walk skips. A folder the
    walk itself covers is recovered once, and a target folder outside the walk
    is recovered for the linked source only - also when its folder is held and
    listed for the boot retry (`held_staged`).

    When `allowed_roots` is given (the resident app's boot walk passes the
    roots it was given), a link whose target folder lies outside all of them
    is not followed for writing: its source is recorded in `outside` instead,
    for the operator to restore with `shrinkray retained recover --dir`.
    Without it - an operator-named CLI folder - the link is followed wherever
    it leads.

    Each folder is recovered under its encode slot (`claim_folder`): the
    swap's siblings belong to a running stage or swap while one holds the
    folder, and discarding its staging copy or restoring its original
    mid-swap would destroy work or a file. A held folder is left alone and
    reported; its holder recovers it on taking the slot (`recover_folder`).
    A folder whose slot cannot be taken at all (a lock that cannot be
    inspected, a stale one that cannot be taken) has no holder to wait for:
    its sources are reported as failed. A folder whose lock file can be
    neither created nor found (a full disk, a read-only folder) has no
    encoder in it, so `engine.lock.try_encode_slot` lets its recovery run
    without the slot (issue #774 round 24); in a read-only folder the rename
    is then refused, and the failure names the rename to do by hand.
    One failure - an unreadable folder, a rename the filesystem refuses, a
    staging copy that cannot be removed - is reported with its path and the
    walk goes on, so one bad folder never strands the swaps after it.

    Args:
        directory (Path): The directory to inspect.
        claim_folder (FolderClaim): Holds a folder's encode slot for the
            recovery of its swaps (`engine.lock.try_encode_slot`).
        allowed_roots (Sequence[Path] | None): When given, the roots a linked
            target folder must lie inside to be recovered (the boot walk).

    Returns:
        RecoveryReport: What was resolved, held, failed, unchecked, outside
        and unreadable, by full path.
    """
    report = RecoveryReport()
    if not _can_walk(directory, report):
        return report
    for folder, staged_names, linked_only in _walk_recovery(directory, report, allowed_roots):
        _recover_under_claim(folder, staged_names, claim_folder, report, linked_only=linked_only)
    return report


def _can_walk(directory: Path, report: RecoveryReport) -> bool:
    """Tells whether a walk's root is a folder, recording why it cannot be read.

    Not `Path.is_dir`: up to Python 3.13 it raises for a folder that cannot be
    reached (no permission), from 3.14 it says False without a word.

    Args:
        directory (Path): The directory to walk.
        report (RecoveryReport): Where an unreadable root is recorded.

    Returns:
        bool: True for a folder; False when there is none or it is unreadable.
    """
    try:
        return stat.S_ISDIR(directory.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        report.unreadable[str(directory)] = f"could not be read: {error}"
        return False


def _same_folder(left: Path, right: Path) -> bool:
    """Tells whether two paths name the same folder by filesystem identity.

    `os.stat` and `os.path.samestat` ask the filesystem, so two spellings match
    only when this filesystem treats them as the same entry: case on Windows
    and default macOS volumes, Unicode normalisation on default macOS volumes,
    and not sibling names NTFS keeps apart (for example NFC and NFD spellings,
    or `ß` and `ss`). When either path cannot be stat'ed, or the filesystem
    reports no inode number (`st_ino == 0`, as some FAT/exFAT, SMB and FUSE
    mounts do) so identity cannot be compared, both real paths are compared
    with `os.path.normcase` only, which folds case on Windows and nothing else.

    Args:
        left (Path): One path.
        right (Path): The other path.

    Returns:
        bool: True when both name the same folder or file.
    """
    try:
        left_stat = os.stat(left)
        right_stat = os.stat(right)
    except OSError:
        pass
    else:
        if left_stat.st_ino != 0 and right_stat.st_ino != 0:
            return os.path.samestat(left_stat, right_stat)
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _under_any_root(folder: Path, roots: Sequence[Path]) -> bool:
    """Tells whether a folder lies inside one of the allowed roots.

    The folder and each root are compared by filesystem identity
    (`_same_folder`), on their real paths and the folder's ancestors, so the
    answer matches how the filesystem itself folds names and does not depend
    on which path happens to be probed.

    Args:
        folder (Path): The folder to test.
        roots (Sequence[Path]): The allowed roots.

    Returns:
        bool: True when the folder's real path is a root or lies below one.
    """
    real = Path(os.path.realpath(folder))
    for root in roots:
        root_real = Path(os.path.realpath(root))
        if any(_same_folder(candidate, root_real) for candidate in (real, *real.parents)):
            return True
    return False


def _match_staged_names(wanted: set[str], present: Sequence[str], folder: Path) -> set[str]:
    """Matches the linked sources' staging names to the names on disk.

    A link's stored target spelling can differ from the name the swap siblings
    were created under in whatever way the filesystem folds names (case on
    Windows and default macOS volumes, Unicode normalisation on default macOS
    volumes), so exact names are matched first and the remaining wanted names
    are compared with the present names by filesystem identity (`os.lstat`
    and `os.path.samestat`). A filesystem that keeps sibling names apart
    (NTFS with NFC and NFD spellings) matches only the entry it resolves to.
    An entry whose filesystem reports `st_ino == 0` (some FAT/exFAT, SMB and
    FUSE mounts) has no identity to compare and matches only by exact name.

    Args:
        wanted (set[str]): Staging names built from the links' targets.
        present (Sequence[str]): The staging names actually in the folder.
        folder (Path): The folder holding them.

    Returns:
        set[str]: The present names that correspond to a wanted name.
    """
    found = wanted & set(present)
    missing = sorted(wanted - found)
    if not missing:
        return found
    present_stats: list[tuple[str, os.stat_result]] = []
    for name in present:
        try:
            present_stat = os.lstat(folder / name)
        except OSError:
            continue
        if present_stat.st_ino == 0:
            continue
        present_stats.append((name, present_stat))
    for name in missing:
        try:
            wanted_stat = os.lstat(folder / name)
        except OSError:
            continue
        if wanted_stat.st_ino == 0:
            continue
        for present_name, present_stat in present_stats:
            if os.path.samestat(wanted_stat, present_stat):
                found.add(present_name)
                break
    return found


def _walk_recovery(
    directory: Path,
    report: RecoveryReport,
    allowed_roots: Sequence[Path] | None = None,
) -> list[tuple[Path, list[str], bool]]:
    """Lists the folder recoveries a walk of one directory calls for.

    The walk lists each folder once with `os.scandir`, reading the link kind
    from the directory entry. The scan's dot-directory rule applies below the
    walk root (issue #439): a dot-directory (a snapshot, a backup, ShrinkRay's
    own `.shrinkray-*` working directory) is never entered. A folder that
    cannot be listed is recorded in `report.unreadable` and the walk goes on.
    A `.shrinkray-staging` or `.shrinkray-restore` name is classified by its
    name before any link check, so a folder that can be listed but not
    searched still yields its staging files when an entry cannot be stat'ed
    (the #839 case); any other entry whose kind or link target cannot be
    inspected is recorded in `report.unchecked` rather than treated as absent.

    A folder that holds staging files, restore markers or an interrupted
    restore is recovered with all of its recovery siblings. A file
    link in a walked folder can lead to a swap state - an interrupted swap, a
    staging-only state, or an orphaned staging copy beside a present source
    (issue #896) - outside what the walk covers (another tree, a
    dot-directory): its target folder is listed for that source only, unless
    the walk covers the folder already. When `allowed_roots` is given, a
    target folder outside all of them is not listed for recovery; its source
    is recorded in `report.outside`.

    Args:
        directory (Path): The directory to walk.
        report (RecoveryReport): Where unreadable folders, unchecked links and
            out-of-root targets are recorded.
        allowed_roots (Sequence[Path] | None): When given, the roots a linked
            target folder must lie inside to be recovered.

    Returns:
        list[tuple[Path, list[str], bool]]: Each folder to recover, its
            recovery sibling names, and whether it is limited to the linked
            source (`True` only for a target folder the walk does not cover).
    """
    staged_in: dict[Path, list[str]] = {}
    linked_in: list[set[Path]] = []
    stack = [directory]
    while stack:
        folder_path = stack.pop()
        try:
            with os.scandir(folder_path) as scanner:
                entries = list(scanner)
        except OSError as error:
            report.unreadable[str(error.filename or folder_path)] = f"could not be read: {error}"
            continue
        subfolders: list[str] = []
        staged_names: list[str] = []
        linked: set[Path] = set()
        for entry in entries:
            candidate = folder_path / entry.name
            try:
                is_dir = entry.is_dir()
            except OSError:
                # a folder with the search permission missing, or a link
                # loop: the old `os.walk` treated such an entry as a file
                is_dir = False
            if is_dir:
                try:
                    is_link = entry.is_symlink()
                except OSError:
                    # cannot tell a directory link from a directory
                    is_link = True
                # a directory link is not descended into
                if not is_link and not entry.name.startswith("."):
                    subfolders.append(entry.name)
                continue
            try:
                recovery_sibling = _is_recovery_sibling(folder_path, entry.name)
            except OSError as error:
                report.unchecked[str(candidate)] = _unchecked_entry_reason(error)
                continue
            if recovery_sibling:
                staged_names.append(entry.name)
                continue
            try:
                is_link = entry.is_symlink()
            except OSError as error:
                # the entry's kind cannot be read (d_type unknown and the
                # folder not searchable): never read the folder as clean
                report.unchecked[str(candidate)] = _unchecked_entry_reason(error)
                continue
            if not is_link:
                continue
            try:
                target = swap_behind_link(candidate)
            except (OSError, RuntimeError) as error:
                report.unchecked[str(candidate)] = unchecked_link_reason(error)
                continue
            if target is not None:
                linked.add(target)
        for name in sorted(subfolders, reverse=True):
            stack.append(folder_path / name)
        if staged_names:
            staged_in[folder_path] = sorted(staged_names)
        if linked:
            linked_in.append(linked)
    jobs: list[tuple[Path, list[str], bool]] = [
        (folder, staged_names, False) for folder, staged_names in staged_in.items()
    ]
    covered = [folder for folder, _, _ in jobs]
    extra: dict[Path, set[str]] = {}
    for linked in linked_in:
        for source in linked:
            folder = source.parent
            if any(_same_folder(folder, walked) for walked in covered):
                continue
            if allowed_roots is not None and not _under_any_root(folder, allowed_roots):
                report.outside[str(source)] = "outside the allowed roots"
                continue
            extra.setdefault(folder, set()).add(source.name + STAGING_SUFFIX)
    for folder, names in sorted(extra.items()):
        try:
            present = _staged_names_in(folder, report)
        except OSError as error:
            report.unreadable[str(folder)] = f"could not be read: {error}"
            continue
        matched = _match_staged_names(names, present, folder)
        if matched:
            jobs.append((folder, sorted(matched), True))
    return jobs


def preview_recovery(
    directory: Path, *, folder_held: Callable[[Path], str | None] | None = None
) -> RecoveryReport:
    """Lists what `recover_directory` would do, touching nothing.

    The read-only twin of `recover_directory` for `encode --dry-run` (issue
    #839): the same walk and the same staging files, including the targets
    of file links (issue #896), classified from the disk alone
    (`swap_interrupted`, `staging_only`). No encode slot is asked for and
    nothing is renamed or unlinked; the outcomes read as the recovery would
    print them ("would restore the original"). A folder a live encoder holds
    is not classified from its files: `folder_held` answers that from the
    lock's heartbeat (review round 1, finding 3), and the folder goes to
    `held` as a real recovery reports it. The callback sits outside this
    module because it lives in `engine.lock`, above this layer.

    Args:
        directory (Path): The directory to inspect.
        folder_held (Callable[[Path], str | None] | None): Returns the busy
            message when a live encoder holds the folder's slot, else None
            (None: no held check is made).

    Returns:
        RecoveryReport: What a recovery walk would resolve, leave alone,
        find held or could not read, by full path.
    """
    report = RecoveryReport()
    if not _can_walk(directory, report):
        return report
    for folder, staged_names, _ in _walk_recovery(directory, report):
        _preview_staged(folder, staged_names, folder_held, report)
    return report


def preview_folder(
    folder: Path, *, folder_held: Callable[[Path], str | None] | None = None
) -> RecoveryReport:
    """Lists what `recover_claimed_folder` would do, touching nothing.

    Args:
        folder (Path): The folder (not walked below).
        folder_held (Callable[[Path], str | None] | None): As in
            `preview_recovery`.

    Returns:
        RecoveryReport: What a recovery of this folder alone would do.
    """
    report = RecoveryReport()
    try:
        staged_names = _staged_names_in(folder, report)
    except OSError as error:
        report.unreadable[str(folder)] = f"could not be read: {error}"
        return report
    if staged_names:
        _preview_staged(folder, staged_names, folder_held, report)
    return report


def _preview_staged(
    folder: Path,
    staged_names: list[str],
    folder_held: Callable[[Path], str | None] | None,
    report: RecoveryReport,
) -> None:
    """Classifies one folder's staged sources from the disk alone.

    Args:
        folder (Path): The folder.
        staged_names (list[str]): Its staging, restore-aside or restore-marker
            file names.
        folder_held (Callable[[Path], str | None] | None): As in
            `preview_recovery`.
        report (RecoveryReport): Collects the outcomes.
    """
    sources = _sources_for(folder, staged_names)
    names = set(staged_names)
    presence = _presence(sources)
    for source, present in presence.items():
        if isinstance(present, OSError):
            report.failed[str(source)] = f"could not be inspected: {present}"
        elif not present:
            report.left_empty.append(source)
    reason = folder_held(folder) if folder_held is not None else None
    if reason is not None:
        report.held[str(folder)] = reason
        return
    for source, present in presence.items():
        if isinstance(present, OSError):
            continue
        has_staging = staging_path_for(source).name in names
        has_marker = restore_marker_path_for(source).name in names
        try:
            if present:
                # a staging copy beside a present source: recovery discards it
                # (a restore-aside sibling of a completed restore is filtered
                # out by `_is_recovery_sibling` before this call)
                if has_marker and not _is_present(restore_marker_path_for(source)):
                    has_marker = False
                if has_staging:
                    report.resolved[str(source)] = "would discard an orphaned staging copy"
                elif has_marker:
                    report.resolved[str(source)] = "would discard an orphaned restore marker"
            elif swap_interrupted(source) or restore_interrupted(source):
                report.resolved[str(source)] = "would restore the original"
            elif staging_only(source):
                report.failed[str(source)] = f"left alone: {staging_only_reason(source)}"
            elif has_marker:
                report.resolved[str(source)] = "would discard an orphaned restore marker"
        except OSError as error:
            report.failed[str(source)] = f"could not be inspected: {error}"


def recover_claimed_folder(
    folder: Path,
    *,
    claim_folder: FolderClaim,
    staged_names: Sequence[str] | None = None,
) -> RecoveryReport:
    """Resolves the interrupted swaps directly in one folder, under its slot.

    The per-folder step of `recover_directory`, for a folder named on its
    own: the boot recovery's retry of a folder a live lock held at the
    walk (issue #774 round 12). Its subfolders are not entered - the walk
    already covered them, and a running encode may hold them by now.

    Args:
        folder (Path): The folder (not walked below).
        claim_folder (FolderClaim): Holds the folder's encode slot for the
            recovery (`engine.lock.try_encode_slot`).
        staged_names (Sequence[str] | None): When given, only these staging
            file names are recovered if present (the retry of a target folder
            listed for one linked source); None recovers every staging file
            directly in the folder.

    Returns:
        RecoveryReport: What was resolved, held, failed and unreadable, by
        full path.
    """
    report = RecoveryReport()
    try:
        present = _staged_names_in(folder, report)
    except OSError as error:
        report.unreadable[str(folder)] = f"could not be read: {error}"
        return report
    names = (
        present if staged_names is None else [name for name in present if name in set(staged_names)]
    )
    if names:
        _recover_under_claim(
            folder, names, claim_folder, report, linked_only=staged_names is not None
        )
    return report


def _recover_under_claim(
    folder: Path,
    staged_names: list[str],
    claim_folder: FolderClaim,
    report: RecoveryReport,
    *,
    linked_only: bool = False,
) -> None:
    """Recovers one folder's staged sources while holding its slot.

    Args:
        folder (Path): The folder.
        staged_names (list[str]): Its staging file names.
        claim_folder (FolderClaim): Holds the folder's encode slot.
        report (RecoveryReport): Collects the outcomes.
        linked_only (bool): Whether the folder was listed for a linked source
            outside the walk only; a held folder then keeps that restriction
            for the retry.
    """
    sources = _sources_for(folder, staged_names)
    with claim_folder(folder) as refused:
        before = _presence(sources)
        if refused is None:
            _recover_staged(folder, staged_names, report)
        elif refused.live_holder:
            report.held[str(folder)] = refused.reason
            if linked_only:
                report.held_staged[str(folder)] = list(staged_names)
        else:
            # nobody holds the slot and nobody can: every source here is
            # named as a failure now, never left to a retry that cannot
            # succeed (issue #774 round 5, finding 1)
            for source, present in before.items():
                empty = "the source path is empty; " if present is False else ""
                report.failed[str(source)] = (
                    f"not recovered: {empty}the folder's encode slot cannot be "
                    f"taken ({refused.reason})"
                )
        for source, present in _presence(sources).items():
            if isinstance(present, OSError):
                # usually the recovery above has already said why
                report.failed.setdefault(str(source), f"could not be inspected: {present}")
            elif not present:
                report.left_empty.append(source)
            elif refused is None and before[source] is False:
                report.restored.append(source)
