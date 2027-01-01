"""Watch mode: automatically encode new movies arriving in a folder.

Polls an inbox directory for new movie files, waits until they are stable
(no longer being written => the download/copy finished), applies the same skip
logic as the encode/plan commands and encodes them (source stays untouched
=> the human stays in the loop for replacing library files).
"""

import contextlib
import ctypes
import errno
import math
import os
import sqlite3
import stat
import struct
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from shrinkray import db
from shrinkray.config import (
    DEFAULT_ENCODER_PRESET,
    DEFAULT_EXTENSIONS,
    DEFAULT_MIN_SOURCE_HEIGHT,
    DEFAULT_MIN_SOURCE_WIDTH,
    encode_window_open,
)
from shrinkray.config import Conf as Conf
from shrinkray.engine.lock import EncodeBusyError, guard_encodes
from shrinkray.engine.pause import pause_reason
from shrinkray.engine.pipeline import (
    DISK_FREE_FLOOR_BYTES,
    cap_threads,
    disk_free_bytes,
    encode_with_quality,
)
from shrinkray.engine.plan import (
    KEPT_ORIGINAL_REASON,
    KEPT_ORIGINAL_UNREADABLE_REASON,
    MIN_ENCODE_SECONDS,
    QualityResult,
    kept_original_error,
)
from shrinkray.engine.samples import ProgressCallback
from shrinkray.engine.scan import (
    discover_movie_files,
    find_movies,
    process_movie,
    unreadable_folder_message,
)
from shrinkray.engine.search import DEFAULT_TARGET_VMAF
from shrinkray.logger import log, log_error, log_warning
from shrinkray.replace import STAGING_DIR_PREFIX, swap_leftover
from shrinkray.tools.ffprobe import probe_duration_seconds
from shrinkray.tools.handbrake import HANDBRAKE_BINARY, find_handbrake
from shrinkray.tools.process import Cancelled


# a file is stable when its last write is at least STABLE_MIN_AGE old and it is
# not sparse (issue #479, `check_stability`); STABLE_CHECK_INTERVAL paces the
# one-shot wait's retries of a file it cannot stat. The env seam below can
# override both (test-only, #537).
# Test-only env overrides (issue #537): the SIGHUP test spawns the CLI as a
# SUBPROCESS, so the suite's in-process patches (tests/test_cli.py's
# `_toolchain_ok`, the inline block in `test_a_signal_after_the_final_encode_*
# and the `_encode` helper, which zero both constants) cannot reach it, and its
# 60 s spawn deadline must not measure a 30 s sleep its subject never
# exercises. This is deliberately NOT the shape of an operator knob: it is read
# once at import, has no config key and no CLI flag, and exists so a test can
# reach a constant that lives in the child process (issue #537's review finding
# 2 — the earlier comment wrongly cited $SHRINKRAY_WATCH_OUTPUT, which is
# documented operator surface, and $SHRINKRAY_SMOKE, which no product module
# reads).
#
# The guard is TOTAL (review findings 1 and 2): a value that `float()` accepts
# but that is not a usable duration — `nan`, `inf`, negative, or too large for
# `time.sleep` — must fall back to the default, because `STABLE_MIN_AGE = -5`
# would make `check_stability()` accept a file still being written (the exact
# #437 defect this witness exists to prevent), and `nan`/`inf`/negative/1e10
# make `time.sleep`/`st_mtime` arithmetic raise where no caller expects it.
def _duration_env(var: str, default: float) -> float:
    """Reads a non-negative, finite duration from the environment.

    Args:
        var (str): The environment variable name.
        default (float): The value when unset, unparsable, or unusable.

    Returns:
        float: The override, or the default.
    """
    raw = os.environ.get(var)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    # `float()` accepts nan/inf/negatives; a duration must be finite, >= 0, and
    # small enough that `time.sleep`/`st_mtime` arithmetic cannot overflow
    # (1e10 passes isfinite and overflows sleep — round-2 review finding 1).
    # The cap bounds OVERFLOW ONLY, not the wait: `wait_until_settled`'s cancel
    # event is observed only BETWEEN sleeps, so a legal value up to a day
    # delays a cancel by up to one sleep of that length. At the defaults the
    # #326 contract's "never absorbs a signal for minutes" holds; the seam's
    # values are a test's choice, never an operator's. Larger values are a
    # mistake or an attempt to disable the witness, and fall back to the
    # default.
    if not math.isfinite(value) or value < 0 or value > 86400.0:
        return default
    return value


# `decide`'s verdict for a file below MIN_ENCODE_SECONDS
TOO_SHORT = "too short"
STABLE_CHECK_INTERVAL = _duration_env("SHRINKRAY_STABLE_CHECK_INTERVAL", 30.0)
STABLE_MIN_AGE = _duration_env("SHRINKRAY_STABLE_MIN_AGE", 60.0)
# below this share of its size allocated on disk, a file is sparse: a download
# that wrote its full size up front and has not filled it (issue #479). Video
# is already compressed, so filesystem compression is expected to keep a
# finished file well above it (reasoned, not measured); the margin is generous
# so that a finished file does not trip it
SPARSE_ALLOCATED_FLOOR = 0.9
# the bounded wait's ceiling for the one-shot CLI (issue #437): the watcher
# has no ceiling (it reconsiders on its next pass); a one-shot run reports
# and skips instead of waiting forever on a file that never settles
STABLE_WAIT_LIMIT = 600.0
POLL_INTERVAL = 60.0
# adaptive polling: while the inbox stays idle the sleep between polls grows
# up to this multiple of POLL_INTERVAL (any new candidate resets it back)
MAX_POLL_MULTIPLIER = 4.0


def next_poll_interval(current: float, base: float, found_new: bool) -> float:
    """Computes the next poll interval for the watch loop.

    The interval doubles while the inbox stays idle (fewer checks when
    nothing happens) and resets to the base interval as soon as a poll
    finds new candidates (activity suggests more may be coming).

    Args:
        current (float): The interval that was just used (seconds).
        base (float): The configured base interval (seconds).
        found_new (bool): Whether the last poll found new candidate files.

    Returns:
        float: The next interval in seconds: double the current one, capped
        at base * MAX_POLL_MULTIPLIER, or the base interval on activity.
    """
    if found_new:
        return base
    return min(current * 2.0, base * MAX_POLL_MULTIPLIER)


def _scan_into_db(
    movie: Path,
    root: Path,
    db_file: Path | None,
    first_seen: str | None = None,
    *,
    kept_original: bool = False,
) -> bool:
    """Scans one file into the database before its encode job runs (issue #231).

    PRODUCT.md's watchdog contract is two halves: a stable new or changed file
    is (1) scanned into the database and (2) re-decided from that fresh scan.
    The engine owns the scan (`engine.scan.process_movie`), so the watcher can
    call it without crossing a layer; the DECISION belongs to the encode job
    the queue runs (`submit`). The scan RECORDS the row here (issue #574):
    process_movie computes and never writes, so the write-back is this
    function's job - a file the watchdog saw but whose encode job never ran
    is still catalogued, under the watch root's category. A failed scan
    returns False and the caller leaves the file eligible (it is already in
    `known`, so the retry happens when the file changes).

    Args:
        movie (Path): The file to scan.
        root (Path): The watch root (the scan's category root).
        db_file (Path | None): The database file; None records nothing.
        first_seen (str | None): The sighting from the passes that waited for
            the copy, when the caller already took it from `COPYING`; None
            falls back to looking it up there.
        kept_original (bool): The file is a restored original the operator
            kept; a failure is retried on the next pass (it never changes)
            and the log says so instead of pointing at the encode path.

    Returns:
        bool: True when the scan succeeded (the row recorded, or - on a
            recording failure - logged and left to the encode job's
            recording, `service.ensure_file_row`'s minimal row, or retried
            next pass for a kept original), False when the scan itself
            failed.
    """
    resolved = str(movie.resolve())
    # keep the sighting from the passes that waited for the copy (#945); the
    # record's path is resolved, like the COPYING key
    sighting = first_seen if first_seen is not None else COPYING.get(resolved)
    # the watcher has handled the settled file: it leaves the copying list even
    # if the scan fails or the row write below does (issue #945)
    _drop_copying(resolved)
    if db_file is None:
        return True
    from shrinkray.config import load_config
    from shrinkray.engine.scan import movie_record_from_data

    try:
        data, error = process_movie(movie, root, load_config(), db_file=db_file)
    except OSError as e:
        # the scan's own filesystem reads (getsize/stat) raise on a file
        # that vanished or a mount that dropped (issue #427): a per-file
        # failure, retried when the file changes - never a thread kill
        data, error = None, str(e)
    if data is None:
        retry = "next pass" if kept_original else "when the file changes"
        log_error(f"Scanning '{movie.name}' failed: {error} => retried {retry}.")
        _set_failure(movie, error or "the file cannot be read", db_file)
        return False
    # record the scan's result (issue #574): the row is the catalog's memory
    # of the watchdog's scan. It also preempts the encode path's minimal row
    # (service.ensure_file_row writes category=parent.name when no row
    # exists) - the recorded category stays the watch root's. A recording
    # failure must not fail the scan (the #507/#517 rule: a failed write
    # costs the shortcut, never the measurement); the encode path's own
    # recording then writes its minimal row.
    try:
        connection = db.connect(db_file)
        try:
            record = movie_record_from_data(movie, data)
            record.first_seen = sighting
            db.upsert_file(connection, record)
            connection.commit()
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as e:
        owner = (
            "retried next pass"
            if kept_original
            else "the encode path's own recording writes the row"
        )
        log(f"Recording '{movie.name}'s scan failed ({e}); {owner}.")
    return True


def _set_failure(movie: Path, error: str | None, db_file: Path | None) -> None:
    """Records what the watcher decides about a file without a job (issue #799).

    Args:
        movie (Path): The file.
        error (str | None): Why it failed; None drops its open failure.
        db_file (Path | None): The database file; None records nothing.
    """
    if db_file is None:
        return
    from shrinkray import db

    try:
        connection = db.connect(db_file)
        try:
            if error is None:
                db.clear_failure(connection, movie)
            else:
                db.record_failure(connection, movie, error)
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as e:
        log_error(f"Recording the state of '{movie.name}' failed: {e}")


def _catalog_identities_from_db(
    db_file: Path, connection: sqlite3.Connection | None = None
) -> dict[str, str]:
    """Maps each catalogued path to the identity key its row states.

    Every row in the files table records the mtime and size its scan decided
    from, which is exactly the watcher's identity key - so the database, not
    an in-process set, is the memory (issue #231). A restart seeds from here
    and resumes; a file that changed since its scan is NOT in the set (its
    mtime/size differ) and is re-decided, which is the contract's "a changed
    file is a new question".

    Args:
        db_file (Path): The sqlite database file (caller checked not-None).
        connection (sqlite3.Connection | None): An open connection the caller
            keeps for related reads in the same pass.

    Returns:
        dict[str, str]: Resolved path string => "path:mtime:size" key, one per
            scanned file.
    """
    close = connection is None
    if connection is None:
        connection = db.connect(db_file)
    try:
        rows = connection.execute("SELECT path, mtime, size FROM files").fetchall()
    finally:
        if close:
            connection.close()
    catalog: dict[str, str] = {}
    for row in rows:
        path = str(Path(row["path"]).resolve())
        catalog[path] = f"{path}:{row['mtime']}:{row['size']}"
    return catalog


def _remember_identity(known: set[str], movie: Path) -> None:
    """Records a file's current identity, forgetting older ones at its path.

    The watcher's filter asks "is this path at this size and mtime already
    decided?". Keeping every identity a path ever had let a restored original
    match the identity it carried before its encode and be filtered out
    (issue #776), so only the current one is kept per path.

    Args:
        known (set[str]): The watcher's identity keys.
        movie (Path): The file whose current identity is remembered.

    Raises:
        OSError: The file cannot be stat'ed.
    """
    identity = _identity(movie)
    path = identity.rsplit(":", 2)[0]
    for old in [key for key in known if key.rsplit(":", 2)[0] == path]:
        known.discard(old)
    known.add(identity)


