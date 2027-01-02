"""The job layer of the resident app: queue, states and persistence.

A job is one unit of work the resident app executes (a scan, a plan, an
encode run, a watch pass). Jobs are persisted in the database so their
history and state survive restarts; the worker thread executes one job at
a time (heavy encodes do not profit from queueing more in parallel), and an
encode job works through its files one at a time.

Thread discipline: the worker thread owns the database connection while a
job runs; the queue itself is protected by a lock and both the API layer
and the worker talk to it through JobQueue's methods only.
"""

import contextlib
import errno
import json
import os
import queue
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from shrinkray import db
from shrinkray.config import (
    Conf,
    encode_window_open,
    refresh_config,
    target_vmaf_warning,
    validate_target_vmaf,
)
from shrinkray.engine.pause import read_pending_cancel_requests, remove_cancel_request
from shrinkray.engine.pipeline import cap_threads
from shrinkray.engine.progress import event as progress_event
from shrinkray.engine.progress import file_state, with_run
from shrinkray.engine.progress import merge as merge_progress
from shrinkray.engine.progress import provenance as progress_provenance
from shrinkray.logger import file_scope, log, log_error, log_warning
from shrinkray.replace import STAGING_DIR_PREFIX, swap_leftover
from shrinkray.tools.process import Cancelled, apply_config, apply_reloaded_config

if TYPE_CHECKING:
    from shrinkray.engine.plan import Decision
    from shrinkray.service import MirroredLayout

# how many terminated (done/failed/cancelled) job rows the history keeps.
# Terminated rows are the job trail (outcomes, errors, retry affordances);
# anything beyond the cap is hard-deleted on the next terminal write. The
# library's own history lives in files/encodes and is NOT affected.
# Stage rows (#602) never count against this cap — a folder job writes up to
# three per file, so a long run would push its own row out with them — they
# are pruned by age instead (issue #799). The watcher's one-file jobs are
# counted on their own.
JOB_RETENTION = 100

# how much result data the job list carries of one kind and state of run. A run
# stores an entry per file: with 5000 files, a list of 100 kept runs was 62 MiB,
# too much to load again at every job change. Once the newer runs like it hold
# this much, a run is listed without its results; `JobQueue.get` still returns
# them.
SERVED_RESULT_BYTES = 512 * 1024

# the engine's live-progress callback: stage detail and counters, never persisted
ProgressCallback = Callable[[dict], None]

# how long a terminated per-file stage row stays (issue #799): stage rows are
# the folder job's own work, so they are kept by AGE, not by the retention
# cap — this many hours after they ended the next terminal write deletes them,
# and the history window stops serving them too. What failed in them stays known
# without them (db.record_failure).
STAGE_RETENTION_HOURS = 24

# how an outcome says that an earlier job had left the file alone (issue #780)
ALREADY_DECIDED = "already decided: "

# how often the cancel-request poller looks at the data folder. It is its own
# thread because the worker's idle loop does not turn during a running encode:
# a cancel for a multi-hour job must arrive while that job holds the worker.
CANCEL_POLL_SECONDS = 1.0

# live progress is FLOW, not state: it is never persisted (a running job's
# row keeps result = NULL) and dies with the process. The bus fans each
# engine callback out to every SSE subscriber; each subscriber gets a
# bounded mailbox (drop-oldest — progress is replaceable, only the latest
# percent matters) and a seed of the latest event per job on connect, so a
# late-joining tab renders the running band instantly.
MAILBOX_SIZE = 64


