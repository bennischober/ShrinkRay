"""Encode mutual exclusion: one encoder at a time per contended directory.

The job queue serializes jobs (one worker thread), but encoders can still
collide from three independent entry points:

- the job worker (UI-initiated encodes)
- the watch loop (in-box automation, runs in its own thread)
- any CLI process (`shrinkray encode ...`) running next to the app

Two encoders writing the same output filename (the watch loop and a job
both encoding an inbox title that also lives in the library produce the
same `output_dir / movie.name`) clobber each other's output — a corrupt
archive that passes the duration check only by luck. A lock file inside
the CONTENDED directory makes the collision a clear "busy" instead of a
silent race.

Which directory is contended depends on the mode (issue #230):

- two-directory mode: the output directory, and the folder below it the file
  lands in (`service.output_slots`). The output mirrors the library, so runs
  with output folders `out` and `out/A` can write the same file (#837).
- in place: the MOVIE'S OWN DIRECTORY. That is where `replace.stage` writes
  `<source>.shrinkray-staging` and where `replace.swap` performs its two
  renames, so it is the only key every writer can agree on. A key on a library
  root is NOT an identity: two writers given nested roots (`/media` and
  `/media/Movies`) take two different lock files for one file (#379). A key on
  each run's staging directory excluded no one at all (#336).

Staleness is a heartbeat, not a pid (issue #383). The holder touches the file
every minute and a lock silent for five minutes is reclaimed. Pids cannot answer
"is this still live?" in the target deployment: the server is pid 1 on every
container start, a one-shot `docker run` is pid 1 in its own namespace, and pids
are reused after a restart. The pid is written into the file only to name the
holder in the busy message.

The steal is a rename, which is atomic: of two claimants that both judged the
same lock stale, exactly one takes it. A rename cannot be made conditional on
the file still being silent, so a holder that beats in the microseconds between
the judgement and the rename has its lock renamed away and then restored; if a rival
has already claimed the path in that instant, the restore cannot win and both
runs proceed. That residual window is logged as an error rather than hidden, and
the holder's own heartbeat notices the loss at its next beat.
"""

import contextlib
import math
import os
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

from shrinkray.logger import log, log_error, log_warning
from shrinkray.replace import (
    ClaimRefused,
    RecoveryReport,
    recover_folder,
    restore_aside_path_for,
    restore_marker_path_for,
    retained_path_for,
    staging_only,
    staging_only_reason,
    staging_path_for,
    swap_interrupted,
    swap_source_for,
    unchecked_link_reason,
)

# how often the holder proves it is still alive (a touch of the lock file)
_HEARTBEAT_SECONDS = 60.0

# five missed beats: the window measures SILENCE, not the age of the run, so a
# multi-hour encode keeps its slot and a killed one is reclaimed in minutes
_LOCK_STALE_SECONDS = 300.0

# bounded retries when the path is being stolen and re-claimed under us
_CLAIM_ATTEMPTS = 8

# the tokens this process wrote into each lock it holds, by lock path. The pid
# cannot answer "is this still my lock?" - the server and a one-shot container are
# both pid 1 - so ownership is compared by token (issue #383). A list per path,
# because a holder that lost its slot and re-acquired it holds two acquisitions in
# turn: the first must not release the second's lock.
_OWNED: dict[Path, list[str]] = {}


class EncodeBusyError(RuntimeError):
    """Raised when another encoder already owns the directory, or when this one
    cannot use it.

    The message names the holder so the user (or the job outcome) can say
    who is encoding and since when.
    """


class EncodeSlotUnavailableError(EncodeBusyError):
    """Raised when the slot cannot be taken here at all, with no live holder.

    The lock could not be created or written (a read-only or permission-denied
    folder), could not be inspected, or a stale one could not be taken. A
    subclass, so every encode path still answers "cannot encode here"; a
    caller that would otherwise wait for a holder to finish (the swap
    recovery's retry, issue #774) can tell that nobody is coming and report
    the folder instead.
    """


class LockNotWritableError(EncodeSlotUnavailableError):
    """Raised when the lock file itself could not be created or written.

    A full disk or a read-only folder. The swap recovery tells this apart
    from the other "nobody is coming" cases (issue #774 round 24): when no
    lock file exists either, no encoder holds the folder, and a restore -
    a rename, which needs no free space - may run without the slot.

    Attributes:
        lock: The lock file that could not be created or written.
    """

    def __init__(self, message: str, lock: Path) -> None:
        super().__init__(message)
        self.lock = lock