def _sync_known_from_db(known: set[str], db_file: Path, reconciled: dict[str, str]) -> None:
    """Reconciles the in-process known set when a catalog row itself changed.

    The catalog is the watcher's memory (issue #231): an encode job rewrites a
    file's row to its output, and a stale in-process identity for the same path
    would hide the original if it is restored before the watcher sees the
    output (issue #776). Only a row that CHANGED since the watcher last
    reconciled that path is considered, and only a swap's output row is
    adopted: a scan or plan also writes a row for changed bytes, and adopting
    it as already decided would hide the changed film from the watcher
    (invariant 9).
    - A changed row that matches the file on disk and is a swap's output
      (`db.is_swapped_in`) replaces the path's identity so the swapped-in file
      is not reconsidered.
    - A changed row that is stale relative to the file on disk (for example an
      encode's output row while a restored original is back) forgets the old
      identity so the bytes on disk are examined.
    - Any other changed row (a scan or plan of changed bytes) is not adopted:
      the old identity stays, the changed bytes are not in `known` and the
      watcher queues the film from a fresh scan.
    For a path the watcher tracks, a changed row is recorded in `reconciled`
    only after the disk identity was read; a transient read error leaves it
    recorded under its previous value so the next pass tries again (issue
    #1037). A changed row for a path with no tracked identity is recorded
    without a disk read: there is no identity to compare or forget.
    An unchanged row must not reset the identity the watcher set for a changed
    file it skipped without a scan, or for a completed direct swap, or the
    file would be re-decided every pass (issue #776 review finding 1). Rows
    written by another process for a path the watcher does not track yet are
    not absorbed: they remain a question (issue #574).

    Args:
        known (set[str]): The watcher's identity keys.
        db_file (Path): The sqlite database file.
        reconciled (dict[str, str]): Path => catalog identity last seen.
    """
    try:
        connection = db.connect(db_file)
    except (OSError, sqlite3.Error) as e:
        log_error(f"Reading the known files from the database failed: {e} => retried next pass.")
        return
    try:
        try:
            current = _catalog_identities_from_db(db_file, connection=connection)
        except (OSError, sqlite3.Error) as e:
            log_error(
                f"Reading the known files from the database failed: {e} => retried next pass."
            )
            return
        for path, fresh in current.items():
            previous = reconciled.get(path)
            if fresh == previous:
                continue
            matching = [key for key in known if key.rsplit(":", 2)[0] == path]
            if not matching:
                reconciled[path] = fresh
                continue
            try:
                disk = _identity(Path(path))
            except OSError:
                continue
            reconciled[path] = fresh
            if disk != fresh:
                # the row is stale relative to the file on disk (a restored
                # original, or a file changed again since the scan): forget the
                # path's old identity so those bytes are not filtered out
                known.difference_update(matching)
                continue
            if fresh in matching:
                # the watcher already remembers these exact bytes
                continue
            try:
                swapped = db.is_swapped_in(connection, Path(path))
            except (OSError, sqlite3.Error):
                swapped = False
            if swapped:
                known.difference_update(matching)
                known.add(fresh)
        for path in [tracked for tracked in reconciled if tracked not in current]:
            del reconciled[path]
    finally:
        connection.close()


def _is_kept_original(movie: Path, db_file: Path) -> bool | None:
    """Whether the operator kept these exact bytes of the file (issue #776).

    Args:
        movie (Path): The candidate file.
        db_file (Path): The sqlite database file.

    Returns:
        bool | None: True for an active kept-original record matching the
            file's stat. False when there is none. None when the lookup failed
            (logged): the caller holds the file for the next pass instead of
            deciding it (invariant 5).
    """
    try:
        connection = db.connect(db_file)
        try:
            return db.kept_original_active(connection, movie) is not None
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as e:
        log_error(
            f"Looking up whether '{db.escaped_text(movie.name)}' is a kept original failed: {e}"
            " => leaving it alone until the database can be read."
        )
        return None


def _record_kept_skip(
    movie: Path,
    record: Callable[[Path, QualityResult, Path | None], int | None] | None,
    db_file: Path,
) -> bool:
    """Records the skip verdict for a kept original through the caller's seam.

    The skip row and its reason are what the dashboard shows as "operator kept
    original"; a caller without a record callback still has a failure cleared.

    Args:
        movie (Path): The kept file.
        record (Callable | None): The persistence callback watch() received.
        db_file (Path): The sqlite database file.

    Returns:
        bool: True when the skip verdict was recorded (or there was no record
            callback to write it through); False when writing it failed and the
            next pass must retry.
    """
    if record is None:
        _set_failure(movie, None, db_file)
        return True
    try:
        found = movie.stat()
        result = QualityResult(
            input=movie,
            output=movie,
            success=False,
            target_vmaf=DEFAULT_TARGET_VMAF,
            skipped_reason=KEPT_ORIGINAL_REASON,
            error=kept_original_error(KEPT_ORIGINAL_REASON),
            input_size=found.st_size,
            input_mtime=found.st_mtime,
        )
        record(movie, result, None)
        return True
    except (OSError, RuntimeError, sqlite3.Error) as e:
        log_error(f"Recording the kept original '{db.escaped_text(movie.name)}' failed: {e}")
    _set_failure(movie, None, db_file)
    return False


def _catalog_records_file(
    movie: Path, db_file: Path, connection: sqlite3.Connection | None = None
) -> bool:
    """Whether the catalog row for a file already holds its current stat.

    Args:
        movie (Path): The library file.
        db_file (Path): The sqlite database file.
        connection (sqlite3.Connection | None): A connection the caller keeps
            open, when it is checking several records in one pass.

    Returns:
        bool: True when the row's size and mtime match the file on disk.
    """
    try:
        found = movie.stat()
        close = connection is None
        if connection is None:
            connection = db.connect(db_file)
        try:
            row = connection.execute(
                "SELECT mtime, size FROM files WHERE path IN (?, ?)",
                (str(movie), str(movie.resolve())),
            ).fetchone()
        finally:
            if close:
                connection.close()
    except (OSError, sqlite3.Error):
        return False
    return (
        row is not None
        and int(row["size"]) == found.st_size
        and float(row["mtime"]) == found.st_mtime
    )


def _kept_skip_recorded(
    movie: Path, db_file: Path, connection: sqlite3.Connection | None = None
) -> bool:
    """Whether the newest decision recorded for a file is its kept-original skip.

    A crash between the scan row and the skip row, a failed skip write, or
    another process's scan (`shrinkray plan --db`) can leave the catalog row
    matching the restored bytes without the skip verdict the dashboards read
    (issue #776 review).

    Args:
        movie (Path): The kept file.
        db_file (Path): The sqlite database file.
        connection (sqlite3.Connection | None): A connection the caller keeps
            open, when it is checking several records in one pass.

    Returns:
        bool: True when the newest encode row for the file is a skip with
            `operator kept original`.
    """
    try:
        close = connection is None
        if connection is None:
            connection = db.connect(db_file)
        try:
            resolved = str(movie.resolve())
            row = connection.execute(
                """
                SELECT e.outcome, e.outcome_reason, e.encoded_at,
                       k.created_at AS kept_at
                FROM encodes e
                JOIN files f ON f.id = e.file_id
                LEFT JOIN kept_originals k ON k.path = ?
                WHERE f.path IN (?, ?)
                ORDER BY e.id DESC
                LIMIT 1
                """,
                (resolved, str(movie), resolved),
            ).fetchone()
        finally:
            if close:
                connection.close()
    except (OSError, sqlite3.Error):
        return False
    if row is None or row["outcome"] != "skipped" or row["outcome_reason"] != KEPT_ORIGINAL_REASON:
        return False
    kept_at = row["kept_at"]
    return kept_at is None or str(row["encoded_at"]) >= str(kept_at)


def _handle_kept_original(
    movie: Path,
    root: Path,
    known: set[str],
    db_file: Path,
    record: Callable[[Path, QualityResult, Path | None], int | None] | None,
    sighting: str | None = None,
) -> None:
    """Refreshes the catalog and records the skip for a kept original.

    A failed scan, catalog write or skip record drops the file's identity so
    nothing hides it in between and the next pass retries it; the kept lookup
    keeps protecting the file meanwhile (issue #776 review).
    """
    if (
        _scan_into_db(movie, root, db_file, sighting, kept_original=True)
        and _catalog_records_file(movie, db_file)
        and _record_kept_skip(movie, record, db_file)
    ):
        with suppress(OSError):
            _remember_identity(known, movie)
        log(f"Skipping '{db.escaped_text(movie.name)}': {KEPT_ORIGINAL_REASON}.")
        return
    with suppress(OSError):
        known.discard(_identity(movie))
    log_error(
        f"Skipping '{db.escaped_text(movie.name)}' as a kept original failed => retried next pass."
    )


def _refresh_kept_originals(
    roots: list[Path],
    known: set[str],
    db_file: Path,
    record: Callable[[Path, QualityResult, Path | None], int | None] | None,
) -> set[str]:
    """Refreshes active kept originals before the pass-level guards run.

    A restored original is a catalog refresh, not an encode: it is scanned and
    its skip recorded even while the watcher is paused, outside its encode
    window, or below the disk floor, so Library and Overview reflect the file
    within one poll (issue #776 review). A record whose catalog row already
    matches the file and whose skip verdict is recorded is left alone; a
    matching catalog row without the skip verdict (a crash, another process's
    scan, a failed write) gets the skip recorded without re-scanning; a failed
    scan, row write or skip record leaves its identity unremembered so the
    next pass retries it.

    Args:
        roots (list[Path]): The watched folders.
        known (set[str]): The watcher's identity keys.
        db_file (Path): The sqlite database file.
        record (Callable | None): The persistence callback watch() received.

    Returns:
        set[str]: Resolved paths attempted this pass, so the candidate loop
            does not try the same failed scan twice in one pass.
    """
    attempted: set[str] = set()
    try:
        connection = db.connect(db_file)
    except (OSError, sqlite3.Error) as e:
        log_error(f"Reading the kept originals failed: {e} => retried next pass.")
        return attempted
    try:
        try:
            rows = db.list_kept_originals(connection)
        except (OSError, sqlite3.Error) as e:
            log_error(f"Reading the kept originals failed: {e} => retried next pass.")
            return attempted
        resolved_roots = [root.resolve() for root in roots]
        for row in rows:
            movie = Path(row["path"])
            try:
                found = movie.stat()
            except OSError:
                continue
            if (
                not stat.S_ISREG(found.st_mode)
                or int(row["size"]) != found.st_size
                or float(row["mtime"]) != found.st_mtime
            ):
                continue
            root = next(
                (
                    candidate
                    for candidate, resolved in zip(roots, resolved_roots, strict=True)
                    if movie.is_relative_to(resolved)
                ),
                None,
            )
            if root is None or not db.is_storable_path(movie):
                continue
            if _catalog_records_file(movie, db_file, connection=connection):
                if record is None or _kept_skip_recorded(movie, db_file, connection=connection):
                    with suppress(OSError):
                        _remember_identity(known, movie)
                    continue
                attempted.add(str(movie))
                key = str(movie)
                sighting = COPYING.get(key)
                _drop_copying(key)
                if _record_kept_skip(movie, record, db_file):
                    with suppress(OSError):
                        _remember_identity(known, movie)
                    log(f"Skipping '{db.escaped_text(movie.name)}': {KEPT_ORIGINAL_REASON}.")
                else:
                    with suppress(OSError):
                        known.discard(_identity(movie))
                    log_error(
                        f"Skipping '{db.escaped_text(movie.name)}' as a kept original failed "
                        "=> retried next pass."
                    )
                continue
            try:
                stability = check_stability(movie)
            except OSError:
                stability = None
            if stability is None or stability.young_for > 0 or stability.incomplete is not None:
                continue
            attempted.add(str(movie))
            key = str(movie)
            sighting = COPYING.get(key)
            _drop_copying(key)
            _handle_kept_original(movie, root, known, db_file, record, sighting)
    finally:
        connection.close()
    return attempted