def utc_timestamp() -> str:
    """Returns the current UTC time in the jobs table's ``datetime('now')`` shape."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def stage_cutoff() -> str:
    """Returns the timestamp a finished stage row must be younger than to be kept.

    The age window's edge (issue #799): ``STAGE_RETENTION_HOURS`` back, in
    the jobs table's timestamp shape, so the retention prune and the history
    window agree on one boundary. It is compared with ``finished_at``: a
    stage can run longer than the window, and measured from its creation it
    would be deleted by the write that records its outcome. Computed per call
    from the wall clock; tests control the ages through the rows' own
    ``finished_at`` values, never through a sleep.

    Returns:
        str: The cutoff timestamp (UTC, ``YYYY-MM-DD HH:MM:SS``).
    """
    return time.strftime(
        "%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - STAGE_RETENTION_HOURS * 3600)
    )


def merge_job_result(result: dict | None, extra: dict) -> dict:
    """Returns a copy of a job result with ``extra`` merged over it.

    The resume ledger (``resumed_at``/``resume_count``) lives in the result
    JSON, so every write that is not a final outcome must merge instead of
    replacing the column: a shutdown cancellation, a crash recovery and the boot
    resume each preserve what the previous attempt recorded (issue #622).

    Args:
        result (dict | None): The row's stored result, if any.
        extra (dict): The keys to add or replace.

    Returns:
        dict: The merged result.
    """
    merged = dict(result or {})
    merged.update(extra)
    return merged


class JobState(str, Enum):
    """The lifecycle states of a job."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # a shutdown interrupted the job: the state is the durable discriminator
    # an operator cancel lacks, and the boot resume step re-queues the row
    INTERRUPTED = "interrupted"


TERMINAL_STATES = frozenset({JobState.DONE, JobState.FAILED, JobState.CANCELLED})


class JobKind(str, Enum):
    """The kinds of work a job can represent.

    LEGACY marks a stored row whose kind this version no longer knows (the
    duplicate analysis, removed with issue #37). Such a row is history only:
    it is rendered as a generic finished job and never executed or enqueued.
    """

    SCAN = "scan"
    PLAN = "plan"
    DECISION = "decision"
    CRF_SEARCH = "crf-search"
    ENCODE = "encode"
    LEGACY = "legacy"


@dataclass
class Job:
    """One unit of work in the queue.

    Attributes:
        id (int | None): The database id (None until persisted).
        kind (JobKind): What kind of work this is.
        payload (dict): The parameters (paths, options) as JSON-able dict.
        state (JobState): The current lifecycle state.
        result (dict | None): The engine summary after completion.
        error (str | None): The failure message if the job failed.
        result_omitted (bool): True when `result` was left out of the list the
            job comes from (`JobQueue.all_jobs`); `JobQueue.get` has it.
        version (int): Which content of its file a watcher job is for, counted
            up when the file was replaced after a job for it began (issue #922;
            in memory only).
    """

    kind: JobKind
    payload: dict
    id: int | None = None
    state: JobState = JobState.QUEUED
    result: dict | None = None
    error: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    result_omitted: bool = False
    version: int = 0

    def to_dict(self) -> dict:
        """Returns the job as a JSON-able dictionary (for the API/UI).

        Returns:
            dict: The job data.
        """
        return {
            "id": self.id,
            "kind": self.kind.value,
            "payload": servable(self.payload),
            "state": self.state.value,
            "result": servable(self.result),
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result_omitted": self.result_omitted,
        }


def servable(value: Any) -> Any:
    """Data for a response with the odd bytes of a file name escaped.

    A name that is not valid UTF-8 can stand in a job's payload or result, but
    not in a response: one such job in the list would fail every poll of it.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode()
    if isinstance(value, list):
        return [servable(item) for item in value]
    if isinstance(value, dict):
        return {key: servable(item) for key, item in value.items()}
    return value


def _row_to_job(row: sqlite3.Row) -> Job:
    """Builds a Job from a database row.

    A row whose kind this version no longer knows is not an error: a user's
    database keeps rows written by an older build (the duplicate analysis,
    removed with issue #37), and reading the history must not crash. Those
    rows become LEGACY and are never executed.

    Args:
        row (sqlite3.Row): The jobs table row.

    Returns:
        Job: The reconstructed job.
    """
    try:
        kind = JobKind(row["kind"])
    except ValueError:
        kind = JobKind.LEGACY
    return Job(
        id=int(row["id"]),
        kind=kind,
        payload=json.loads(row["payload"]),
        state=JobState(row["state"]),
        result=json.loads(row["result"]) if row["result"] else None,
        error=row["error"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


class ProgressBus:
    """In-memory pub-sub for live job progress (flow, never persisted).

    The worker thread publishes each engine callback; SSE handlers
    subscribe with a bounded mailbox and drain it into the browser. The
    latest event per job is kept as the seed for late subscribers (a newly
    opened tab renders the running band without waiting for the next
    engine tick). Thread discipline mirrors the JobQueue/cancel-event
    registry: producers and consumers are arbitrary threads, all state
    changes under one lock, mailboxes are bounded queue.Queue instances
    (drop-oldest, because progress is replaceable — only the latest
    percent matters).
    """

    def __init__(self) -> None:
        """Initializes the bus (no subscribers, empty seed cache)."""
        self._lock = threading.Lock()
        self._subs: dict[int, queue.Queue] = {}
        self._last: dict[int, dict] = {}
        self._next_id = 0

    def publish(self, job_id: int, data: dict) -> None:
        """Fans a progress event out to every subscriber (worker thread).

        Non-blocking by construction: a slow consumer's mailbox drops its
        oldest event instead of stalling the engine.

        Args:
            job_id (int): The running job's id.
            data (dict): The engine's progress data (JSON-able).
        """
        with self._lock:
            # MERGE, never replace (issue #631): a percent tick carries no
            # run/file counter, so replacing the latest event would wipe the
            # folder's 3/12 and the probes measured so far. The hello frame
            # seeds this merged state, so a reload mid-search rebuilds the
            # whole picture.
            merged = merge_progress(self._last.get(job_id), data)
            self._last[job_id] = merged
            for box in self._subs.values():
                if box.full():
                    with contextlib.suppress(queue.Empty):
                        box.get_nowait()  # drop-oldest
                box.put_nowait((job_id, merged))

    def subscribe(self) -> tuple[int, "queue.Queue", list[tuple[int, dict]]]:
        """Registers a subscriber and returns its mailbox and seed events.

        Returns:
            tuple[int, queue.Queue, list[tuple[int, dict]]]: The subscriber
            id, its bounded mailbox, and the latest event per job (the
            seed; may be empty).
        """
        with self._lock:
            self._next_id += 1
            sid = self._next_id
            box: queue.Queue = queue.Queue(maxsize=MAILBOX_SIZE)
            self._subs[sid] = box
            return sid, box, list(self._last.items())

    def unsubscribe(self, sid: int) -> None:
        """Removes a subscriber (SSE handler's finally block).

        Args:
            sid (int): The subscriber id from subscribe().
        """
        with self._lock:
            self._subs.pop(sid, None)

    def forget(self, job_id: int) -> None:
        """Drops a job from the seed cache (terminal state reached).

        Called by the queue's terminal writes: a finished job's progress is
        dead live state — without this the cache would grow with every job
        id over the app's lifetime.

        Args:
            job_id (int): The job to drop from the cache.
        """
        with self._lock:
            self._last.pop(job_id, None)

    def latest(self) -> dict[int, dict]:
        """Returns the latest event per job (seed-cache inspection, tests).

        Returns:
            dict[int, dict]: Job id -> latest progress data.
        """
        with self._lock:
            return dict(self._last)


class JobQueue:
    """A persistent job queue backed by the sqlite database.

    The queue holds pending jobs in memory (fast, lock-protected) and
    mirrors every state change into the jobs table (durable, visible to
    the UI and the CLI). The worker thread consumes one job at a time.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        bus: "ProgressBus | None" = None,
        connection_lock: "threading.RLock | None" = None,
    ) -> None:
        """Initializes the queue on an open database connection.

        Args:
            connection (sqlite3.Connection): The database connection.
            bus (ProgressBus | None): The live-progress bus (None in
                CLI/tests without a resident app — progress is dropped).
            connection_lock (threading.RLock | None): The lock every OTHER
                user of this connection holds (the resident app's database
                lock). Every queue method takes it around its connection
                use: the queue's connection calls ran with no lock while
                the routes read the same connection under the app's lock -
                the unsynchronized-access shape behind the observed
                ``SystemError: commit returned NULL`` (issue #649).
                Re-entrant, so a route that already holds it and calls into
                the queue nests safely. None (tests without the app lock)
                uses the connection bare; the CLI never builds a queue.
        """
        self._connection = connection
        self._bus = bus
        # the output folder THIS start validated ($SHRINKRAY_WATCH_OUTPUT,
        # issue #775 round 29), set by the app at boot. A restored encode job
        # keeps the folder it was queued with, which this start may have
        # dropped or never checked (unset, unmounted, now overlapping a
        # root), so execute_encode refuses a job naming another one.
        self.output_folder: Path | None = None
        self._connection_lock = connection_lock
        self._lock = threading.Lock()
        self._pending: list[Job] = []
        self._cancel_events: dict[int, threading.Event] = {}
        # the operator-cancel mark for a RUNNING job (issue #622): the worker's
        # cancel branches read it before the shutdown flag, so an operator cancel
        # whose unwind is still running when a shutdown lands stays cancelled
        self._operator_cancelled: set[int] = set()
        self._wake = threading.Event()
        # where the running run stands (issue #922): the job, its files
        # finished and its files in all; None while nothing has a file
        self._position: tuple[Job, int, int] | None = None
        # the files of the watcher's one-file jobs ended since none of them was
        # waiting: together with those still queued they are one run to the
        # operator. (path, version), not a number: after a restart the new
        # watcher queues the restored jobs' files again, while a replaced file
        # is one more film
        self._watched_done: set[tuple[str, int]] = set()
        # per file of that run: the version and the (mtime, size) last queued
        self._watched_files: dict[str, tuple[int, tuple[int, int] | None]] = {}
        # set as a watcher job leaves the queue, so it is never seen in neither
        self._watched_at_work: Job | None = None
        self._load_pending()

    def _conn_gate(self) -> "contextlib.AbstractContextManager[None]":
        """Serializes this queue's connection use with its other users.

        See __init__'s connection_lock: the shared connection's queue calls
        ran with NO lock (only cancel held _lock) while the routes read the
        same connection under the app's database lock - the
        unsynchronized-access shape that produced the observed
        ``SystemError: commit returned NULL without setting an exception``
        (issue #649). The lock is re-entrant, so nesting is safe.
        """
        lock = self._connection_lock
        if lock is None:
            return contextlib.nullcontext()

        @contextlib.contextmanager
        def _held() -> Iterator[None]:
            with lock:
                yield

        return _held()

    def _load_pending(self) -> None:
        """Loads queued jobs from the database (after a restart).

        A queued row of a kind this version no longer knows (the duplicate
        analysis, removed with issue #37) is retired as failed instead of
        being executed: the operator sees why it never ran rather than a
        queue that silently cannot drain.
        """
        with self._conn_gate():
            rows = self._connection.execute(
                "SELECT * FROM jobs WHERE state = ? ORDER BY id", (JobState.QUEUED.value,)
            ).fetchall()
            pending: list[Job] = []
            retired = 0
            for row in rows:
                job = _row_to_job(row)
                if job.kind is JobKind.LEGACY:
                    self._connection.execute(
                        "UPDATE jobs SET state = ?, error = ?, finished_at = datetime('now') "
                        "WHERE id = ?",
                        (JobState.FAILED.value, "job kind removed in this version", job.id),
                    )
                    retired += 1
                else:
                    pending.append(job)
            if retired:
                self._connection.commit()
        self._add_pending(pending, replace=True)

    def enqueue(self, job: Job) -> Job:
        """Adds a job to the queue and persists it.

        Args:
            job (Job): The job to add.

        Returns:
            Job: The job with its database id set.
        """
        with self._conn_gate():
            cursor = self._connection.execute(
                "INSERT INTO jobs (kind, payload, state) VALUES (?, ?, ?)",
                (job.kind.value, json.dumps(job.payload), JobState.QUEUED.value),
            )
            self._connection.commit()
        job.id = int(cursor.lastrowid or 0)
        self._add_pending([job])
        self._wake.set()
        return job

    def _add_pending(self, added: list[Job], *, replace: bool = False) -> None:
        """Appends queued jobs; a watcher job gets its file's version.

        Args:
            added (list[Job]): The jobs, in queue order.
            replace (bool): True when they are the whole queue, read anew.
        """
        found: list[tuple[Job, list[tuple[str, tuple[int, int] | None]]]] = []
        for job in added:
            contents: list[tuple[str, tuple[int, int] | None]] = []
            for path in payload_paths(job.payload) if "watcher" in job.payload else []:
                try:
                    stat = path.stat()
                    contents.append((str(path), (stat.st_mtime_ns, stat.st_size)))
                except OSError:
                    contents.append((str(path), None))
            found.append((job, contents))
        with self._lock:
            if replace:
                self._pending = []
            for job, contents in found:
                for name, content in contents:
                    job.version, queued = self._watched_files.get(name, (0, content))
                    # one only waiting takes the new content along: it is no more
                    begun = set(self._watched_done)
                    if self._watched_at_work is not None:
                        begun |= self._watched_units(self._watched_at_work)
                    if content != queued and (name, job.version) in begun:
                        job.version += 1
                        # the file's other queued jobs are for the new content too
                        for other in self._pending:
                            before = (name, job.version - 1)
                            if "watcher" in other.payload and before in self._watched_units(other):
                                other.version = job.version
                    self._watched_files[name] = (job.version, content)
                self._pending.append(job)

    def at_file(self, job: Job, done: int, total: int) -> None:
        """Notes which file of its list the running folder job has reached.

        Args:
            job (Job): The running job.
            done (int): Files the job has finished.
            total (int): Files in the job.
        """
        with self._lock:
            self._position = (job, done, total)

    def run_position(self) -> dict[str, int] | None:
        """Returns where the running run stands, counted in files.

        The watcher queues one job per file (issue #231), so its jobs are
        counted together: the files of those that ended since none was
        waiting, the one at work and those still queued, each file once, and
        once more when it was replaced after a job for it began.
        Cancelling the last waiting one with none at work ends the run too.

        Returns:
            dict[str, int] | None: ``job_id``, ``done`` and ``total``, or None
                while no job has a file at work.
        """
        with self._lock:
            if self._position is None:
                return None
            job, done, total = self._position
            if "watcher" in job.payload:
                # an unchanged file queued again, while it runs or after, is not one more
                at_work = self._watched_units(job)
                ended = self._watched_done - at_work
                waiting = self._watched_waiting() - ended - at_work
                done, total = len(ended), len(ended) + 1 + len(waiting)
        return {"job_id": job.id or 0, "done": done, "total": total}

    def end_run(self, job: Job) -> None:
        """Forgets the ended job's position; a watcher job counts into its run.

        Args:
            job (Job): The job that ended.
        """
        with self._lock:
            self._position = None
            if "watcher" in job.payload:
                self._watched_at_work = None
                if self._watched_waiting():
                    self._watched_done.update(self._watched_units(job))
                else:
                    self._watched_done.clear()
                    self._watched_files.clear()

    def _watched_units(self, job: Job) -> set[tuple[str, int]]:
        """The (path, version) a watcher job counts as."""
        return {(str(path), job.version) for path in payload_paths(job.payload)}

    def _watched_waiting(self) -> set[tuple[str, int]]:
        """What the queued watcher jobs count as (the caller holds _lock)."""
        return {
            unit
            for job in self._pending
            if job.state is JobState.QUEUED and "watcher" in job.payload
            for unit in self._watched_units(job)
        }

    def stage(self, kind: JobKind, payload: dict) -> Job:
        """Records one per-file stage row a running folder job executes.

        The folder job stays the runner (issue #602): the decision, the CRF
        search and the encode of one file are rows of their own so the film
        page's history can follow each stage, but the worker already holds
        the folder job - the row is written RUNNING directly instead of being
        queued and picked up a second time.

        Args:
            kind (JobKind): The stage's kind (decision, crf-search, encode).
            payload (dict): The stage's payload (the file it is about).

        Returns:
            Job: The stage row, with its database id set.
        """
        job = Job(kind=kind, payload=payload, state=JobState.RUNNING)
        with self._conn_gate():
            cursor = self._connection.execute(
                "INSERT INTO jobs (kind, payload, state, started_at, stage) "
                "VALUES (?, ?, ?, datetime('now'), 1)",
                (kind.value, json.dumps(payload), JobState.RUNNING.value),
            )
            self._connection.commit()
        job.id = int(cursor.lastrowid or 0)
        return job

    def finish_stage(self, job: Job, result: dict) -> None:
        """Marks a per-file stage row done with its outcome.

        Args:
            job (Job): The stage row from stage().
            result (dict): The stage's outcome (JSON-able).
        """
        self.finish(job, result)

    def fail_stage(self, job: Job, error: str) -> None:
        """Marks a per-file stage row failed with its reason.

        Args:
            job (Job): The stage row from stage().
            error (str): The failure message.
        """
        self.fail(job, error)

    def take_next(self, only_kinds: set[JobKind] | None = None) -> Job | None:
        """Returns the next queued job and marks it running.

        Args:
            only_kinds (set[JobKind] | None): When set, only jobs of these
                kinds are taken; other queued jobs stay queued (issue #434's
                encode window holds plan/encode work while scan proceeds).

        Returns:
            Job | None: The job, or None if the queue is empty (or holds no
                job of the requested kinds).
        """
        with self._lock:
            if not self._pending:
                return None
            index = None
            for i, job in enumerate(self._pending):
                # only QUEUED jobs are taken: a job a concurrent cancel
                # marked CANCELLED (its commit may still be in flight) is
                # not handed out (issue #660 round 11, finding 1)
                if (only_kinds is None or job.kind in only_kinds) and job.state is JobState.QUEUED:
                    index = i
                    break
            if index is None:
                return None
            job = self._pending[index]
            job.state = JobState.RUNNING
        # the row is marked running and committed BEFORE the job leaves the
        # in-memory queue (issue #660 round 1, finding 2): the observed
        # SystemError is raised by exactly this commit - if it fails, the
        # job must still be in _pending for the next take_next, or a queued
        # row exists that nothing will ever run
        with self._conn_gate():
            try:
                self._connection.execute(
                    "UPDATE jobs SET state = ?, started_at = datetime('now') WHERE id = ?",
                    (JobState.RUNNING.value, job.id),
                )
                self._connection.commit()
            except Exception:
                # the take failed: the failed commit did NOT end the
                # transaction - the UPDATE is still pending on the shared
                # connection and the next successful commit would persist
                # it - so roll the transaction back before restoring (issue
                # #660 round 17, finding 3), restore QUEUED so the next
                # take_next can hand it out, and let the caller see the
                # real cause (issue #660 round 11, finding 1)
                with contextlib.suppress(Exception):
                    self._connection.rollback()
                job.state = JobState.QUEUED
                raise
        with self._lock:
            self._pending.remove(job)
            if "watcher" in job.payload:
                self._watched_at_work = job
        return job

    def report_progress(self, job: Job, progress: dict) -> None:
        """Publishes a running job's live progress (flow, never persisted).

        The event goes to the bus (SSE subscribers + seed cache) only — the
        job's row keeps ``result = NULL`` while running, so the database
        stores no live state and every progress consumer is a subscriber.
        Only the worker thread calls this.

        Args:
            job (Job): The running job.
            progress (dict): The current progress data (JSON-able).
        """
        job.result = None
        if self._bus is not None:
            self._bus.publish(job.id or 0, progress)

    def finish(self, job: Job, result: dict) -> None:
        """Marks a job as done and stores its result.

        The row is bookkeeping; the artifact is the truth (issue #681): a
        finished encode's verified output has already replaced the source path
        when this runs, so a failed commit cannot undo the swap. The commit is
        attempted BEFORE the in-memory state changes: on failure the transaction
        is rolled back, the job is restored to its pre-transition state (still
        re-transitionable), and the error propagates to the caller. The row stays
        running until the worker repeats the write before its next job (`_end`).
        If the app ends before that, the outcome is lost, the artifact is still
        the truth, and the next start's stale-row recovery marks the row
        interrupted: a folder row is re-queued, and the re-run skips the file as
        AV1 output instead of re-encoding it (#650); a per-file stage row stays
        history.

        Args:
            job (Job): The finished job.
            result (dict): The engine summary (JSON-able).
        """
        previous_state = job.state
        previous_result = job.result
        with self._conn_gate():
            try:
                self._connection.execute(
                    "UPDATE jobs SET state = ?, result = ?, finished_at = datetime('now') WHERE id = ?",
                    (JobState.DONE.value, json.dumps(result), job.id),
                )
                self._prune_history()
                self._connection.commit()
            except Exception:
                # the failed commit did NOT end the transaction - the DONE
                # UPDATE is still pending and the next successful commit
                # would persist it - so roll back before restoring, exactly
                # like take_next/cancel (issue #660 round 17, finding 3);
                # the job is not done, so restore RUNNING and re-raise
                with contextlib.suppress(Exception):
                    self._connection.rollback()
                job.state = previous_state
                job.result = previous_result
                raise
        job.state = JobState.DONE
        job.result = result
        if self._bus is not None and job.id is not None:
            self._bus.forget(job.id)

    def _newest_finished(self, limit: int) -> list[int]:
        """Returns the finished jobs the history keeps, stage rows aside.

        The runs and the watcher's one-file jobs each have the limit for
        themselves, because a first start queues hundreds of the latter behind
        the boot backlog's folder run (#780).

        Args:
            limit (int): How many of each to return, the newest ones.

        Returns:
            list[int]: Their ids, in no particular order.
        """
        with self._conn_gate():
            rows = self._connection.execute(
                """
                SELECT id FROM (
                    SELECT id, ROW_NUMBER() OVER (
                               PARTITION BY json_extract(payload, '$.watcher') IS NOT NULL
                               ORDER BY id DESC
                           ) AS position
                      FROM jobs
                     WHERE stage = 0 AND state NOT IN ('queued', 'running')
                ) WHERE position <= ?
                """,
                (limit,),
            ).fetchall()
        return [int(row["id"]) for row in rows]

    def _prune_history(self) -> None:
        """Hard-deletes terminated jobs beyond the retention cap, and stage
        rows beyond the age window.

        Called on every terminal write, so the table stays bounded without
        a background sweeper. Of the finished runs and the watcher's one-file
        jobs those of `_newest_finished` survive, older ones go; ``all_jobs``
        serves by the same rule. Stage rows (#602) never count
        against the cap, or a long folder run would delete its own row,
        the only place its per-file outcomes live, in the same step that ends
        it (issue #799). Stage rows instead age out:
        ``STAGE_RETENTION_HOURS`` after they ended they are deleted here and
        stop being served by ``all_jobs``. The table's whole content is the
        UI's job trail (the DETAIL expansions, retry affordances, run
        outcomes) — nothing outside the app reads it, and the library's own
        history lives in ``encodes``/``files``, not here.
        """
        with self._conn_gate():
            self._connection.execute(
                """
                DELETE FROM jobs
                 WHERE state IN ('done', 'failed', 'cancelled', 'interrupted')
                   AND stage = 0
                   AND id NOT IN (SELECT value FROM json_each(?))
                """,
                (json.dumps(self._newest_finished(JOB_RETENTION)),),
            )
            self._connection.execute(
                """
                DELETE FROM jobs
                 WHERE stage = 1
                   AND state IN ('done', 'failed', 'cancelled', 'interrupted')
                   AND finished_at < ?
                """,
                (stage_cutoff(),),
            )

    def fail(self, job: Job, error: str) -> None:
        """Marks a job as failed and stores the error.

        The result column is cleared: a failed job's row is the durable
        trail (state, error, timestamps) — anything live was flow on the
        bus and died with the process.

        Args:
            job (Job): The failed job.
            error (str): The failure message.
        """
        # it can name a file whose name is not valid UTF-8
        error = error.encode("utf-8", "backslashreplace").decode()
        previous_state = job.state
        previous_error = job.error
        with self._conn_gate():
            try:
                self._connection.execute(
                    "UPDATE jobs SET state = ?, error = ?, result = NULL, "
                    "finished_at = datetime('now') WHERE id = ?",
                    (JobState.FAILED.value, error, job.id),
                )
                self._prune_history()
                self._connection.commit()
            except Exception:
                # the failed commit did NOT end the transaction - the FAILED
                # UPDATE is still pending and the next successful commit
                # would persist it - so roll back before restoring, exactly
                # like take_next/cancel (issue #660 round 17, finding 3);
                # the job is not failed, so restore its pre-transition state
                # and re-raise
                with contextlib.suppress(Exception):
                    self._connection.rollback()
                job.state = previous_state
                job.error = previous_error
                raise
        job.state = JobState.FAILED
        job.error = error
        if self._bus is not None and job.id is not None:
            self._bus.forget(job.id)

    def mark_cancelled(self, job: Job, result: dict | None = None) -> None:
        """Marks a job as cancelled (user request, not a failure).

        A graceful cancel carries the engine's partial result (e.g. the
        outcomes completed before the cancel) — the UI renders those on
        cancelled rows. Without one the result column stays empty, exactly
        like fail().

        Args:
            job (Job): The cancelled job.
            result (dict | None): The engine's partial result, if any.
        """
        previous_state = job.state
        with self._conn_gate():
            try:
                self._connection.execute(
                    "UPDATE jobs SET state = ?, result = ?, finished_at = datetime('now') WHERE id = ?",
                    (
                        JobState.CANCELLED.value,
                        json.dumps(result) if result is not None else None,
                        job.id,
                    ),
                )
                self._prune_history()
                self._connection.commit()
            except Exception:
                # the failed commit did NOT end the transaction - the
                # CANCELLED UPDATE is still pending and the next successful
                # commit would persist it - so roll back before restoring,
                # exactly like take_next/cancel (issue #660 round 17,
                # finding 3); the job is not cancelled, so restore RUNNING
                # and re-raise
                with contextlib.suppress(Exception):
                    self._connection.rollback()
                job.state = previous_state
                raise
        job.state = JobState.CANCELLED
        if self._bus is not None and job.id is not None:
            self._bus.forget(job.id)

    def mark_interrupted(self, job: Job, result: dict | None = None) -> None:
        """Marks a job as interrupted by an app shutdown (issue #622).

        The state is the durable discriminator an operator cancel lacks: the next
        boot re-queues this row instead of leaving it cancelled. The result JSON
        is MERGED, never replaced - it carries the resume ledger
        (``resumed_at``/``resume_count``) an earlier boot wrote, and a graceful
        stop must not reset that ledger or the resume cap could never fire.

        Args:
            job (Job): The interrupted job.
            result (dict | None): The engine's partial result, if any.
        """
        previous_state = job.state
        previous_result = job.result
        with self._conn_gate():
            try:
                row = self._connection.execute(
                    "SELECT result FROM jobs WHERE id = ?", (job.id,)
                ).fetchone()
                existing = json.loads(row["result"]) if row and row["result"] else None
                merged = merge_job_result(
                    existing,
                    {
                        **(result or {}),
                        "interrupted_at": utc_timestamp(),
                        "interrupted_reason": "app shutdown",
                    },
                )
                self._connection.execute(
                    "UPDATE jobs SET state = ?, result = ?, finished_at = datetime('now') WHERE id = ?",
                    (JobState.INTERRUPTED.value, json.dumps(merged), job.id),
                )
                self._prune_history()
                self._connection.commit()
            except Exception:
                # the failed commit did NOT end the transaction - the
                # INTERRUPTED UPDATE is still pending and the next successful
                # commit would persist it - so roll back before restoring,
                # exactly like take_next/cancel (issue #660 round 17,
                # finding 3); the job is not interrupted, so restore its
                # pre-transition state (including the merged result) and
                # re-raise
                with contextlib.suppress(Exception):
                    self._connection.rollback()
                job.state = previous_state
                job.result = previous_result
                raise
        job.state = JobState.INTERRUPTED
        job.result = merged
        if self._bus is not None and job.id is not None:
            self._bus.forget(job.id)

    def cancel(self, job_id: int) -> bool:
        """Requests cancellation of a queued job (or signals a running one).

        Queued jobs are removed from the queue directly; running jobs get
        their cancel event set (the engine checks it between movies). A job
        in the TAKE window (marked RUNNING while its gated write runs, still
        in the pending list) is found but NOT cancellable as queued: cancel
        returns False for it, and the running job's own cancel event (the
        one _execute registers) is the way to stop it.

        The connection gate is taken BEFORE _lock, and `_lock` is never
        held while waiting for the gate (`take_next` releases it before
        taking the gate for its commit) - no lock cycle is possible (issue
        #660 round 9, finding 1 / round 15, finding 2). The row is
        committed CANCELLED before the job leaves _pending (the ordering
        take_next got, round 5, finding 4): a failed commit leaves the job
        takable instead of stranding a queued row.

        Args:
            job_id (int): The job to cancel.

        Returns:
            bool: True if a queued job was cancelled or a running job's
                cancel event was signalled; False for a job in the take
                window (not cancellable as queued) or an unknown id.
        """
        cancelled = None
        event = None
        # the gate is taken BEFORE _lock, and _lock is never held while
        # waiting for the gate (take_next releases _lock before taking the
        # gate for its commit, issue #660 round 10, finding 1 / round 14,
        # finding 5) - so no lock cycle is possible; the state write and the
        # pop happen with both held (the commit runs under the gate alone):
        # take_next (which now filters QUEUED) can never hand out a job this
        # method decided about
        with self._conn_gate():
            with self._lock:
                for job in self._pending:
                    if job.id == job_id:
                        # only a QUEUED job is cancelled here: a job being
                        # taken (RUNNING) or already running is not
                        # cancelled as queued (issue #660 round 4, finding 1)
                        if job.state is not JobState.QUEUED:
                            break
                        job.state = JobState.CANCELLED
                        cancelled = job
                        break
                else:
                    event = self._cancel_events.get(job_id)
                    if event is not None:
                        # a running cancel is the operator's intent, not the
                        # shutdown's (issue #622): the worker's cancel branches
                        # read this mark before the stop flag
                        self._operator_cancelled.add(job_id)
            if cancelled is not None:
                try:
                    self._connection.execute(
                        "UPDATE jobs SET state = ?, finished_at = datetime('now') WHERE id = ?",
                        (JobState.CANCELLED.value, job_id),
                    )
                    self._connection.commit()
                except Exception:
                    # the commit failed (the observed SystemError's shape):
                    # the failed commit did NOT end the transaction - the
                    # CANCELLED UPDATE is still pending and the next
                    # successful commit would persist it - so roll back
                    # first (issue #660 round 17, finding 3); the job is NOT
                    # cancelled - restore QUEUED so take_next can still hand
                    # it out, and let the caller see the real cause
                    with contextlib.suppress(Exception):
                        self._connection.rollback()
                    cancelled.state = JobState.QUEUED
                    raise
                with self._lock:
                    if cancelled in self._pending:
                        self._pending.remove(cancelled)
                    # the last watcher job gone without one at work ends the run
                    if self._watched_at_work is None and not any(
                        "watcher" in job.payload for job in self._pending
                    ):
                        self._watched_done.clear()
                        self._watched_files.clear()
        if cancelled is not None:
            return True
        if event is not None:
            event.set()
            return True
        return False

    def register_cancel_event(self, job_id: int, event: threading.Event) -> None:
        """Registers the cancel event of a running job.

        Args:
            job_id (int): The running job's id.
            event (threading.Event): The event the engine polls.
        """
        with self._lock:
            self._cancel_events[job_id] = event

    def unregister_cancel_event(self, job_id: int) -> None:
        """Removes the cancel event and operator mark of a finished job.

        Args:
            job_id (int): The job's id.
        """
        with self._lock:
            self._cancel_events.pop(job_id, None)
            self._operator_cancelled.discard(job_id)

    def take_operator_cancel(self, job_id: int) -> bool:
        """Returns whether an operator cancelled the job, clearing the mark.

        The worker's cancel branches call this before checking the shutdown
        flag: an operator cancel whose unwind is still running when a shutdown
        lands is still the operator's cancel and must stay cancelled (issue
        #622).

        Args:
            job_id (int): The job's id.

        Returns:
            bool: True when JobQueue.cancel signalled this running job.
        """
        with self._lock:
            if job_id in self._operator_cancelled:
                self._operator_cancelled.discard(job_id)
                return True
            return False

    def cancel_event(self, job_id: int) -> threading.Event | None:
        """Returns the cancel event of a job, if registered.

        Args:
            job_id (int): The job's id.

        Returns:
            threading.Event | None: The event, or None.
        """
        with self._lock:
            return self._cancel_events.get(job_id)

    def wait_for_work(self, timeout: float) -> bool:
        """Waits until a job might be available (or the timeout passes).

        Args:
            timeout (float): Maximum seconds to wait.

        Returns:
            bool: True if woken by a new job (check take_next), False on timeout.
        """
        woken = self._wake.wait(timeout)
        self._wake.clear()
        return woken

    def queued_jobs(self) -> list[Job]:
        """Returns the pending backlog: every queued and running job, oldest first.

        This is a database read, not the in-memory `_pending` snapshot, so it
        also returns a job the worker has already taken (`take_next` removed it
        from `_pending`) while the database still says `running` (issue #626).
        The boot backlog's dedupe reads it before the worker starts (issue
        #774 round 11), so at boot no row is running yet.

        No result is loaded, so `result` is None on every returned job: a
        resumed run holds an entry per file from before the stop, and a caller
        that asks what is pending needs none of them. `get` has it.

        Returns:
            list[Job]: The queued and running jobs in enqueue order.
        """
        with self._conn_gate():
            rows = self._connection.execute(
                "SELECT id, kind, payload, state, NULL AS result, error, created_at, "
                "started_at, finished_at "
                "FROM jobs WHERE state IN (?, ?) ORDER BY id",
                (JobState.QUEUED.value, JobState.RUNNING.value),
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    def interrupted_jobs(self) -> list[Job]:
        """Returns the jobs an interruption left behind, oldest first.

        These are the rows the boot resume step re-queues (issue #622); the
        resume happens before the worker starts, so the oldest id is the first
        work the app does after a restart.

        Returns:
            list[Job]: The interrupted jobs in id order.
        """
        with self._conn_gate():
            rows = self._connection.execute(
                "SELECT * FROM jobs WHERE state = ? ORDER BY id",
                (JobState.INTERRUPTED.value,),
            ).fetchall()
        return [_row_to_job(row) for row in rows]

    def history_window(self, limit: int = 100) -> list[tuple[int, str]]:
        """Returns which jobs `all_jobs` lists, newest first, with their state.

        Every running and queued row is returned: live work is never history,
        so it neither falls out of the window nor uses up its limit (issue
        #799). Of the terminated rows, runs, the watcher's one-file jobs and
        the per-file stage rows (#602) each get the limit for themselves, so
        only newer runs push a run out. The stage rows are the newest ones
        inside the age window the retention prune deletes them at; they are
        bounded too, because a folder run writes them per file: unbounded, one
        pass over a large library would put thousands of rows into every
        snapshot.

        It reads no run's results: the dashboard's poll asks here first, and
        those of the kept runs are many megabytes on a large library.

        Args:
            limit (int): Maximum number of terminated runs, of the watcher's
                terminated one-file jobs, and of terminated stage rows, to
                return; below 1 none are.

        Returns:
            list[tuple[int, str]]: The id and state of each job, live rows
                always included.
        """
        limit = max(limit, 0)  # SQLite reads a negative LIMIT as no limit
        with self._conn_gate():
            rows = self._connection.execute(
                """
                SELECT id, state
                  FROM jobs
                 WHERE state IN ('queued', 'running')
                    OR id IN (SELECT value FROM json_each(?))
                    OR id IN (
                        SELECT id FROM jobs
                         WHERE stage = 1 AND state NOT IN ('queued', 'running')
                           AND finished_at >= ?
                         ORDER BY id DESC LIMIT ?
                    )
                 ORDER BY id DESC
                """,
                (json.dumps(self._newest_finished(limit)), stage_cutoff(), limit),
            ).fetchall()
        return [(int(row["id"]), str(row["state"])) for row in rows]

    def all_jobs(self, limit: int = 100) -> list[Job]:
        """Returns the recent jobs (history), newest first.

        Every run in the window (`history_window`) is listed, an older one
        without its results (``SERVED_RESULT_BYTES``, `Job.result_omitted`).
        The newest run of a kind and state always has them.

        Args:
            limit (int): The window's limit, see `history_window`.

        Returns:
            list[Job]: The recent jobs, live rows always included.
        """
        with self._conn_gate():
            rows = self._connection.execute(
                """
                SELECT id, kind, payload, state, NULL AS result, error, created_at,
                       started_at, finished_at, stage,
                       LENGTH(COALESCE(result, '')) AS result_size
                  FROM jobs
                 WHERE id IN (SELECT value FROM json_each(?))
                 ORDER BY id DESC
                """,
                (json.dumps([job_id for job_id, _state in self.history_window(limit)]),),
            ).fetchall()
            served = [_row_to_job(row) for row in rows]
            # per state: a stopped run holds an entry for every file it did not
            # reach, and must not take the results of the last finished one
            newer_bytes: Counter[tuple[str, str, int, bool]] = Counter()
            for job, row in zip(served, rows, strict=True):
                like = (row["kind"], row["state"], row["stage"], "watcher" in job.payload)
                job.result_omitted = (
                    row["result_size"] > 0 and newer_bytes[like] >= SERVED_RESULT_BYTES
                )
                newer_bytes[like] += row["result_size"]
            results = dict(
                self._connection.execute(
                    "SELECT id, result FROM jobs "
                    "WHERE result IS NOT NULL AND id IN (SELECT value FROM json_each(?))",
                    (json.dumps([job.id for job in served if not job.result_omitted]),),
                ).fetchall()
            )
        for job in served:
            if job.id in results:
                job.result = json.loads(results[job.id])
        return served

    def get(self, job_id: int) -> Job | None:
        """Returns one job by id.

        Args:
            job_id (int): The job's id.

        Returns:
            Job | None: The job, or None if not found.
        """
        with self._conn_gate():
            row = self._connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row is not None else None


def payload_paths(payload: dict) -> list[Path]:
    """Resolves the job payload's movie targets (multi-directory aware).

    The payload form the UI submits is ``path`` = first target plus
    ``paths`` = the remaining targets, so the resolver returns the UNION of
    both keys, deduplicated - not one preferred over the other (issue #100:
    preferring ``paths`` dropped the first target of every multi-target
    batch, so plan/encode skipped folder one and the per-movie history
    filter showed it "no jobs"). The legacy single-``path`` form is the
    degenerate case of the same shape.

    Args:
        payload (dict): The job payload.

    Returns:
        list[Path]: The movie targets, first-submission order preserved.
    """
    resolved: list[Path] = []
    seen: set[Path] = set()
    for key in ("path", "paths"):
        value = payload.get(key)
        if not value:
            continue
        candidates = value if isinstance(value, list) else [value]
        for item in candidates:
            path = Path(item)
            if path not in seen:
                seen.add(path)
                resolved.append(path)
    return resolved


def _file_of(movie: Path) -> dict[str, str]:
    """The fields that name the file of a per-file result.

    Args:
        movie (Path): The movie file.

    Returns:
        dict[str, str]: `movie`, the file name, and `path`, spelled as the
            library row's: the one of the two the dashboard can join on (#801).
    """
    return {"movie": movie.name, "path": str(movie)}


def resolve_movies(
    payload: dict,
    config: Conf,
    connection: sqlite3.Connection | None = None,
    exclude: Path | None = None,
    db_file: Path | None = None,
) -> list[Path]:
    """Resolves the payload's movies: scan directories, pass files through.

    A payload path may be a directory (scanned recursively, per the scan
    engine) or a single movie file (per-movie action from the UI; passed
    through directly). The return type is always a list of paths - the
    engines (plan_quality, encode_with_quality) take Path objects.

    Args:
        payload (dict): The job payload (paths list or legacy path string).
        config (Conf): The config settings (directory scans only).
        connection (sqlite3.Connection | None): Database connection for the
            scan cache.
        exclude (Path | None): Directory to exclude from the scan.
        db_file (Path | None): The database file, read per movie to project
            an existing timeline crop summary into the scan's flag (issue
            #181); None derives it from the connection.

    Returns:
        list[Path]: The movie files.
    """
    from shrinkray.engine.scan import scan_movies

    movies: list[Path] = []
    seen: set[Path] = set()
    for path in payload_paths(payload):
        if path.is_file():
            # single movie file (per-movie action) => pass through directly
            candidates = [path]
        else:
            # the crop-cache projection needs the db FILE: the connection may
            # be None here (a stateless scan), and _db_file_of needs one
            derived = db_file if db_file is not None else None
            if derived is None and connection is not None:
                derived = _db_file_of(connection)
            _, part_movies, _ = scan_movies(
                path,
                config,
                connection=connection,
                exclude=exclude,
                db_file=derived,
            )
            candidates = part_movies
        for movie in candidates:
            # overlapping payload paths (a root and a subfolder of it both
            # named) scan the same file twice: the second sighting is a
            # duplicate that would encode twice (the multi-root review case
            # on PR #389 found b.mkv three times in one payload)
            key = movie.resolve()
            if key in seen:
                continue
            seen.add(key)
            movies.append(movie)
    return movies


def _db_file_of(connection: sqlite3.Connection) -> Path:
    """Returns the database file a connection is bound to.

    Args:
        connection (sqlite3.Connection): The connection.

    Returns:
        Path: The database file path (relative as stored; the logs helper
            treats it as user data location).
    """
    row = connection.execute("PRAGMA database_list").fetchone()
    return Path(row[2]) if row and row[2] else Path("metadata.db")


def _run_counts(queue: "JobQueue | None", done: int, total: int) -> tuple[int, int]:
    """The run's position for a progress event: the queue's, else the job's.

    Args:
        queue (JobQueue | None): The queue, or None for a direct executor call.
        done (int): Files the job has finished.
        total (int): Files in the job.

    Returns:
        tuple[int, int]: Files finished and files in the run.
    """
    position = queue.run_position() if queue is not None else None
    if position is None:
        return done, total
    return position["done"], position["total"]


def _hold_while_paused(
    connection: sqlite3.Connection,
    cancel: threading.Event,
    progress: ProgressCallback | None,
    movie: Path,
    done: int,
    total: int,
) -> None:
    """Holds a plan or encode job before its next movie while paused.

    The operator's pause and a manual encode (issue #250) stop the next file,
    never the running one; the job resumes where it stood.

    Args:
        connection (sqlite3.Connection): The job's connection (its database
            folder holds the pause state).
        cancel (threading.Event): A cancel ends the wait.
        progress (ProgressCallback | None): Told why the job waits.
        movie (Path): The movie that waits.
        done (int): Files of the run finished before it.
        total (int): Files in the run.
    """
    from shrinkray.engine.pause import wait_while_paused

    def report(reason: str) -> None:
        if progress:
            progress(
                progress_event(
                    "paused",
                    file=file_state(movie.name, str(movie), "paused"),
                    run={"done": done, "total": total},
                    detail=reason,
                )
            )

    wait_while_paused(_db_file_of(connection).resolve().parent, cancel, on_pause=report)


def execute_scan(
    job: Job,
    connection: sqlite3.Connection,
    cancel: threading.Event,
    progress: ProgressCallback | None = None,
) -> dict:
    """Executes a scan job.

    Args:
        job (Job): The job (payload: path, workers, rescan, hash, exclude).
        connection (sqlite3.Connection): The database connection.
        cancel (threading.Event): Cooperative cancellation signal.
        progress (callable | None): Callback progress(dict) for live updates.

    Returns:
        dict: The scan summary.
    """
    from shrinkray.config import load_config
    from shrinkray.engine.scan import scan_movies

    payload = job.payload
    if cancel.is_set():
        return {"cancelled": True}
    if progress:
        progress(
            progress_event(
                "scan",
                run={"done": 0, "total": None},
                detail="scanning library",
            )
        )

    config = load_config()
    apply_config(config)
    movies: list = []
    errors: list = []
    by_category: dict = {}

    def on_movie(index: int, data: dict | None, error: str | None) -> None:
        """Persists each finished movie immediately (progressive UI)."""
        if progress and not cancel.is_set():
            progress(
                progress_event(
                    "scan",
                    run={"done": index, "total": None},
                    detail=error or f"scanned {data['name']}" if data else "scanning",
                )
            )

    # the category roots: the resident app's allowed roots - the same roots
    # the watcher scans (app.allowed_roots; the lazy import keeps the
    # module-level import direction app -> jobs acyclic)
    from shrinkray.server.app import allowed_roots

    roots = [root for root in allowed_roots() if root.exists()]

    for path in payload_paths(payload):
        if path.is_file():
            # single movie file (per-movie action). RECORD it the way the
            # watch path records (issue #489): process_movie computes, it
            # never writes - the row goes through scan_movies's write-back
            # (the same recording the directory branch and the encode job's
            # payload scan use). The category root is the MOST SPECIFIC
            # allowed root containing the file - a rule that depends only on
            # the folder structure, never on the roots' submission order. A
            # file outside every root keeps parent-as-root, this branch's
            # original and documented CLI semantics (scan.resolve_input_paths).
            from shrinkray.engine.scan import scan_movies

            resolved = path.resolve()
            scan_root = max(
                (root for root in roots if resolved.is_relative_to(root)),
                key=lambda r: len(r.parts),
                default=path.parent,
            )
            part_by_cat, part_movies, part_errors = scan_movies(
                scan_root,
                config,
                workers=payload.get("workers"),
                connection=connection,
                rescan=payload.get("rescan", False),
                compute_hash=payload.get("hash", False),
                exclude=Path(payload["exclude"]) if payload.get("exclude") else None,
                on_movie=on_movie,
                files=[resolved],
                walked=False,
                db_file=_db_file_of(connection),
            )
            movies.extend(part_movies)
            errors.extend(part_errors)
            for cat, mvs in part_by_cat.items():
                by_category.setdefault(cat, []).extend(mvs)
            # on_movie is scan_movies's callback now: the per-movie progress
            # fires inside it (the old branch's own call referenced the
            # removed data/error locals)
        else:
            part_by_cat, part_movies, part_errors = scan_movies(
                path,
                config,
                workers=payload.get("workers"),
                connection=connection,
                rescan=payload.get("rescan", False),
                compute_hash=payload.get("hash", False),
                exclude=Path(payload["exclude"]) if payload.get("exclude") else None,
                on_movie=on_movie,
                db_file=_db_file_of(connection),
            )
            movies.extend(part_movies)
            errors.extend(part_errors)
            for cat, mvs in part_by_cat.items():
                by_category.setdefault(cat, []).extend(mvs)
    return {
        "movies": len(movies),
        "categories": len(by_category),
        "errors": errors,
        "cancelled": cancel.is_set(),
    }


@dataclass
class _AtWork:
    """The file a run is working on: an error that ends the run is its failure.

    Attributes:
        file (Path | None): The file, or None between two files.
        encoding (bool): Its encode has begun, so a good plan does not settle
            the error.
        stage (Job | None): The row of the stage it is in, which ends with the
            run.
        placed (Path | None): The file whose encode stands where it belongs.
            Its open failure is over, also when an error ends the run before
            the run has said so.
        replaced (bool): Some file's encode was put where it belongs. It stays
            set between files: a one-file job's later error is about a film
            that has been converted.
    """

    file: Path | None = None
    encoding: bool = False
    stage: Job | None = None
    placed: Path | None = None
    replaced: bool = False
    # the kind of the run's error, where the error itself does not say it
    end_kind: db.FailureKind | None = None

    def move_to(self, file: Path | None) -> None:
        """Goes to the next file, or to none."""
        self.file, self.encoding, self.stage, self.placed = file, False, None, None

    def place(self) -> None:
        """The encode is where it belongs: an error is no longer its file's."""
        self.placed, self.file, self.encoding = self.file, None, False
        self.replaced = True


def _failure_kind(error: BaseException) -> db.FailureKind:
    """Returns the kind of failure an exception stands for (issue #923).

    Args:
        error (BaseException): What ended the file's work.

    Returns:
        db.FailureKind: The kind; "failed" for everything without one of its own.
    """
    from shrinkray.engine.lock import EncodeSlotUnavailableError
    from shrinkray.engine.pipeline import DiskFull

    # a slot's error wraps what the system said about the folder
    cause = error.__cause__ if isinstance(error, EncodeSlotUnavailableError) else error
    if isinstance(error, DiskFull) or (isinstance(cause, OSError) and cause.errno == errno.ENOSPC):
        return "no_space"
    if isinstance(error, EncodeSlotUnavailableError):
        return "folder_unusable"
    return "failed"


def _raise_if_cancelled(cancel: threading.Event) -> None:
    """Raises Cancelled when the job's cancel event fired before an error.

    A probe that fails or times out after the operator asked to stop is a
    cancellation, not a file failure: recording it would persist a failure
    for a file the run never decided (failure-and-recovery review, #778).

    Args:
        cancel (threading.Event): The job's cancel event.

    Raises:
        Cancelled: When the event is set.
    """
    if cancel.is_set():
        raise Cancelled("cancelled by user")


def _payload_target_vmaf(payload: dict) -> float | None:
    """Checks a pre-#159 payload's stored target against the shared rules.

    Current payloads carry no ``target_vmaf`` key and use the config's
    validated target. A job row persisted before #159 still carries the
    target it was queued with; it passes through ``validate_target_vmaf`` and
    ``target_vmaf_warning`` like every other entry point, so a stored value
    below 80 is refused with the shared rule sentence instead of bypassing
    the floor (issue #1022).

    Args:
        payload (dict): The job's payload.

    Returns:
        float | None: The stored target, or None when the payload has no
        ``target_vmaf`` key.

    Raises:
        TargetVmafError: The stored target breaks a rule; the message names
            the rule.
    """
    if "target_vmaf" not in payload:
        return None
    target = validate_target_vmaf(payload["target_vmaf"])
    warning = target_vmaf_warning(target)
    if warning is not None:
        log_warning(warning)
    return target


def execute_plan(
    job: Job,
    connection: sqlite3.Connection,
    cancel: threading.Event,
    progress: ProgressCallback | None = None,
    queue: "JobQueue | None" = None,
    at_work: _AtWork | None = None,
) -> dict:
    """Executes a plan job (probing only, no encodes).

    Args:
        job (Job): The job (payload: path, target_vmaf).
        connection (sqlite3.Connection): The database connection.
        cancel (threading.Event): Cooperative cancellation signal.
        progress (callable | None): Callback progress(dict) for live updates.
        queue (JobQueue | None): The queue that records the per-file stage
            rows (issue #602); None for a direct executor call.
        at_work (_AtWork | None): Kept at the file the run is working on.

    Returns:
        dict: The per-movie plan summary.
    """
    from shrinkray.config import load_config, refresh_config
    from shrinkray.engine.plan import (
        decide_quality,
        plan_quality,
        search_quality,
        skipped_result,
    )
    from shrinkray.engine.watch import check_stability

    payload = job.payload
    config = load_config()
    apply_config(config)
    payload_target = _payload_target_vmaf(payload)
    movies = resolve_movies(payload, config, connection=connection, db_file=_db_file_of(connection))

    plans: list[dict] = []
    at_work = at_work or _AtWork()

    def failed(movie: Path, error: Exception) -> None:
        db.record_failure(connection, movie, str(error))
        plans.append(
            {**_file_of(movie), "state": "error", "error": str(error), "failure": "decision"}
        )

    total = len(movies)
    for index, movie in enumerate(movies):
        at_work.move_to(None)
        if cancel.is_set():
            plans.append({**_file_of(movie), "state": "cancelled", "undecided": True})
            continue
        if queue is not None:
            queue.at_file(job, index, total)
        if not db.is_storable_path(movie):
            message = db.unstorable_message(movie)
            log_error(f"Skipping {message}.")
            plans.append(
                {**_file_of(movie), "state": "error", "error": message, "failure": "decision"}
            )
            continue
        _hold_while_paused(connection, cancel, progress, movie, index, total)
        if cancel.is_set():
            plans.append({**_file_of(movie), "state": "cancelled", "undecided": True})
            continue
        # a config saved while the job runs applies from the next file on
        # (issue #247)
        config = refresh_config()
        apply_reloaded_config(config)
        target_vmaf = payload_target if payload_target is not None else config.target_vmaf
        at_work.move_to(movie)
        # the completeness witness (issues #437, #479, #586): the boot
        # backlog's jobs run on whatever the boot scan catalogued - a copy
        # a container restart interrupted, or a stalled sparse download,
        # must not be decided from. Skip-and-leave, like the watcher: the
        # file stays eligible and a later pass re-decides it once settled.
        try:
            stability = check_stability(movie)
        except OSError as e:
            failed(movie, e)
            continue
        if not stability.settled:
            # the reason comes from the witness itself (#587's review): the
            # wording lives with the verdict it explains. The state is the
            # dashboard's plan-entry vocabulary: execute_plan already
            # reports a decided skip as "skip" with a reason, and the
            # dashboard matches only "skip" for plans (a "skipped" entry
            # renders as the red failed chip and reads as planned on the
            # detail page), so the witness's skip is a "skip" too
            log(f"Plan for '{movie.name}': skip ({stability.not_settled_reason})")
            plans.append(
                {
                    **_file_of(movie),
                    "state": "skip",
                    "crf": None,
                    "vmaf": None,
                    "estimated_size": None,
                    "tested_size": None,
                    "saved_percent": 0.0,
                    "reason": stability.not_settled_reason,
                    "undecided": True,
                }
            )
            continue
        # one precedence for every entry point (issue #526): the resident
        # job reads the same keys as the CLI - an unset count leaves density
        # (sample_every) in charge instead of the old fixed default of 3
        sample_every, sample_count, sample_seconds = config.probe_settings()
        # the per-file pipeline is its own job rows (issue #602): the
        # decision (the gates) and the CRF search are separate kinds, so the
        # dashboard can follow each file stage by stage. This folder job stays
        # their runner; a direct executor call (the CLI, tests) has no queue
        # and keeps the single-call shape.
        if queue is not None:
            decision_row = at_work.stage = queue.stage(
                JobKind.DECISION, {"paths": [str(movie)], "pipeline": "plan"}
            )
            if progress:
                progress(
                    progress_event(
                        "decision",
                        file=file_state(movie.name, str(movie), "decision"),
                        run={"done": index, "total": total},
                        detail=f"deciding {movie.name}",
                        stage_job_id=decision_row.id,
                    )
                )
            try:
                # the [i/N] prefix on this file's decision lines (issue #471)
                with file_scope(index + 1, total):
                    decision = decide_quality(
                        movie,
                        min_source_height=config.min_source_height,
                        min_source_width=config.min_source_width,
                        min_source_size_gb=config.min_source_size_gb,
                        candidate_codecs=tuple(config.candidate_codecs),
                        # one precedence for every entry point (issue #526):
                        # the resident job reads the same keys as the CLI
                        sample_every=sample_every,
                        sample_count=sample_count,
                        sample_seconds=sample_seconds,
                        db_file=_db_file_of(connection),
                    )
            except (RuntimeError, FileNotFoundError) as e:
                _raise_if_cancelled(cancel)
                queue.fail_stage(decision_row, str(e))
                failed(movie, e)
                continue
            queue.finish_stage(
                decision_row,
                {
                    "eligible": decision.eligible,
                    "reason": decision.skipped_reason,
                    "duration": decision.duration,
                },
            )
            if not decision.eligible:
                # a gate skip is still recorded (issue #602): the plans row
                # says why the file is left and which bytes that is about. A
                # later encode asks the gates again (db.get_valid_plan).
                # Best-effort, exactly as before.
                from shrinkray.service import record_plan

                try:
                    record_plan(
                        connection,
                        movie,
                        skipped_result(decision, target_vmaf),
                        config,
                    )
                except (RuntimeError, FileNotFoundError) as e:
                    _raise_if_cancelled(cancel)
                    failed(movie, e)
                    continue
                plans.append(
                    {
                        **_file_of(movie),
                        "state": "skip",
                        "crf": None,
                        "vmaf": None,
                        "estimated_size": None,
                        "tested_size": None,
                        "saved_percent": 0.0,
                        "reason": decision.skipped_reason,
                    }
                )
                continue
            search_row = at_work.stage = queue.stage(
                JobKind.CRF_SEARCH, {"paths": [str(movie)], "pipeline": "plan"}
            )
            # the plan path's search row shows the same live progress as the
            # folder job (issue #639): the search is usually the longest stage
            plan_queue = queue
            plan_row: list[Job | None] = [search_row]

            def report_plan_search(
                data: dict,
                row_ref: list[Job | None] = plan_row,
                job_queue: JobQueue = plan_queue,
                done: int = index,
                total_files: int = total,
            ) -> None:
                event = with_run(data, done, total_files)
                row = row_ref[0]
                if row is not None and row.id is not None:
                    event["stage_job_id"] = row.id
                if progress is not None:
                    progress(event)
                if row is not None:
                    job_queue.report_progress(row, event)

            try:
                with file_scope(index + 1, total):
                    result = search_quality(
                        decision,
                        target_vmaf=target_vmaf,
                        min_saving_percent=config.min_saving_percent,
                        probe_encoder_preset=payload.get(
                            "probe_encoder_preset", config.handbrake_probe_encoder_preset
                        ),
                        encoder_preset=payload.get(
                            "encoder_preset", config.handbrake_encoder_preset
                        ),
                        cancel=cancel,
                        db_file=_db_file_of(connection),
                        encoder_threads=cap_threads(config.handbrake_max_threads),
                        progress=report_plan_search,
                        crop_sample_count=config.crop_sample_count,
                        audio_languages=config.handbrake_audio_languages,
                        subtitle_languages=config.handbrake_subtitle_languages,
                    )
            except Cancelled:
                queue.mark_cancelled(search_row)
                raise
            except (RuntimeError, FileNotFoundError) as e:
                _raise_if_cancelled(cancel)
                queue.fail_stage(search_row, str(e))
                failed(movie, e)
                continue
            stage_source, stage_measured_at = progress_provenance(
                result.probes,
                crf_source=getattr(result, "crf_source", None),
                plan_created_at=getattr(result, "plan_created_at", None),
            )
            queue.finish_stage(
                search_row,
                {
                    "crf": result.chosen_crf,
                    "vmaf": result.achieved_vmaf,
                    "reason": result.skipped_reason,
                    "source": stage_source,
                    "measured_at": stage_measured_at,
                },
            )
        else:
            # a direct executor call (the one-shot CLI, tests): no queue, so
            # the single-call engine path keeps the old shape
            if progress:
                progress(
                    progress_event(
                        "decision",
                        file=file_state(movie.name, str(movie), "decision"),
                        run={"done": index, "total": total},
                        detail=f"deciding {movie.name}",
                    )
                )
            try:
                with file_scope(index + 1, total):
                    result = plan_quality(
                        movie,
                        target_vmaf=target_vmaf,
                        min_saving_percent=config.min_saving_percent,
                        probe_encoder_preset=payload.get(
                            "probe_encoder_preset", config.handbrake_probe_encoder_preset
                        ),
                        encoder_preset=payload.get(
                            "encoder_preset", config.handbrake_encoder_preset
                        ),
                        cancel=cancel,
                        db_file=_db_file_of(connection),
                        encoder_threads=cap_threads(config.handbrake_max_threads),
                        progress=progress,
                        min_source_height=config.min_source_height,
                        min_source_width=config.min_source_width,
                        min_source_size_gb=config.min_source_size_gb,
                        candidate_codecs=tuple(config.candidate_codecs),
                        crop_sample_count=config.crop_sample_count,
                        sample_every=sample_every,
                        sample_count=sample_count,
                        sample_seconds=sample_seconds,
                        audio_languages=config.handbrake_audio_languages,
                        subtitle_languages=config.handbrake_subtitle_languages,
                    )
            except (RuntimeError, FileNotFoundError) as e:
                _raise_if_cancelled(cancel)
                failed(movie, e)
                continue
        # persist the decision for later encodes ("quicksave"): chosen CRF
        # AND skip verdicts short-circuit a future encode's probing when
        # the fingerprint matches. Best-effort: an unscanned movie has no
        # file row, the plan is simply not reusable then. The record call
        # sits INSIDE the per-movie error handling (issue #436's round-2
        # review): its identity gate raises when the file changed while the
        # run was deciding it, and one changed file is one error entry,
        # never an aborted plan job.
        from shrinkray.service import record_plan

        try:
            record_plan(connection, movie, result, config)
        except (RuntimeError, FileNotFoundError) as e:
            _raise_if_cancelled(cancel)
            failed(movie, e)
            continue
        entry = {
            **_file_of(movie),
            "state": "skip" if result.skipped_reason else "encode",
            "crf": result.chosen_crf,
            "vmaf": result.achieved_vmaf,
            # a skip predicts no output size; its measured size rides only
            # in tested_size, never in this prediction column (issue #946)
            "estimated_size": result.output_size if result.success else None,
            "tested_size": None if result.success else result.tested_size,
            "saved_percent": result.saved_percent,
        }
        if result.skipped_reason:
            entry["reason"] = result.skipped_reason
        plans.append(entry)
    return {"plans": plans, "cancelled": cancel.is_set()}


def _stale_output_folder(output_dir: Path | None, queue: "JobQueue | None") -> str | None:
    """Why a job's output setting is not the one this start validated.

    A restored job keeps the setting it was queued with (issue #775 rounds
    29-30): an output folder this start dropped or never checked, or in place
    while this start writes to an output folder (a writable library would
    otherwise be swapped although the operator asked to leave it alone).

    Args:
        output_dir (Path | None): The folder the job was queued with, or None
            for an in-place job.
        queue (JobQueue | None): The resident queue, which carries the folder
            this start validated; None outside the worker.

    Returns:
        str | None: The skip reason, or None when the job may run.
    """
    if queue is None:
        return None
    current = queue.output_folder
    if current is None and output_dir is None:
        return None
    if (
        current is not None
        and output_dir is not None
        and os.path.normcase(str(current)) == os.path.normcase(str(output_dir))
    ):
        return None
    queued = f"for the output folder '{output_dir}'" if output_dir is not None else "in place"
    now = f"uses '{current}'" if current is not None else "encodes in place"
    # nothing lets the operator queue a job (the dashboard reports, the CLI
    # never reaches the queue): the reason names what queues the file again
    return (
        f"queued {queued}, which this start does not use (it {now}): the file is left "
        "alone; it is queued again by the boot backlog (app.auto_backlog) or by the "
        "watcher once the file changes"
    )


def execute_encode(
    job: Job,
    connection: sqlite3.Connection,
    cancel: threading.Event,
    progress: ProgressCallback | None = None,
    queue: "JobQueue | None" = None,
    at_work: _AtWork | None = None,
) -> dict:
    """Executes an encode job (the measured quality path - the only mode).

    Args:
        job (Job): The job (payload: path, output_dir, roots, quality,
            target_vmaf, overwrite).
        connection (sqlite3.Connection): The database connection.
        cancel (threading.Event): Cooperative cancellation signal.
        progress (callable | None): Callback progress(dict) for live updates.
        queue (JobQueue | None): The queue that records the per-file stage
            rows (issue #602); None for a direct executor call.
        at_work (_AtWork | None): Kept at the file the run is working on.

    Returns:
        dict: The per-movie outcome summary.

    Raises:
        ValueError: The payload does not ask for the measured quality path.
    """
    from shrinkray.config import load_config
    from shrinkray.service import MirroredLayout

    payload = job.payload
    # One encode mode (invariant 6, issue #329): there is no unmeasured branch
    # to fall into. A payload without quality:true fails the job before any
    # staging or scan, so the worker records it FAILED where the operator sees it.
    if not payload.get("quality", False):
        raise ValueError(
            "encode payload has no quality flag: ShrinkRay encodes only "
            "through the measured quality path (issue #202/#329)"
        )
    config = load_config()
    apply_config(config)
    payload_target = _payload_target_vmaf(payload)
    # an omitted output_dir is the IN-PLACE form (issue #192): the backlog's
    # payload carries no output directory, and the job crashed on the
    # unconditional index on every container boot. In place the encode lands
    # in a working directory INSIDE the scanned root - the same filesystem, so
    # the swap's two renames stay atomic - and a verified output takes the
    # source's own path, the original renamed aside and kept.
    raw_output_dir = payload.get("output_dir")
    output_dir = Path(raw_output_dir) if raw_output_dir else None
    first = payload_paths(payload)
    stale = _stale_output_folder(output_dir, queue)
    if stale is not None:
        # no `path`: a payload target can be a folder, and nothing was decided
        # about any file
        return {
            "outcomes": [{"movie": str(path), "state": "skipped", "error": stale} for path in first]
            or [{"movie": "*", "state": "skipped", "error": stale}],
            "cancelled": False,
        }
    layout: MirroredLayout | None = None
    root: Path | None = None
    if output_dir is not None:
        # the output folder mirrors the library (issue #775): a payload naming
        # one discovered file carries the scanned roots (the watcher's); a
        # payload naming the roots themselves (the backlog's) is its own set.
        # Built here, when the job runs, so the watcher's missing roots exist
        # by then; roots with no common folder fail the job before any write.
        raw_roots = payload.get("roots")
        roots = [Path(raw) for raw in raw_roots] if raw_roots else first
        if roots:
            layout = MirroredLayout.of(output_dir, roots)
    else:
        if not first:
            return {
                "outcomes": [{"movie": "*", "state": "skipped", "error": "no paths in payload"}],
                "cancelled": False,
            }
        root = first[0].parent
        # the backlog's payload names a DIRECTORY (the scanned root, e.g.
        # /media): staging inside its PARENT would create the working dir at
        # `/` in the container and the job would fail with PermissionError on
        # every boot (issue #335). The watcher stages inside roots[0] itself
        # (watch.py); the job must agree. A single-file payload keeps the
        # parent form, so its staging stays on the file's own filesystem.
        if first[0].is_dir():
            root = first[0]
    staging: contextlib.AbstractContextManager[str]
    if output_dir is not None:
        staging = contextlib.nullcontext(str(output_dir))
    else:
        try:
            staging = tempfile.TemporaryDirectory(prefix=STAGING_DIR_PREFIX, dir=root)
        except OSError as e:
            # the folder the encode has to write to; a full disk says so itself
            if at_work is not None and e.errno != errno.ENOSPC:
                at_work.end_kind = "folder_unusable"
            raise
    with staging as staging_str:
        write_dir = Path(staging_str)
        # one payload scan per encode job (issue #374): _encode_measured
        # resolves the movies itself; the exclusion is the directory the
        # job writes into - the user's output_dir in two-directory mode,
        # the per-run staging directory in place.
        outcomes = _encode_measured(
            job,
            connection,
            cancel,
            progress,
            config,
            payload,
            payload_target,
            output_dir=write_dir,
            in_place=output_dir is None,
            layout=layout,
            queue=queue,
            at_work=at_work,
        )
    return outcomes


def _decide(movie: Path, config: "Conf", db_file: Path | None = None) -> "Decision":
    """Runs an encode job's eligibility gates for one file.

    Args:
        movie (Path): The movie file.
        config (Conf): The settings in effect for this file.
        db_file (Path | None): The database file, for the kept-original lookup
            (issue #776).

    Returns:
        Decision: The gates' verdict.
    """
    from shrinkray.engine.plan import decide_quality

    sample_every, sample_count, sample_seconds = config.probe_settings()
    return decide_quality(
        movie,
        min_source_height=config.min_source_height,
        min_source_width=config.min_source_width,
        min_source_size_gb=config.min_source_size_gb,
        candidate_codecs=tuple(config.candidate_codecs),
        sample_every=sample_every,
        sample_count=sample_count,
        sample_seconds=sample_seconds,
        db_file=db_file,
    )


def _stored_plan(
    connection: sqlite3.Connection,
    movie: Path,
    decision: "Decision",
    config: "Conf",
    payload: dict,
    target_vmaf: float,
) -> sqlite3.Row | None:
    """Returns the plan measured for an eligible file under the job's settings.

    Args:
        connection (sqlite3.Connection): The worker's database connection.
        movie (Path): The movie file.
        decision (Decision): The gates' verdict.
        config (Conf): The settings in effect for this file.
        payload (dict): The job's payload.
        target_vmaf (float): The job's effective VMAF target.

    Returns:
        sqlite3.Row | None: The plan row, or None when nothing valid is stored.
    """
    from shrinkray.engine.plan import stored_plan_row

    return stored_plan_row(
        movie,
        decision,
        target_vmaf=target_vmaf,
        min_saving_percent=config.min_saving_percent,
        probe_encoder_preset=payload.get(
            "probe_encoder_preset", config.handbrake_probe_encoder_preset
        ),
        crop_sample_count=config.crop_sample_count,
        db_file=_db_file_of(connection),
        audio_languages=config.handbrake_audio_languages,
        subtitle_languages=config.handbrake_subtitle_languages,
    )


def _decided_skip(
    connection: sqlite3.Connection,
    movie: Path,
    config: "Conf",
    payload: dict,
    target_vmaf: float,
) -> str | None:
    """Looks up whether a file was already left alone for good (issue #780).

    The recorded verdict must be about these bytes and still hold under the
    current settings. The gates run again for that, because no record keeps
    their thresholds; they read the file's headers and measure nothing.

    Args:
        connection (sqlite3.Connection): The worker's database connection.
        movie (Path): The movie file.
        config (Conf): The settings in effect for this file.
        payload (dict): The job's payload.
        target_vmaf (float): The job's effective VMAF target.

    Returns:
        str | None: The reason it was left alone, or None when it has to be
            decided now.
    """
    from shrinkray.engine.identity import RunIdentity
    from shrinkray.engine.plan import _plan_crop, encode_fingerprint

    try:
        skip = db.recorded_skip(connection, movie)
        if skip is None:
            return None
        decision = _decide(movie, config, _db_file_of(connection))
    except (RuntimeError, OSError):
        # not decided: the stages that follow meet the same error and report it
        return None
    reason = str(skip["outcome_reason"])
    if not decision.eligible:
        return reason if decision.skipped_reason == reason else None
    stored = _stored_plan(connection, movie, decision, config, payload, target_vmaf)
    if stored is None:
        return None
    if reason == db.OUTPUT_NOT_SMALLER:
        # a finished encode showed it: does the plan ask for the same one?
        next_encode = encode_fingerprint(
            RunIdentity(size=stored["input_size"], mtime=stored["input_mtime"]),
            crf=stored["chosen_crf"],
            encoder=decision.encoder,
            encoder_preset=payload.get("encoder_preset", config.handbrake_encoder_preset),
            crop=_plan_crop(stored),
            audio_languages=config.handbrake_audio_languages,
            subtitle_languages=config.handbrake_subtitle_languages,
        )
        return reason if skip["encode_fingerprint"] == next_encode else None
    return reason if stored["skipped_reason"] == reason else None


def _encode_measured(
    job: Job,
    connection: sqlite3.Connection,
    cancel: threading.Event,
    progress: ProgressCallback | None,
    config: "Conf",
    payload: dict,
    payload_target: float | None,
    output_dir: Path,
    in_place: bool,
    layout: "MirroredLayout | None" = None,
    queue: "JobQueue | None" = None,
    at_work: _AtWork | None = None,
) -> dict:
    """Runs one encode job's body (the measured quality path) against write_dir.

    Resolves the payload's movies itself (issue #374): one scan per encode
    job, excluding the directory the job writes into.

    Args:
        job (Job): The folder job that runs the per-file stages.
        connection: The worker's database connection.
        cancel: Cooperative cancellation signal.
        progress: Callback progress(dict) for live updates.
        config: The config to encode with (refreshed per file inside).
        payload (dict): The job's payload.
        payload_target (float | None): A validated pre-#159 stored target, or
            None to use the refreshed config value.
        output_dir (Path): Where encoded files are written (a per-run staging
            directory when the job encodes in place).
        in_place (bool): True when the payload named no output directory: a
            verified output is swapped into the source's path (issue #192).
        layout (MirroredLayout | None): Where each file lands in the output
            folder (issue #775); None in place, where the per-run staging
            directory takes the bare name and the swap moves it into the
            library.
        queue (JobQueue | None): The queue that records the stage rows.
        at_work (_AtWork | None): Kept at the file the run is working on.

    Returns:
        dict: The per-movie outcome summary.
    """
    from shrinkray.config import refresh_config
    from shrinkray.engine.lock import (
        EncodeBusyError,
        EncodeSlotUnavailableError,
        guard_encodes,
        restore_interrupted_source,
    )
    from shrinkray.engine.pipeline import encode_with_quality
    from shrinkray.engine.plan import (
        search_quality,
        skipped_result,
    )
    from shrinkray.engine.watch import check_stability
    from shrinkray.service import (
        PartialStuck,
        TargetOccupied,
        TargetUnreadable,
        claim_target,
        clear_interrupted,
        finished_movies,
        occupied_reason,
        output_slots,
        partial_output_path,
        publish_output,
        record_plan,
        record_quality_results,
        settle_partial,
        swap_encode_into_place,
    )
    from shrinkray.tools.ffprobe import probe_duration_seconds

    # The job's ONE payload scan (issue #374): execute_encode passes no
    # movies, so the walk the caller used to throw away is gone and the one
    # that remains is the call that consumes it. The exclusion is the
    # directory the job writes into (output_dir): the user's output
    # directory in two-directory mode - its outputs must never re-enter a
    # payload scanning the same root - and the per-run staging directory in
    # place. resolve_movies (not a bare scan_movies): a payload path may be
    # a single movie FILE (per-movie action from the UI) — scanning it as a
    # directory finds nothing and the job reported done with 0 outcomes
    outcomes: list[dict] = []
    at_work = at_work or _AtWork()
    # a named file whose swap a crash interrupted is put back first, through
    # the folder's slot (issue #774 round 6): resolve_movies drops a path that
    # does not exist, so a resumed or watcher-submitted job for that file would
    # end with no outcome while the boot walk restores it moments later
    for path in payload_paths(payload):
        refused = restore_interrupted_source(path, "encode-job")
        if refused is not None:
            refused = f"interrupted swap not recovered: {refused}"
            db.record_failure(connection, path, refused, path_empty=True, kind="swap_interrupted")
            outcomes.append(
                {**_file_of(path), "state": "skipped", "error": refused, "failure": "decision"}
            )
    movies = resolve_movies(
        payload, config, connection=connection, exclude=output_dir, db_file=_db_file_of(connection)
    )

    total = len(movies)
    encoded_paths: set[str] = (
        set()
        if payload.get("overwrite")
        else finished_movies(connection, movies, output_dir, layout)
    )
    for index, movie in enumerate(movies):
        at_work.move_to(None)
        if cancel.is_set():
            outcomes.append({**_file_of(movie), "state": "cancelled", "undecided": True})
            continue
        # before any way out of this file: a skipped file moves the run too.
        # A watcher job counts its run over the queue, so it is read per event
        done, of = index, total
        if queue is not None:
            queue.at_file(job, index, total)
            done, of = _run_counts(queue, index, total)
        if not db.is_storable_path(movie):
            message = db.unstorable_message(movie)
            log_error(f"Skipping {message}.")
            outcomes.append({**_file_of(movie), "state": "failed", "error": message})
            continue
        _hold_while_paused(connection, cancel, progress, movie, done, of)
        if cancel.is_set():
            outcomes.append({**_file_of(movie), "state": "cancelled", "undecided": True})
            continue
        # a config saved while the job runs applies from the next file on
        # (issue #247); the running encode keeps the settings it started with
        config = refresh_config()
        apply_reloaded_config(config)
        target_vmaf = payload_target if payload_target is not None else config.target_vmaf
        # the target of a link, whose place an encode takes: the file's failure
        # is kept under it (not Path.resolve: db.record_failure)
        source = Path(os.path.realpath(movie))
        at_work.move_to(source)
        if layout is not None:
            clear_interrupted(connection, output_dir, layout, movie)
        if str(movie) in encoded_paths:
            db.clear_failure(connection, movie)
            outcomes.append({**_file_of(movie), "state": "already_encoded"})
            continue
        # the completeness witness (issues #437, #479, #586): the boot
        # backlog's encode job runs on whatever the boot scan catalogued,
        # and the watcher checks ITS submissions before submitting (#479)
        # but this job also serves the backlog and the UI. Skip-and-leave,
        # like the watcher: the file stays eligible and a later pass
        # re-decides it once settled.
        try:
            stability = check_stability(movie)
        except OSError as e:
            db.record_failure(connection, movie, str(e))
            outcomes.append(
                {**_file_of(movie), "state": "skipped", "error": str(e), "failure": "decision"}
            )
            continue
        if not stability.settled:
            # the reason comes from the witness itself (#587's review):
            # one wording with the plan job, so the same situation reads
            # the same in both. The encode job's own vocabulary keeps
            # "skipped" and carries the text in "error" like every other
            # `skipped` outcome of this loop, so the movie detail page's
            # hover (title={outcome?.error}) shows it
            log(f"Skipping '{movie.name}': {stability.not_settled_reason}")
            outcomes.append(
                {
                    **_file_of(movie),
                    "state": "skipped",
                    "error": stability.not_settled_reason,
                    "undecided": True,
                }
            )
            continue
        target = output_dir / movie.name
        partial_output: Path | None = None
        if layout is not None:
            # each file writes its OWN path below the output folder (issue
            # #775): the engine overwrites that path and its not-smaller gate
            # unlinks it, so a shared flat name cost another file its encode.
            # Formed before the stages, so a refused path costs no CRF search.
            try:
                target = layout.target(movie)
            except ValueError as e:
                if isinstance(e, TargetUnreadable):
                    db.record_failure(connection, movie, str(e), encode_failed=True)
                outcomes.append(
                    {
                        **_file_of(movie),
                        "state": "skipped",
                        "error": str(e),
                        **(
                            {"failure": "encode"}
                            if isinstance(e, TargetUnreadable)
                            else {"undecided": True}
                        ),
                    }
                )
                continue
            partial_output = partial_output_path(target)
            if not payload.get("overwrite"):
                # refused early, before any CRF search, and checked again
                # under the encode slot (claim_target)
                reason = occupied_reason(connection, movie, target)
                if reason is not None:
                    outcomes.append(
                        {**_file_of(movie), "state": "skipped", "error": reason, "undecided": True}
                    )
                    continue
        # the per-file stages exist for the RESIDENT pipeline (issue #602): the
        # film page's history shows a decision row, a CRF-search row and an encode
        # row per file. A direct executor call (the one-shot CLI, tests) has no queue
        # and keeps the single-call shape below.
        encode_row: Job | None = None
        # every stage row shows the same live progress as the folder job
        # (issue #639): a row that receives no events reads "starting..." for
        # the whole stage. The holder names the row that is running now; the
        # default argument binds it per iteration (ruff's B rules reject a direct
        # loop-variable capture in a closure).
        active_row: list[Job | None] = [None]

        def report_stage_progress(
            data: dict,
            row_ref: list[Job | None] = active_row,
            done: int = index,
            total_files: int = total,
        ) -> None:
            event = with_run(data, *_run_counts(queue, done, total_files))
            row = row_ref[0]
            if row is not None and row.id is not None:
                event["stage_job_id"] = row.id
            if progress is not None:
                progress(event)
            if queue is not None and row is not None:
                queue.report_progress(row, event)

        sample_every, sample_count, sample_seconds = config.probe_settings()
        if queue is not None:
            decided = (
                None
                if payload.get("overwrite")
                else _decided_skip(connection, movie, config, payload, target_vmaf)
            )
            if decided is not None:
                outcomes.append(
                    {
                        **_file_of(movie),
                        "state": "skipped",
                        "error": f"{ALREADY_DECIDED}{decided}",
                        "undecided": True,
                    }
                )
                continue
            decision_row = at_work.stage = queue.stage(
                JobKind.DECISION, {"paths": [str(movie)], "pipeline": "encode"}
            )
            active_row[0] = decision_row
            report_stage_progress(
                progress_event(
                    "decision",
                    file=file_state(movie.name, str(movie), "decision"),
                    detail=f"deciding {movie.name}",
                )
            )
            try:
                decision = _decide(movie, config, _db_file_of(connection))
            except (RuntimeError, FileNotFoundError) as e:
                _raise_if_cancelled(cancel)
                queue.fail_stage(decision_row, str(e))
                db.record_failure(connection, movie, str(e))
                outcomes.append(
                    {**_file_of(movie), "state": "skipped", "error": str(e), "failure": "decision"}
                )
                continue
            queue.finish_stage(
                decision_row,
                {
                    "eligible": decision.eligible,
                    "reason": decision.skipped_reason,
                    "duration": decision.duration,
                },
            )
            if not decision.eligible:
                # a gate skip is recorded exactly as before the split: the skip
                # verdict rides the encodes row through the same recorder
                verdict = skipped_result(decision, target_vmaf)
                skipped = record_quality_results(
                    connection,
                    movie,
                    verdict,
                    config,
                    final_output=movie if in_place else None,
                )
                # the plan says about which bytes: the next job for this file
                # finds it decided (issue #780). Best-effort like the search's
                try:
                    record_plan(connection, movie, verdict, config)
                except (RuntimeError, FileNotFoundError) as e:
                    _raise_if_cancelled(cancel)
                    log(f"could not record the plan for '{movie.name}': {e}")
                outcomes.append({**_file_of(movie), "state": "skipped", "error": skipped.error})
                continue
            search_row = at_work.stage = queue.stage(
                JobKind.CRF_SEARCH, {"paths": [str(movie)], "pipeline": "encode"}
            )
            active_row[0] = search_row
            # a valid stored plan means the folder job's search already
            # measured these bytes and these settings (issue #602's
            # no-double-probe rule): the search stage reports the reuse
            # and the encode boundary below reuses the same plan.
            stored = _stored_plan(connection, movie, decision, config, payload, target_vmaf)
            if stored is not None:
                queue.finish_stage(
                    search_row,
                    {
                        "crf": stored["chosen_crf"],
                        "vmaf": stored["achieved_vmaf"],
                        "reason": stored["skipped_reason"],
                        "source": "plan",
                        "measured_at": dict(stored).get("created_at"),
                    },
                )
            else:
                try:
                    prediction = search_quality(
                        decision,
                        target_vmaf=target_vmaf,
                        min_saving_percent=config.min_saving_percent,
                        probe_encoder_preset=payload.get(
                            "probe_encoder_preset", config.handbrake_probe_encoder_preset
                        ),
                        encoder_preset=payload.get(
                            "encoder_preset", config.handbrake_encoder_preset
                        ),
                        cancel=cancel,
                        db_file=_db_file_of(connection),
                        encoder_threads=cap_threads(config.handbrake_max_threads),
                        progress=report_stage_progress,
                        crop_sample_count=config.crop_sample_count,
                        audio_languages=config.handbrake_audio_languages,
                        subtitle_languages=config.handbrake_subtitle_languages,
                    )
                except Cancelled:
                    queue.mark_cancelled(search_row)
                    raise
                except (RuntimeError, FileNotFoundError) as e:
                    _raise_if_cancelled(cancel)
                    queue.fail_stage(search_row, str(e))
                    db.record_failure(connection, movie, str(e))
                    outcomes.append(
                        {
                            **_file_of(movie),
                            "state": "skipped",
                            "error": str(e),
                            "failure": "decision",
                        }
                    )
                    continue
                stage_source, stage_measured_at = progress_provenance(
                    prediction.probes,
                    crf_source=getattr(prediction, "crf_source", None),
                    plan_created_at=getattr(prediction, "plan_created_at", None),
                )
                queue.finish_stage(
                    search_row,
                    {
                        "crf": prediction.chosen_crf,
                        "vmaf": prediction.achieved_vmaf,
                        "reason": prediction.skipped_reason,
                        "source": stage_source,
                        "measured_at": stage_measured_at,
                    },
                )
                # the prediction is recorded so the encode below REUSES it instead of
                # measuring again (issue #602); the encode boundary still
                # re-validates the gates and the fingerprint, so a stale search never
                # encodes. Best-effort like the plan job's write.
                try:
                    record_plan(connection, movie, prediction, config)
                except (RuntimeError, FileNotFoundError) as e:
                    _raise_if_cancelled(cancel)
                    # best-effort exactly as before the split: a failed plan write
                    # must never stop the encode (the boundary re-plans when no
                    # plan is stored), so the search row stays done and the
                    # failure is only reported
                    log(f"could not record the plan for '{movie.name}': {e}")
                if prediction.skipped_reason is not None:
                    # the search's own skip (no size gain, target unreachable,
                    # saving below the threshold) is recorded as before the split
                    skipped = record_quality_results(
                        connection,
                        movie,
                        prediction,
                        config,
                        final_output=movie if in_place else None,
                    )
                    outcomes.append({**_file_of(movie), "state": "skipped", "error": skipped.error})
                    continue
                # a changed search setting voids the stored plan, and the new
                # search can still ask for the very encode that did not shrink
                # the file (issue #780): asked again, now that its plan is stored
                decided = (
                    None
                    if payload.get("overwrite")
                    else _decided_skip(connection, movie, config, payload, target_vmaf)
                )
                if decided is not None:
                    outcomes.append(
                        {
                            **_file_of(movie),
                            "state": "skipped",
                            "error": f"{ALREADY_DECIDED}{decided}",
                            "undecided": True,
                        }
                    )
                    continue
            encode_row = at_work.stage = queue.stage(
                JobKind.ENCODE, {"paths": [str(movie)], "pipeline": "encode"}
            )
            active_row[0] = encode_row
        if layout is not None:
            # the mirrored subfolder is made only for a file that passed the
            # decision and the search; a busy slot or a stop may leave it empty
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                if queue is not None and encode_row is not None:
                    queue.fail_stage(encode_row, str(e))
                # the folder the encode has to write to, or a full disk
                db.record_failure(
                    connection,
                    movie,
                    str(e),
                    encode_failed=True,
                    kind="no_space" if e.errno == errno.ENOSPC else "folder_unusable",
                )
                outcomes.append(
                    {**_file_of(movie), "state": "skipped", "error": str(e), "failure": "encode"}
                )
                continue
        at_work.encoding = True
        try:
            # hold the encode slot on the MOVIE'S OWN DIRECTORY (in place): that
            # is where the staging copy and the swap's two renames happen, so it
            # is the one key the CLI, the watcher and this job can all agree on.
            # A library root is not an identity - a job on /media and a watcher
            # on /media/Movies take two different locks for one file (#379).
            # Two-directory mode, the mirrored resident mode included, keys on
            # the output directory and the folder the file lands in, which a
            # CLI run into a subfolder shares (output_slots): with the variable set,
            # nothing - not even a lock file - is written under the library
            # (issue #775's Expected; round 35 withdrew rounds 31-34's
            # source-folder slot, which wrote one). A manual in-place CLI run
            # on a writable library is not coordinated with these jobs
            # (docs/docker.md). Per movie, never nested.
            lock_targets = [movie.parent] if in_place else output_slots(output_dir, target)
            # the [i/N] prefix covers the record and swap lines too (issue
            # #471 round 1, finding 4): they are per-file lines
            with (
                file_scope(index + 1, total),
                contextlib.ExitStack() as slots,
            ):
                for folder in lock_targets:
                    slots.enter_context(guard_encodes(folder, holder="encode-job"))
                if partial_output is not None:
                    claim_target(
                        connection, movie, target, overwrite=bool(payload.get("overwrite"))
                    )
                    # before the slot is released, however the encode ends
                    slots.callback(
                        settle_partial, movie, partial_output, target, probe_duration_seconds(movie)
                    )
                result = encode_with_quality(
                    movie,
                    partial_output if partial_output is not None else target,
                    target_vmaf=target_vmaf,
                    min_saving_percent=config.min_saving_percent,
                    encoder=config.handbrake_encoder,
                    probe_encoder_preset=payload.get(
                        "probe_encoder_preset", config.handbrake_probe_encoder_preset
                    ),
                    encoder_preset=payload.get("encoder_preset", config.handbrake_encoder_preset),
                    progress=report_stage_progress,
                    cancel=cancel,
                    db_file=_db_file_of(connection),
                    encoder_threads=cap_threads(config.handbrake_max_threads),
                    min_source_height=config.min_source_height,
                    min_source_width=config.min_source_width,
                    min_source_size_gb=config.min_source_size_gb,
                    candidate_codecs=tuple(config.candidate_codecs),
                    crop_sample_count=config.crop_sample_count,
                    sample_every=sample_every,
                    sample_count=sample_count,
                    sample_seconds=sample_seconds,
                    audio_languages=config.handbrake_audio_languages,
                    subtitle_languages=config.handbrake_subtitle_languages,
                )
                # the ledger write and the swap stay INSIDE the slot
                # (issue #230): stage() puts the output at the deterministic
                # '<source>.shrinkray-staging' (a rename on the same
                # filesystem, a copy across) and swap() renames it over the
                # source - unguarded, a concurrent writer keyed on the same
                # root could interleave both writers on one path
                outcome = record_quality_results(
                    connection,
                    movie,
                    result,
                    config,
                    # in place the artifact's real location is the source's own
                    # path once the swap succeeds (issue #232); the row records it
                    # up front and a DECLINED swap clears it, because the encode is
                    # then discarded
                    final_output=movie if in_place else None,
                    unmoved=partial_output is not None,
                )
                declined_error: str | None = None
                move_failed = False
                if partial_output is not None and outcome.encoded:
                    try:
                        reason = publish_output(
                            connection,
                            movie,
                            partial_output,
                            target,
                            overwrite=bool(payload.get("overwrite")),
                            encode_id=outcome.encode_id,
                            error=result.error,
                            input_size=result.input_size,
                            input_mtime=getattr(result, "input_mtime", None),
                            on_placed=at_work.place,
                        )
                    except OSError as e:
                        reason, move_failed = str(e), True
                    if reason is not None:
                        log_error(f"'{movie.name}': {reason}")
                        # without its source the encode is kept (settle_partial)
                        discarded = " (the encode is discarded)" if os.path.exists(movie) else ""
                        declined_error = f"{reason}{discarded}"
                if in_place and outcome.encoded:
                    report_stage_progress(
                        progress_event(
                            "swap",
                            file=file_state(movie.name, str(movie), "swap"),
                            detail="swapping the verified output into place",
                        )
                    )
                    swap = swap_encode_into_place(
                        connection,
                        movie,
                        target,
                        outcome.encode_id,
                        # a verification finding (issue #240: a lost track, an
                        # unverifiable probe) declines the swap
                        error=result.error,
                        # a source that changed during the encode declines it
                        # too (issue #585): the run identity is the swap's
                        # last comparison before the library
                        input_size=result.input_size,
                        input_mtime=getattr(result, "input_mtime", None),
                        on_placed=at_work.place,
                        in_place=True,
                    )
                    declined = not swap.replaced
                    if declined:
                        declined_error = (
                            f"the swap was declined: {swap.reason} (the encode is discarded)"
                        )
                    report_stage_progress(
                        progress_event(
                            "swap",
                            file=file_state(movie.name, str(movie), "swap"),
                            detail=(
                                "swapped; the original is retained"
                                if swap.replaced
                                else f"swap declined: {swap.reason}"
                            ),
                        )
                    )
                else:
                    declined = declined_error is not None
                if outcome.encoded and not declined:
                    db.clear_failure(connection, source)
                    db.clear_failure(connection, movie)
        except TargetOccupied as e:
            stuck = isinstance(e, PartialStuck)
            if queue is not None and encode_row is not None:
                if stuck:
                    queue.fail_stage(encode_row, str(e))
                else:
                    queue.finish_stage(encode_row, {"skipped": True, "error": str(e)})
            if stuck:
                db.record_failure(connection, source, str(e), encode_failed=True)
            outcomes.append(
                {
                    **_file_of(movie),
                    "state": "skipped",
                    "error": str(e),
                    **({"failure": "encode"} if stuck else {"undecided": True}),
                }
            )
            continue
        except EncodeBusyError as e:
            # a busy slot is routine contention, not a failure (issue #602):
            # the row reads done with the skip, like the folder outcome. A
            # folder without a slot to take (no permission, a full disk) is one
            unavailable = isinstance(e, EncodeSlotUnavailableError)
            if unavailable:
                db.record_failure(
                    connection, source, str(e), encode_failed=True, kind=_failure_kind(e)
                )
            if queue is not None and encode_row is not None:
                if unavailable:
                    queue.fail_stage(encode_row, str(e))
                else:
                    queue.finish_stage(encode_row, {"skipped": True, "error": str(e)})
            outcomes.append(
                {
                    **_file_of(movie),
                    "state": "skipped",
                    "error": str(e),
                    **({"failure": "encode"} if unavailable else {"undecided": True}),
                }
            )
            continue
        except Cancelled:
            # a stop must not leave the stage row running (issue #602): the
            # worker marks the folder job cancelled, this row too
            if queue is not None and encode_row is not None:
                queue.mark_cancelled(encode_row)
            raise
        except Exception as e:
            # an unexpected failure must not leave the stage row RUNNING: the
            # folder job fails too, and the row carries the same reason
            if queue is not None and encode_row is not None:
                queue.fail_stage(encode_row, str(e))
            raise
        entry = {
            **_file_of(movie),
            "state": (
                "skipped"
                if declined
                else "encoded"
                if outcome.encoded
                else "skipped"
                if outcome.skipped
                else "failed"
            ),
            "input_size": result.input_size,
            "output_size": None if declined else result.output_size,
            "crf": result.chosen_crf,
            "vmaf": result.achieved_vmaf,
            "error": (declined_error if declined else result.error),
        }
        outcomes.append(entry)
        # lost work; a file that is kept at the output name is none
        lost = declined and (in_place or move_failed or not os.path.lexists(target))
        reason = None
        if entry["state"] == "failed" or lost:
            reason = declined_error or result.error or "the encode failed"
        # the row says it now: the run can go on for days (issue #800)
        if queue is not None and encode_row is not None:
            if reason is None:
                queue.finish_stage(
                    encode_row,
                    {"encoded": outcome.encoded, "declined": declined, "error": outcome.error},
                )
            else:
                queue.fail_stage(encode_row, reason)
        if reason is not None:
            entry["failure"] = "not_used" if declined else "encode"
        elif declined:
            entry["undecided"] = True
        if reason is not None:
            kind: db.FailureKind = "failed"
            if declined:
                kind = "not_used"
            elif getattr(result, "disk_free_bytes", None) is not None:
                kind = "no_space"
            db.record_failure(
                connection,
                source,
                reason,
                encode_failed=True,
                # a swap that failed halfway, too
                path_empty=not os.path.exists(source) and swap_leftover(source),
                kind=kind,
                free_bytes=getattr(result, "disk_free_bytes", None),
                needed_bytes=getattr(result, "disk_needed_bytes", None),
            )
        at_work.move_to(None)
        if progress:
            done, of = _run_counts(queue, index, total)
            progress(
                progress_event(
                    "encode",
                    file=file_state(movie.name, str(movie), "encode"),
                    run={"done": done + 1, "total": of},
                    detail=f"{movie.name}: {entry['state']}",
                )
            )
    # what the caller still does (the staging folder goes) is no file's failure
    at_work.move_to(None)
    return {"outcomes": outcomes, "cancelled": cancel.is_set()}


# a failed iteration is survived (logged, backed off, retried); only this
# many CONSECUTIVE failures end the worker, with the reason recorded for
# /api/status (issue #649: an unattended server must never stop working
# silently - and must not keep serving as if healthy either)
WORKER_MAX_CONSECUTIVE_FAILURES = 5


class JobWorker:
    """The background worker executing jobs from the queue, one at a time.

    Runs as a daemon thread: the process can always exit without waiting
    for long encodes (the running job's state stays 'running' in the db and
    is reported as interrupted on the next start).
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        queue: JobQueue,
        state_dir: Path | None = None,
    ) -> None:
        """Initializes the worker.

        Args:
            connection (sqlite3.Connection): The database connection the
                worker owns while executing jobs.
            queue (JobQueue): The queue to consume.
            state_dir (Path | None): The data folder holding the terminal
                UI's cancel requests; None disables the cancel surface.
        """
        self.connection = connection
        self.queue = queue
        self._state_dir = state_dir
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # the cancel-request poller's own thread (issue #621): the worker's
        # idle loop does not turn during a running encode, so a cancel for a
        # multi-hour job would never be seen without a second reader.
        self._cancel_thread: threading.Thread | None = None
        self._cancel_poll_done = threading.Event()
        # the running job's cancel event: a shutdown must terminate the
        # encode child, not leave it running unattended (issue #431
        # review, round 2 finding 1 - the measurement path has opted out of
        # the stall watchdog, so the cancel event is its only kill path)
        self._running_cancel: threading.Event | None = None
        # why the worker gave up (issue #649): None while it runs; the
        # reason after it ended itself on repeated failed iterations -
        # /api/status carries it so a dead worker is never a silent one
        self.fatal_error: str | None = None
        # how the last run ended, while that is not written yet (`_end`)
        self._owed: Callable[[], None] | None = None

    def start(self) -> None:
        """Starts the worker thread."""
        # a restarted worker must not render running with a previous
        # give-up's error strip (issue #660 round 9, finding 3), and a
        # restart after a graceful stop() must actually run: _stop is the
        # loop's exit flag, so a restart gets a fresh one (issue #660 round
        # 13, finding 1). Fresh, not cleared: a previous cancel poller still
        # inside a slow poll when the give-up set the old flag would see a
        # cleared flag and run on beside the new one (issue #773 round 5,
        # finding 4) - it holds the old, set flag and exits instead
        self.fatal_error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="job-worker", daemon=True)
        self._thread.start()
        self._start_cancel_poller()

    def stop(self, join_timeout: float = 30.0) -> None:
        """Signals the worker to stop and joins it.

        The running job's cancel event is set too (issue #431): a shutdown
        must terminate the running encode child, not wait out a
        multi-hour measurement the watchdog no longer bounds. The default
        join covers the child's kill window (terminate_tree's 5 s SIGTERM +
        5 s SIGKILL and the pipe drainers' joins) plus the job's unwinding,
        so the caller closing the database afterwards does not race the
        CANCELLED write (review round 3, finding 2).

        Args:
            join_timeout (float): Seconds to wait for the thread to finish.
        """
        self.request_stop()
        if self._thread is not None:
            self._thread.join(timeout=join_timeout)
        if (
            self._thread is not None
            and self._thread.is_alive()
            and self._running_cancel is not None
        ):
            # the worker took a job but had not published its event yet
            # (review round 4, finding 3): set whatever it published since,
            # then wait out the unwind - the caller closes the database
            # right after this returns, and the CANCELLED write must not
            # race it (review round 5, finding 3)
            self._running_cancel.set()
            self._thread.join(timeout=join_timeout)
        # the poller must be joined BEFORE the caller closes the database: a
        # late cancel write after the close would race it (issue #621)
        if self._cancel_thread is not None:
            self._cancel_thread.join(timeout=join_timeout)

    def request_stop(self) -> None:
        """Signals the worker to stop without joining it.

        The non-blocking half of stop() (issue #431, review round 6,
        finding 2): the server's exit hook runs in signal context, where a
        join may not run at all, so arming and joining must be separate
        moves. Sets the same flags stop() sets - the stop event, the running
        job's cancel event (the only kill path the watchdog-opted-out
        measurement child has) and the queue's wake - and returns; the
        worker ends itself and its child on those flags.
        """
        self._stop.set()
        if self._running_cancel is not None:
            self._running_cancel.set()
        self.queue._wake.set()

    def _start_cancel_poller(self) -> None:
        """Starts the cancel-request poller (no-op without a data folder)."""
        if self._state_dir is None:
            return
        self._cancel_poll_done.clear()
        self._cancel_thread = threading.Thread(
            target=self._cancel_poll_loop, args=(self._stop,), name="cancel-poller", daemon=True
        )
        self._cancel_thread.start()

    def _cancel_poll_loop(self, stop: threading.Event) -> None:
        """Consumes the terminal UI's cancel requests until the worker stops.

        A dead poller silently ends the cancel surface, so an exception is
        logged and the loop continues: one unreadable request must not take the
        rest down with it.

        Args:
            stop (threading.Event): The stop flag of the start that launched
                this poller; a later start replaces the worker's flag, so this
                poller never outlives its own worker.
        """
        try:
            while not stop.is_set():
                self._poll_cancel_requests()
                self._cancel_poll_done.set()
                stop.wait(CANCEL_POLL_SECONDS)
        finally:
            self._cancel_poll_done.set()

    def _poll_cancel_requests(self) -> None:
        """Applies every pending cancel request once (poller thread)."""
        if self._state_dir is None:
            return
        try:
            pending = read_pending_cancel_requests(self._state_dir)
        except Exception as e:
            log_error(f"Cancel poller could not read the requests: {e}")
            return
        for job_id in pending:
            try:
                self._apply_cancel_request(job_id)
            except Exception as e:
                log_error(f"Cancel poller failed for job #{job_id}: {e}")

    def _apply_cancel_request(self, job_id: int) -> None:
        """Applies one cancel request, leaving the file until the job ends.

        A request for an already terminal job is consumed. A request accepted on
        a queued job is left for the next poll, which sees the terminal row; one
        accepted on a running job is left until its unwind writes the terminal
        state. A take-window or unknown request is left for a later poll.

        Args:
            job_id (int): The requested job id.
        """
        if self._state_dir is None:
            return
        job = self.queue.get(job_id)
        if job is None:
            log(f"Cancel request for job #{job_id} ignored: no such job; left for a later poll")
            return
        if job.state in TERMINAL_STATES:
            remove_cancel_request(self._state_dir, job_id)
            log(f"Cancel request for job #{job_id} consumed: the job is already {job.state.value}")
            return
        if job.state is JobState.INTERRUPTED:
            # the boot resume step applies this request (issue #622);
            # consuming it here would lose the operator's intent before the
            # restart that resumes the row
            log(
                f"Cancel request for job #{job_id} left for the boot resume: the job is interrupted"
            )
            return
        if self.queue.cancel(job_id):
            log(f"Cancel request for job #{job_id} accepted; the request stays until the job ends")
        else:
            log(
                f"Cancel request for job #{job_id} not applied yet "
                "(take window or unknown id); left for a later poll"
            )

    def _run(self) -> None:
        """Consumes jobs until stopped.

        A failed iteration is survived: it is logged and backed off, and
        the next iteration still runs (issue #649's observed
        ``SystemError`` from sqlite3's commit killed the whole worker -
        the web server kept serving a queue nothing drained). Only
        WORKER_MAX_CONSECUTIVE_FAILURES consecutive failures end the
        loop, and the reason is recorded on fatal_error for /api/status:
        the server keeps serving, and the dashboard says the worker is
        dead and why.
        """
        consecutive_failures = 0
        while not self._stop.is_set():
            try:
                self._run_one()
            except Exception as e:
                consecutive_failures += 1
                if consecutive_failures >= WORKER_MAX_CONSECUTIVE_FAILURES:
                    self.fatal_error = (
                        f"the worker gave up after {consecutive_failures} consecutive "
                        f"failed iterations; the last: {e}"
                    )
                    log_error(f"Job worker: {self.fatal_error}")
                    # the give-up ends the loop but not the cancel poller
                    # (its own loop reads _stop): retire it with the worker,
                    # or every later restart orphans one more 1-second
                    # poller thread (issue #773 review, finding 1)
                    self._stop.set()
                    return
                log_error(f"Job worker iteration failed ({consecutive_failures} consecutive): {e}")
                # a real back-off: a stale wake (an enqueue during the failed
                # iteration) would otherwise return immediately and the
                # "back off" would be no delay at all (issue #660 round 1,
                # finding 6)
                self.queue._wake.clear()
                self.queue.wait_for_work(timeout=1.0)
            else:
                consecutive_failures = 0

    def _run_one(self) -> None:
        """Runs one consume iteration (take a job, or wait for work)."""
        if self._owed is not None:
            self._end(self._owed)
        # the cancel event exists before the job is taken (review round 3,
        # finding 3): a stop landing between take_next and _execute's
        # publish would otherwise miss a multi-hour job entirely
        cancel = threading.Event()
        self._running_cancel = cancel
        # the daily encode window (issue #434): plan and encode jobs are
        # held back while outside it - scan jobs (cheap cataloging)
        # proceed, and an in-flight job always runs to completion. The
        # config is re-read each tick, so the queue resumes when the
        # window opens.
        conf = refresh_config()
        if not encode_window_open(conf.encode_window_start, conf.encode_window_end):
            job = self.queue.take_next(only_kinds={JobKind.SCAN})
        else:
            job = self.queue.take_next()
        if job is None:
            self._running_cancel = None
            self.queue.wait_for_work(timeout=1.0)
            return
        self._execute(job, cancel)

    def _end(self, write: Callable[[], None]) -> None:
        """Writes how a run ended; a write the database refuses is repeated before the next job.

        The run's row stays running until then, and every running row is served
        as live work (issue #799). No other error is worth a repetition: it
        would come back and end the worker.

        Args:
            write (Callable[[], None]): The writes. They can run twice.
        """
        self._owed = None
        try:
            write()
        except (sqlite3.Error, SystemError):  # sqlite3's commit raised one (#649)
            self._owed = write
            raise

    def _execute(self, job: Job, cancel: threading.Event | None = None) -> None:
        """Runs one job and records its outcome.

        Args:
            job (Job): The job to execute.
            cancel (threading.Event | None): The runner's cancel event for
                this job (issue #431); None creates one (direct _execute
                callers in tests).
        """
        if job.id is None:  # not persisted => programming error
            self.queue.fail(job, "job has no id")
            return
        job_id = job.id
        if cancel is None:
            cancel = threading.Event()
        self._running_cancel = cancel
        self.queue.register_cancel_event(job.id, cancel)
        # the transcript's phase boundaries (issue #471): a job that runs for
        # hours between two progress lines is invisible in docker logs
        # without these
        started = time.perf_counter()
        log(f"Job #{job.id} ({job.kind.value}) started")
        result: dict | None = None
        failure: str | None = None
        cancelled = False
        interrupted = False

        def shutdown_caused_it() -> bool:
            """Whether a shutdown, not the operator, cancelled the job.

            The operator mark is read BEFORE the stop flag (issue #622): an
            operator cancel whose unwind is still running when a shutdown lands
            is still the operator's cancel, never an interruption.
            """
            operator_cancelled = self.queue.take_operator_cancel(job_id)
            return self._stop.is_set() and not operator_cancelled

        def progress(data: dict) -> None:
            """Persists live progress for the API/UI (worker thread only)."""
            if not cancel.is_set():
                self.queue.report_progress(job, data)

        unknown_kind = job.kind not in (JobKind.SCAN, JobKind.PLAN, JobKind.ENCODE)
        one_file: Path | None = None
        at_work = _AtWork()

        def record_end(error: str, kind: db.FailureKind) -> None:
            """Records the error that ends the run for the file it is about.

            A one-file job's error is that file's, also when it never got to
            the file; once its film is replaced the kind says so, because a
            "failed" one reads as unchanged (issue #923). A folder run's error
            after another file's swap keeps the kind of the file it ends at.
            Before the job's own end: the next start runs a job again that has
            not ended.
            """
            if at_work.placed is not None:
                db.clear_failure(self.connection, at_work.placed)
            file = at_work.file or one_file
            if file is not None:
                db.record_failure(
                    self.connection,
                    file,
                    error,
                    encode_failed=at_work.encoding,
                    path_empty=not os.path.exists(file) and swap_leftover(file),
                    # no file at work: the one-file job's film, already swapped
                    kind="after_replace" if at_work.replaced and at_work.file is None else kind,
                )

        try:
            if job.payload.get("watcher"):
                one_file = Path(job.payload["paths"][0])
            if unknown_kind:
                result = {}
            elif job.kind == JobKind.SCAN:
                result = execute_scan(job, self.connection, cancel, progress=progress)
            elif job.kind == JobKind.PLAN:
                result = execute_plan(
                    job,
                    self.connection,
                    cancel,
                    progress=progress,
                    queue=self.queue,
                    at_work=at_work,
                )
            else:
                result = execute_encode(
                    job,
                    self.connection,
                    cancel,
                    progress=progress,
                    queue=self.queue,
                    at_work=at_work,
                )
        except Cancelled as e:
            # the engine raised between checkpoints (subprocess terminated);
            # partial probe/output artifacts are cleaned by the engine.
            # Without a request it is the disk that is full
            unasked = None if cancel.is_set() else str(e)
            unasked_kind = _failure_kind(e)
            interrupted = shutdown_caused_it()
            cancelled = not interrupted
            mark = self.queue.mark_interrupted if interrupted else self.queue.mark_cancelled

            def end_cancelled() -> None:
                if unasked is not None:
                    record_end(unasked, unasked_kind)
                if at_work.stage is not None and at_work.stage.state is JobState.RUNNING:
                    self.queue.mark_cancelled(at_work.stage)
                mark(job, None)

            self._end(end_cancelled)
        except Exception as e:
            from shrinkray.telemetry import save_failure

            save_failure(
                db_file=_db_file_of(self.connection),
                kind=f"job-{job.kind.value}",
                context={"job_id": job.id, "payload": job.payload},
            )
            failure = reason = f"{type(e).__name__}: {e}"
            kind = at_work.end_kind or _failure_kind(e)

            def end_failed() -> None:
                record_end(reason, kind)
                if at_work.stage is not None and at_work.stage.state is JobState.RUNNING:
                    # a stage closes its row only for the errors it expects, and
                    # a row left running would count as live work
                    self.queue.fail_stage(at_work.stage, reason)
                self.queue.fail(job, reason)

            self._end(end_failed)
        else:
            # the terminal write runs OUTSIDE the engine's exception boundary
            # (issue #681): a failed commit restores the job and re-raises, so
            # it must surface as the iteration's failure, never be re-recorded
            # as a job failure by the except above
            if unknown_kind:
                self._end(partial(self.queue.fail, job, f"unknown job kind: {job.kind}"))
            elif result.get("cancelled"):
                # a graceful cancel carries the engine's partial result —
                # the UI renders outcomes on cancelled encode rows
                interrupted = shutdown_caused_it()
                cancelled = not interrupted
                mark = self.queue.mark_interrupted if interrupted else self.queue.mark_cancelled
                self._end(partial(mark, job, result))
            else:
                self._end(partial(self.queue.finish, job, result))
        finally:
            self._running_cancel = None
            self.queue.end_run(job)
            self.queue.unregister_cancel_event(job.id)
            # one end line per job, whatever the outcome (issue #471): the
            # duration is measured, never subtracted from console stamps; the
            # line carries the outcome counts and, on failure, the error - a
            # failed job's transcript must not read like success
            outcome = self._outcome_counts(result, interrupted=interrupted) if result else ""
            if interrupted:
                # the interrupted state is the discriminator the issue exists
                # for, so the verb itself must say it: a partial result with
                # no cancelled item would otherwise read like a normal finish
                # (issue #622 review)
                verb = "interrupted"
                outcome = f" - {outcome}" if outcome else ""
            elif cancelled:
                verb = "finished"
                outcome = f", {outcome}" if outcome else ", cancelled"
            else:
                verb = "finished"
                outcome = f" - {outcome}" if outcome else ""
            log(
                f"Job #{job.id} ({job.kind.value}) {verb} in "
                f"{time.perf_counter() - started:.0f}s"
                + outcome
                + (f" - FAILED: {failure}" if failure else "")
            )

    @staticmethod
    def _outcome_counts(result: dict, *, interrupted: bool = False) -> str:
        """Counts the result's per-item outcomes for the job end line.

        Args:
            result (dict): The executor's result dict.
            interrupted (bool): True when a shutdown caused the cancel, so the
                cancelled bucket reads interrupted (issue #622).

        Returns:
            str: A short summary like ``6 to encode, 2 skipped, 0 failed``. A
                file that an earlier job had decided counts as skipped, and the
                summary says how many those are (issue #780).
        """
        items = result.get("plans") or result.get("outcomes") or []
        if not items:
            movies = result.get("movies")
            errors = result.get("errors") or []
            if movies is not None:
                return f"{movies} scanned, {len(errors)} errors"
            return ""
        encode_like = sum(1 for x in items if x.get("state") in ("encode", "encoded"))
        decided = sum(
            1
            for x in items
            if x.get("state") == "already_encoded"
            or (x.get("error") or "").startswith(ALREADY_DECIDED)
        )
        skipped = sum(1 for x in items if x.get("state") in ("skip", "skipped", "already_encoded"))
        failed = sum(1 for x in items if x.get("state") in ("error", "failed"))
        cancelled = sum(1 for x in items if x.get("state") == "cancelled")
        if "plans" in result:
            summary = f"{encode_like} to encode, {skipped} skipped, {failed} failed"
        else:
            summary = f"{encode_like} encoded, {skipped} skipped"
            if decided:
                summary += f" ({decided} already decided)"
            summary += f", {failed} failed"
        word = "interrupted" if interrupted else "cancelled"
        return summary + (f", {cancelled} {word}" if cancelled else "")
