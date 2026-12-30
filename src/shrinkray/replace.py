"""Swap a verified encode into the source's place, retaining the original.

ShrinkRay changes a file's bytes, never its identity: the path, the filename
and the set of files stay as they are. That is why the swap happens in this
module and not by writing into a second output directory - a library only gets
smaller when the verified output takes the original's place.

The library is sacred, so this module has no code path that deletes a source.
A swapped original is renamed aside and retained; the operator deletes it
manually when they are satisfied. The one `unlink` in this module removes a
*partial temp file this module itself created*, never a source.

The swap is deliberately small and serial:

1. `stage` copies the encoded output next to the source, under a temp name.
2. `swap` renames the source aside (the retained name), then renames the
   staged file into the source's path.

Both renames are same-directory `os.replace`/`os.rename` calls, so each one is
atomic on any POSIX or Windows filesystem. Between the two renames the source
path holds neither file - that window is what `recover` resolves: a crash
there leaves the original retained beside the empty source path, and recovery
renames it back.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
from collections.abc import Callable, Iterator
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
    (issue #237). The two suffixes cover the swap's own siblings; the prefix
    covers the working directory. One predicate, shared by both walkers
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
    if path.name.endswith((RETAINED_SUFFIX, STAGING_SUFFIX, RESTORE_ASIDE_SUFFIX)):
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


def resolve_restore_paths(path: Path) -> tuple[Path, Path]:
    """Accepts either the library file or its retained name for a restore.

    Args:
        path (Path): The film's path or its `.shrinkray-original` sibling.

    Returns:
        tuple[Path, Path]: The source path and its retained original path.

    Raises:
        RestoreError: The path is only a suffix, naming no file.
    """
    if path.name.endswith(RETAINED_SUFFIX):
        name = path.name[: -len(RETAINED_SUFFIX)]
        if not name:
            raise RestoreError(f"'{path}' names no film to restore")
        return path.with_name(name), path
    return path, retained_path_for(path)


def stage(output: Path, source: Path) -> Path:
    """Copies a verified output next to its source, under the staging name.

    The copy, not a move: the caller's output file stays where it is until the
    swap succeeds, so a failed copy cannot lose the encode. The copy is flushed
    to disk before returning (`os.fsync`), because a swap must not proceed on a
    file the kernel still holds in a write-back cache.

    Args:
        output (Path): The verified encoded file.
        source (Path): The library file the output will replace.

    Returns:
        Path: The staged copy's path.

    Raises:
        SwapError: If the copy fails or the staged file is not the expected
            size.
    """
    staged = staging_path_for(source)
    try:
        with output.open("rb") as src, staged.open("wb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
    except OSError as error:
        _discard(staged)
        raise SwapError(f"could not stage the output next to the source: {error}") from error
    expected = output.stat().st_size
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


def _discard(path: Path) -> bool:
    """Removes a partial staging file this module created.

    Never a source: only ever called with a `staging_path_for` result.

    Args:
        path (Path): The staging file to remove.

    Returns:
        bool: True when the file is gone; False when it could not be removed
        (the error is logged). `stage` raises its own error either way;
        `recover` must not report a discard that did not happen.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        log_error(f"could not remove the staging file '{path}': {error}")
        return False
    return True