def _record_too_short(
    movie: Path,
    target_vmaf: float,
    record: Callable[[Path, QualityResult, Path | None], int | None] | None,
    db_file: Path,
    plan_id: int,
) -> bool:
    """Records the watcher's too-short verdict and replaces the failure plan.

    The skip row is written through `record` at most once for these bytes, so
    a failed plan write does not duplicate the film's history; the stale
    failure plan row is then retagged as a `too short` plan by row id, so the
    durable-skip readers recognise the verdict and a concurrent job's newer
    plan is untouched. A caller without a `record` seam writes nothing and
    leaves the plan row alone.

    Args:
        movie (Path): The movie file.
        target_vmaf (float): The VMAF target the file was decided under.
        record (Callable | None): The persistence callback watch() received.
        db_file (Path): The sqlite database file.
        plan_id (int): The recorded failure plan row to replace.

    Returns:
        bool: True when the verdict is stored (or a concurrent decision
            already replaced the plan row); False when nothing could be
            written or a write failed, so the caller retries next pass.
    """
    if record is None:
        return False
    try:
        found = movie.stat()
        result = QualityResult(
            input=movie,
            output=movie,
            success=False,
            target_vmaf=target_vmaf,
            skipped_reason=TOO_SHORT,
            error=f"duration is below the {MIN_ENCODE_SECONDS:.0f}s minimum",
            input_size=found.st_size,
            input_mtime=found.st_mtime,
        )
    except OSError as e:
        log_error(
            f"Reading '{db.escaped_text(movie.name)}' for the too-short skip failed: {e}"
            " => retried next pass."
        )
        return False
    try:
        connection = db.connect(db_file)
        try:
            row = connection.execute(
                "SELECT file_id, skipped_reason, created_at FROM plans WHERE id = ?",
                (plan_id,),
            ).fetchone()
            if row is None or row["skipped_reason"] != KEPT_ORIGINAL_UNREADABLE_REASON:
                # a concurrent decision replaced or cleared the failure plan
                return True
            latest = connection.execute(
                "SELECT outcome, outcome_reason, encoded_at FROM encodes "
                "WHERE file_id = ? ORDER BY id DESC LIMIT 1",
                (int(row["file_id"]),),
            ).fetchone()
            recorded = (
                latest is not None
                and latest["outcome"] == "skipped"
                and latest["outcome_reason"] == TOO_SHORT
                and str(latest["encoded_at"]) >= str(row["created_at"])
            )
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as e:
        log_error(
            f"Reading the recorded kept-original failure for '{db.escaped_text(movie.name)}' "
            f"failed: {e} => retried next pass."
        )
        return False
    if not recorded:
        try:
            record(movie, result, None)
        except (OSError, RuntimeError, sqlite3.Error) as e:
            log_error(
                f"Recording the too-short skip for '{db.escaped_text(movie.name)}' failed: {e}"
                " => retried next pass."
            )
            return False
    try:
        connection = db.connect(db_file)
        try:
            db.retag_plan_skip(connection, plan_id, TOO_SHORT)
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as e:
        log_error(
            f"Replacing the recorded kept-original failure for '{db.escaped_text(movie.name)}' "
            f"failed: {e} => retried next pass."
        )
        return False
    return True


def _job_active(path: Path, active: set[Path]) -> bool:
    """Whether a queued or running job covers this path.

    A job's payload names a file or a folder, and a folder job covers every
    film below it (the queue resolves folder payloads the same way), so a
    match is the film's path, raw or resolved, equal to a target or below it.

    Args:
        path (Path): The catalogued file path.
        active (set[Path]): Payload targets of films with a queued or running
            job.

    Returns:
        bool: True when the path, raw or resolved, is covered by `active`.
    """
    candidates = [path]
    with suppress(OSError, RuntimeError):
        candidates.append(path.resolve())
    targets: set[Path] = set()
    for target in active:
        targets.add(target)
        with suppress(OSError, RuntimeError):
            targets.add(target.resolve())
    return any(
        candidate == target or candidate.is_relative_to(target)
        for candidate in candidates
        for target in targets
    )


def _resolved_watched_paths(movies: Iterable[Path]) -> set[str]:
    """Resolves the movie files one walk of the watched folders found.

    The catalog stores a film's resolved path, so a symbolic link under a
    watched folder whose target lies elsewhere is catalogued under that
    target. Resolving the movie files the pass already walked finds the link's
    target the same way, so a stored plan for the target still counts as a
    film under the watched folders (issue #1047) without walking the roots a
    second time.

    Args:
        movies (Iterable[Path]): The movie files the pass discovered below
            the watched folders.

    Returns:
        set[str]: Resolved path strings of those movie files.
    """
    reached: set[str] = set()
    for movie in movies:
        with suppress(OSError, RuntimeError):
            reached.add(str(movie.resolve()))
    return reached


def _retry_kept_check_failures(
    known: set[str],
    db_file: Path,
    roots: list[Path],
    retried: set[int],
    active_jobs: Callable[[], set[Path]] | None = None,
    walked: Iterable[Path] | None = None,
) -> dict[str, tuple[int, str]]:
    """Offers films left alone by a failed kept-original lookup for a new decision.

    A resident plan or encode job that could not read the kept-original
    database recorded the fail-closed skip `kept-original check failed`, and
    the watcher kept the film's identity, so the film stayed skipped when the
    database could be read again (issue #1047). On a readable database whose
    stored plan still holds that skip for the film's bytes, the identity is
    forgotten so the candidate walk offers the film again; an active
    kept-original record is left to `_refresh_kept_originals`. Only films under
    `roots` are considered, including a symbolic link under a watched folder
    whose catalogued target lies elsewhere (matched through `walked`), and a
    swapped-in output of ShrinkRay's own swap (which the watcher never
    re-decides) has its stale failure plan cleared once instead of being
    offered.

    A plan id in `retried` has already been offered by the watcher for this
    plan row (queued, or suppressed after a cheap skip that recorded no
    verdict) and stays suppressed while the row still names the failure skip,
    so an operator-cancelled job or a pass that cannot reach the row's path
    leaves the film alone like an ordinary watcher film; a replaced, retagged
    or deleted row frees the id. `active_jobs` separately suppresses a row
    whose film a queued or running job (file or folder payload) already
    covers. An open failure or a changed file stat excludes the row.

    Args:
        known (set[str]): The watcher's identity keys.
        db_file (Path): The sqlite database file.
        roots (list[Path]): The watched folders; plans outside them are not
            offered unless a folder holds a symbolic link to the film.
        retried (set[int]): Plan row ids the watcher has already consumed for
            this run (queued, or suppressed after a cheap skip); pruned when a
            plan row no longer names the failure skip.
        active_jobs (Callable[[], set[Path]] | None): Returns the payload
            targets of films with a queued or running job; None skips the
            active-job check.
        walked (Iterable[Path] | None): The movie files the pass's walk of
            `roots` found, used only when a stored plan path lies outside them
            to match a symbolic link's target; None treats such plans as
            outside and does not offer them.

    Returns:
        dict[str, tuple[int, str]]: Resolved path string => (plan row id,
            catalogued path string) for each film whose identity was forgotten
            this pass.
    """
    try:
        connection = db.connect(db_file)
    except (OSError, sqlite3.Error) as e:
        log_error(f"Reading the recorded kept-original failures failed: {e} => retried next pass.")
        return {}
    try:
        try:
            rows = db.plan_skip_rows(connection, KEPT_ORIGINAL_UNREADABLE_REASON)
        except (OSError, sqlite3.Error) as e:
            log_error(
                f"Reading the recorded kept-original failures failed: {e} => retried next pass."
            )
            return {}
        retried.intersection_update(int(row["plan_id"]) for row in rows)
        resolved_roots = [root.resolve() for root in roots]
        current: dict[int, tuple[Path, float, int]] = {}
        outside: list[sqlite3.Row] = []
        for row in rows:
            path = Path(str(row["path"]))
            if any(path.is_relative_to(root) for root in resolved_roots):
                current[int(row["plan_id"])] = (
                    path,
                    float(row["input_mtime"]),
                    int(row["input_size"]),
                )
            else:
                outside.append(row)
        if outside:
            reached = _resolved_watched_paths(walked or ())
            for row in outside:
                path = Path(str(row["path"]))
                try:
                    reached_path = str(path.resolve())
                except (OSError, RuntimeError):
                    continue
                if reached_path in reached:
                    current[int(row["plan_id"])] = (
                        path,
                        float(row["input_mtime"]),
                        int(row["input_size"]),
                    )
        active: set[Path] | None = None
        if active_jobs is not None:
            try:
                active = active_jobs()
            except (OSError, sqlite3.Error) as e:
                log_error(f"Reading the active jobs failed: {e} => retried next pass.")
                return {}
        offered: dict[str, tuple[int, str]] = {}
        for plan_id, (path, input_mtime, input_size) in current.items():
            if plan_id in retried:
                continue
            if active is not None and _job_active(path, active):
                continue
            try:
                matches = db.plan_skip_matches(connection, path, input_mtime, input_size)
            except (OSError, sqlite3.Error) as e:
                log_error(
                    f"Checking the recorded kept-original failure for "
                    f"'{db.escaped_text(path.name)}' failed: {e} => retried next pass."
                )
                continue
            if not matches:
                continue
            try:
                own = db.is_swapped_in(connection, path)
            except (OSError, sqlite3.Error) as e:
                log_error(
                    f"Checking whether '{db.escaped_text(path.name)}' is a swapped-in "
                    f"output failed: {e} => retried next pass."
                )
                continue
            if own:
                try:
                    db.delete_plan(connection, plan_id)
                except (OSError, sqlite3.Error) as e:
                    log_error(
                        f"Clearing the stale kept-original failure of swapped-in "
                        f"'{db.escaped_text(path.name)}' failed: {e} => retried next pass."
                    )
                continue
            try:
                kept = db.kept_original_active(connection, path)
            except (OSError, sqlite3.Error) as e:
                log_error(
                    f"Reading whether '{db.escaped_text(path.name)}' is a kept original "
                    f"failed: {e} => retried next pass."
                )
                continue
            if kept is not None:
                continue
            try:
                resolved = str(path.resolve())
            except (OSError, RuntimeError) as e:
                log_error(
                    f"Resolving '{db.escaped_text(path.name)}' failed: {e} => retried next pass."
                )
                continue
            matching = [key for key in known if key.rsplit(":", 2)[0] == resolved]
            if matching:
                known.difference_update(matching)
                log(
                    f"Trying '{db.escaped_text(path.name)}' again: "
                    "the kept-original record can be read again."
                )
            offered[resolved] = (plan_id, str(path))
        return offered
    finally:
        connection.close()


def _is_own_output(movie: Path, db_file: Path) -> bool:
    """Whether a swap put this file into the library (issue #780).

    Asked for each candidate, not once per pass: a swap can happen while a
    pass over many new files runs.

    Args:
        movie (Path): The candidate.
        db_file (Path): The sqlite database file.

    Returns:
        bool: True for ShrinkRay's own unchanged output. False when that cannot
            be read: the file is then queued, and its job finds it encoded.
    """
    from shrinkray import db

    try:
        connection = db.connect(db_file)
        try:
            return db.is_swapped_in(connection, movie)
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as e:
        log_error(f"Looking up whether '{movie.name}' is a swapped-in file failed: {e}")
        return False


def _drop_failures_of_gone_files(roots: list[Path], db_file: Path) -> None:
    """Drops the open failures of files that are gone, or back (issue #799).

    A deleted or renamed file is never decided again, and a scan, which drops
    the failure with the file's row, only runs at a start with the backlog on.
    Nor is a file that an interrupted swap had taken from its path: whoever put
    it back, it is the file the library knows.

    Args:
        roots (list[Path]): The watched folders.
        db_file (Path): The sqlite database file.
    """
    from shrinkray import db

    watched = [root.resolve() for root in roots]
    try:
        connection = db.connect(db_file)
        try:
            for row in db.open_failures(connection, limit=-1)[1]:
                path = Path(row["path"])
                back = row["path_empty"] and not row["encode_failed"] and os.path.exists(path)
                if back:
                    log(f"'{path.name}' is back at its path: its failure is no longer open.")
                    db.drop_failure(connection, row["id"])
                elif _is_gone(path, watched):
                    log(f"'{path.name}' is gone: its failure is no longer open.")
                    db.drop_failure(connection, row["id"])
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as e:
        log_error(f"Looking for failed files that are gone failed: {e} => retried next pass.")