class LockUnreadableError(RuntimeError):
    """Raised when a lock file exists but cannot be inspected.

    A missing lock means the slot is free; an unreadable one means nothing can be
    concluded. Treating the second as the first steals a live holder's slot, and
    treating it as a rival names a phantom encoder (invariant 5).
    """


def _lock_path(output_dir: Path) -> Path:
    """Returns the lock file path for an output directory.

    Args:
        output_dir (Path): The output directory being guarded.

    Returns:
        Path: The lock file inside the output directory.
    """
    return output_dir / ".shrinkray_encode.lock"


def _read_fields(lock: Path) -> list[str] | None:
    """Returns the lock file's whitespace-separated fields.

    Args:
        lock (Path): The lock file.

    Returns:
        list[str] | None: The stamp's fields (pid, holder, token), or None when
            the file could not be READ. A missing file and an unreadable one are
            different facts: only the first means the slot is free.
    """
    try:
        return lock.read_text(encoding="ascii").split()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as e:
        log_warning(f"Could not read the encode lock '{lock}' ({e}).")
        return None


def _silence_seconds(lock: Path) -> float | None:
    """Returns how long the lock has been silent, or None when it is gone.

    A stat that fails for any reason other than the file being absent raises
    `LockUnreadableError`: "cannot tell" is not "stale", and reading it as stale
    would delete a live holder's lock.

    Args:
        lock (Path): The lock file.

    Returns:
        float | None: Seconds since its last heartbeat (its mtime), or None when the
            file is gone.

    Raises:
        LockUnreadableError: The file exists but could not be inspected.
    """
    try:
        return time.time() - lock.stat().st_mtime
    except FileNotFoundError:
        return None
    except OSError as e:
        raise LockUnreadableError(f"could not inspect '{lock}': {e}") from e


def _busy_message(output_dir: Path, lock: Path, silence: float) -> str:
    """Builds the EncodeBusyError text naming the holder, its lock and the wait.

    The wait is the time without a heartbeat left before the folder's encode
    lock can be taken over (issue #1035): a killed restore or recovery leaves
    a fresh lock whose holder will never beat again, and the operator needs to
    know how long the refusal lasts. A lock that is still being beaten stays
    busy past that time, so the wait is conditioned on the holder having
    stopped and names the command to run again; a non-positive or already
    stale age cannot give a countdown and states the rule alone.

    Args:
        output_dir (Path): The guarded directory.
        lock (Path): The lock file.
        silence (float): Seconds since the holder's last heartbeat.

    Returns:
        str: The message.
    """
    fields = _read_fields(lock)
    pid = int(fields[0]) if fields and fields[0].isdigit() else 0
    label = fields[1] if fields and len(fields) > 1 else ""
    who = f"pid {pid}" if pid else "an unknown process"
    if label:
        who = f"{label}, {who}"
    stale_minutes = _LOCK_STALE_SECONDS / 60
    rule = (
        f"the folder's encode lock can be taken over after {stale_minutes:.0f} min "
        "without a heartbeat - if its holder has stopped, run the command again"
    )
    if silence <= 0 or silence >= _LOCK_STALE_SECONDS:
        # the age could not be measured (clock skew, future mtime), or a steal
        # race left the lock at the threshold: no countdown, never "up to 0 min"
        return f"another encoder is already using '{output_dir}' ({who}; {rule} then)"
    wait_minutes = max(1, math.ceil((_LOCK_STALE_SECONDS - silence) / 60))
    return (
        f"another encoder is already using '{output_dir}' "
        f"({who}; last heartbeat {int(silence // 60)} min ago; "
        f"{rule} in up to {wait_minutes} min)"
    )


def _claim(lock: Path, holder: str) -> str | None:
    """Creates the lock file and stamps it, exclusively.

    Args:
        lock (Path): The lock file to create.
        holder (str): A short label naming the encoder (job/watch/CLI).

    Returns:
        str | None: The token written, or None when the file already exists.

    Raises:
        EncodeBusyError: The lock could not be created or stamped (it is removed).
    """
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None
    except OSError as e:
        # a read-only or unmounted library: the same "cannot encode here" answer as
        # the directory checks, never a raw OSError (the watcher does not catch one)
        raise LockNotWritableError(f"could not create the encode lock '{lock}' ({e})", lock) from e
    token = uuid.uuid4().hex[:12]
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(f"{os.getpid()} {holder} {token}")
    except OSError as e:
        # fdopen failed before taking ownership of the descriptor
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            lock.unlink()
        raise LockNotWritableError(f"could not write the encode lock '{lock}' ({e})", lock) from e
    _OWNED.setdefault(lock, []).append(token)
    return token