class StagingOnly(RuntimeError):
    """The source path is empty and only its staging copy remains.

    Recovery never decides this state: the staging copy may be the file's only
    content. The message is `staging_only_reason`'s, telling the operator what
    to inspect and rename by hand.
    """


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
    try:
        path.stat()
    except OSError as error:
        # too long: the retained suffix is one byte longer than the staging
        # one, so a staging copy can exist where no original can be retained
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
            return False
        raise
    return True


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

    Args:
        source (Path): The library file.

    Returns:
        bool: True when its path is empty while its retained original and the
            smaller version put aside by `restore_original` are both beside it.
    """
    return (
        not os.path.exists(source)
        and os.path.exists(retained_path_for(source))
        and os.path.exists(restore_aside_path_for(source))
    )


def restore_original(source: Path) -> Path | None:
    """Puts the retained original back, keeping the displaced file beside it.

    Never deletes a source file: a file in the source's place is renamed to
    `restore_aside_path_for(source)` before the retained original takes the
    path. A crash between the two renames leaves `restore_interrupted(source)`
    - `recover` (and a repeated restore) completes it. A refused second rename
    puts the displaced file back and raises.

    Args:
        source (Path): The library file.

    Returns:
        Path | None: Where the displaced file was kept, or None when the source
            path was already empty.

    Raises:
        RestoreError: No retained original exists, the aside name is occupied,
            or a rename failed. The source is left as it was found.
    """
    retained = retained_path_for(source)
    if not _is_present(retained):
        raise RestoreError(f"no retained original at '{retained}'")
    aside = restore_aside_path_for(source)
    aside_exists = _is_present(aside)
    if not _is_present(source):
        try:
            os.rename(retained, source)
        except OSError as error:
            raise RestoreError(f"could not put the original back: {error}") from error
        return aside if aside_exists else None
    if aside_exists:
        raise RestoreError(
            f"'{aside.name}' already exists; move or delete it before restoring '{source.name}'"
        )
    try:
        os.rename(source, aside)
    except OSError as error:
        raise RestoreError(f"could not move '{source.name}' aside: {error}") from error
    try:
        os.rename(retained, source)
    except OSError as error:
        try:
            os.rename(aside, source)
        except OSError as restore_error:
            log_error(
                f"restore left '{source.name}' missing: putting it back failed "
                f"({restore_error}); it is at '{aside}' and the original at '{retained}'"
            )
            raise RestoreError(
                f"could not put the original back ({error}); the file that was in its "
                f"place is at '{aside}' and the original at '{retained}'"
            ) from error
        raise RestoreError(f"could not put the original back: {error}") from error
    return aside


def recover(source: Path) -> str:
    """Resolves an interrupted swap in one source's directory.

    The states a crash can leave, and what each means:

    - source present, no staging: nothing happened (including a completed
      restore whose displaced file is kept beside it).
    - source present AND retained present: the swap never started (or a
      previous one completed and the operator kept the original).
    - source absent, retained present, staging present: the first rename
      succeeded and the second did not. Restore the original: an interrupted
      swap must not lose a source, and the staged file was never verified
      as being in place.
    - source absent, retained present, aside present: a restore stopped
      between its two renames. Put the original back and keep the aside file
      (it is the displaced smaller version, never discarded).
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

    Args:
        source (Path): The library file.

    Returns:
        str: A short description of the state found ("clean" when the
        directory holds no interrupted swap).

    Raises:
        OSError: The files could not be inspected, a rename failed (the
            message names the rename to do by hand), or the staging copy could
            not be removed (the message says whether the original was restored
            first).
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
    if source_exists and not staged_exists:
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
        if not _discard(staged):
            raise OSError(
                f"original restored, but the staging copy '{staged}' could not be "
                "removed (logged above)"
            )
        return "restored the original"
    if retained_exists and aside_exists:
        try:
            os.rename(retained, source)
        except OSError as error:
            raise OSError(f"{error}; rename '{retained}' back to '{source}' by hand") from error
        return "restored the original"
    if staged_exists:
        raise StagingOnly(staging_only_reason(source))
    if retained_exists:
        return "source missing with its original retained"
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
        failed: source path => what stopped its recovery (a refused rename,
            named as the step to do by hand; a staging copy that could not be
            removed; a folder whose slot cannot be taken at all; a file
            that could not be inspected).
        unreadable: folder path => why it could not be listed; the walk went
            on past it, and a swap inside it was not seen.
        restored: the sources whose path was empty before the recovery and
            holds a file after it.
        left_empty: the sources whose path is still empty after the pass,
            whichever of the outcomes above says why. One that could not be
            inspected is not known to be empty and is in `failed` only.
    """

    resolved: dict[str, str] = field(default_factory=dict)
    held: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    unreadable: dict[str, str] = field(default_factory=dict)
    restored: list[Path] = field(default_factory=list)
    left_empty: list[Path] = field(default_factory=list)


def _sources_for(folder: Path, names: list[str]) -> list[Path]:
    """Maps staging and restore-aside siblings to their source files, once each.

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
        else:
            continue
        if source not in sources:
            sources.append(source)
    return sources


def _recover_staged(folder: Path, staged_names: list[str], report: RecoveryReport) -> None:
    """Recovers the swaps of one folder whose slot the caller holds.

    Args:
        folder (Path): The folder.
        staged_names (list[str]): Its staging or restore-aside sibling names.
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

    A staging file always does. A restore-aside sibling marks work only for an
    interrupted restore (its source path is empty and the original is still
    retained): a completed restore keeps that sibling beside a present source
    and needs no recovery walk (issue #776).

    Args:
        folder (Path): The folder holding the file.
        name (str): The file name.

    Returns:
        bool: True when recovery has work for it.
    """
    if name.endswith(STAGING_SUFFIX):
        return True
    if name.endswith(RESTORE_ASIDE_SUFFIX):
        return restore_interrupted(folder / name[: -len(RESTORE_ASIDE_SUFFIX)])
    return False


def _staged_names_in(folder: Path) -> list[str]:
    """Lists the recovery siblings directly in one folder that need recovery.

    Args:
        folder (Path): The folder (not walked below).

    Returns:
        list[str]: The staging and interrupted-restore file names, sorted.

    Raises:
        OSError: The folder cannot be listed.
    """
    return sorted(
        entry.name
        for entry in os.scandir(folder)
        if not entry.is_dir() and _is_recovery_sibling(folder, entry.name)
    )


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
        names = _staged_names_in(folder)
    except OSError as error:
        report.unreadable[str(folder)] = f"could not be read: {error}"
        return report
    _recover_staged(folder, names, report)
    return report