def _reset_files_that_are_back(roots: list[Path], extensions: list[str], db_file: Path) -> None:
    """Ends the grace period of missing files that are there again (issue #874).

    The watcher knows such a file and does nothing with it, and a scan only runs
    at a start with the backlog on. Without this, a folder that is away again at
    a later start would count as missing since the earlier one, and the first
    scan would delete the encode history of its files.

    Args:
        roots (list[Path]): The watched folders.
        extensions (list[str]): The extensions of the library's files.
        db_file (Path): The sqlite database file.
    """
    from shrinkray import db

    try:
        connection = db.connect(db_file)
        try:
            there = [path for path in db.missing_paths(connection) if os.path.isfile(path)]
            if not there:
                return
            # by the scan's own rules: a file that the library leaves out (its
            # suffix, a dot-directory) is missing for a scan although it is there
            found = {
                str(movie)
                for root in roots
                for movie in find_movies(root, extensions, report=False)
            }
            back = [path for path in there if path in found]
            if back:
                db.reset_missing(connection, back)
                log(f"Recovered {len(back)} previously missing movie(s).")
        finally:
            connection.close()
    except (OSError, RuntimeError, sqlite3.Error) as e:
        # RuntimeError: a link that leads to itself, before Python 3.13
        log_error(f"Looking for missing files that are back failed: {e} => retried next pass.")


def _is_gone(path: Path, roots: list[Path]) -> bool:
    """Whether a file was removed, and not only the folder it is in unmounted.

    The folder of a mount that is not there stands empty. So the closest folder
    above the file that still exists must hold something, apart from the
    watcher's own staging folder. A file with its original or a staging copy
    beside it is not gone either: a swap that failed halfway leaves its path
    empty. A path that leads elsewhere, because a folder in it was replaced by
    a link, is gone: what fails there now is recorded under its own path.

    Args:
        path (Path): The file.
        roots (list[Path]): The watched folders; outside them nothing is gone.

    Returns:
        bool: True when the file is gone for certain.
    """
    try:
        path.lstat()
        return path.resolve() != path
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, RuntimeError):
        # RuntimeError: a link that leads to itself, before Python 3.13
        return False
    if swap_leftover(path):
        return False
    if path.resolve() != path:
        return True
    for folder in path.parents:
        if not any(folder.is_relative_to(root) for root in roots):
            return False
        try:
            return any(not name.startswith(STAGING_DIR_PREFIX) for name in os.listdir(folder))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return False
    return False


def find_new_movies(
    inbox: Path,
    extensions: list[str],
    known: set[str],
    *,
    unreadable: list[Path] | None = None,
    errors: list[str] | None = None,
    movies: list[Path] | None = None,
) -> list[Path]:
    """Finds movie files under the roots that are not in the known set.

    The tree is walked RECURSIVELY, not one directory: Mode B's watchdog is
    specified over the mounted library, where a new file can appear in any
    subdirectory. An inbox only ever catches what someone drops in one folder.
    The walk shares the scanner's rules (`discover_movie_files`, issue #935):
    dot-directories and staging paths are not library content, and a folder
    that cannot be listed is reported instead of silently skipped.

    A path is "known" when it is in `known` at the same mtime and size, so a
    CHANGED file (same path, new content) is a new question and gets
    re-decided. A file that is still being written is filtered by the caller's
    stability check, not here.

    Args:
        inbox (Path): The root directory to watch (walked recursively).
        extensions (list[str]): The extensions to search for.
        known (set[str]): "path:mtime:size" keys that were already decided.
        unreadable (list[Path] | None): Extended with the folders the walk
            could not list or enter.
        errors (list[str] | None): When given, extended with the warning
            messages for read errors that are not a permission refusal.
        movies (list[Path] | None): The movie files a walk of `inbox` already
            found this pass; None walks `inbox` here. The watcher passes the
            pass's walk so one pass walks its roots once.

    Returns:
        list[Path]: The new or changed movie files.
    """
    if movies is None:
        found, folders = discover_movie_files(inbox, extensions, errors=errors)
        if unreadable is not None:
            unreadable.extend(folders)
        movies = found
    kept = []
    for m in movies:
        try:
            identity = _identity(m)
        except OSError:
            # a dangling entry: the file vanished between the listing and
            # this stat (issue #427's discovery-class escapes) - skip it;
            # it is gone, there is nothing to watch
            continue
        if identity not in known:
            kept.append(m)
    return kept


@dataclass(frozen=True)
class UnreadableFolders:
    """What the watcher's last walk published (issues #935, #1040).

    Kept as one immutable value, replaced as a whole, so a status read never
    pairs one walk's list with another walk's stamp.

    Attributes:
        folders (tuple[str, ...]): Sorted paths the walk could not list or
            enter; empty when it could read every folder.
        at (str | None): When that walk published the list (UTC), or None
            before any walk has run.
    """

    folders: tuple[str, ...] = ()
    at: str | None = None


def _publish_unreadable(
    folders: list[Path], reported: set[str], warnings: list[str] | None = None
) -> set[str]:
    """Publishes the folders the walk could not list and logs new problems.

    The status field changes on every full pass, and on held-back passes on the
    idle backoff (every 4 minutes by default); a folder newly unreadable, or a
    read error that was not a permission refusal, is logged once per change
    (issue #935): the same key stays in the returned set while it persists, so
    the next pass does not repeat the line.

    Args:
        folders (list[Path]): The folders the walk could not list or enter.
        reported (set[str]): The keys reported on the previous pass.
        warnings (list[str]): Warning messages for read errors that are not a
            permission refusal.

    Returns:
        set[str]: The folder paths and warning messages reported on this pass.
    """
    global UNREADABLE_FOLDERS
    UNREADABLE_FOLDERS = UnreadableFolders(
        folders=tuple(sorted({str(folder) for folder in folders})),
        at=_utc_stamp(),
    )
    for folder in UNREADABLE_FOLDERS.folders:
        if folder not in reported:
            log_error(unreadable_folder_message(Path(folder)))
    for message in sorted(set(warnings or ())):
        if message not in reported:
            log_warning(message)
    return set(UNREADABLE_FOLDERS.folders) | set(warnings or ())


def _refresh_unreadable(roots: list[Path], extensions: list[str], reported: set[str]) -> set[str]:
    """Walks the roots read-only and publishes what could not be listed (issue #935).

    Used on passes the watcher holds back (paused, outside the encode window,
    disk floor): the status still names the folders that cannot be read now,
    without encoding anything or adding a file to `known`. Other read errors
    are collected and deduplicated like the folders.

    Args:
        roots (list[Path]): The watched folders.
        extensions (list[str]): The extensions of the library's files.
        reported (set[str]): The keys reported on the previous pass.

    Returns:
        set[str]: The keys reported on this pass.
    """
    folders: list[Path] = []
    warnings: list[str] = []
    for root in roots:
        _, unreadable = discover_movie_files(root, extensions, errors=warnings)
        folders.extend(unreadable)
    return _publish_unreadable(folders, reported, warnings)


def _identity(path: Path) -> str:
    """Returns the change-tracking key of one movie file.

    mtime and size are part of the key so a CHANGED file at the same path is a
    new question, not a file the watcher remembers deciding. Without them a
    replaced file would never be re-scanned.

    Args:
        path (Path): The movie file.

    Returns:
        str: "absolute path:mtime:size".
    """
    stat = path.stat()
    return f"{path.resolve()}:{stat.st_mtime}:{stat.st_size}"


@dataclass(frozen=True)
class Stability:
    """One `stat()`'s verdict on whether a file is complete (issue #479).

    Attributes:
        young_for (float): Seconds until the file's last write is
            STABLE_MIN_AGE old; 0.0 once it is. Positive means a writer may
            still be at work: wait that long, then ask again.
        incomplete (str | None): Why a file old enough for the age check is
            still not complete, worded for the operator; None when it is
            complete or its allocation cannot be judged.
    """

    young_for: float
    incomplete: str | None

    @property
    def settled(self) -> bool:
        """True when the file may be decided on now."""
        return self.young_for == 0.0 and self.incomplete is None

    @property
    def not_settled_reason(self) -> str:
        """Why the file may not be decided on yet, worded for the operator.

        The single source of that wording (#587's review): `plan`'s wait
        row (#587) and the boot backlog's plan and encode jobs (#586)
        report this property instead of building their own sentences, so
        the wording lives with the verdict it explains. Only asked of a
        verdict that is not `settled`: a settled verdict has no reason.

        Returns:
            str: The witness's reason: `incomplete`'s own wording when the
                sparse verdict judged the file, otherwise the sentence
                naming the time since the last write.
        """
        if self.incomplete is not None:
            return self.incomplete
        # clamped at 0 for a clock-skewed future mtime (a file written by a
        # fast clock must not read "only -3600 s ago") and floored, never
        # rounded, so the sentence cannot claim the file is old enough at
        # the very threshold it says it needs
        age = max(0.0, STABLE_MIN_AGE - self.young_for)
        return (
            f"not complete: last write only {math.floor(age):.0f} s ago "
            f"(needs {STABLE_MIN_AGE:g} s of quiet)"
        )


def _allocated_fraction(stat: os.stat_result) -> float | None:
    """The share of a file's size that is allocated on disk.

    `st_blocks` counts 512-byte units on every POSIX platform. Windows has no
    `st_blocks`, and some FUSE/SMB filesystems report 0 for a complete file:
    both mean "unknown", never "sparse" (the maintainer's #479 refinement A).
    A file with nothing allocated at all is all zeros, which no probe reads
    as a video stream, so treating it as unknown cannot lead to an encode.

    Args:
        stat (os.stat_result): The file's stat.

    Returns:
        float | None: allocated bytes / size, or None when it cannot be judged.
    """
    blocks: int | None = getattr(stat, "st_blocks", None)
    if not blocks or stat.st_size == 0:
        return None
    return blocks * 512 / stat.st_size


def check_stability(path: Path) -> Stability:
    """Judges from a single `stat()` whether a file has finished arriving.

    The witness (issue #479, replacing #437's size re-check): the file's last
    write is at least STABLE_MIN_AGE old, and it is not sparse. Every write
    updates mtime, so a file still being written always looks young; an old
    mtime means nothing wrote for STABLE_MIN_AGE. That made the old 30 s size
    comparison a second, shorter copy of the age question, paid by every
    settled file. What the age check cannot see is a sparse download that
    stalled: it reports its full size from the start, and only its allocated
    blocks show the holes. Video is already compressed, so a finished file on
    a compressing filesystem (ZFS, btrfs) is expected to stay well above
    SPARSE_ALLOCATED_FLOOR (reasoned, not measured). Accepted gaps: a fully preallocated (fallocate)
    download that stalls, and a network mount serving stale metadata. #436's
    run identity aborts a run whose file changes while it is measured, up to
    the start of the final encode - not during or after that encode.

    Args:
        path (Path): The file to judge.

    Returns:
        Stability: The verdict; it never sleeps.

    Raises:
        OSError: When the file cannot be stat'ed (vanished, unreadable).
    """
    stat = path.stat()
    young_for = STABLE_MIN_AGE - (time.time() - stat.st_mtime)
    if young_for > 0:
        return Stability(young_for=young_for, incomplete=None)
    allocated = _allocated_fraction(stat)
    if allocated is not None and allocated < SPARSE_ALLOCATED_FLOOR:
        # floor, not round: 89.6 % must not read as the 90 % that passes
        return Stability(
            young_for=0.0,
            incomplete=(
                f"appears incomplete: only {math.floor(allocated * 100)} % of its size "
                "is allocated on disk (a stalled download?)"
            ),
        )
    return Stability(young_for=0.0, incomplete=None)