def acquire_encode_slot(output_dir: Path, holder: str = "encode") -> Path:
    """Acquires the encode slot for a directory (blocking-free).

    Creates the directory if needed, then claims the lock file atomically
    (O_CREAT|O_EXCL). A lock that has been silent for the stale window is
    stolen with a warning. Concurrent claimants get the exception, never a wait -
    the product's answer to "already encoding" is a clear no, not a queue.

    Args:
        output_dir (Path): The directory to guard.
        holder (str): A short label naming the encoder (job/watch/CLI).

    Returns:
        Path: The lock file path (release_encode_slot takes it back).

    Raises:
        EncodeBusyError: When another live encoder holds the slot, or the stale
            lock could not be taken.
    """
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        # canonicalize BEFORE keying: a symlinked or relative path must not produce
        # a second lock file for one directory
        output_dir = output_dir.resolve()
    except OSError as e:
        # a read-only or unmounted library must not kill the watcher loop or
        # surface as a CLI traceback: it is the same "cannot encode here" answer
        raise EncodeSlotUnavailableError(f"could not use '{output_dir}' ({e})") from e
    lock = _lock_path(output_dir)
    for _ in range(_CLAIM_ATTEMPTS):
        token = _claim(lock, holder)
        if token is not None:
            return lock
        try:
            silence = _silence_seconds(lock)
        except LockUnreadableError as e:
            # "cannot tell" is neither "free" nor "busy": say which, and do not
            # touch the file (PR #409's review finding 2)
            log_error(f"Could not claim the encode slot in '{output_dir}': {e}")
            raise EncodeSlotUnavailableError(
                f"could not inspect the encode lock in '{output_dir}' ({e})"
            ) from None
        if silence is None:
            continue  # it vanished: the path is free again
        if silence < _LOCK_STALE_SECONDS:
            # the holder's heartbeat is recent: busy, whoever the pid names.
            # This also covers the window between O_CREAT and the stamp write,
            # where the file is still empty (issue #383): a fresh empty file is
            # a live claim, not a stale one.
            raise EncodeBusyError(_busy_message(output_dir, lock, silence)) from None
        log_warning(f"Stale encode lock in '{output_dir}' - stealing it.")
        outcome = _steal(lock)
        if outcome == "live":
            try:
                again = _silence_seconds(lock)
            except LockUnreadableError:
                again = None
            raise EncodeBusyError(_busy_message(output_dir, lock, again or 0.0)) from None
        if outcome == "error":
            raise EncodeSlotUnavailableError(
                f"could not take the stale encode lock in '{output_dir}' (see the log)"
            ) from None
        # "won" or "gone": the path is free, claim it again
    raise EncodeBusyError(
        f"could not claim the encode slot for '{output_dir}' after {_CLAIM_ATTEMPTS} attempts"
    )