def recover_directory(directory: Path, *, claim_folder: FolderClaim) -> RecoveryReport:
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

    Returns:
        RecoveryReport: What was resolved, held, failed and unreadable, by
        full path.
    """
    report = RecoveryReport()
    if not _can_walk(directory, report):
        return report
    for folder, staged_names in _walk_staged(directory, report):
        _recover_under_claim(folder, staged_names, claim_folder, report)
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


def _walk_staged(directory: Path, report: RecoveryReport) -> Iterator[tuple[Path, list[str]]]:
    """Yields each folder of a walk that holds staging files, with their names.

    The scan's dot-directory rule applies below the walk root (issue #439):
    a dot-directory (a snapshot, a backup, ShrinkRay's own `.shrinkray-*`
    working directory) is never entered. A folder that cannot be listed is
    recorded in `report.unreadable` and the walk goes on.

    Args:
        directory (Path): The directory to walk.
        report (RecoveryReport): Where unreadable folders are recorded.

    Yields:
        tuple[Path, list[str]]: The folder and its sorted staging file names.
    """

    def unreadable(error: OSError) -> None:
        report.unreadable[str(error.filename or directory)] = f"could not be read: {error}"

    for folder, subfolders, files in os.walk(directory, onerror=unreadable):
        subfolders[:] = sorted(name for name in subfolders if not name.startswith("."))
        folder_path = Path(folder)
        staged_names = sorted(name for name in files if _is_recovery_sibling(folder_path, name))
        if staged_names:
            yield folder_path, staged_names


def preview_recovery(
    directory: Path, *, folder_held: Callable[[Path], str | None] | None = None
) -> RecoveryReport:
    """Lists what `recover_directory` would do, touching nothing.

    The read-only twin of `recover_directory` for `encode --dry-run` (issue
    #839): the same walk and the same staging files, classified from the disk
    alone (`swap_interrupted`, `staging_only`). No encode slot is asked for
    and nothing is renamed or unlinked; the outcomes read as the recovery
    would print them ("would restore the original"). A folder a live encoder
    holds is not classified from its files: `folder_held` answers that from
    the lock's heartbeat (review round 1, finding 3), and the folder goes to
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
    for folder, staged_names in _walk_staged(directory, report):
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
        staged_names = _staged_names_in(folder)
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
        staged_names (list[str]): Its staging file names.
        folder_held (Callable[[Path], str | None] | None): As in
            `preview_recovery`.
        report (RecoveryReport): Collects the outcomes.
    """
    sources = _sources_for(folder, staged_names)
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
        try:
            if present:
                # a staging copy beside a present source: recovery discards it
                # (a restore-aside copy beside it is a completed restore)
                if staging_path_for(source).exists():
                    report.resolved[str(source)] = "would discard an orphaned staging copy"
            elif swap_interrupted(source) or restore_interrupted(source):
                report.resolved[str(source)] = "would restore the original"
            elif staging_only(source):
                report.failed[str(source)] = f"left alone: {staging_only_reason(source)}"
        except OSError as error:
            report.failed[str(source)] = f"could not be inspected: {error}"


def recover_claimed_folder(folder: Path, *, claim_folder: FolderClaim) -> RecoveryReport:
    """Resolves the interrupted swaps directly in one folder, under its slot.

    The per-folder step of `recover_directory`, for a folder named on its
    own: the boot recovery's retry of a folder a live lock held at the
    walk (issue #774 round 12). Its subfolders are not entered - the walk
    already covered them, and a running encode may hold them by now.

    Args:
        folder (Path): The folder (not walked below).
        claim_folder (FolderClaim): Holds the folder's encode slot for the
            recovery (`engine.lock.try_encode_slot`).

    Returns:
        RecoveryReport: What was resolved, held, failed and unreadable, by
        full path.
    """
    report = RecoveryReport()
    try:
        staged_names = _staged_names_in(folder)
    except OSError as error:
        report.unreadable[str(folder)] = f"could not be read: {error}"
        return report
    if staged_names:
        _recover_under_claim(folder, staged_names, claim_folder, report)
    return report


def _recover_under_claim(
    folder: Path, staged_names: list[str], claim_folder: FolderClaim, report: RecoveryReport
) -> None:
    """Recovers one folder's staged sources while holding its slot.

    Args:
        folder (Path): The folder.
        staged_names (list[str]): Its staging file names.
        claim_folder (FolderClaim): Holds the folder's encode slot.
        report (RecoveryReport): Collects the outcomes.
    """
    sources = _sources_for(folder, staged_names)
    with claim_folder(folder) as refused:
        before = _presence(sources)
        if refused is None:
            _recover_staged(folder, staged_names, report)
        elif refused.live_holder:
            report.held[str(folder)] = refused.reason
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