def wait_until_settled(
    path: Path,
    limit: float = STABLE_WAIT_LIMIT,
    cancel: threading.Event | None = None,
) -> str | None:
    """Waits, bounded and cancel-aware, until the file may be decided on; the
    one-shot CLI's entry to the witness the watcher uses (issues #437, #479).

    A settled file returns at once, with no sleep. A young file sleeps its
    remaining age and is judged again, so a file written meanwhile waits
    again from its new mtime. An old file that is still incomplete (sparse)
    is not waited on: it is a stalled download, and waiting would not finish
    it - the reason is returned at once and the caller skips the file. The
    watcher calls `check_stability` directly once per candidate per pass; it
    needs no bound because it reconsiders on its next pass.

    Args:
        path (Path): The file to wait for.
        limit (float): Total seconds to wait before giving up. A wait that
            would end past the limit gives up before sleeping.
        cancel (threading.Event | None): Cooperative cancellation, checked
            after every sleep (the #326 contract: closing the terminal
            cancels the wait too). A cancel that arrives DURING a sleep is
            honoured at the next check, so the worst case is one sleep: the
            remaining age (up to STABLE_MIN_AGE, 60 s at the default) or,
            on the unreadable-file retry, STABLE_CHECK_INTERVAL (30 s).

    Returns:
        str | None: None when the file settled; otherwise why it is skipped,
            worded for the operator. The file stays eligible: a later run
            decides it again.

    Raises:
        Cancelled: When the cancel event fires during the wait.
    """
    deadline = time.monotonic() + limit
    while True:
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled while waiting for the file to settle")
        try:
            verdict = check_stability(path)
        except OSError as e:
            # vanished or unreadable: retried on the interval until the limit
            if time.monotonic() + STABLE_CHECK_INTERVAL >= deadline:
                return f"could not be read within {int(limit)} s ({e})"
            time.sleep(STABLE_CHECK_INTERVAL)
            continue
        if verdict.incomplete is not None:
            return verdict.incomplete
        if verdict.settled:
            return None
        if time.monotonic() + verdict.young_for >= deadline:
            return f"did not settle within {int(limit)} s (still copying?)"
        time.sleep(verdict.young_for)


def decide(movie: Path, target_vmaf: float, encoder: str) -> str:
    """Decides what to do with a movie without encoding it.

    Applies only the CHEAP pre-checks (duration minimum, binary presence);
    the skip decisions that need probing (no size gain, target unreachable)
    happen inside encode_with_quality, which reports them via
    skipped_reason. This used to run the full probe here and then discard
    the CRF - double probe cost for nothing.

    Args:
        movie (Path): The movie file.
        target_vmaf (float): The VMAF quality floor (unused here since the
            quality search owns the skip rules; kept for signature
            compatibility).
        encoder (str): The video encoder (unused here, same reason).

    Returns:
        str: 'encode' or a cheap skip reason.
    """
    duration = probe_duration_seconds(movie)
    if duration is None:
        # unreadable/corrupt file (or missing ffprobe): let the encode path
        # decide => it reports the error properly instead of looping forever
        return "encode"
    if duration < MIN_ENCODE_SECONDS:
        return TOO_SHORT

    handbrake = find_handbrake()
    if handbrake is None:
        return f"'{HANDBRAKE_BINARY}' not found"
    return "encode"


def acquire_lock(lock_file: Path) -> bool:
    """Tries to acquire the single-instance lock.

    The lock's authority is the OS, not the file's text: an exclusive
    non-blocking file lock (fcntl.flock on POSIX, msvcrt.locking on
    Windows) held on an open descriptor for the process lifetime. The OS
    releases it when the process dies, so a stale file - a container
    restart that reuses PID 1, a crashed run - can never make the watcher
    refuse to start (issue #648; the PID heuristic it replaces read its
    own PID from the leftover file and saw a live process). A genuinely
    live second watcher holds its own descriptor's lock and still blocks.
    The file is never unlinked while or after holding the lock: a stable
    inode is what makes "the lock" one object - unlinking it after release
    let a third process create a fresh inode and run alongside the second
    (the classic unlink race).

    Args:
        lock_file (Path): The lock file path (the owner PID in it is
            diagnostics only).

    Returns:
        bool: True if the lock was acquired (this is the only watcher);
            False only when the OS lock is held by someone else.

    Raises:
        OSError: An infrastructure failure (the directory cannot be
            created, the path is not a regular file, the lock call failed
            for a reason other than "held") - the caller records the real
            cause instead of mistaking it for "another watcher".
    """
    global _LOCK_FD
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    # O_NOFOLLOW (POSIX): a symlink planted at the fixed lock path must not
    # make us truncate someone else's file (issue #648 review); %TEMP% is
    # per-user on Windows, where the flag does not exist
    fd = os.open(
        lock_file,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        import stat

        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"the lock path is not a regular file: {lock_file}")
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # POSIX: the lock is held by another watcher - the one legitimate
        # refusal
        os.close(fd)
        return False
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            # Windows: msvcrt.locking reports a held lock as EACCES/EDEADLK
            return False
        raise
    # acquired: keep the descriptor open (the lock lives on it) and record
    # the owner for diagnostics - a reader can see who holds the file even
    # though the text decides nothing
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
    except OSError as e:
        # the lock is held regardless; the PID text is diagnostics only, but
        # a reader counting on it should know it may be stale
        log_error(f"The lock file's owner-PID note could not be written: {e}")
    _LOCK_FD = fd
    return True


class _FsWaiter:
    """Wakes the watch loop early when the filesystem changes (issue #176).

    The waiter replaces the loop's plain sleep: `wait()` returns on an fs
    event or the stop event, whichever comes first, and otherwise after the
    full interval. It never bypasses the stability check (a still-writing
    file is deferred exactly as before). Platforms without a supported event
    API (and every error path) fall back to the plain sleep, which is
    today's behavior.

    Linux: inotify via ctypes (recursive watches on each root; a watch
    descriptor budget caps the recursion). Windows: ReadDirectoryChangesW
    via ctypes on a background thread per root. Everywhere else: disabled —
    `wait()` just sleeps.
    """

    _IN_CLOSE_WRITE = 0x00000008
    _IN_MOVED_TO = 0x00000080
    _IN_CREATE = 0x00000100
    _IN_IGNORED = 0x00000040
    _IN_MOVED_FROM = 0x00000040  # same value family as IN_IGNORED; both end a watch

    def __init__(self, roots: list[Path]) -> None:
        self._roots = roots
        self._wake: threading.Event | None = None
        self._fd: int | None = None
        self._thread: threading.Thread | None = None
        self._wd_paths: dict[int, Path] = {}
        self._failed = False
        self._supported = sys.platform in ("linux", "win32")
        self._libc: ctypes.CDLL | None = None

    def start(self) -> None:
        """Sets up the watches; errors disable the waiter (poll fallback)."""
        if not self._supported:
            return
        try:
            if sys.platform == "linux":
                self._start_linux()
            else:
                self._start_windows()
        except (OSError, AttributeError):
            self._failed = True
            self.stop()

    def is_active(self) -> bool:
        """Reports whether fs events are wired (False: the caller sleeps)."""
        return not self._failed and self._wake is not None

    def _start_linux(self) -> None:
        libc = ctypes.CDLL(None, use_errno=True)
        # inotify_init1(IN_NONBLOCK) keeps the read from blocking so the
        # stop event stays responsive
        IN_NONBLOCK = 0x800
        self._fd = libc.inotify_init1(IN_NONBLOCK)
        if self._fd < 0:
            raise OSError(ctypes.get_errno())
        self._libc = libc
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._drain, daemon=True)
        for root in self._roots:
            self._add_recursive(root)
        self._thread.start()

    def _add_recursive(self, root: Path) -> None:
        assert self._libc is not None and self._fd is not None  # set by _start_linux
        IN_CLOSE_WRITE = self._IN_CLOSE_WRITE
        IN_MOVED_TO = self._IN_MOVED_TO
        IN_CREATE = self._IN_CREATE
        mask = IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE
        for dirpath, _dirnames, _files in os.walk(root):
            wd = self._libc.inotify_add_watch(self._fd, os.fsencode(dirpath), mask)
            if wd < 0:
                # too many watches (the descriptor budget): disable quietly
                self._failed = True
                return
            self._wd_paths[wd] = Path(dirpath)

    def _drain(self) -> None:
        import ctypes
        import select

        assert self._libc is not None and self._fd is not None and self._wake is not None
        buf = ctypes.create_string_buffer(4096)
        fd = self._fd
        libc = self._libc
        wake = self._wake
        while not wake.is_set():
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                continue
            n = libc.read(fd, buf, len(buf))
            if n <= 0:
                # EINTR (stop() no longer closes under a running read: it
                # joins this thread first, issue #642) means "no events"
                continue
            offset = 0
            while offset + 16 <= n:
                wd, mask, _cookie, _name_len = struct.unpack_from("iIII", buf, offset)
                offset += 16 + _name_len
                if mask & self._IN_IGNORED:
                    self._wd_paths.pop(wd, None)
                    continue
                if wd in self._wd_paths:
                    wake.set()

    def _start_windows(self) -> None:
        # ReadDirectoryChangesW needs a pumping thread per handle; the poll
        # fallback is the honest behavior on this port until someone needs it
        raise NotImplementedError

    def wait(self, seconds: float, stop_event: threading.Event | None) -> None:
        """Sleeps up to seconds, early-woken by an fs event or the stop event.

        Args:
            seconds (float): The poll interval (the backoff value).
            stop_event (threading.Event | None): Cooperative stop.
        """
        if self._failed or self._wake is None:
            _sleep_plain(seconds, stop_event)
            return
        wake = self._wake
        deadline = time.monotonic() + seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # whichever fires first: the stop event or an fs wake; the fs
            # wake is cleared immediately so a stale event cannot shorten
            # the NEXT sleep too
            if stop_event is not None and stop_event.wait(min(0.5, remaining)):
                break
            if wake.wait(min(0.5, remaining)):
                wake.clear()
                break
            wake.clear()

    def stop(self) -> None:
        """Tears the watches down (the loop's finally)."""
        if self._wake is not None:
            self._wake.set()
        # the drain must be out of select() before the descriptor closes
        # (issue #642): its select is bounded at 0.5 s, so the join is too,
        # and closing first raced the drain into EBADF - or onto a reused
        # descriptor number under a still-running read. A drain that never
        # started (a failed _start_linux) is not alive and needs no join.
        if self._thread is not None and self._thread.is_alive():
            self._thread.join()
        if self._fd is not None and self._fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None


def _sleep_plain(seconds: float, stop_event: threading.Event | None) -> None:
    if stop_event is not None:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


def _wait_or_stop(
    seconds: float,
    stop_event: threading.Event | None,
    waiter: "_FsWaiter | None" = None,
) -> None:
    """Sleeps between two watch passes, early-woken by fs changes or stop.

    The watch loop's ONLY sleep call. With an active fs waiter the sleep is
    interruptible by filesystem events (issue #176); the plain sleep stays
    the fallback, so behavior without events is exactly what it was.

    Args:
        seconds (float): The poll interval (the backoff value).
        stop_event (threading.Event | None): Cooperative stop; when set,
            this returns immediately (the caller re-checks it).
        waiter (._FsWaiter | None): The watcher's fs-event waiter.
    """
    if waiter is not None and waiter.is_active():
        waiter.wait(seconds, stop_event)
        return
    _sleep_plain(seconds, stop_event)


def release_lock(lock_file: Path) -> None:
    """Releases the single-instance lock if this process holds it.

    The file is left in place on purpose: a stable inode is what makes
    "the lock" one object (unlinking it after release lets a third process
    create a fresh inode and run alongside the second), and a leftover
    file decides nothing - the OS lock does.

    Args:
        lock_file (Path): The lock file path (unused by the unlock, which
            works on the held descriptor; kept for signature stability).
    """
    global _LOCK_FD
    fd = _LOCK_FD
    _LOCK_FD = None
    if fd is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass  # the close below releases the lock regardless
    finally:
        os.close(fd)


# the single-instance lock's path: one watcher per process (per container -
# the path is the container's own temp dir). A module-level
# constant so tests can point it at a per-test temp file (issue #176: a
# shared /tmp path made one test run's lock block another's). The file's
# text is diagnostics; the OS lock on it decides (issue #648).
WATCH_LOCK_FILE = Path(tempfile.gettempdir()) / "shrinkray_watch.lock"