def _steal(lock: Path) -> str:
    """Takes a stale lock out of the way, atomically, if it is still stale.

    The rename is the atomic step: of two claimants that both judged the same
    lock stale, exactly one renames it and the other finds nothing to take.

    Args:
        lock (Path): The lock file judged stale.

    Returns:
        str: "won" (the path is free), "gone" (someone else took it), "live"
            (the holder beat in the meantime and its lock was restored), or
            "error" (the lock could not be inspected or restored; it is logged).
    """
    taken = lock.with_name(f"{lock.name}.stale.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        os.rename(lock, taken)
    except FileNotFoundError:
        return "gone"
    except OSError as e:
        log_error(f"Could not take the stale encode lock '{lock}' ({e}).")
        return "error"
    try:
        silence = _silence_seconds(taken)
    except LockUnreadableError as e:
        # cannot tell whether the holder is alive: put the lock back untouched
        _restore(taken, lock)
        log_error(f"Could not inspect the stale encode lock '{lock}' ({e}).")
        return "error"
    if silence is not None and silence < _LOCK_STALE_SECONDS:
        # the holder beat between the judgement and the rename: put it back. A
        # restore that fails leaves no lock at this path to name a holder from, so
        # the claimant reports the failure rather than a phantom busy (invariant 5).
        if not _restore(taken, lock):
            return "error"
        return "live"
    with contextlib.suppress(OSError):
        taken.unlink()
    return "won"


def _restore(taken: Path, lock: Path) -> bool:
    """Puts a renamed-aside lock back at its path, if the path is free.

    `os.link` is exclusive, so a rival that claimed the path in the meantime is
    never replaced. A failed restore is logged and reported to the caller as an error
    naming the cause, never as "another encoder" - that would name a phantom holder
    (invariant 5).

    Args:
        taken (Path): The renamed-aside lock file.
        lock (Path): The path it belongs at.

    Returns:
        bool: True when the lock is back where it was.
    """
    try:
        os.link(taken, lock)
    except FileExistsError:
        log_error(
            f"A rival claimed '{lock}' while a live holder's lock was being "
            f"restored; two encoders may now be running in '{lock.parent}'."
        )
        with contextlib.suppress(OSError):
            taken.unlink()
        return False
    except OSError as e:
        log_error(
            f"Could not restore the live encode lock '{lock}' ({e}); it is at "
            f"'{taken}'. Two encoders may now be running in '{lock.parent}'."
        )
        return False
    with contextlib.suppress(OSError):
        taken.unlink()
    return True


def _beat(lock: Path, token: str) -> str:
    """Refreshes a held lock's mtime, if it is still ours.

    A holder that lost its slot must not refresh the new holder's file: that would
    keep the rival's lease alive and hide the loss from this run (PR #389's review
    finding 2). `os.utime` is used, never `Path.touch`, because touch CREATES a
    missing file and would leave a token-less lock behind.

    Args:
        lock (Path): The lock file.
        token (str): The token this process wrote when it acquired the slot.

    Returns:
        str: "ok" (refreshed), "lost" (no longer ours), or "failed" (the refresh
            could not be attempted or written; the slot is on a timer).
    """
    fields = _read_fields(lock)
    if fields is None:
        return "failed"
    if len(fields) < 3 or fields[2] != token:
        return "lost"
    try:
        os.utime(lock)
    except FileNotFoundError:
        return "lost"
    except OSError as e:
        log_warning(f"Could not refresh the encode lock '{lock}' ({e}).")
        return "failed"
    return "ok"


def release_encode_slot(lock: Path, token: str | None = None) -> None:
    """Releases a held encode slot.

    Only the lock this process wrote is removed: a holder that lost its slot must
    not delete the new holder's file on its way out, and the pid cannot tell the
    two apart (the server and a one-shot container are both pid 1), so the token
    written at acquisition decides (issue #383).

    The token is what identifies the ACQUISITION, not the path: one process can hold
    a path more than once in turn (a holder that stalled past the window and
    re-acquired), and releasing the older acquisition must not remove the newer
    lock. Callers that hold their token pass it; a caller that passes only the path
    releases the most recent acquisition.

    Args:
        lock (Path): The lock file path returned by acquire_encode_slot.
        token (str | None): The token this acquisition wrote.
    """
    tokens = _OWNED.get(lock)
    if not tokens:
        return
    if token is None:
        token = tokens[-1]
    if token not in tokens:
        return
    tokens.remove(token)
    if not tokens:
        _OWNED.pop(lock, None)
    fields = _read_fields(lock)
    if fields is None:
        # unreadable, so ownership is unknown: leaving the file alone is the
        # only safe choice, and it goes stale on its own
        return
    if len(fields) < 3 or fields[2] != token:
        return
    try:
        lock.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        log_error(f"Could not release the encode lock '{lock}' ({e}).")


def stale_window_seconds() -> float:
    """Returns how long a lock must be silent before it is reclaimed.

    A caller that has to wait out a crashed holder's lock (the boot swap
    recovery, issue #774) waits this long; after it, a lock that is still live
    belongs to a running encoder, never to the dead one.

    Returns:
        float: The silence window in seconds.
    """
    return _LOCK_STALE_SECONDS


@contextlib.contextmanager
def try_encode_slot(directory: Path, holder: str) -> Iterator[ClaimRefused | None]:
    """Holds a directory's encode slot for a short operation, or says why not.

    For maintenance that must never run beside a live encoder in the same folder
    but must not fail when one is there: the swap recovery (issue #774) renames
    and unlinks the swap's siblings, which a running stage or swap owns. Taking
    the slot, rather than peeking at the lock, makes the exclusion atomic - an
    encoder that starts meanwhile gets "busy" instead of losing its staging
    copy. A refusal is an answer, not an exception: it is yielded and the
    caller leaves the folder alone. No heartbeat: the body is a few renames
    and unlinks, far inside the stale window. A process killed inside the body
    leaves its fresh lock behind until the stale window passes, and the
    refusal names the wait and says to run the command again once the holder
    has stopped (issue #1035).

    One refusal is not one (issue #774 round 24): when the lock file cannot
    be created or written (a full disk) and no lock file exists in the
    folder, the body runs without the slot. Every encoder that can be
    mid-swap in a folder holds that folder's lock file, so with none there
    nobody is, and the recovery's renames need no free space - refusing
    would leave the source path empty exactly when the disk is full. It is
    logged as a warning naming the folder and the error.

    Args:
        directory (Path): The directory to hold.
        holder (str): A short label naming the operation (shown to a rival).

    Yields:
        ClaimRefused | None: None while the slot is held for the body, or
            while the body may run without it (above);
            otherwise the reason, and whether a live encoder holds the slot
            (it will release it) or it cannot be taken here at all
            (`EncodeSlotUnavailableError`: nobody is coming).
    """
    try:
        lock = acquire_encode_slot(directory, holder)
    except LockNotWritableError as e:
        if os.path.lexists(e.lock):
            yield ClaimRefused(reason=str(e), live_holder=False)
            return
        log_warning(
            f"swap recovery in '{directory}' runs without the encode slot: {e}, "
            "and no encoder holds the folder (no lock file there)"
        )
        yield None
        return
    except EncodeSlotUnavailableError as e:
        yield ClaimRefused(reason=str(e), live_holder=False)
        return
    except EncodeBusyError as e:
        yield ClaimRefused(reason=str(e), live_holder=True)
        return
    token = _OWNED[lock][-1]
    try:
        yield None
    finally:
        release_encode_slot(lock, token)


def holder_reason(directory: Path) -> str | None:
    """Returns the busy message when a live encoder holds a folder's slot.

    The read-only check `encode --dry-run` uses (issue #839 review round 1,
    finding 3): it reads the lock file's heartbeat (its mtime) without
    creating, stealing or touching it. A lock whose last heartbeat is inside
    the stale window is a live holder - the same answer `acquire_encode_slot`
    gives a rival (`_busy_message`, so the words match a real run's); a stale
    lock would be taken over, so the folder is not held. A lock that cannot be
    inspected has no readable answer from disk: this returns None and the
    caller classifies the folder from its files (a real run reports that lock
    as failed, not held).

    Args:
        directory (Path): The directory to check.

    Returns:
        str | None: The busy message naming the holder, or None when no live
            encoder holds the slot.
    """
    lock = _lock_path(directory)
    try:
        silence = _silence_seconds(lock)
    except LockUnreadableError:
        return None
    if silence is None or silence >= _LOCK_STALE_SECONDS:
        return None
    return _busy_message(directory, lock, silence)


def _recover_held_folder(folder: Path) -> RecoveryReport:
    """Puts back the interrupted swaps in a folder this run now holds.

    A run killed mid-swap leaves its source path empty and its lock live for
    the stale window. Whoever takes that folder's slot next - typically the
    watcher, reclaiming the stale lock for another file in the same season
    or film folder - owns the folder and is the one that can recover it
    safely, before it stages anything of its own (issue #774 round 4,
    finding 1). Failures are logged, not raised: they concern other files
    than the one this run encodes, and the boot recovery and `shrinkray
    retained recover` report the same state.

    Args:
        folder (Path): The folder whose slot was just taken.

    Returns:
        RecoveryReport: What the recovery did, for a caller that named one
        of its files (`restore_interrupted_source`).
    """
    report = recover_folder(folder)
    for source, outcome in report.resolved.items():
        log(f"swap recovery: '{source}' {outcome}")
    for path, reason in report.unchecked.items():
        log_error(f"swap recovery: '{path}' {reason}")
    for source, reason in report.failed.items():
        log_error(f"swap recovery: '{source}' {reason}")
    for path, reason in report.unreadable.items():
        log_warning(f"swap recovery: '{path}' {reason}")
    return report


@contextlib.contextmanager
def guard_encodes(output_dir: Path, holder: str = "encode") -> Iterator[Path]:
    """Context manager around a whole encode run (all entry points).

    Keeps the slot alive for the run's whole duration by beating every
    `_HEARTBEAT_SECONDS`, so the stale window measures silence (issue #383).
    A beat that finds the lock taken over, or that cannot write, is reported
    once and the run continues UNGUARDED: this context manager cannot stop an
    encode already in progress, so the operator has to act on that message.

    On taking the slot it first resolves the interrupted swaps directly in
    the directory (`replace.recover_folder`): the holder owns the folder, so
    it is the one run that may put back what a crash left there (#774).

    Args:
        output_dir (Path): The directory the run writes into.
        holder (str): A short label naming the encoder (job/watch/CLI).

    Yields:
        Path: The lock file path.
    """
    lock = acquire_encode_slot(output_dir, holder)
    token = _OWNED[lock][-1]
    stop = threading.Event()

    def _refresh() -> None:
        reported: str | None = None
        while not stop.wait(_HEARTBEAT_SECONDS):
            status = _beat(lock, token)
            if status == "ok":
                reported = None
                continue
            if reported == status:
                continue
            reported = status
            if status == "lost":
                log_error(
                    f"Another encoder took the slot for '{output_dir}'; "
                    "this run is no longer exclusive."
                )
                return
            log_warning(
                f"Could not refresh the encode lock in '{output_dir}'; another "
                f"encoder may take the slot after {_LOCK_STALE_SECONDS / 60:.0f} min."
            )

    refresher = threading.Thread(target=_refresh, name="encode-lock-refresh", daemon=True)
    refresher.start()
    try:
        _recover_held_folder(lock.parent)
        yield lock
    finally:
        stop.set()
        refresher.join(timeout=5)
        if refresher.is_alive():
            log_warning(f"The encode-lock heartbeat for '{output_dir}' did not stop.")
        release_encode_slot(lock, token)


def restore_interrupted_source(source: Path, holder: str) -> str | None:
    """Puts back a named source whose swap a crash interrupted, before it is used.

    An encode that is handed one file by path (a resumed or watcher-submitted
    job, `shrinkray encode <file>`) reads it before it takes the folder's slot:
    the file's existence, its stability, its probe. When the source path is
    empty because a crash hit between the swap's two renames, that first read
    would drop or skip the file before `guard_encodes`' recovery on taking
    the slot could run (issue #774 round 6). This takes the slot for the
    recovery alone (`try_encode_slot`), runs the same recovery
    `guard_encodes` runs (`_recover_held_folder`) and releases it; the
    caller then reads the restored file as usual. A file held as a symbolic
    link names the swap at the file the link leads to, and the slot is that
    target folder's (issue #896). A recovery that ran but left the path empty
    - a refused rename, an original held open on Windows - is a reason too,
    naming the error, never None (round 21): the caller would otherwise go
    on with a missing file and record no outcome.

    Args:
        source (Path): The named file, or the file a symbolic link leads to;
            the slot is taken only when the target path is empty with its
            retained original and staging copy beside it
            (`replace.swap_interrupted`).
        holder (str): The label naming the caller in a rival's busy message.

    Returns:
        str | None: None when there was nothing to do or the file is back at
        its path; otherwise why it is not - the slot could not be taken, the
        restore failed (the error, and where the original is kept), or only
        a staging copy remains (`replace.staging_only_reason`) - for the
        caller to report as a skip.
    """
    try:
        target = swap_source_for(source)
    except (OSError, RuntimeError) as link_error:
        # a loop or an unreadable link says nothing about a swap; the caller
        # reports the path as it found it
        log_warning(f"'{source}' {unchecked_link_reason(link_error)}")
        return None
    if staging_only(target):
        # recovery never decides this state (the staging copy may be the
        # file's only content): no slot, the operator's manual step instead
        return staging_only_reason(target)
    if not swap_interrupted(target):
        return None
    with try_encode_slot(target.parent, holder) as refused:
        if refused is not None:
            return refused.reason
        report = _recover_held_folder(target.parent)
    if target.exists():
        return None
    siblings = {
        target,
        staging_path_for(target),
        retained_path_for(target),
        restore_aside_path_for(target),
        restore_marker_path_for(target),
    }
    error = next(
        (reason for path, reason in report.failed.items() if Path(path) == target),
        next(
            (
                f"'{path}' {reason}"
                for path, reason in report.unchecked.items()
                if Path(path) in siblings
            ),
            "its path is still empty after the swap recovery (see the log)",
        ),
    )
    retained = retained_path_for(target)
    if retained.exists():
        return f"the restore failed: {error}; the original is kept at '{retained}'"
    return f"the restore failed: {error}"