# why the last watch() did not run (issue #648): None while the watcher is
# running; the lock refusal sets it here, and a watch-loop crash is recorded
# by the server's run_watch wrapper - /api/status carries it so a watcher
# that stopped says why. Before the resident app starts the watcher (it waits
# for the boot's interrupted-swap recovery walk, issue #774) it is stopped
# with None too; /api/status's "starting" tells that window apart (issue #773)
WATCHER_ERROR: str | None = None

# the free bytes on the disk the watcher checks, while it waits for space
# there (issue #921): as of its last look, None whenever it is not waiting
SPACE_WAIT_FREE_BYTES: int | None = None

# whether a watch pass has listed every folder and looked at every file since
# the watcher started (issue #922): until then an empty library may only be
# one not yet listed. A folder that cannot be read keeps it False. It says
# nothing about the library: a skipped file has no row (issue #936)
FIRST_SCAN_DONE = False

# the files the watcher is waiting for because they are still being copied
# (issue #945): resolved path (the path a library row gets) -> when the watcher
# first saw it, UTC. Kept in memory because an unsettled file has no library
# row yet; replaced as a whole every pass, a settled file leaves it when the
# watcher has handled it in a pass (its row written, or it was skipped or
# stalled), cleared while the watcher is held back or stops. A stat-only row a
# scan writes for a still-copied file leaves it listed.
COPYING: dict[str, str] = {}

# when the watcher last went through every candidate of a pass without being
# held back, UTC, or None until then (issue #945): a copying path that left
# COPYING while this is unchanged has not been looked at again yet.
WATCHER_LOOKED_AT: str | None = None

# the library folders the watcher could not list in its last walk and when that
# walk published them (issues #935, #1040): sorted paths and a UTC stamp, empty
# and None until a walk has run. Updated on every walk, also after the first
# scan; published by the status routes.
UNREADABLE_FOLDERS = UnreadableFolders()


def _no_current_walk() -> UnreadableFolders:
    """The published folders when no walk is current (issues #935, #1040).

    The list is empty: a watcher that has not walked yet, or has stopped, has
    no current walk to report. A stamp from a last walk that found every
    folder readable is kept, so it still settles a finished scan's folder
    message; a last walk that named a folder drops the stamp too, so a scan's
    folder error is shown again while the watcher is stopped or before the
    first walk.

    Returns:
        UnreadableFolders: The published state with an empty folder list.
    """
    return UnreadableFolders(at=UNREADABLE_FOLDERS.at if not UNREADABLE_FOLDERS.folders else None)


def _drop_copying(path: str) -> None:
    """Removes one path from the published copying list.

    The whole dict is replaced, never mutated, so a request reads a complete
    list; called when the watcher has handled a file that is no longer young
    (in a pass before its row is written, or when it skips or stalls it), so a
    reader does not see the copying entry while the rest of the pass runs
    (issue #945).

    Args:
        path (str): The resolved path the watcher has handled.
    """
    global COPYING
    if path in COPYING:
        COPYING = {key: stamp for key, stamp in COPYING.items() if key != path}


def _utc_stamp() -> str:
    """The current UTC time in the shape the database writes timestamps.

    Returns:
        str: `YYYY-MM-DD HH:MM:SS` in UTC.
    """
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time()))


def _now_stamp() -> str:
    """The current UTC time for a copying sighting (tests pin this clock).

    Returns:
        str: `YYYY-MM-DD HH:MM:SS` in UTC.
    """
    return _utc_stamp()


# the descriptor the OS lock is held on (issue #648): the lock lives on the
# open file description, so the descriptor stays open for the process
# lifetime and the OS releases the lock when the process dies
_LOCK_FD: int | None = None


@dataclass(frozen=True)
class WatchSettings:
    """The settings the watcher applies to one file (issue #247).

    A resident watcher runs for months; the operator changes settings while it
    runs. The watcher asks for these before every file, so a saved change
    applies at the next file and a running encode keeps what it started with.
    """

    max_threads: int | None
    target_vmaf: float
    min_source_height: int
    min_source_width: int
    min_source_size_gb: float
    candidate_codecs: tuple[str, ...]
    crop_sample_count: int
    min_saving_percent: int = 15
    audio_languages: list[str] | None = None
    subtitle_languages: list[str] | None = None
    # the daily encode window (issue #434): resident automation holds back
    # new files while outside it (an empty pair = no window; a stateless
    # run constructs without these and is never gated)
    encode_window_start: str = ""
    encode_window_end: str = ""


def watch(
    roots: list[Path],
    output_dir: Path | None = None,
    target_vmaf: float = DEFAULT_TARGET_VMAF,
    encoder: str = "svt_av1",
    probe_encoder_preset: str = "5",
    encoder_preset: str = DEFAULT_ENCODER_PRESET,
    poll_interval: float = POLL_INTERVAL,
    once: bool = False,
    max_threads: int | None = None,
    stop_event: threading.Event | None = None,
    db_file: Path | None = None,
    min_source_height: int = DEFAULT_MIN_SOURCE_HEIGHT,
    min_source_width: int = DEFAULT_MIN_SOURCE_WIDTH,
    min_saving_percent: int = 15,
    min_source_size_gb: float = 0.0,
    candidate_codecs: tuple[str, ...] = ("h264",),
    crop_sample_count: int = 10,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
    progress: ProgressCallback | None = None,
    settings: Callable[[], WatchSettings] | None = None,
    load_config: Callable[[], "Conf"] | None = None,
    record: Callable[[Path, QualityResult, Path | None], int | None] | None = None,
    submit: Callable[[Path], bool] | None = None,
    extensions: list[str] | None = None,
    active_jobs: Callable[[], set[Path]] | None = None,
) -> None:
    """Watches the inbox and encodes newly arrived movies.

    This function blocks (unless once=True); stop it with Ctrl+C - the stop
    event ends the pass loop and terminates the running encode child
    on the direct-encode route (issue #431; the submit route's running job
    is terminated by the worker's stop), and the process exits cleanly.

    Args:
        roots (list[Path]): The folders to watch, each walked recursively
            so a new or changed file anywhere under one is picked up.
        output_dir (Path | None): Directory for the encoded files, or None to
            encode IN PLACE: each verified output takes the source's own path
            and the original is renamed aside and kept.
        target_vmaf (float): The VMAF quality floor.
        min_saving_percent (int): The minimum predicted saving (percent)
            the decision demands (issue #316; 0 = any real shrink).
        encoder (str): The video encoder.
        probe_encoder_preset (str): The PROBE's speed preset (a measurement
            setting, issue #22).
        encoder_preset (str): The FINAL encode's speed preset (an output
            setting, issue #22).
        poll_interval (float): Seconds between inbox checks (grows while the
            inbox stays idle, resets on any new candidate).
        once (bool): One pass and return (for tests).
        max_threads (int | None): Per-encode thread cap (None/0 = all cores).
        stop_event (threading.Event | None): Cooperative stop for the resident
            app: checked between passes AND passed to encode_with_quality as
            its cancel event, so a stop terminates the running encode
            child on the direct-encode route (the submit route's running job
            is terminated by the worker's stop, issue #431).
        db_file (Path | None): The sqlite database file - enables the stall
            watchdog's failure-bundle telemetry (None: no telemetry; the
            CLI one-shot watch prints the reason instead).
        progress (ProgressCallback | None): Live-update callback receiving the
            engine's event dicts ({'stage': 'encode', 'percent': ..., 'movie':
            ...} and {'stage': 'probe', 'detail': ...}); the CLI's watch display
            renders these. None (default): the events are dropped.
        settings (Callable[[], WatchSettings] | None): Asked at the start of
            every pass and before every file for the settings to apply, so a
            changed config takes effect at the next file and an idle watcher
            still notices it (the resident app passes one, issue #247). None:
            the fixed arguments above apply to every file.
        load_config (Callable[[], Conf] | None): The operator's configuration
            provider, used ONLY to fill the language filters when the caller
            passed none (review finding 6: the built-in defaults must not be
            a silent narrowing filter; the resident app passes its loader so
            a saved change applies at the next file). None (default): the
            built-in defaults - no filtering, the 1:1 behaviour.
        record (Callable[[Path, QualityResult, Path | None], int | None] | None):
            Persisted one encode's (or skip's) outcome (issue #232): called as
            record(movie, result, final_output) where final_output is the path
            the artifact occupies when the run replaces sources in place, and
            returns the encode row's id so a DECLINED swap can correct the row
            (`_swap`). The engine layer cannot import the service layer (the
            import-linter contract), so the caller above passes this in - the
            resident app passes one closure, a stateless run passes None and
            records nothing, exactly as db_file=None does.
        active_jobs (Callable[[], set[Path]] | None): Returns the payload
            targets (files or folders) of queued or running jobs, so the retry
            of a recorded kept-original failure is not queued twice while its
            job waits or runs (a folder job covers the films below it) and a
            watcher restart does not queue it beside its active job (issue
            #1047). A plan id the watcher itself queued stays suppressed in
            this watcher run even if that job is cancelled, so an operator
            cancel leaves the film alone like an ordinary watcher film. None
            skips the active-job check.
    """

    # no provider: no language filter, the strict 1:1 behaviour the docstring
    # promises (review finding 6) - never the built-in narrowing lists
    if load_config is None:
        default_audio_languages: list[str] = []
        default_subtitle_languages: list[str] = []
    else:
        _conf = load_config()
        default_audio_languages = _conf.handbrake_audio_languages
        default_subtitle_languages = _conf.handbrake_subtitle_languages
    current = WatchSettings(
        max_threads=max_threads,
        target_vmaf=target_vmaf,
        min_saving_percent=min_saving_percent,
        min_source_height=min_source_height,
        min_source_width=min_source_width,
        min_source_size_gb=min_source_size_gb,
        candidate_codecs=candidate_codecs,
        crop_sample_count=crop_sample_count,
        audio_languages=audio_languages if audio_languages is not None else default_audio_languages,
        subtitle_languages=subtitle_languages
        if subtitle_languages is not None
        else default_subtitle_languages,
    )
    extensions = extensions or list(DEFAULT_EXTENSIONS)
    # the pause state lives beside the database (issue #250): no database,
    # no resident app to pause
    state_dir = db_file.resolve().parent if db_file is not None else None
    paused_reason: str | None = None
    window_reason: str | None = None
    known: set[str] = set()
    reconciled: dict[str, str] = {}
    retried_plans: set[int] = set()
    if db_file is not None:
        # the scanned library IS the memory (issue #231): every file row holds
        # the mtime+size its decision was made from, so a restart resumes
        # instead of re-probing the whole library - the cost that made every
        # container restart burn hours of CPU on files it had already decided
        reconciled = _catalog_identities_from_db(db_file)
        known = set(reconciled.values())
    lock_file = WATCH_LOCK_FILE
    sleep_interval = poll_interval
    # while held back (paused, outside the encode window, disk floor) the
    # read-only status walk runs on the idle backoff (4 min by default), not
    # on every poll or fs event: a paused watcher must not walk a NAS library
    # per arriving file for days (issue #935 review)
    held_back_interval = poll_interval * MAX_POLL_MULTIPLIER
    held_back_since_walk = held_back_interval

    # misconfiguration guard: when the output lands inside the watched
    # inbox, the next pass sees it as a new movie and re-encodes - for
    # inbox == output_dir that means HandBrake writes its own INPUT's path
    # (truncating the source mid-read, then A1 debris-removal on it).
    # Overlap in either direction poisons the candidate set => refuse.
    # the overlap guard applies ONLY to the two-directory form: in place there
    # is no second tree, and the staging/retained names are excluded from the
    # candidate scan instead
    if output_dir is not None:
        inbox_resolved = roots[0].resolve()
        output_resolved = output_dir.resolve()
        if (
            inbox_resolved == output_resolved
            or inbox_resolved in output_resolved.parents
            or (output_resolved in inbox_resolved.parents)
        ):
            raise ValueError(
                "inbox and output_dir must be separate directories (the output "
                f"must not live inside the inbox): inbox='{roots[0]}', output='{output_dir}'"
            )

    global WATCHER_ERROR, SPACE_WAIT_FREE_BYTES, FIRST_SCAN_DONE, COPYING, WATCHER_LOOKED_AT
    global UNREADABLE_FOLDERS
    FIRST_SCAN_DONE = False
    COPYING = {}
    WATCHER_LOOKED_AT = None
    UNREADABLE_FOLDERS = _no_current_walk()
    reported_unreadable: set[str] = set()
    try:
        acquired = acquire_lock(lock_file)
    except OSError as e:
        WATCHER_ERROR = f"the single-instance lock could not be acquired: {e}"
        log_error(f"The watcher did not start: {WATCHER_ERROR}.")
        return
    if not acquired:
        WATCHER_ERROR = "another watcher holds the single-instance lock"
        log_error(f"The watcher did not start: {WATCHER_ERROR}.")
        return
    WATCHER_ERROR = None
    # the setup below can fail (an unwritable root, a watcher budget): the
    # try/finally covers it too, so a failure releases the lock instead of
    # leaving _LOCK_FD set for a later watch() to false-refuse on (issue
    # #648 round 3)
    waiter: _FsWaiter | None = None
    try:
        for root in roots:
            root.mkdir(parents=True, exist_ok=True)
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)

        # the watches need the roots to EXIST: _add_recursive walks each root, so
        # a root created here would otherwise be watched never (os.walk of a
        # missing directory yields nothing, silently - no events, _failed stays
        # False, the poll still works but the wake never fires)
        waiter = _FsWaiter(roots)
        waiter.start()

        # in place: the encode still needs a real path to write to, so it lands in
        # a working directory INSIDE the inbox - the same filesystem, so the swap's
        # two renames stay atomic and cheap. The output directory only says where
        # the bytes are written; the swap target is always the source.
        staging: contextlib.AbstractContextManager[str] = (
            contextlib.nullcontext(str(output_dir))
            if output_dir is not None
            else tempfile.TemporaryDirectory(prefix=STAGING_DIR_PREFIX, dir=roots[0])
        )
        disk_target = output_dir if output_dir is not None else roots[0]
        in_place_mode = output_dir is None

        with staging as work_dir:
            target_dir = Path(work_dir)

            def held_back(interval: float) -> bool:
                """Keeps the status folder list current on a held-back pass.

                Paused, outside the encode window or low on disk, the watcher
                still refreshes `UNREADABLE_FOLDERS` read-only, on the idle
                backoff interval rather than every poll, and sleeps without
                the fs waiter so an arriving file does not trigger a library
                walk. Returns True when the pass must end the loop (`once`).
                """
                nonlocal reported_unreadable, held_back_since_walk
                if held_back_since_walk >= held_back_interval:
                    reported_unreadable = _refresh_unreadable(
                        roots, extensions, reported_unreadable
                    )
                    held_back_since_walk = 0.0
                if once:
                    return True
                _wait_or_stop(interval, stop_event)
                held_back_since_walk += interval
                return False

            while True:
                if stop_event is not None and stop_event.is_set():
                    log("Watch stopped (stop event set).")
                    return
                # every pass asks too, not only every file: an idle watcher
                # still notices a broken config edit within one poll interval
                # and reports it (issue #247)
                if settings is not None:
                    current = settings()
                if db_file is not None:
                    _drop_failures_of_gone_files(roots, db_file)
                    _reset_files_that_are_back(roots, extensions, db_file)
                    # a kept original is a catalog refresh, not an encode: it
                    # is refreshed before the pause, encode-window and disk
                    # guards hold other candidates back (issue #776 review)
                    kept_attempted = _refresh_kept_originals(roots, known, db_file, record)
                else:
                    kept_attempted = set()
                # paused (by the operator, or for a manual encode, issue #250):
                # nothing enters `known`, so every file stays eligible, and the
                # base interval (not the idle backoff) notices a resume promptly
                reason = pause_reason(state_dir)
                if reason is not None:
                    if reason != paused_reason:
                        log(f"Watcher paused: {reason}. Files stay eligible.")
                    paused_reason = reason
                    SPACE_WAIT_FREE_BYTES = None
                    COPYING = {}
                    if held_back(poll_interval):
                        return
                    continue
                if paused_reason is not None:
                    log("Watcher resumed.")
                    paused_reason = None
                # the daily encode window (issue #434): outside it the pass
                # defers - nothing enters `known`, so every file stays
                # eligible, and the base interval notices the window opening
                window_open = encode_window_open(
                    current.encode_window_start, current.encode_window_end
                )
                if not window_open:
                    if window_reason is None:
                        log(
                            f"Watcher outside the encode window "
                            f"({current.encode_window_start}-"
                            f"{current.encode_window_end}): files stay eligible."
                        )
                        window_reason = "outside the encode window"
                    SPACE_WAIT_FREE_BYTES = None
                    COPYING = {}
                    if held_back(poll_interval):
                        return
                    continue
                if window_reason is not None:
                    log("Watcher inside the encode window: resuming.")
                    window_reason = None
                # pass-level disk guard: a full output drive would burn a full
                # CRF probe per candidate per pass (probe, watchdog cancel,
                # retry next pass, repeat). Skipping the pass BEFORE anything
                # enters `known` keeps the movies eligible for when space frees
                # up, and the adaptive poll backs off meanwhile.
                free = disk_free_bytes(disk_target)
                waits = free is not None and free < DISK_FREE_FLOOR_BYTES
                SPACE_WAIT_FREE_BYTES = free if waits else None
                if free is not None and waits:
                    log_error(
                        f"Output drive nearly full: {free / (1024**3):.1f} GB free "
                        f"(floor 1.0 GB) => waiting. Movies stay eligible; the "
                        "watcher retries when space frees up."
                    )
                    COPYING = {}
                    if held_back(sleep_interval):
                        return
                    continue
                unreadable_now: list[Path] = []
                other_errors_now: list[str] = []
                walked: list[tuple[Path, list[Path]]] = []
                for root in roots:
                    found, blocked = discover_movie_files(root, extensions, errors=other_errors_now)
                    walked.append((root, found))
                    unreadable_now.extend(blocked)
                offered_retries: dict[str, tuple[int, str]] = {}
                if db_file is not None:
                    _sync_known_from_db(known, db_file, reconciled)
                    offered_retries = _retry_kept_check_failures(
                        known,
                        db_file,
                        roots,
                        retried_plans,
                        active_jobs,
                        walked=[movie for _, found in walked for movie in found],
                    )
                candidates = [
                    (root, movie)
                    for root, found in walked
                    for movie in find_new_movies(root, extensions, known, movies=found)
                ]
                reported_unreadable = _publish_unreadable(
                    unreadable_now, reported_unreadable, other_errors_now
                )
                copying_now: dict[str, str] = {}
                previous_copying = COPYING
                for movie_root, movie in candidates:
                    if stop_event is not None and stop_event.is_set():
                        log("Watch stopped (stop event set).")
                        return
                    if db_file is not None and str(movie.resolve()) in kept_attempted:
                        # already tried this pass by the kept-original refresh;
                        # a failure retries on the next pass
                        continue
                    if db_file is not None and not db.is_storable_path(movie):
                        log_error(f"Skipping {db.unstorable_message(movie)}.")
                        with suppress(OSError):
                            _remember_identity(known, movie)
                        continue
                    if db_file is not None and _is_own_output(movie, db_file):
                        with suppress(OSError):
                            _remember_identity(known, movie)
                        continue
                    try:
                        stability = check_stability(movie)
                    except OSError:
                        stability = None
                    if stability is None or stability.young_for > 0:
                        # NOT marked known: the file is still copying and stays
                        # eligible (it must be reconsidered once stable - the
                        # old code added it to `known` first and never looked
                        # at it again, starving every normal copy arrival)
                        if stability is not None and stability.young_for > 0:
                            key = str(movie.resolve())
                            copying_now[key] = previous_copying.get(key) or _now_stamp()
                        else:
                            # unreadable or vanished: not waiting for a copy; the
                            # next pass lists it again if it comes back (issue #945)
                            _drop_copying(str(movie.resolve()))
                        log(f"'{movie.name}' is not stable yet (still copying?) => later.")
                        continue
                    # the file is no longer young: it leaves the copying list
                    # now, whatever the rest of this pass decides (a skip, a
                    # stalled download, a failed row write or a queue refusal
                    # all drop it too; issue #945). Its earlier sighting is kept
                    # for the row this pass may write.
                    key = str(movie.resolve())
                    retry_offer = offered_retries.get(key)
                    sighting = COPYING.get(key)
                    _drop_copying(key)
                    if stability.incomplete is not None:
                        # an old file that is still incomplete is a stalled
                        # download: another pass will not finish it. Marked known
                        # like a decided skip, so it is reported once; a resumed
                        # download writes, which gives it a new identity and
                        # brings it back (issue #479)
                        log(
                            f"Skipping '{movie.name}': {stability.incomplete} "
                            "=> re-decided when it changes."
                        )
                        with suppress(OSError):
                            _remember_identity(known, movie)
                        if retry_offer is not None:
                            retried_plans.add(retry_offer[0])
                        continue
                    # a manual encode, a pause, or the encode window can begin
                    # mid-pass: hold this file and the rest back; the next pass
                    # reports it (issue #434)
                    if pause_reason(state_dir) is not None:
                        copying_now = {}
                        break
                    if not encode_window_open(
                        current.encode_window_start, current.encode_window_end
                    ):
                        copying_now = {}
                        break
                    try:
                        _remember_identity(known, movie)
                    except OSError:
                        # the file vanished mid-pass (issue #427): skip it
                        continue

                    if db_file is not None:
                        kept = _is_kept_original(movie, db_file)
                        if kept is None:
                            # the lookup failed: hold the file for the next
                            # pass rather than deciding it (invariant 5). Drop
                            # the identity just remembered so it stays a
                            # candidate when the database can be read again.
                            with suppress(OSError):
                                known.discard(_identity(movie))
                            continue
                        if kept:
                            # a restored original the operator kept (issue
                            # #776): the catalog is refreshed now (within this
                            # poll), and the file is recorded as left alone
                            # rather than encoded while its bytes are unchanged
                            _handle_kept_original(
                                movie, movie_root, known, db_file, record, sighting
                            )
                            continue

                    if settings is not None:
                        current = settings()
                    decision = decide(movie, current.target_vmaf, encoder)
                    if decision != "encode":
                        log(f"Skipping '{movie.name}': {decision}.")
                        if decision == TOO_SHORT:
                            _set_failure(movie, None, db_file)
                            if retry_offer is not None and db_file is not None:
                                if record is None:
                                    # no record seam: nothing can be written;
                                    # leave the plan row and the film alone for
                                    # this watcher run
                                    retried_plans.add(retry_offer[0])
                                elif not _record_too_short(
                                    movie, current.target_vmaf, record, db_file, retry_offer[0]
                                ):
                                    with suppress(OSError):
                                        known.discard(_identity(movie))
                        elif retry_offer is not None:
                            # the cheap skip recorded no verdict: leave the
                            # plan row and the film's identity in place, and
                            # suppress the retry for this watcher run so a
                            # missing tool backs off instead of re-deciding
                            # every pass (a restart or changed bytes offers it
                            # again)
                            retried_plans.add(retry_offer[0])
                        continue
                    if submit is not None:
                        # the queue owns the work (issue #231): the watcher is a
                        # discovery loop, not a second engine. The file is
                        # SCANNED into the database here (the contract's first
                        # half) and the encode job decides from that fresh scan
                        # - with db rows, job history, retry and verification
                        # all coming from the queue's own path. submit is the
                        # enqueue seam the layer contract requires (engine
                        # cannot import server); False means the queue refused
                        # (e.g. the same file is already queued) and the file
                        # stays eligible for a later pass.
                        if _scan_into_db(movie, movie_root, db_file, sighting):
                            try:
                                queued = submit(movie)
                            except sqlite3.Error as e:
                                # the enqueue's database write failed (a read-only
                                # or full db, issue #427): a per-file failure -
                                # the file stays eligible, retried when the file changes
                                suffix = (
                                    " => retried next pass."
                                    if retry_offer is not None
                                    else " => retried when the file changes."
                                )
                                log_error(f"Queuing '{movie.name}' failed: {e}{suffix}")
                                if retry_offer is not None:
                                    with suppress(OSError):
                                        known.discard(_identity(movie))
                                continue
                            if queued:
                                log(f"Queued '{movie.name}' for the backlog.")
                                if retry_offer is not None:
                                    retried_plans.add(retry_offer[0])
                            elif retry_offer is not None:
                                # not queued: forget the identity so the next
                                # readable pass offers the retry again
                                with suppress(OSError):
                                    known.discard(_identity(movie))
                            continue
                        # the scan failed (unreadable file): log and retry when
                        # the file changes - it is already in `known`, so a
                        # failed read is not re-attempted until then
                        if retry_offer is not None:
                            with suppress(OSError):
                                known.discard(_identity(movie))
                        continue
                    # no queue in play (a stateless/test run): the direct path
                    # below is the engine's own, and it records through `record`.
                    # Unreachable in two-directory production (issue #837): the
                    # server always passes submit (app.py), so no shipped entry
                    # point reaches this route - the CLI carries the mirrored
                    # layout itself, and this flat name never fires in a
                    # deployed watcher.
                    try:
                        # hold the encode slot on the MOVIE'S OWN DIRECTORY:
                        # that is where the staging copy and the swap's two
                        # renames happen, so it is the one key every writer can
                        # agree on. A library root is not an identity - a
                        # watcher on /media and a job on /media/Movies would
                        # take two different locks for one file (#379). One
                        # slot at a time, never nested: the pass is sequential.
                        lock_target = movie.parent if in_place_mode else target_dir
                        with guard_encodes(lock_target, holder="watch"):
                            result = encode_with_quality(
                                movie,
                                target_dir / movie.name,
                                # the measurement child opts out of the stall
                                # watchdog (issue #431): without this event a
                                # hung measurement is unbounded until the
                                # container stops - the shutdown event is the
                                # kill path (review on PR #468, finding 1)
                                cancel=stop_event,
                                target_vmaf=current.target_vmaf,
                                encoder=encoder,
                                probe_encoder_preset=probe_encoder_preset,
                                encoder_preset=encoder_preset,
                                encoder_threads=cap_threads(current.max_threads),
                                db_file=db_file,
                                # inbox automation must not silently depend on
                                # plan staleness: watch always measures fresh
                                force_reprobe=True,
                                min_source_height=current.min_source_height,
                                min_source_width=current.min_source_width,
                                min_source_size_gb=current.min_source_size_gb,
                                min_saving_percent=current.min_saving_percent,
                                candidate_codecs=current.candidate_codecs,
                                crop_sample_count=current.crop_sample_count,
                                # a struct without the filters (tests, older
                                # callers) falls back to the same defaults as
                                # the first pass: the provider's, or no filter
                                audio_languages=current.audio_languages
                                if current.audio_languages is not None
                                else default_audio_languages,
                                subtitle_languages=current.subtitle_languages
                                if current.subtitle_languages is not None
                                else default_subtitle_languages,
                                progress=progress,
                            )
                            # the ledger write and the swap stay INSIDE the
                            # slot (the review on this PR, finding 1): the
                            # in-place form's deterministic
                            # '<source>.shrinkray-staging' name and the swap's
                            # two renames are what two writers keyed on the
                            # same root race on - the job path covers them
                            # inside its guard, the watcher must too
                            if result.skipped_reason:
                                # NO line here (issue #471's no-duplicate rule):
                                # the decision line came from the engine site
                                # that decided it (plan.py's verdict or the
                                # pipeline's gate/skip lines); this branch only
                                # records
                                if record is not None:
                                    record(movie, result, None)
                            elif result.success:
                                encode_id = (
                                    record(movie, result, movie if in_place_mode else None)
                                    if record
                                    else None
                                )
                                if in_place_mode:
                                    if not _swap(
                                        db_file,
                                        movie,
                                        result.output,
                                        encode_id,
                                        error=result.error,
                                        input_size=result.input_size,
                                        input_mtime=getattr(result, "input_mtime", None),
                                    ):
                                        # declined (a verification finding, a grown
                                        # output or a refused rename): _swap said why,
                                        # and the green "Done" below would read as a
                                        # replacement
                                        continue
                                    log(
                                        f"Done: '{movie.name}' -> CRF {result.chosen_crf} "
                                        f"(VMAF {result.achieved_vmaf}), "
                                        f"{result.saved_percent:.1f}% saved (original retained)."
                                    )
                                    # the file now is the output; remembering its
                                    # identity drops the original's stale one, so
                                    # a restored original is seen again (#776)
                                    with suppress(OSError):
                                        _remember_identity(known, movie)
                                else:
                                    log(
                                        f"Done: '{movie.name}' -> CRF {result.chosen_crf} "
                                        f"(VMAF {result.achieved_vmaf}), "
                                        f"{result.saved_percent:.1f}% saved (source left untouched)."
                                    )
                            else:
                                log_error(f"Encoding '{movie.name}' failed: {result.error}")
                    except EncodeBusyError as e:
                        log(f"Skipping '{movie.name}' for now: {e} => retry next pass.")
                        # the file vanished mid-pass (issue #427): there is
                        # nothing to retry - the next scan re-decides it
                        with suppress(OSError):
                            known.discard(_identity(movie))
                        continue
                    except Cancelled as e:
                        # disk watchdog (free space hit the floor) or user cancel:
                        # partial output already removed by the engine; retry
                        # when space freed up (or the user re-ran watch)
                        log_error(f"Encoding '{movie.name}' cancelled: {e} => retry next pass.")
                        # the file vanished mid-pass (issue #427)
                        with suppress(OSError):
                            known.discard(_identity(movie))
                        continue
                    except RuntimeError as e:
                        # a per-file failure (unreadable, unprobeable, encode
                        # error): logged with the file's name, and the WATCHER
                        # CONTINUES - one corrupt file must not end the loop
                        # that runs unattended for months (issue #260). The
                        # file is already in `known` (marked above), so it is
                        # not retried until it changes; whether it should be
                        # retried at all is #231's failure-memory decision.
                        log_error(f"Encoding '{movie.name}' failed: {e} => the watcher continues.")
                        continue
                    except (OSError, sqlite3.Error) as e:
                        # the DIRECT path's swap and encode filesystem work
                        # (issue #427): the stat/rename/unlink and db-write
                        # calls that are not SwapError-wrapped (stage/swap's
                        # own causes convert) - a PER-FILE failure under the same
                        # #260 rule as the RuntimeError branch above: logged
                        # with the file's name and the watcher continues. This
                        # branch covers the stateless/direct form; the QUEUE
                        # path's escapes are guarded in find_new_movies (the
                        # identity stat), _scan_into_db (the scan's reads) and
                        # the submit/enqueue call (its sqlite write).
                        log_error(f"Encoding '{movie.name}' failed: {e} => the watcher continues.")
                        continue

                else:
                    # no break: every file the listing returned was looked at,
                    # so the watcher has finished a look for the status routes'
                    # watcher_looked_at (issue #945)
                    WATCHER_LOOKED_AT = _utc_stamp()
                    if not FIRST_SCAN_DONE and not UNREADABLE_FOLDERS.folders:
                        FIRST_SCAN_DONE = True

                # what this pass found still young; a pause or a closed time
                # window that broke the pass discards the whole pass's copying
                # list (COPYING is cleared while the watcher is held back)
                COPYING = dict(copying_now)
                sleep_interval = next_poll_interval(sleep_interval, poll_interval, bool(candidates))
                # a new hold-back starts with a fresh status walk
                held_back_since_walk = held_back_interval
                if once:
                    return
                _wait_or_stop(sleep_interval, stop_event, waiter=waiter)
    except KeyboardInterrupt:
        log("Watch stopped (current state is kept).")
    finally:
        if waiter is not None:
            waiter.stop()
        SPACE_WAIT_FREE_BYTES = None
        COPYING = {}
        if not once:
            # a continuous watcher that stopped has no current walk to report;
            # one pass (`once`) keeps its result for its caller and the status
            # routes. A last walk that found every folder readable keeps its
            # stamp, so a scan folder error it settled stays settled while the
            # watcher is stopped; a last walk that named a folder clears it
            # (issue #1040).
            UNREADABLE_FOLDERS = _no_current_walk()
        release_lock(lock_file)


def _swap(
    db_file: Path | None,
    source: Path,
    output: Path,
    encode_id: int | None = None,
    error: str | None = None,
    input_size: int | None = None,
    input_mtime: float | None = None,
) -> bool:
    """Swaps a verified encode into the source's path, retaining the original.

    The watcher's in-place form writes its encode into a staging directory and
    then moves it here, so no second copy survives in the watched tree. Size is a
    gate even though the engine already refused a grown encode: this is the last
    code before a file enters the library. A failed swap never loses the source -
    replace.swap renames the original back when the second rename fails.

    Args:
        db_file (Path | None): The database file, or None for a stateless run
            (the swap still happens, but no ledger row is written).
        source (Path): The library file the output replaces.
        output (Path): The verified encoded file.
        encode_id (int | None): The encode row the watcher wrote for this
            encode (issue #232). A DECLINED swap clears the row's output_file:
            the encode is discarded and, while the source stands, removed from
            the staging directory at once (issue #915), so the row must not
            point at a path that is about to vanish.
        error (str | None): The encode's verification finding (issue #240: a
            lost track, an unverifiable probe). A finding declines the swap
            before any filesystem work: the source is never touched.
        input_size (int | None): The source's size in the run identity
            (issue #436), when the watcher carries one. A source whose size
            or mtime differs at swap time declines the swap (issue #585).
        input_mtime (float | None): The source's mtime in the run identity
            (issue #436). Compared strictly, like
            `engine.identity.ensure_unchanged`; the 1 s tolerance in `db.py`
            belongs to the plan cache's fingerprint, a different mechanism.

    Returns:
        bool: True when the source was replaced, False when the swap was
            declined (the reason is logged).
    """
    from shrinkray import db, replace

    def _discard_row(reason: str | None = None) -> None:
        if db_file is not None and encode_id is not None:
            connection = db.connect(db_file)
            try:
                # clearing the path IS the discard: one statement records the
                # outcome and its reason (issue #625)
                db.set_encode_output(connection, encode_id, None, reason)
            finally:
                connection.close()

    if error is not None:
        log_error(f"Not replacing '{source.name}': {error} => the original is kept.")
        _discard_row(error)
        replace.discard_refused_output(source, output)
        return False
    if input_size is not None and input_mtime is not None:
        # the swap is the most consequential write (issue #585): a source that
        # changed since the encode was decided must not be replaced by an encode
        # of its old bytes (#436's identity, compared at the last code before
        # the library - strict, like `ensure_unchanged`, because the identity
        # was captured by a stat of this very file and an unchanged file
        # re-stats identical; a same-size, mtime-preserved change is #438's
        # boundary)
        try:
            current = source.stat()
        except OSError:
            current = None
        if current is None or current.st_size != input_size or current.st_mtime != input_mtime:
            log_error(
                f"Not replacing '{source.name}': the source changed during the "
                "encode => the original is kept, the encode is discarded."
            )
            _discard_row("the source changed during the encode")
            replace.discard_refused_output(source, output)
            return False
    size_before = source.stat().st_size
    size_after = output.stat().st_size
    if size_after >= size_before:
        reason = f"the output is not smaller ({size_before} -> {size_after} bytes)"
        log_error(f"Not replacing '{source.name}': {reason}")
        _discard_row(reason)
        replace.discard_refused_output(source, output)
        return False
    staged: Path | None = None
    try:
        staged = replace.stage(output, source)
        retained = replace.swap(source, staged)
    except replace.SwapError as swap_error:
        log_error(f"Not replacing '{source.name}': {swap_error}")
        _discard_row(str(swap_error))
        replace.discard_refused_output(source, output, staged)
        return False
    if db_file is not None:
        connection = db.connect(db_file)
        try:
            db.add_retained(connection, source, retained, None, size_before, size_after)
        finally:
            connection.close()
    output.unlink(missing_ok=True)
    log(
        f"Replaced '{source.name}': the original is retained at "
        f"'{retained.name}' ({size_before / (1024**3):.2f} GB); delete it when "
        "you are satisfied (see the retained command)."
    )
    return True
