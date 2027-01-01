"""The resident application: HTTP API over the engine and job queue.

The app owns long-running work (the job queue and the watch loop); the CLI
stays fully functional without it. Consumers (web UI, curl, scripts) talk
to the local HTTP API — same engine, same database, same guardrails.

Run with `shrinkray serve` (the resident mode; `app` stays as a hidden alias).
"""

import hmac
import json
import os
import os.path
import queue
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import FrameType
from typing import Any, TypeVar

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from shrinkray import __version__, db
from shrinkray.config import (
    Conf,
    ConfigError,
    encode_window_open,
    load_config,
    refresh_config,
    validate_target_vmaf,
)
from shrinkray.engine import watch as watch_mod
from shrinkray.engine.encoders import HDR_ESTIMATE_NOTE
from shrinkray.engine.pause import (
    current_pause,
    pause_reason,
    read_pending_cancel_requests,
    remove_cancel_request,
)
from shrinkray.engine.pipeline import cap_threads
from shrinkray.engine.search import DEFAULT_TARGET_VMAF, best_probe
from shrinkray.logger import log, log_error, log_warning
from shrinkray.replace import (
    STAGING_DIR_PREFIX,
    RecoveryReport,
    place_is_empty,
    restore_aside_path_for,
    retained_recover_command,
)
from shrinkray.server.jobs import (
    Job,
    JobKind,
    JobQueue,
    JobState,
    JobWorker,
    ProgressBus,
    merge_job_result,
    payload_paths,
    servable,
    utc_timestamp,
)
from shrinkray.server.metrics import CONTENT_TYPE, render_metrics
from shrinkray.service import (
    ENDED_BEFORE_OUTPUT,
    RetainedState,
    file_state,
    library_root_of,
    retained_states,
)
from shrinkray.tools.process import apply_config, apply_reloaded_config

app = FastAPI(title="ShrinkRay", version=__version__)

# the shared-secret token's environment variable (issue #36). Never read from
# config.json: that file is tracked, and a token in it would be committed.
AUTH_TOKEN_ENV = "SHRINKRAY_TOKEN"

# where the server keeps a GENERATED token when $SHRINKRAY_TOKEN is empty (issue
# #249). Opt-in: the container image sets it to /data/token so a fresh install
# is never tokenless and never needs the operator to invent a secret; a native
# `serve` without it never generates a secret on its own.
TOKEN_FILE_ENV = "SHRINKRAY_TOKEN_FILE"

# the token read from (or generated into) $SHRINKRAY_TOKEN_FILE at boot
_file_token: str | None = None

# the resident watcher's output directory (issue #193). In place is the
# default and needs a WRITABLE library mount; a read-only /media (test
# containers, special setups) must be able to point the watcher's encodes at
# a writable volume instead of crashing on its staging directory. Env var,
# not config.json: it is deployment shape, like SHRINKRAY_TOKEN.
WATCH_OUTPUT_ENV = "SHRINKRAY_WATCH_OUTPUT"

# how many times one row may be re-queued after an interruption (issue #622):
# a crash loop must not repeat forever
MAX_RESUME_ATTEMPTS = 3

# how many of the open failures the snapshot names, the newest ones (issue #799):
# in a library that cannot be read, every file fails
LISTED_FAILURES = 100

_T = TypeVar("_T")

# issue #646: the per-title reclaimed figure the dashboard's space story reads
# is the true per-title library delta plus the savings output-directory/legacy
# rows recorded outside the library. Both surfaces read it from ONE set-based
# join over encodes+files - no per-title chain walk runs inside the snapshot
# lock. An applied in-place row
# that claims the file's own path AND matches its current size corroborates the
# library's current state (both halves of the #647 predicate; a restored original
# matches none, so it reclaims nothing), so the library delta starts at the
# chain's first applied in-place row's input and ends at the file's current
# size; every applied output-directory/legacy row adds its own
# input-minus-output. A discarded attempt (#625) is not applied and contributes
# nothing; a missing file contributes nothing; every term clamps at 0.
_LIBRARY_FROM = """
            FROM files f
            LEFT JOIN encodes e ON e.id = (
                SELECT id FROM encodes WHERE file_id = f.id ORDER BY id DESC LIMIT 1
            )
            LEFT JOIN plans p ON p.id = (
                SELECT id FROM plans WHERE file_id = f.id ORDER BY id DESC LIMIT 1
            )
            LEFT JOIN (
                SELECT e.file_id,
                       MIN(CASE WHEN e.output_file = f.path THEN e.id END)
                           AS first_in_place_id,
                       MAX(CASE
                               WHEN e.output_file = f.path AND e.output_size = f.size
                               THEN 1 ELSE 0
                           END) AS has_current_in_place,
                       SUM(CASE
                               WHEN e.output_file IS NULL OR e.output_file != f.path
                               THEN MAX(e.input_size - e.output_size, 0)
                               ELSE 0
                           END) AS output_dir_savings
                FROM encodes e JOIN files f ON f.id = e.file_id
                WHERE e.outcome = 'applied'
                GROUP BY e.file_id
            ) reclaimed ON reclaimed.file_id = f.id
            LEFT JOIN encodes first_in_place ON first_in_place.id = reclaimed.first_in_place_id
"""

_RECLAIMED_COLUMN = """
                    CASE
                        WHEN COALESCE(f.missing_scans, 0) > 0 THEN 0
                        ELSE COALESCE(
                            CASE
                                WHEN reclaimed.has_current_in_place = 1
                                THEN MAX(first_in_place.input_size - f.size, 0)
                                ELSE 0
                            END, 0)
                            + COALESCE(reclaimed.output_dir_savings, 0)
                    END AS reclaimed_bytes
"""


# whether plan `p` no longer describes file `f`: the scanned mtime (by more than
# /api/movie's 1.0 s) or size is not the one it was probed on, or a conversion in
# place was recorded since the last scan and the row still has the original's size
# (the read of the new file after a swap is pending or failed, issue #780). A
# restored original is scanned after that record and keeps its plan
_PLAN_STALE = """
    (ABS(p.input_mtime - f.mtime) > 1.0 OR p.input_size != f.size OR EXISTS(
        SELECT 1 FROM encodes w
        WHERE w.id = (SELECT MAX(id) FROM encodes WHERE file_id = f.id)
          AND w.outcome = 'applied' AND w.output_file = f.path
          AND w.output_size != f.size AND w.encoded_at >= f.scanned_at))
"""

# the stored plan's columns of a library row, read through _LIBRARY_FROM's join
_PLAN_COLUMNS = f"""
                    p.chosen_crf AS plan_crf, p.achieved_vmaf AS plan_vmaf,
                    p.skipped_reason AS plan_reason, p.estimated_size AS plan_size,
                    p.tested_size AS plan_tested_size, p.crop AS plan_crop,
                    p.created_at AS plan_created, p.target_vmaf AS plan_target,
                    p.min_saving_percent AS plan_min_saving,
                    p.encoder AS plan_encoder, p.encoder_preset AS plan_preset,
                    p.input_mtime AS plan_mtime, {_PLAN_STALE} AS plan_stale
"""

# what moves a library ETag for the plans, beside the files' own facts: a new
# row (ids are never reused), a plan that became or stopped being stale, a
# deleted plan row (the count) and a skip reason retagged in place (its row in
# the concatenated id:reason list) (S608: the one value interpolated is the
# constant above)
_PLAN_FINGERPRINT_QUERY = f"""
    SELECT COALESCE((SELECT MAX(id) FROM plans), 0),
           COALESCE((SELECT GROUP_CONCAT(p.id) FROM plans p JOIN files f ON f.id = p.file_id
                     WHERE {_PLAN_STALE}), ''),
           COALESCE((SELECT COUNT(*) FROM plans), 0),
           COALESCE((SELECT GROUP_CONCAT(p.id || ':' || p.skipped_reason) FROM plans p
                     WHERE p.skipped_reason IS NOT NULL), '')
"""  # noqa: S608

# the output format is never a source (issue #650)
_AV1_PLAN_REASON = "already AV1 (the output format)"


def _bars(raw: str | None) -> list[int] | None:
    """Parses a stored crop rect (``"top,bottom,left,right"``).

    A damaged value reads as unknown, like the engine's `_plan_crop`: one
    bad row never takes down the library, snapshot or movie route.

    Args:
        raw (str | None): The stored crop or bars column.

    Returns:
        list[int] | None: The four values, or None when nothing recorded or
            the value is not four integers.
    """
    if not raw:
        return None
    parts = str(raw).split(",")
    if len(parts) != 4:
        return None
    try:
        return [int(v) for v in parts]
    except ValueError:
        return None


def _library_plan(row: sqlite3.Row) -> dict | None:
    """Shapes a library row's stored plan, the same for both library routes.

    Reads the database only: no stat, unlike `/api/movie`.

    Args:
        row (sqlite3.Row): A row with `_PLAN_COLUMNS` and the file's codec.

    Returns:
        dict | None: The plan, or None when the title has no plan row.
    """
    # input_mtime is NOT NULL on every plan row, so it is the existence test
    if row["plan_mtime"] is None:
        return None
    if row["codec"] == "av1" and row["plan_reason"] is None:
        # a prediction for an AV1 file predates the codec rule: that file is
        # never re-encoded, so there is no saving to announce (/api/movie)
        return {
            "crf": None,
            "achieved_vmaf": None,
            "skipped_reason": _AV1_PLAN_REASON,
            "estimated_size": None,
            "tested_size": None,
            "tested_black_bars": None,
            "created_at": row["plan_created"],
            "encoder": None,
            "encoder_preset": None,
            "target_vmaf": None,
            "min_saving_percent": None,
            "stale": False,
        }
    return {
        "crf": row["plan_crf"],
        "achieved_vmaf": row["plan_vmaf"],
        "skipped_reason": row["plan_reason"],
        "estimated_size": row["plan_size"],
        "tested_size": row["plan_tested_size"],
        "tested_black_bars": _bars(row["plan_crop"]),
        "created_at": row["plan_created"],
        "encoder": row["plan_encoder"],
        "encoder_preset": row["plan_preset"],
        "target_vmaf": row["plan_target"],
        "min_saving_percent": row["plan_min_saving"],
        "stale": bool(row["plan_stale"]),
    }


def _configured_token() -> str | None:
    """Returns the operator's bearer token, or None when auth is off.

    Auth is opt-in: with no token set the dashboard is unauthenticated, which
    is the loopback development flow. `run_app` refuses a non-loopback bind
    without one, so "off" can never be a remotely reachable state.

    Returns:
        str | None: The token from $SHRINKRAY_TOKEN, else the one `run_app`
            read from $SHRINKRAY_TOKEN_FILE, or None.
    """
    token = os.environ.get(AUTH_TOKEN_ENV, "")
    return token or _file_token


def _tokens_match(presented: str, token: str) -> bool:
    """Whether a presented key matches the configured token, in constant time.

    `hmac.compare_digest` raises `TypeError` for str arguments with non-ASCII
    characters (issue #943): a header value arrives decoded as latin-1 and a
    query value as UTF-8, so a mistyped key such as `schlüssel` must be
    rejected as not matching instead of turning into a 500. A configured token
    is ASCII-only (`run_app` refuses any other), so a non-ASCII key can never
    match; the check also keeps a direct middleware call from raising when a
    non-ASCII token was configured without the boot check.

    Args:
        presented (str): The key the request sent.
        token (str): The configured token.

    Returns:
        bool: True only when both are ASCII and equal.
    """
    if not presented.isascii() or not token.isascii():
        return False
    return hmac.compare_digest(presented, token)


def ensure_token_file(path: Path) -> str:
    """Returns the token stored in `path`, generating it first when missing.

    The generated token is 32 random bytes (`secrets.token_urlsafe`), written
    to a file created exclusively with mode 0600: an existing file is never
    replaced, and a second process that created it first wins. The token is
    never logged; the operator reads it from the file (issue #249).

    Args:
        path (Path): The token file.

    Returns:
        str: The token.

    Raises:
        ValueError: When the file exists but holds no token: an empty file must
            not quietly become "no authentication".
        OSError: When the file cannot be read or created.
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        token = path.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(
                f"the token file '{path}' is empty: delete it to have a new token "
                f"generated, or write your token into it"
            ) from None
        # Windows reports 0o666 for every file: the bits mean nothing there
        if os.name != "nt" and path.stat().st_mode & 0o077:
            log_warning(f"The token file '{path}' is readable by other users; chmod 600 it.")
        return token
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    log(f"Generated a dashboard token in '{path}' (it is never logged; read it from the file).")
    return token


def _is_loopback(host: str) -> bool:
    """Whether a bind address is reachable only from this machine.

    Args:
        host (str): The requested bind address.

    Returns:
        bool: True for a loopback address.
    """
    return host in ("127.0.0.1", "::1", "localhost")


# the SPA shell is the login surface (issue #600): the document and its
# static assets must load without a token so the built-in paste-token
# prompt (issue #36) can appear — the shell carries no operator data, and
# every API route stays gated. GET only: a write is not the shell.
SPA_SHELL_PATHS = ("/", "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png")
SPA_SHELL_PREFIX = "/assets/"


@app.middleware("http")
async def require_token(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Rejects an unauthenticated request when a token is configured.

    A middleware rather than a per-route dependency: the point is that a NEW
    route cannot be added unauthenticated by forgetting a decorator. The SSE
    stream is covered the same way.

    The SPA shell — the document (`GET /`) and its static assets — is the one
    path-shape exemption (issue #600): a browser navigation cannot send an
    Authorization header, so the shell must load without a token for the
    built-in paste-token prompt (issue #36) to appear. The shell carries no
    operator data and renders nothing without a valid token; every API route
    stays gated, and the exemption is GET only.

    The comparison is constant-time (`hmac.compare_digest`) so a wrong token
    leaks nothing through timing, and the response never echoes the token. A
    presented key with a character outside ASCII is rejected without comparing
    (`_tokens_match`, issue #943): `compare_digest` raises `TypeError` for
    non-ASCII strings, while the configured token is ASCII-only (`run_app`
    refuses any other at startup).

    Args:
        request: The incoming request.
        call_next: The next middleware/handler.

    Returns:
        The response, or a 401 when the token is missing or wrong.
    """
    token = _configured_token()
    if token is None:
        return await call_next(request)
    if request.method == "GET" and (
        request.url.path in SPA_SHELL_PATHS or request.url.path.startswith(SPA_SHELL_PREFIX)
    ):
        return await call_next(request)
    presented = request.headers.get("authorization", "")
    prefix = "Bearer "
    if presented.startswith(prefix) and _tokens_match(presented[len(prefix) :], token):
        return await call_next(request)
    # EventSource cannot set a request header, so the SSE stream passes the
    # token as a query parameter instead. It is accepted only here: a token in
    # a URL is logged by proxies, so every other route requires the header.
    query_token = request.query_params.get("token")
    if (
        request.url.path == "/api/events"
        and query_token is not None
        and _tokens_match(query_token, token)
    ):
        return await call_next(request)
    return JSONResponse(
        status_code=401,
        content={"detail": "missing or invalid bearer token"},
        headers={"WWW-Authenticate": "Bearer"},
    )


@app.middleware("http")
async def log_requests(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Logs every request with duration and status (the app's access log).

    Args:
        request: The incoming request.
        call_next: The next middleware/handler.

    Returns:
        The response.
    """
    import time as _time

    start = _time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as e:
        duration = (_time.perf_counter() - start) * 1000
        log_error(
            f"{request.method} {request.url.path} crashed after {duration:.0f}ms: "
            f"{type(e).__name__}: {e}"
        )
        raise
    duration = (_time.perf_counter() - start) * 1000
    # A refused request is logged on every path: on a NAS every device can
    # reach, it is the operator's only trace of something trying the API or
    # /metrics without the token, and uvicorn's access line that used to show
    # it is off because it logged the query string, and with it the token
    # (issue #823). The line carries neither the query string nor the client
    # address: an address can be personal data, and logs get pasted into
    # public bug reports (hard invariant 11). Who it was is for the operator's
    # router or proxy to say.
    if response.status_code in (401, 403):
        log_warning(
            f"{request.method} {request.url.path} -> {response.status_code} refused "
            f"({duration:.0f}ms)"
        )
    # the healthcheck polls /api/status every 30 s (issue #471): two lines
    # per poll carried no operator signal and dominated docker logs
    elif request.url.path.startswith("/api") and request.url.path != "/api/status":
        log(f"{request.method} {request.url.path} -> {response.status_code} ({duration:.0f}ms)")
    return response


# paths the API may operate on. Requests can only address folders inside
# these roots (plus the roots themselves) => the API cannot be tricked into
# scanning, writing or exposing arbitrary filesystem locations. Set via
# allow_roots() at startup, derived from the database location by default.
_allowed_roots: list[Path] = []


def allow_roots(roots: list[Path]) -> None:
    """Sets the folder roots the API may operate on.

    Args:
        roots (list[Path]): The allowed root folders (absolute paths).
    """
    global _allowed_roots
    _allowed_roots = [root.resolve() for root in roots]


def allowed_roots() -> list[Path]:
    """Returns the folder roots the API may operate on (a copy).

    These are the same roots the watcher is started with, so a server-side
    scan can derive a file's category root from the same root the watcher
    scans under (issue #489).
    """
    return list(_allowed_roots)


def validate_path(path_str: str, what: str = "path") -> Path:
    """Validates a user-provided path against the allowed roots.

    A path is allowed when it is inside one of the allowed roots (or equal
    to one). Relative paths and paths that escape a root via '..' are
    rejected.

    Args:
        path_str (str): The user-provided path.
        what (str): Name of the parameter (for the error message).

    Returns:
        Path: The resolved absolute path.

    Raises:
        HTTPException: If the path is not inside an allowed root.
    """
    if not path_str or not path_str.strip():
        raise HTTPException(status_code=400, detail=f"{what} is empty")
    try:
        # realpath normalizes away '..' segments and symlinks
        normalized = os.path.realpath(path_str)
    except (OSError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"invalid {what}: {e}") from e

    for root in _allowed_roots:
        # CodeQL-recognized containment: the realpath must be the root
        # itself or a child of it (root with trailing separator)
        # strip the trailing separator: a drive root ('D:\\') already ends
        # in one, and appending os.sep would require a double separator
        root_str = os.path.realpath(str(root)).rstrip(os.sep)
        if normalized == root_str or normalized.startswith(root_str + os.sep):
            return Path(normalized)
    raise HTTPException(
        status_code=403,
        detail=f"{what} is outside the allowed roots: {_allowed_roots}",
    )


class RevealRequest(BaseModel):
    """Request body for the reveal endpoint.

    Attributes:
        path (str): The file whose containing folder should be revealed.
    """

    path: str


class JobRequest(BaseModel):
    """Request body for creating a job.

    Attributes:
        kind (JobKind): What to do (scan/plan/encode).
        path (str): The movie folder the job operates on.
        paths (list[str] | None): Additional movie folders (multi-directory
            support; merged with path).
        output_dir (str | None): Output directory (encode only).
        quality (bool): Use VMAF-driven quality mode (encode/plan).
        target_vmaf (float): The VMAF quality floor.
        overwrite (bool): Re-encode already encoded movies.
        workers (int | None): Concurrent encodes (the scan's pool; unused by
            the measured encode path).
        encoder_preset (str | None): Quality mode's encoder speed preset
            (None = the configured value).
        rescan (bool): Ignore the scan cache.
        hash (bool): Compute content hashes while scanning.
    """

    kind: JobKind
    path: str = ""
    paths: list[str] | None = None
    output_dir: str | None = None
    # defaulted True (issue #375 review): the measured quality path is the
    # only encode mode; jobs.py rejects an explicit false payload regardless
    quality: bool = True
    target_vmaf: float = Field(DEFAULT_TARGET_VMAF)

    @field_validator("target_vmaf")
    @classmethod
    def _target_follows_the_rules(cls, v: float) -> float:
        """The same bounds and precision rules the config's loader enforces
        (issues #596, #785), so the server cannot accept what the config would
        refuse."""
        return validate_target_vmaf(v)

    overwrite: bool = False
    workers: int | None = Field(None, ge=1, le=64)
    probe_encoder_preset: str | None = None
    encoder_preset: str | None = None
    rescan: bool = False
    hash: bool = False


class AppState:
    """The shared state of the resident app (queue, worker, watcher).

    The sqlite connection is shared across threads (FastAPI request threads,
    the worker, the watcher). Access is serialized by a re-entrant lock:
    every read/write of the database outside the worker's own job execution
    goes through with_lock(). WAL mode keeps writers and readers from
    blocking each other across processes.
    """

    def __init__(self, db_file: Path, output_folder: Path | None = None) -> None:
        """Initializes the app state.

        Jobs left 'running' by a previous app instance are marked interrupted
        and resumed on boot: the worker is single-threaded, so a running state
        in the database without a live worker is stale by definition.

        Args:
            db_file (Path): The sqlite database file.
            output_folder (Path | None): The output folder this start
                validated ($SHRINKRAY_WATCH_OUTPUT), or None to encode in
                place. A restored encode job naming another folder is
                refused, never written into a folder this start did not
                check (issue #775 round 29).
        """
        self.db_file = db_file
        self.connection = db.connect(db_file)
        self.db_lock = self.connection.lock
        try:
            self.bus = ProgressBus()
            self.queue = JobQueue(self.connection, bus=self.bus, connection_lock=self.db_lock)
            self.queue.output_folder = output_folder
            # the db file's folder is the data folder the terminal UI shares
            # its cancel requests in (issue #621); the same folder the pause
            # flag lives in
            self.worker = JobWorker(self.connection, self.queue, state_dir=db_file.resolve().parent)
            with self.db_lock:
                self._recover_stale_jobs()
        except BaseException:
            # a failure after the connect leaves no caller holding the AppState
            # to call shutdown() on: the constructor owns the cleanup (issue
            # #487, the #480 deterministic-close contract) - close and raise
            # the original exception unchanged
            self.connection.close()
            raise
        self.watch_thread: threading.Thread | None = None
        self.watch_stop = threading.Event()
        # set first in shutdown(): the SSE generator observes it and exits, so
        # uvicorn's graceful wait completes promptly (issue #431)
        self.app_shutdown = threading.Event()
        # armed vs torn down: the signal handler may only ARM the shutdown
        # (it must not join inside the handler), and run_app's finally runs
        # the real teardown afterwards (issue #431, review round 6)
        self.app_torn_down = threading.Event()
        # the worker and the watcher start late, from the swap-recovery thread
        # (issue #774 round 11): a start and the teardown must not interleave,
        # or a worker started after shutdown() stopped nothing runs on a closed
        # database. shutdown() passes through this lock after arming
        self._start_lock = threading.Lock()
        # set by run_app while the boot's swap-recovery walk keeps the worker
        # and the watcher from starting; cleared once both have had their
        # first start. /api/status reports it as "starting", so the healthcheck
        # and an operator can tell the wait from a dead thread (issue #773,
        # the maintainer's decision for the boot window of #774)
        self.starting = threading.Event()

    def start_unless_shutting_down(self, start: Callable[[], object]) -> bool:
        """Runs one late start step (the worker, the watcher) unless the
        shutdown has been armed.

        Args:
            start (Callable[[], object]): The start step.

        Returns:
            bool: Whether the step ran.
        """
        with self._start_lock:
            if self.app_shutdown.is_set():
                return False
            start()
            return True

    def with_lock(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """Runs fn(connection) under the database lock.

        Args:
            fn (callable): Function receiving the connection.

        Returns:
            The function's return value.
        """
        with self.db_lock:
            return fn(self.connection)

    def _recover_stale_jobs(self) -> None:
        """Marks jobs left running by a previous app instance as interrupted.

        The row is not failed: it becomes ``interrupted``. The boot resume
        step re-queues a folder row; a per-file stage row stays history. The
        result column is MERGED, never replaced - it carries the resume ledger
        (``resumed_at``/``resume_count``) an earlier boot wrote, and a crash
        loop must not wipe it (issue #622).
        """
        # announce each recovered row (issue #471): the one event that
        # explains why the previous run's work stopped is the one event the
        # transcript omitted
        rows = self.connection.execute(
            "SELECT id, kind, started_at, result FROM jobs WHERE state = ?", ("running",)
        ).fetchall()
        interrupted_at = utc_timestamp()
        for row in rows:
            log(
                f"Recovering job #{row['id']} ({row['kind']}) started "
                f"{row['started_at']}: interrupted by app restart"
            )
            result = json.loads(row["result"]) if row["result"] else None
            merged = merge_job_result(
                result,
                {
                    "interrupted_at": interrupted_at,
                    "interrupted_reason": "interrupted by app restart",
                },
            )
            self.connection.execute(
                "UPDATE jobs SET state = ?, error = NULL, result = ?, "
                "finished_at = datetime('now') WHERE id = ?",
                (
                    JobState.INTERRUPTED.value,
                    json.dumps(merged),
                    row["id"],
                ),
            )
        self.connection.commit()

    def resume_interrupted_jobs(self) -> list[int]:
        """Re-queues the jobs an interruption left behind (issue #622).

        Runs at boot after the stale-row recovery and before the worker starts,
        so the resumed row is the first work the app does. The same row keeps
        its id and only its terminal bookkeeping is cleared: a queued row has no
        error, finish or start time, and the result JSON keeps the resume
        ledger (``resumed_at``/``resume_count``) with one more attempt. The
        original id order restores the scan -> plan -> encode chain ahead of
        anything enqueued later.

        A pending cancel request from the terminal UI's surface is applied
        instead: the operator's intent survives the restart and the row stays
        cancelled. A per-file stage row (payload carries ``pipeline``) is
        history, never resumed. A row at MAX_RESUME_ATTEMPTS stays interrupted
        with a note in its result JSON, so a crash loop cannot repeat forever.

        Returns:
            list[int]: The re-queued job ids, oldest first.
        """
        state_dir = self.db_file.resolve().parent
        try:
            pending_cancels = set(read_pending_cancel_requests(state_dir))
        except OSError as e:
            # the cancel surface must not stop the boot: the request stays on
            # disk for the poller, and the interrupted rows still resume
            log_error(f"could not read pending cancel requests: {e}")
            pending_cancels = set()
        resumed: list[int] = []
        with self.db_lock:
            for job in self.queue.interrupted_jobs():
                job_id = job.id
                if job_id is None:  # a stored row always has an id
                    continue
                if job.payload.get("pipeline"):
                    if job_id in pending_cancels:
                        remove_cancel_request(state_dir, job_id)
                        log(
                            f"Cancel request for interrupted stage job #{job_id} "
                            "consumed: stage rows are never resumed"
                        )
                    continue
                if job_id in pending_cancels:
                    self.queue.mark_cancelled(job, job.result)
                    remove_cancel_request(state_dir, job_id)
                    log(
                        f"Cancel request for interrupted job #{job_id} applied: "
                        "the row is cancelled"
                    )
                    continue
                result = dict(job.result or {})
                count = int(result.get("resume_count", 0))
                if count >= MAX_RESUME_ATTEMPTS:
                    result["resume_cap_reached"] = True
                    self.connection.execute(
                        "UPDATE jobs SET result = ? WHERE id = ?",
                        (json.dumps(result), job_id),
                    )
                    log(
                        f"Interrupted job #{job_id} ({job.kind.value}) left "
                        f"interrupted: the resume cap ({MAX_RESUME_ATTEMPTS}) was reached"
                    )
                    continue
                result["resumed_at"] = utc_timestamp()
                result["resume_count"] = count + 1
                self.connection.execute(
                    "UPDATE jobs SET state = ?, error = NULL, finished_at = NULL, "
                    "started_at = NULL, result = ? WHERE id = ?",
                    (JobState.QUEUED.value, json.dumps(result), job_id),
                )
                log(
                    f"Resuming interrupted job #{job_id} ({job.kind.value}) started "
                    f"{job.started_at}: re-queued (resume {count + 1}/{MAX_RESUME_ATTEMPTS})"
                )
                resumed.append(job_id)
            self.connection.commit()
        if resumed:
            # the queue loaded its pending list in __init__, before these rows
            # were queued again: reload it so take_next sees them in id order
            self.queue._load_pending()
        return resumed

    def shutdown(self) -> None:
        """Stops the worker and closes the database.

        Called once from run_app's finally, after serve() returns; idempotent
        through the armed/torn-down pair of guards, so a caller that arrives
        after a teardown does nothing (issue #431). The signal handler arms
        this via request_shutdown() and does NOT call it - joining in signal
        context would defer the second Ctrl+C (review round 6, finding 2).
        """
        if self.app_shutdown.is_set() and self.app_torn_down.is_set():
            return
        self.app_shutdown.set()
        # a late start already past its shutdown check finishes before the
        # stops below, so they see its thread; any later one sees the flag
        with self._start_lock:
            pass
        if self.app_torn_down.is_set():
            return
        self.app_torn_down.set()
        self.worker.stop()
        self.watch_stop.set()
        if self.watch_thread is not None:
            self.watch_thread.join(timeout=10)
        self.connection.close()

    def request_shutdown(self) -> None:
        """Arms the shutdown without joining (the signal handler's move).

        Runs inside uvicorn's handle_exit, on the main thread, in signal
        context: joining here (the worker's stop alone can block 60 s) would
        defer the second Ctrl+C - uvicorn's force-quit escape - behind the
        whole teardown (review round 6, finding 2). It sets the SSE flag and
        the running job's cancel event, then returns; the teardown itself
        runs from run_app's finally, after serve() returns.
        """
        self.app_shutdown.set()
        self.worker.request_stop()


state: AppState | None = None


def get_state() -> AppState:
    """Returns the app state (initialized at startup).

    Returns:
        AppState: The app state.

    Raises:
        HTTPException: If the state is not initialized.
    """
    if state is None:
        raise HTTPException(status_code=503, detail="app not initialized")
    return state


def db_access() -> Iterator[sqlite3.Connection]:
    """FastAPI dependency providing the app's database connection.

    Locking happens in the handlers (s.with_lock) so that acquire, work and
    release run on the same worker thread — a generator-yielded lock here
    would be released by a different threadpool thread than it was acquired
    on (the 'cannot release un-acquired lock' crash).

    Yields:
        sqlite3.Connection: The app's connection (unlocked).
    """
    s = get_state()
    yield s.connection


@app.get("/")
def index() -> Response:
    """Serves the built web UI.

    Returns:
        FileResponse: The UI's index.html (or a hint when not built).
    """
    # the built UI lives at the repo root (dev: ui/dist; the app resolves it
    # relative to the repository root so a checkout layout works everywhere)
    index_path = _ui_dist() / "index.html"
    if not index_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="UI not built. Run: npm install && npm run build in ui/",
        )
    # no-cache, not no-store: the entry revalidates on every load so a
    # rebuilt UI reaches an open tab with a plain reload. The app is
    # resident — its UI updates underneath the tab (fixes, rebuilds) —
    # and a user should never need a hard-refresh ritual to see the
    # current build. Hashed assets under /assets are immutable (below),
    # so revalidation is one cheap 304, not a refetch.
    return FileResponse(index_path, headers={"Cache-Control": "no-cache"})


def _ui_dist() -> Path:
    """Resolves the built UI directory (repo-root ui/dist).

    Returns:
        Path: The dist directory (may not exist if the UI is not built).
    """
    # dev/checkout layout: repo root is four levels above this module
    # (src/shrinkray/server/app.py)
    repo_root = Path(__file__).resolve().parent.parent.parent.parent
    return repo_root / "ui" / "dist"


@app.get("/assets/{asset_path:path}")
def ui_asset(asset_path: str) -> Response:
    """Serves the built UI's static assets.

    The asset path is contained to the build output: traversal attempts
    ('..', absolute paths, drive letters) resolve outside dist/ and are
    rejected.

    Args:
        asset_path (str): The asset file path within the build output.

    Returns:
        FileResponse: The asset file.
    """
    dist = os.path.realpath(str(_ui_dist() / "assets"))
    # a NUL byte in the path raises from the filesystem calls, not a clean
    # 404 — and since #600 the shell's error paths are public, so it must
    # stay an ordinary 404. It can only arrive percent-encoded (%00) and it
    # names no asset.
    if "\x00" in asset_path:
        raise HTTPException(status_code=404, detail="asset not found")
    # realpath normalizes away '..' segments => the result must stay a child
    # of the assets directory, otherwise the path escapes the build output
    normalized = os.path.realpath(os.path.join(dist, asset_path))
    if not (normalized == dist or normalized.startswith(dist + os.sep)):
        raise HTTPException(status_code=404, detail="asset not found")
    if not os.path.isfile(normalized):
        raise HTTPException(status_code=404, detail="asset not found")
    # Vite fingerprints asset filenames with a content hash, so a new build
    # produces new URLs; content at a given URL never changes. immutable
    # lets the browser skip revalidation entirely — the entry page (no-cache)
    # is the single point of freshness.
    return FileResponse(
        normalized, headers={"Cache-Control": "public, max-age=31536000, immutable"}
    )


@app.get("/favicon.ico")
@app.get("/favicon.svg")
@app.get("/apple-touch-icon.png")
def ui_root_static(request: Request) -> Response:
    """Serves the built UI's root favicon files.

    ui/index.html references these from the dist root; without this route
    the tab icon 404s in every served instance (only the Vite dev server
    resolves public/ itself). The filenames are fixed by the route
    declarations and never user-controlled, so containment is by
    construction; the resolved file must exist inside the build output.
    The media type is declared, not guessed: mimetypes varies by platform
    (a system mime.types or the Windows registry overrides the builtin),
    and a served file's type is a contract, not a coin flip.

    Args:
        request: The incoming request.

    Returns:
        FileResponse: The requested file. Cached no-cache like the entry
        page: a favicon is fetched once per browser session, so
        revalidation is cheap and a rebuilt UI needs no cache purge.

    Raises:
        HTTPException: 404 when the UI is not built or the file is absent.
    """
    media_types = {
        "favicon.ico": "image/x-icon",
        "favicon.svg": "image/svg+xml",
        "apple-touch-icon.png": "image/png",
    }
    name = request.url.path.lstrip("/")
    path = _ui_dist() / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="asset not found")
    return FileResponse(path, media_type=media_types[name], headers={"Cache-Control": "no-cache"})


def get_config() -> dict:
    """Returns the configuration in effect, plus the loader's verdict.

    One reader (issue #541, the maintainer's 2026-11-01 decision): the route
    answers what the engine is actually running with - `refresh_config()`'s Conf
    - and never parses config.json itself. Two readers of one file is how the
    page came to show values the engine never applied: a byte-corrupted file
    answered an opaque 500 (`UnicodeDecodeError` is a ValueError, not an
    OSError), an unreadable directory answered differently per interpreter,
    and a schema-rejected value was served as if it were live.

    A file that does not parse, does not validate or no longer exists changes
    nothing: the previous settings stay in effect and `config_error` carries the
    reason for the page's banner. There is deliberately no fall-back to the code
    defaults (hard invariant 5): the defaults can widen what gets encoded.

    Returns:
        dict: The configuration in effect, plus `config_error` (null when the
        file on disk is the one in effect).
    """
    from shrinkray import config as config_module

    conf = config_module.refresh_config()
    return {**_conf_to_dict(conf), "config_error": servable(config_module.config_error)}


def _conf_to_dict(conf: Conf) -> dict:
    """Converts a Conf object into the config.json dict shape.

    Built FROM THE SCHEMA MODEL (issue #61): every field the model has is
    returned - including settings the hand-written dict had already drifted
    past (handbrake.stall_minutes, the two encoder speed presets) - and the
    canonical key names ('separator', not the deprecated 'seperator').

    Args:
        conf (Conf): The configuration object.

    Returns:
        dict: The config.json-shaped dict.
    """
    from shrinkray.config import (
        AppSection,
        BlackBarsSection,
        CodecSection,
        ConfigModel,
        EligibilitySection,
        FfmpegSection,
        FileSection,
        HandbrakeSection,
        OutputSection,
        QualitySection,
        ResourcesSection,
    )

    model = ConfigModel(
        file=FileSection(
            extensions=conf.extensions,
            output=OutputSection(separator=conf.separator),
        ),
        ffmpeg=FfmpegSection(
            black_bars=BlackBarsSection(
                MIN_WIDTH=conf.black_bar_min_width,
                MIN_HEIGHT=conf.black_bar_min_height,
            ),
            crop_sample_count=conf.crop_sample_count,
        ),
        handbrake=HandbrakeSection(
            preset=conf.handbrake_preset,
            encoder=conf.handbrake_encoder,
            probe_encoder_preset=conf.handbrake_probe_encoder_preset,
            encoder_preset=conf.handbrake_encoder_preset,
            max_threads=conf.handbrake_max_threads,
            stall_minutes=conf.handbrake_stall_minutes,
            audio_languages=conf.handbrake_audio_languages,
            subtitle_languages=conf.handbrake_subtitle_languages,
        ),
        quality=QualitySection(
            target_vmaf=conf.target_vmaf,
            min_saving_percent=conf.min_saving_percent,
            sample_every=conf.sample_every,
            sample_count=conf.sample_count,
            sample_seconds=conf.sample_seconds,
        ),
        resources=ResourcesSection(idle_priority=conf.idle_priority),
        codec=CodecSection(),
        eligibility=EligibilitySection(
            min_source_height=conf.min_source_height,
            min_source_width=conf.min_source_width,
            min_source_size_gb=conf.min_source_size_gb,
            candidate_codecs=conf.candidate_codecs,
        ),
        app=AppSection(
            auto_backlog=conf.auto_backlog,
            encode_window_start=conf.encode_window_start,
            encode_window_end=conf.encode_window_end,
        ),
        language=conf.language,
    )
    return model.model_dump()


@app.get("/metrics")
def metrics(conn: sqlite3.Connection = Depends(db_access)) -> Response:
    """Serves the Prometheus text exposition format (issue #168).

    Pull-based on purpose: the scraper connects to ShrinkRay, so the container
    opens no outbound connection. Covered by the token middleware: it is
    registered after `require_token` and is not part of the SPA-shell
    exemption (issue #600).

    Args:
        conn: The database connection (db_access dependency).

    Returns:
        Response: The metrics in Prometheus text exposition format.
    """
    s = get_state()
    # $SHRINKRAY_WATCH_OUTPUT sends every conversion to the output folder, so
    # that is the disk whose free space matters; in place it is the first
    # watched folder (issue #940)
    root = s.queue.output_folder
    if root is None and _allowed_roots:
        root = _allowed_roots[0]
    # the gauges answer the same questions /api/status does (issue #773): is
    # the worker serving, is the watcher watching, is the pause on, is the
    # boot window still open. The window is read FIRST: it closes only after
    # both first starts, so a false read here guarantees the thread reads
    # below see the started threads (round 5, finding 2)
    starting = s.starting.is_set()
    alive, fatal = _worker_state(s)
    liveness = {
        "starting": 1 if starting else 0,
        "worker": 1 if alive and not fatal else 0,
        "watcher": 1 if _watcher_running(s) else 0,
        "paused": 1 if pause_reason(s.db_file.resolve().parent) else 0,
    }
    # one stat per retained original: on a slow share that must not hold the
    # lock /api/status needs, or a scrape fails the container's healthcheck
    retained = retained_states(s.with_lock(db.list_retained))
    body = s.with_lock(lambda c: render_metrics(c, root, liveness, retained))
    return Response(content=body, media_type=CONTENT_TYPE)


@app.get("/api/config")
def read_config() -> dict:
    """Returns the configuration in effect (issue #541).

    Returns:
        dict: The settings the engine runs with, plus `config_error`.
    """
    return get_config()


@app.get("/api/retained")
def retained_list(conn: sqlite3.Connection = Depends(db_access)) -> list[dict]:
    """Lists the originals a swap retained (issue #35).

    The list is what tells the operator which files they may delete. ShrinkRay
    never removes them: the deletion is their own action, in their own file
    manager, once they are satisfied with the result. The disk is read on each
    request, so a version deleted since the last scan is not called there.

    Args:
        conn: The database connection (db_access dependency).

    Returns:
        list[dict]: One entry per retained path, newest first. `present` says
        whether the original is there; `new_version` what is at `source_path`
        now ("there", "other", "gone", see `service.file_state`). "there" is a
        file of the size the swap put there, for a film the catalog held then;
        a row without that link never says it. Either is None when the path
        cannot be read. `restored` says the original was put back at its path
        (`service.retained_states` status "restored", issue #776), with
        `aside_path`/`aside_size` naming the smaller version kept aside when
        one was kept (None otherwise). `kept` says whether an active
        kept-original record matches the restored bytes (so only that case may
        promise ShrinkRay leaves the film alone; a hand restore or a record
        whose stat no longer matches the file has no active one).
    """
    s = get_state()
    # a file encoded, restored and encoded again has one row per swap, and the
    # file at the retained path belongs to the newest of them (issue #809)
    rows, kept_rows = s.with_lock(lambda c: (db.list_retained(c), db.list_kept_originals(c)))
    newest: dict[str, RetainedState] = {}
    for found in retained_states(rows, kept_records=kept_rows):
        newest.setdefault(found.row["retained_path"], found)
    return [
        {
            "source_path": state.row["source_path"],
            "retained_path": state.row["retained_path"],
            "size_before": state.row["size_before"],
            "size_after": state.row["size_after"],
            "created_at": state.row["created_at"],
            "present": None if state.status == "unchecked" else state.status == "held",
            "new_version": _new_version(state.row),
            "restored": state.status == "restored",
            "kept": state.kept,
            "aside_path": (
                str(restore_aside_path_for(Path(state.row["source_path"])))
                if state.status == "restored" and state.size
                else None
            ),
            "aside_size": state.size if state.status == "restored" and state.size else None,
        }
        for state in newest.values()
    ]


def _new_version(row: sqlite3.Row) -> str | None:
    """Whether the version made from a ledger row's original is at its path.

    A row without a catalog link says nothing about a version: an `--overwrite`
    into an output folder sets aside a file ShrinkRay cannot account for, and
    the encode that takes its name was made from another file. A link is also
    lost when the catalog drops a film that was missing for long.

    Args:
        row (sqlite3.Row): A retained-ledger row.

    Returns:
        str | None: `service.file_state` of `source_path`, with "other" in
        place of "there" for a row without a catalog link.
    """
    state = file_state(row["source_path"], row["size_after"])
    return "other" if state == "there" and row["file_id"] is None else state


def _output_elsewhere(row: "sqlite3.Row | dict[str, Any]") -> str | None:
    """Where an applied encode put its version, when not in the film's place.

    Args:
        row (sqlite3.Row): An encode row.

    Returns:
        str | None: The output path, or None: the film was replaced, nothing
        was applied, or the row is too old to say.
    """
    source, output = row["source_file"], row["output_file"]
    if row["outcome"] != "applied" or not source or not output or source == output:
        return None
    # up to 0.4.0 an in-place run recorded its temporary folder, which it
    # made in the folder it ran on and deleted afterwards (#232)
    staging = Path(output).parent
    if staging.name.startswith(STAGING_DIR_PREFIX) and Path(source).is_relative_to(staging.parent):
        return None
    return str(output)


def _output_state(row: "sqlite3.Row | dict[str, Any]") -> str | None:
    """Whether the version an encode put into another folder is there.

    Args:
        row (sqlite3.Row): An encode row.

    Returns:
        str | None: `service.file_state` of it, or None when the row put no
        version elsewhere or the path cannot be read.
    """
    output = _output_elsewhere(row)
    return None if output is None else file_state(output, row["output_size"])


def _encode_window_state() -> str | None:
    """The daily encode window's state for the status payload (issue #434).

    Returns:
        str | None: "open" or "closed" when a window is configured, None
            when no window is set (the dashboard renders nothing then).
    """
    config = refresh_config()
    if not config.encode_window_start:
        return None
    return (
        "open"
        if encode_window_open(config.encode_window_start, config.encode_window_end)
        else "closed"
    )


def _reveal_available() -> bool:
    """Whether this host can open a file manager window (issue #239).

    The reveal action spawns the OS opener; a container has no desktop
    and no opener binary, so a client can avoid promising a folder window
    that would end in a 500 (no dashboard page calls the route). Windows
    has os.startfile built in; elsewhere the opener binary decides.

    Returns:
        bool: True when a reveal can plausibly work here.
    """
    if os.name == "nt":
        return True
    import shutil as _shutil

    opener = "open" if sys.platform == "darwin" else "xdg-open"
    return _shutil.which(opener) is not None


def _worker_state(s: "AppState") -> tuple[bool, str | None]:
    """Reads the worker's liveness and give-up reason in one fixed order.

    The order is the #660 contract: alive first, then fatal_error - a give-up
    records fatal_error before the thread exits, so this pair always renders
    consistently, and both routes and /metrics must read it through here
    instead of restating the reads.

    Args:
        s (AppState): The app state.

    Returns:
        tuple[bool, str | None]: (thread alive, give-up reason or None).
    """
    worker = s.worker
    alive = bool(worker and worker._thread and worker._thread.is_alive())
    fatal = worker.fatal_error if worker else None
    return alive, fatal


def _watcher_running(s: "AppState") -> bool:
    """Tells whether the resident watch loop's thread is alive."""
    return bool(s.watch_thread and s.watch_thread.is_alive())


# the files Docker and Podman create inside every container they start
_CONTAINER_MARKERS = (Path("/.dockerenv"), Path("/run/.containerenv"))


def _hold_fields(s: "AppState") -> dict:
    """Why nothing is being converted, and where the server runs.

    One read for both /api/status and /api/snapshot (issue #921).

    Args:
        s (AppState): The app state.

    Returns:
        dict: The pause (`paused` in words, `paused_by`, `paused_since` in UTC),
            `space_wait_free_bytes` and `in_container`; each None when it does
            not apply or is not known.
    """
    pause = current_pause(s.db_file.resolve().parent)
    since = None
    if pause is not None and pause.since is not None:
        # the jobs table's `datetime('now')` shape, like every other time sent
        since = datetime.fromtimestamp(pause.since, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # a pause or a closing window does not wake the watcher, so its last look
    # at the disk can be older than what holds it back now
    held = pause is not None or _encode_window_state() == "closed"
    return {
        # why no new file starts (the operator's pause or a manual encode,
        # issue #250), or None while the app works normally
        "paused": None if pause is None else pause.reason,
        "paused_by": None if pause is None else pause.by,
        "paused_since": since,
        "space_wait_free_bytes": None if held else watch_mod.SPACE_WAIT_FREE_BYTES,
        # only a marker proves it; without one nothing does, so never False
        "in_container": True if any(m.exists() for m in _CONTAINER_MARKERS) else None,
    }


def _copying_field() -> dict:
    """The files the watcher is waiting for because they are still being copied.

    One read for both /api/status and /api/snapshot (issue #945). The watcher
    keeps them in memory until it has handled the settled file (its row is
    written, or it skips or stalls it); a stat-only row from a scan leaves the
    file listed. A file whose name is not valid UTF-8 is escaped like every
    other response string.

    Returns:
        dict: `copying`: a list of `{"path", "first_seen"}` (UTC), empty when
            nothing is being copied.
    """
    return {
        "copying": servable(
            [
                {"path": path, "first_seen": first_seen}
                for path, first_seen in sorted(watch_mod.COPYING.items())
            ]
        )
    }


def _unreadable_folders_field() -> dict:
    """The library folders the watcher could not list in its last walk.

    One read of the watcher's published state for both /api/status and
    /api/snapshot (issues #935, #1040). The watcher updates the list on every
    full pass, and on held-back passes on the idle backoff (every 4 minutes by
    default), so a folder that becomes unreadable after the first scan is
    named too; a continuous watch clears the list when it stops, keeping the
    stamp only when the last walk found every folder readable (so a finished
    scan's folder message it settled stays settled). The paths are escaped
    with `db.escaped_text`, the same way `engine/scan.py` writes a scan job's
    unreadable-folder message, so the dashboard compares the two spellings.

    Returns:
        dict: `unreadable_folders`: the sorted paths in `db.escaped_text`'s
            escaped form, empty when all can be read; `unreadable_folders_at`:
            when the walk that published the list ran (UTC), None until a walk
            has run.
    """
    unreadable = watch_mod.UNREADABLE_FOLDERS
    return {
        "unreadable_folders": [db.escaped_text(folder) for folder in unreadable.folders],
        "unreadable_folders_at": unreadable.at,
    }


def _setup_fields(s: "AppState") -> dict:
    """What this server is and where it writes (issue #924).

    One read for both /api/status and /api/snapshot. Fixed for the life of the
    process: none of it comes from config.json.

    Args:
        s (AppState): The app state.

    Returns:
        dict: The `version`, the `data_folder` (the database's folder) and the
            `output_folder` conversions are written to, None when they replace
            the film in place.
    """
    output = s.queue.output_folder
    return {
        "version": __version__,
        "data_folder": servable(str(s.db_file.resolve().parent)),
        "output_folder": None if output is None else servable(str(output)),
    }


@app.get("/api/status")
def status(conn: sqlite3.Connection = Depends(db_access)) -> dict:
    """Returns the app status: the run's position, worker and watcher state.

    The queued and running jobs are not part of it: `/api/jobs` and the
    snapshot's `jobs` list them (issue #870).

    Args:
        conn: The database connection (db_access dependency).

    Returns:
        dict: The status summary.
    """
    s = get_state()
    from shrinkray import config as config_module
    from shrinkray.tools.process import rss_mib

    # prompt detection (issue #541): a broken config.json edit is judged HERE
    # - one stat when nothing changed - instead of waiting for the watcher's
    # next file boundary (60 s, up to 4 min idle). The dashboard's own poll is
    # /api/snapshot (which makes the same call); this route keeps it for its
    # own consumers (curl, scripts, tests, and the maintainer decision named
    # it). Applying a change stays at file boundaries: a running encode keeps
    # the settings it started with.
    config_module.refresh_config()
    recent_encodes = s.with_lock(_recent_encodes)
    rss = rss_mib()
    # the worker fields come from one fixed-order read pair (issue #660
    # round 13, finding 2 / round 14, finding 2): a give-up landing between
    # the reads would render either running-with-error or
    # stopped-without-reason - both fields come from the same pair
    # the boot window is read before the thread reads: it closes only
    # after both first starts, so starting=false read first means the
    # reads below see the started threads, never a stopped pair with no
    # window (issue #773 round 5, finding 2)
    starting = s.starting.is_set()
    alive, fatal = _worker_state(s)
    return {
        "run": s.queue.run_position(),
        "first_scan_done": watch_mod.FIRST_SCAN_DONE,
        **_unreadable_folders_field(),
        # when the watcher last went through its files without being held back
        # (UTC), null until it has (issue #945)
        "watcher_looked_at": watch_mod.WATCHER_LOOKED_AT,
        "watcher": "running" if _watcher_running(s) else "stopped",
        # a stopped watcher says why (issue #648): the refusal reason, null
        # while it runs
        "watcher_error": watch_mod.WATCHER_ERROR,
        # the worker's liveness and, when it gave up, why (issue #649). Both
        # also read stopped with a null error before they start: at every
        # start they wait for the interrupted-swap recovery walk (issue #774),
        # the window "starting" names (issue #773)
        "worker": "running" if alive and not fatal else "stopped",
        "worker_error": fatal,
        # true while the boot's recovery walk holds the worker and the
        # watcher back; false once both have had their first start
        "starting": starting,
        "database": servable(str(s.db_file)),
        "roots": servable([str(root) for root in _allowed_roots]),
        "rss_mib": round(rss, 1) if rss is not None else None,
        # the last real encodes by RECENCY (issue #631): /api/library is
        # ordered by category/name, so a caller cannot derive the newest five
        # from it; no dashboard page reads this today
        "recent_encodes": recent_encodes,
        # an edited config.json that was NOT applied (issue #247): the app
        # keeps running on the previous settings, and the operator must see why
        "config_error": servable(config_module.config_error),
        **_hold_fields(s),
        **_copying_field(),
        # the daily encode window (issue #434): the dashboard must not be
        # unaware of why nothing starts (open/closed, or None unconfigured)
        "encode_window": _encode_window_state(),
        # the reveal capability (issue #239): a container has no desktop and
        # no opener binary, so a client can avoid promising a folder window
        # that would end in a 500; no dashboard page calls the route
        "reveal_available": _reveal_available(),
        **_setup_fields(s),
    }


@app.get("/api/jobs")
def list_jobs(limit: int = 50, conn: sqlite3.Connection = Depends(db_access)) -> list[dict]:
    """Returns the recent job history, newest first.

    Args:
        limit (int): Maximum number of finished runs, of the watcher's finished
            one-file jobs, and of finished per-file stage rows; every running
            and queued row is returned on top (JobQueue.history_window).
        conn: The database connection (db_access dependency).

    Returns:
        list[dict]: The jobs.
    """
    s = get_state()
    return s.with_lock(lambda c: [j.to_dict() for j in s.queue.all_jobs(limit=limit)])


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int, conn: sqlite3.Connection = Depends(db_access)) -> dict:
    """Returns one job by id.

    Args:
        job_id (int): The job id.
        conn: The database connection (db_access dependency).

    Returns:
        dict: The job.
    """
    s = get_state()
    job = s.with_lock(lambda c: s.queue.get(job_id))
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job.to_dict()


def _open_failures(connection: sqlite3.Connection, empty_now: dict[int, bool | None]) -> dict:
    """Returns the files whose last failure nothing has settled.

    Args:
        connection (sqlite3.Connection): The database connection.
        empty_now (dict[int, bool | None]): For the failures that left their
            path empty, whether it still is (`_empty_places`).

    Returns:
        dict: The ids of all of them, because the dashboard counts those that
        were not dismissed, and the newest `LISTED_FAILURES` of them.
    """
    ids, newest = db.open_failures(connection, LISTED_FAILURES)
    sent = ("id", "path", "error", "failed_at", "kind", "free_bytes", "needed_bytes")
    return {
        "ids": ids,
        "newest": [
            {k: row[k] for k in sent}
            | {"path_empty": bool(row["path_empty"]), "empty_now": empty_now.get(row["id"])}
            for row in newest
        ],
    }


def _empty_places(state: AppState) -> dict[int, bool | None]:
    """Looks whether the paths that a failure left empty still are (issue #923).

    Asked on every poll, because nothing is written when a file is put back.
    The disk is asked outside the database lock.

    Args:
        state (AppState): The app's state.

    Returns:
        dict[int, bool | None]: The failure's id and `place_is_empty` of its path.
    """
    rows = state.with_lock(lambda c: db.emptied_failures(c, LISTED_FAILURES))
    return {row["id"]: place_is_empty(Path(row["path"])) for row in rows}


# response_model=None: the handler returns either a dict payload or a 304
# Response, which is not a valid Pydantic field type. FastAPI would otherwise
# try to infer a model from the annotation and refuse to start.
@app.get("/api/snapshot", response_model=None)
def snapshot(
    jobs_limit: int = 100,
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
) -> dict | Response:
    """Returns the full UI state in one request: status, jobs and library.

    The poll endpoint: instead of three requests (status, jobs, library)
    per tick, the UI fetches everything with one round-trip and one lock
    pass. Library and job history are ETag-cached — the client sends its
    known tags as If-None-Match (comma-separated, standard list syntax)
    and unchanged collections come back as `null` (client keeps its copy)
    while status stays fresh. The jobs fingerprint covers (id, state) of
    the returned window: a job row never mutates except on a state
    transition (result/error are written with the final state), so the
    pair is a sound change signal; and the number and the newest id of the
    open failures, whose rows are only added and deleted. An older run comes
    without its per-file results (`result_omitted`, see `JobQueue.all_jobs`);
    `/api/jobs/{id}` returns them. The queued and running jobs are sent in
    `jobs` only, never in `status`: a long queue is then left out of a poll
    that brings no news (issue #870). The three individual endpoints remain
    available (curl, scripts, tests).

    Args:
        jobs_limit (int): Maximum number of finished runs, of the watcher's
            finished one-file jobs, and of finished per-file stage rows, in the
            history; running and queued rows come on top.
        if_none_match (str | None): The client's known ETags.

    Returns:
        dict: {"status": ..., "jobs": [...] | None, "failures": {...} | None,
        "jobs_etag": str, "library": [...] | None, "library_etag": str}; the
        open failures come with the jobs: {"ids": [int], "newest": [{"id",
        "path", "error", "failed_at", "kind", "free_bytes", "needed_bytes",
        "path_empty", "empty_now"}]}
    """
    import hashlib

    from shrinkray import config as config_module

    # prompt detection (issue #541): THIS is the poll the open dashboard
    # actually makes (the snapshot loop in ui/src/data.svelte.ts), so a broken
    # config.json edit is judged here - one stat when nothing changed - and the
    # status block below carries the fresh config_error. /api/status keeps the
    # same call for its own consumers; applying a change stays at file
    # boundaries.
    config_module.refresh_config()
    from shrinkray.tools.process import rss_mib

    s = get_state()

    def tag(prefix: str, value: object) -> str:
        return '"' + prefix + hashlib.md5(str(value).encode()).hexdigest()[:16] + '"'

    # If-None-Match may carry a list: '"lib-x", "jobs-y"'
    sent = {t.strip() for t in (if_none_match or "").split(",") if t.strip()}

    empty_now = _empty_places(s)

    def read(c: sqlite3.Connection) -> dict:
        """Reads jobs, status and both fingerprints in one pass."""
        # (id, state) is a sound change signal: a running row never
        # mutates (live progress is flow on /api/events, the row keeps
        # result = NULL), and a terminated row is written exactly once
        # by the state transition itself. The jobs are read only when it
        # moved, because that reads the results of every listed run. The open
        # failures are sent with them: a run on the command line can settle one
        failures = tuple(c.execute("SELECT COUNT(*), MAX(id) FROM failures").fetchone())
        etag_jobs = tag(
            "jobs-",
            (s.queue.history_window(limit=jobs_limit), failures, sorted(empty_now.items())),
        )
        jobs = None if etag_jobs in sent else s.queue.all_jobs(limit=jobs_limit)
        fingerprint = c.execute(
            """
            SELECT COUNT(*), COALESCE(MAX(f.rowid), 0),
                   COALESCE((SELECT MAX(id) FROM encodes), 0),
                   COALESCE((SELECT MAX(mtime) FROM files), 0),
                   COALESCE((SELECT COUNT(*) FROM files WHERE missing_scans > 0), 0),
                   -- an encode's outcome is written by an UPDATE (issue #625):
                   -- MAX(id) does not move, so the count of non-applied rows is
                   -- the change signal the library ETag needs
                   COALESCE((SELECT COUNT(*) FROM encodes WHERE outcome != 'applied'), 0),
                   -- a refused move changes only the reason of its row (issue #837)
                   (SELECT COUNT(*) FROM encodes WHERE outcome_reason = ?),
                   -- the identity rule (issue #647): a restore rewrites the file's
                   -- size without touching any encode row, and the restored
                   -- original's mtime is typically not the library maximum
                   COALESCE((SELECT GROUP_CONCAT(e.id) FROM files f JOIN encodes e ON e.file_id = f.id WHERE e.outcome = 'applied' AND e.output_file = f.path AND e.output_size != f.size), ''),
                   -- first_seen can be lowered by an UPDATE (issue #945): the
                   -- sum moves even when mtime and the row count stay
                   COALESCE((SELECT SUM(CAST(strftime('%s', first_seen) AS INTEGER)) FROM files), 0)
            FROM files f
            """,
            (ENDED_BEFORE_OUTPUT,),
        ).fetchone()
        return {
            "jobs": jobs,
            "failures": None if jobs is None else _open_failures(c, empty_now),
            "jobs_etag": etag_jobs,
            # a stored plan is library state too (issue #802)
            "fingerprint": (*fingerprint, *c.execute(_PLAN_FINGERPRINT_QUERY).fetchone()),
            "rss_mib": rss_mib(),
            # recent_encodes is the NEWEST encodes by recency, not the
            # library's category/name order (issue #631); no dashboard page
            # reads it today
            "recent_encodes": _recent_encodes(c),
        }

    data = s.with_lock(read)

    etag_lib = tag("lib-", data["fingerprint"])
    library_unchanged = etag_lib in sent
    library = None
    if not library_unchanged:
        library = s.with_lock(
            lambda c: [
                {
                    "path": r["path"],
                    "name": r["name"],
                    "category": r["category"],
                    "duration": r["duration"],
                    "codec": r["codec"],
                    "resolution": [r["width"], r["height"]],
                    "size": r["size"],
                    "reclaimed_bytes": r["reclaimed_bytes"],
                    "hdr": bool(r["hdr"]),
                    "missing": bool(r["missing_scans"]),
                    "missing_since": r["missing_since"],
                    "first_seen": r["first_seen"],
                    "encode": {
                        "preset": r["preset"],
                        "crf": r["chosen_crf"],
                        "vmaf": r["achieved_vmaf"],
                        "input_size": r["input_size"],
                        "output_size": r["output_size"],
                        "saved_percent": r["saved_percent"],
                        "encoder_preset": r["encoder_preset"],
                        "encode_seconds": r["encode_seconds"],
                        "probe_count": r["probe_count"],
                        "probe_seconds": r["probe_seconds"],
                        "tool_versions": r["tool_versions"],
                        # generation-drift data (schema v7; NULL for legacy rows)
                        "generation": r["generation"],
                        "input_bitrate": r["input_bitrate"],
                        "output_bitrate": r["output_bitrate"],
                        # what the artifact became (issue #625): a discarded
                        # attempt stays visible as an attempt, with its reason,
                        # but no surface may count it as an applied encode
                        "outcome": r["outcome"],
                        "outcome_reason": r["outcome_reason"],
                        "encoded_at": r["encoded_at"],
                        "output_elsewhere": _output_elsewhere(r),
                    }
                    # the identity rule (issue #647): the LATEST row is the
                    # one judged - an applied row claiming this path whose
                    # recorded output no longer matches the scan's size is
                    # history (a restored original), and an older row must
                    # not fall back in as the current state
                    if r["preset"]
                    and (
                        r["outcome"] != "applied"
                        or r["output_file"] is None
                        or r["output_file"] != r["path"]
                        or r["output_size"] == r["size"]
                    )
                    else None,
                    "plan": _library_plan(r),
                }
                for r in c.execute(
                    f"""
                    SELECT f.path, f.name, f.category, f.duration, f.codec, f.width, f.height,
                           f.size, f.hdr, f.missing_scans, f.missing_since, f.first_seen,
                           e.preset, e.chosen_crf, e.achieved_vmaf, e.input_size, e.output_size,
                           e.saved_percent, e.encoder_preset, e.probe_encoder_preset,
                           e.encode_seconds,
                           e.probe_count, e.probe_seconds, e.tool_versions,
                           e.generation, e.input_bitrate, e.output_bitrate,
                           e.outcome, e.outcome_reason, e.encoded_at, e.output_file,
                           e.source_file,
                           {_PLAN_COLUMNS},
                           {_RECLAIMED_COLUMN}
                    {_LIBRARY_FROM}
                    ORDER BY f.category, f.name
                    """
                ).fetchall()
            ]
        )
    # the same fixed-order read pair as /api/status (issue #660 round 14,
    # finding 2)
    # the boot window is read before the thread reads: it closes only
    # after both first starts, so starting=false read first means the
    # reads below see the started threads, never a stopped pair with no
    # window (issue #773 round 5, finding 2)
    starting = s.starting.is_set()
    alive, fatal = _worker_state(s)
    return {
        "status": {
            "run": s.queue.run_position(),
            "first_scan_done": watch_mod.FIRST_SCAN_DONE,
            **_unreadable_folders_field(),
            "watcher_looked_at": watch_mod.WATCHER_LOOKED_AT,
            "watcher": "running" if _watcher_running(s) else "stopped",
            # a stopped watcher says why (issue #648): the refusal reason, null
            # while it runs
            "watcher_error": watch_mod.WATCHER_ERROR,
            # the worker's liveness and, when it gave up, why (issue #649). Both
            # also read stopped with a null error before they start: at every
            # start they wait for the interrupted-swap recovery walk (issue
            # #774), the window "starting" names (issue #773)
            "worker": "running" if alive and not fatal else "stopped",
            "worker_error": fatal,
            "starting": starting,
            "database": servable(str(s.db_file)),
            "roots": servable([str(root) for root in _allowed_roots]),
            "rss_mib": round(data["rss_mib"], 1) if data["rss_mib"] is not None else None,
            # the last real encodes by recency (issue #631): the library list
            # is category/name-ordered, not recent; no dashboard page reads it
            "recent_encodes": data["recent_encodes"],
            # the snapshot is the UI's one state channel (data.svelte.ts polls
            # it): it must carry the same status fields /api/status does, or
            # the surfaces behind them can never render (issue #323) - the
            # config-error block (#247) and the state sentence's pause and
            # space reasons (#250, #921)
            "config_error": servable(config_module.config_error),
            **_hold_fields(s),
            **_copying_field(),
            "encode_window": _encode_window_state(),
            "reveal_available": _reveal_available(),
            **_setup_fields(s),
        },
        "jobs": None if data["jobs"] is None else [j.to_dict() for j in data["jobs"]],
        "failures": data["failures"],
        "jobs_etag": data["jobs_etag"],
        "library": library,
        "library_etag": etag_lib,
    }


@app.get("/api/events")
def events() -> StreamingResponse:
    """Streams live job progress as server-sent events.

    The one flow channel (state stays on the ETag-cached poll): each
    subscriber gets a bounded mailbox drained into SSE frames —
    ``data: {"job_id": N, ...progress}`` per engine tick, a ``hello`` frame
    seeding the latest known progress per job on connect (page load,
    reconnect), and a ping comment every 15 s to keep intermediaries from
    closing an idle connection and to detect dead tabs. The generator
    blocks on its mailbox with a timeout so the ping interleaves; the bus
    is unregistered in the finally block. No auth beyond localhost.

    Returns:
        StreamingResponse: text/event-stream; the generator runs until the
        client disconnects.
    """
    s = get_state()
    sid, box, seed = s.bus.subscribe()

    def stream() -> Iterator[str]:
        """Drains the mailbox into SSE frames until the client leaves or the
        app shuts down (issue #431)."""
        yield from _sse_stream(s.bus, sid, box, seed, shutdown_requested=s.app_shutdown.is_set)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse_stream(
    bus: ProgressBus,
    sid: int,
    box: "queue.Queue[dict]",
    seed: list,
    ping_after: float = 15.0,
    shutdown_requested: "Callable[[], bool]" = lambda: False,
) -> Iterator[str]:
    """Builds the SSE frame generator for one subscriber.

    Extracted from the endpoint so tests can drive the generator directly
    (an infinite stream cannot be read to completion through an HTTP test
    client without blocking forever).

    Args:
        bus (ProgressBus): The bus to unsubscribe from on exit.
        sid (int): The subscriber id.
        box (queue.Queue): The subscriber's mailbox.
        seed (list): The latest event per job at subscribe time.
        ping_after (float): Mailbox wait before emitting a ping comment.
        shutdown_requested (Callable[[], bool]): Checked at the top of every
            loop iteration; True returns the generator (subscriber
            unregistered in the finally) within one ping period IF the
            generator is still being advanced. A live stream is actually
            ended by whichever lands first - uvicorn closing the connection
            during its shutdown, or timeout_graceful_shutdown cancelling the
            task; both paths reach the finally, so the unsubscribe holds
            either way (issue #431, review round 7, finding 4).

    Yields:
        str: SSE frames (retry, hello, data, ping comments).
    """
    try:
        yield "retry: 3000\n\n"
        # always hello: authoritative seed on connect AND reconnect —
        # carries the latest event of every live job (empty after a
        # quiet stretch, which resets the client's map correctly)
        yield "event: hello\n"
        yield "data: " + json.dumps({"jobs": {str(jid): d for jid, d in seed}}) + "\n\n"
        while not shutdown_requested():
            try:
                job_id, data = box.get(timeout=ping_after)
                yield "data: " + json.dumps({"job_id": job_id, **data}) + "\n\n"
            except queue.Empty:
                yield ": ping\n\n"
    finally:
        bus.unsubscribe(sid)


# response_model=None: the handler returns either the library payload or a 304
# Response, which is not a valid Pydantic field type.
@app.get("/api/library", response_model=None)
def library(
    conn: sqlite3.Connection = Depends(db_access),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
) -> dict | Response:
    """Returns the scanned library from the database.

    Supports ETag-based conditional requests: the ETag is a fingerprint
    over the library contents (file count, max rowid, latest encode id,
    max mtime, the missing-file count, the non-applied encode count, the
    count of encodes not yet moved to their output path, and
    the identity rule's mismatching-row id set - issue #647: a restore
    moves no encode row and may not move the max mtime), so an unchanged
    library answers 304 without a payload - the UI's 3-second poll becomes
    nearly free. Each entry also carries `reclaimed_bytes`, the per-title
    library delta plus output-directory savings (issue #646).

    Args:
        conn: The database connection (db_access dependency).
        if_none_match (str | None): The client's If-None-Match header value.

    Returns:
        Response: JSON list, or 304 Not Modified when unchanged.
    """
    import hashlib

    s = get_state()
    fingerprint = s.with_lock(
        lambda c: (
            *c.execute(
                """
            SELECT COUNT(*), COALESCE(MAX(f.rowid), 0),
                   COALESCE((SELECT MAX(id) FROM encodes), 0),
                   COALESCE((SELECT MAX(mtime) FROM files), 0),
                   COALESCE((SELECT COUNT(*) FROM files WHERE missing_scans > 0), 0),
                   COALESCE((SELECT COUNT(*) FROM encodes WHERE outcome != 'applied'), 0),
                   -- a refused move changes only the reason of its row (issue #837)
                   (SELECT COUNT(*) FROM encodes WHERE outcome_reason = ?),
                   -- the identity rule (issue #647): a restore rewrites the file's
                   -- size without touching any encode row, and the restored
                   -- original's mtime is typically not the library maximum
                   COALESCE((SELECT GROUP_CONCAT(e.id) FROM files f JOIN encodes e ON e.file_id = f.id WHERE e.outcome = 'applied' AND e.output_file = f.path AND e.output_size != f.size), ''),
                   -- first_seen can be lowered by an UPDATE (issue #945): the
                   -- sum moves even when mtime and the row count stay
                   COALESCE((SELECT SUM(CAST(strftime('%s', first_seen) AS INTEGER)) FROM files), 0)
            FROM files f
            """,
                (ENDED_BEFORE_OUTPUT,),
            ).fetchone(),
            # a stored plan is library state too (issue #634)
            *c.execute(_PLAN_FINGERPRINT_QUERY).fetchone(),
        )
    )
    etag = '"lib-' + hashlib.md5(str(fingerprint).encode()).hexdigest()[:16] + '"'
    if if_none_match == etag:
        return Response(status_code=304, headers={"ETag": etag})
    rows = s.with_lock(
        lambda c: c.execute(
            f"""
            SELECT f.path, f.name, f.category, f.duration, f.codec, f.width, f.height,
                   f.size, f.hdr, f.missing_scans, f.missing_since, f.mtime, f.first_seen,
                   e.preset, e.chosen_crf, e.achieved_vmaf, e.input_size, e.output_size,
                   e.saved_percent, e.encoder_preset, e.probe_encoder_preset,
                   e.encode_seconds, e.outcome, e.outcome_reason, e.encoded_at, e.output_file,
                   e.probe_count, e.probe_seconds, e.tool_versions, e.source_file,
                   {_PLAN_COLUMNS},
                   {_RECLAIMED_COLUMN}
            {_LIBRARY_FROM}
            ORDER BY f.category, f.name
            """
        ).fetchall()
    )
    body = [
        {
            "path": r["path"],
            "name": r["name"],
            "category": r["category"],
            "duration": r["duration"],
            "codec": r["codec"],
            "resolution": [r["width"], r["height"]],
            "size": r["size"],
            "reclaimed_bytes": r["reclaimed_bytes"],
            "hdr": bool(r["hdr"]),
            "missing": bool(r["missing_scans"]),
            "missing_since": r["missing_since"],
            "first_seen": r["first_seen"],
            "encode": {
                "preset": r["preset"],
                "crf": r["chosen_crf"],
                "vmaf": r["achieved_vmaf"],
                "input_size": r["input_size"],
                "output_size": r["output_size"],
                "saved_percent": r["saved_percent"],
                "encoder_preset": r["encoder_preset"],
                "probe_encoder_preset": r["probe_encoder_preset"],
                "encode_seconds": r["encode_seconds"],
                "probe_count": r["probe_count"],
                "probe_seconds": r["probe_seconds"],
                "tool_versions": r["tool_versions"],
                # the attempt's outcome (issue #625): the same contract the
                # snapshot's library and /api/movie's history carry
                "outcome": r["outcome"],
                "outcome_reason": r["outcome_reason"],
                "encoded_at": r["encoded_at"],
                "output_elsewhere": _output_elsewhere(r),
            }
            # the identity rule (issue #647): the LATEST row is the one
            # judged - an applied row claiming this path whose recorded
            # output no longer matches the scan's size is history (a
            # restored original), and an older row must not fall back in
            if r["preset"]
            and (
                r["outcome"] != "applied"
                or r["output_file"] is None
                or r["output_file"] != r["path"]
                or r["output_size"] == r["size"]
            )
            else None,
            "plan": _library_plan(r),
        }
        for r in rows
    ]
    return JSONResponse(body, headers={"ETag": etag})


@app.get("/api/movie")
def movie_detail(path: str, conn: sqlite3.Connection = Depends(db_access)) -> dict:
    """Returns one movie's full record: file facts plus its COMPLETE encode
    history (the library list only carries the latest encode per title)
    and the stored plan (the prediction display's data, with a file-level
    staleness flag).

    History rows carry the schema-v7 provenance chain (generation,
    input/output bitrate, chain links) so the UI can show generation
    drift per title.

    Args:
        path (str): The movie file's path (allowlist-checked).
        conn: The database connection (db_access dependency).

    Returns:
        dict: {"file": {..., "generation": N}, "history": [one entry per
        encode touching this title — its own rows plus the chain rows whose
        output produced it or whose input it produced — in generation
        order, ties by id; for a file ShrinkRay made, without the skips
        recorded after the conversion], "plan": {crf, achieved_vmaf, skipped_reason,
        estimated_size, tested_size, tested_black_bars, created_at, encoder,
        encoder_preset, target_vmaf, min_saving_percent, stale} | None} — 404
        when the path is unknown to the database. `generation` counts the
        encodes that made the file's content, 0 for a file ShrinkRay did not
        make. For a file it made, `plan` is the search that led to it (issue
        #804). `estimated_size` is the prediction of a plan that encodes and
        null on every skip; a search skip's tested size is `tested_size`, and
        `tested_black_bars` is the bars the test measured and would crop (issue
        #946). `min_saving_percent` is the saving limit the verdict was decided
        under (issue #316), null where the record does not carry one.
    """
    p = validate_path(path, "path")
    s = get_state()
    # one lock pass for both reads — the snapshot's discipline applies to
    # every endpoint: a write between two separate reads would hand back a
    # file row and an encode history that never coexisted
    with s.db_lock:
        row = s.connection.execute(
            """
            SELECT f.id, f.path, f.name, f.category, f.duration, f.codec,
                   f.width, f.height, f.size, f.hdr, f.missing_scans,
                   f.missing_since, f.scanned_at, f.first_seen
            FROM files f WHERE f.path = ?
            """,
            (str(p),),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="movie not found in the library")
        # the encode that made the file now at the path, if one did. The claim
        # must match its size (issue #647, the rule the surfaces use)
        made_by = db.latest_ancestry(s.connection, str(p), row["size"])
        history = [
            {
                "preset": r["preset"],
                "crf": r["chosen_crf"],
                "vmaf": r["achieved_vmaf"],
                "input_size": r["input_size"],
                "output_size": r["output_size"],
                "saved_percent": r["saved_percent"],
                "encoder_preset": r["encoder_preset"],
                "probe_encoder_preset": r["probe_encoder_preset"],
                "encode_seconds": r["encode_seconds"],
                "probe_count": r["probe_count"],
                "probe_seconds": r["probe_seconds"],
                "tool_versions": r["tool_versions"],
                "id": r["id"],
                # which library file the row belongs to (the chain crosses
                # files: a row for the parent encode may appear here)
                "file_path": r["file_path"],
                "file_name": r["file_name"],
                # schema v7: the provenance chain (generation + drift data)
                "input_bitrate": r["input_bitrate"],
                "output_bitrate": r["output_bitrate"],
                "generation": r["generation"],
                "source_file": r["source_file"],
                "output_file": r["output_file"],
                "encoded_at": r["encoded_at"],
                # the attempt's outcome (issue #625): discarded rows keep their
                # measurements and name why nothing was reclaimed
                "outcome": r["outcome"],
                "outcome_reason": r["outcome_reason"],
                # what the encode was made from and with (issue #804)
                "source_codec": r["source_codec"],
                "source_resolution": (
                    [r["source_width"], r["source_height"]] if r["source_width"] else None
                ),
                "target_vmaf": r["target_vmaf"],
                "black_bars": _bars(r["crop"]),
            }
            for r in s.connection.execute(
                """
                SELECT e.*, f.path AS file_path, f.name AS file_name
                FROM encodes e
                JOIN files f ON f.id = e.file_id
                WHERE e.file_id = ? OR e.output_file = ? OR e.source_file = ?
                ORDER BY e.generation, e.id
                """,
                (row["id"], str(p), str(p)),
            ).fetchall()
            # a gate leaving ShrinkRay's own output alone, whichever gate it
            # is, is not an event of the title (issue #804)
            if not (made_by is not None and r["id"] > made_by["id"] and r["outcome"] == "skipped")
        ]
        generation = 0 if made_by is None else int(made_by["generation"])

        # the stored plan ("quicksave"): what a future encode would do —
        # the prediction display's data. Staleness is FILE-level only
        # (mtime+size vs plan time); a settings mismatch simply makes the
        # encode ignore the plan and measure fresh, which shows there.
        plan_row = s.connection.execute(
            """
            SELECT p.chosen_crf, p.achieved_vmaf, p.skipped_reason,
                   p.estimated_size, p.tested_size, p.crop, p.created_at,
                   p.input_mtime, p.input_size, p.encoder, p.encoder_preset,
                   p.target_vmaf, p.min_saving_percent, p.probes
            FROM plans p JOIN files f ON f.id = p.file_id
            WHERE f.path = ?
            """,
            (str(p),),
        ).fetchone()
        plan = None
        if made_by is not None:
            # ShrinkRay's own output: the stored plan is about the source or,
            # once the output was looked at, the codec rule's skip. What the
            # operator asks is what led to this file (issue #804)
            # the scan record can be behind the disk, as for any other plan
            try:
                changed = not p.is_file() or p.stat().st_size != made_by["output_size"]
            except OSError:
                changed = True
            plan = _plan_of_encode(made_by, stale=changed)
        elif plan_row is not None and row["codec"] == "av1" and plan_row["skipped_reason"] is None:
            # the output format is never a source (issue #650): a stored
            # PREDICTION for an AV1 file predates the rule and is never a
            # prediction - the file cannot be re-encoded, so the dashboard
            # shows the codec rule's reason and no saving. A stored SKIP
            # verdict falls through to the branch below: it keeps its own
            # reason (an AV1 file can have been skipped by an earlier gate
            # - HDR, duration, resolution, size - before the codec rule
            # existed), its stored settings and its staleness.
            plan = {
                "crf": None,
                "achieved_vmaf": None,
                "skipped_reason": _AV1_PLAN_REASON,
                "estimated_size": None,
                "tested_size": None,
                "tested_black_bars": None,
                "created_at": plan_row["created_at"],
                "encoder": None,
                "encoder_preset": None,
                "probe_encoder_preset": None,
                "target_vmaf": None,
                "min_saving_percent": None,
                "stale": False,
                "estimate_note": None,
                "probes": [],
                "best_probe_crf": None,
                "best_probe_vmaf": None,
            }
        elif plan_row is not None:
            try:
                file_ok = (
                    p.is_file()
                    and abs(p.stat().st_mtime - plan_row["input_mtime"]) <= 1.0
                    and p.stat().st_size == plan_row["input_size"]
                )
            except OSError:
                file_ok = False
            plan_probes = _plan_probes(plan_row["probes"])
            best = (
                best_probe((probe["crf"], probe["vmaf"]) for probe in plan_probes)
                if plan_row["skipped_reason"] == "target unreachable"
                else None
            )
            plan = {
                "crf": plan_row["chosen_crf"],
                "achieved_vmaf": plan_row["achieved_vmaf"],
                "skipped_reason": plan_row["skipped_reason"],
                "estimated_size": plan_row["estimated_size"],
                "tested_size": plan_row["tested_size"],
                # what the test measured and would crop (issue #946): a
                # tested result, not a record of what an encode did (that is
                # history[].black_bars)
                "tested_black_bars": _bars(plan_row["crop"]),
                "created_at": plan_row["created_at"],
                "encoder": plan_row["encoder"],
                "encoder_preset": plan_row["encoder_preset"],
                "probe_encoder_preset": plan_row["encoder_preset"],
                "target_vmaf": plan_row["target_vmaf"],
                "min_saving_percent": plan_row["min_saving_percent"],
                "stale": not file_ok,
                # the persisted probe trail (issue #631): the film page reads
                # it to date a stored plan's "Tested short pieces." line when
                # the job rows are gone. The search does not compute a
                # predicted size per probe, so the pairs carry only crf/vmaf
                # (estimated_size is the prediction of a plan that encodes; a
                # skip's tested size is in tested_size).
                "probes": plan_probes,
                # the target-unreachable skip's measured facts, built from the
                # probes list (issue #820); None for every other plan
                "best_probe_crf": None if best is None else best[0],
                "best_probe_vmaf": None if best is None else best[1],
                # the HDR estimate bias note (issue #98): derived, not stored -
                # the files row's hdr flag is the same one the plan used
                "estimate_note": (
                    HDR_ESTIMATE_NOTE
                    if row["hdr"] and plan_row["estimated_size"] and not plan_row["skipped_reason"]
                    else None
                ),
            }
    # outside the lock: a slow share must not hold up the other routes
    for entry in history:
        entry["output_elsewhere"] = _output_elsewhere(entry)
        entry["output_state"] = _output_state(entry)
    return {
        "file": {
            "path": row["path"],
            "name": row["name"],
            "category": row["category"],
            "duration": row["duration"],
            "codec": row["codec"],
            "resolution": [row["width"], row["height"]] if row["width"] else None,
            "size": row["size"],
            "hdr": bool(row["hdr"]),
            "missing": bool(row["missing_scans"]),
            "missing_since": row["missing_since"],
            "scanned_at": row["scanned_at"],
            "first_seen": row["first_seen"],
            "generation": generation,
        },
        "history": history,
        "plan": plan,
    }


@app.post("/api/reveal")
def reveal(request: RevealRequest) -> dict:
    """Reveals a file's containing folder in the system file manager.

    The path must be a file inside the allowed roots (the same allowlist
    as every other endpoint); the reveal itself is the OS file manager
    opening a window - a local, user-visible action.

    Args:
        request (RevealRequest): The file whose folder to reveal.

    Returns:
        dict: The acknowledgement.
    """
    path = validate_path(request.path, "path")
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"file not found: {path}")
    folder = str(path.parent)
    try:
        if os.name == "nt":
            # getattr because mypy's linux stubs lack os.startfile (windows-only API)
            startfile = getattr(os, "startfile", None)
            if startfile is not None:
                startfile(folder)
        elif sys.platform == "darwin":
            subprocess.run(["open", folder], check=False, timeout=10)
        else:
            subprocess.run(["xdg-open", folder], check=False, timeout=10)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"could not open folder: {e}") from e
    return {"revealed": folder}


# the /report route was removed with issue #202 (Zef-X: "report is a fossil");
# `shrinkray report` was removed with it. The provenance surface is the
# dashboard's per-title chain and `shrinkray retained`.


def _plan_of_encode(row: sqlite3.Row, *, stale: bool) -> dict | None:
    """Shapes an encode record as the plan that led to it (issue #804).

    Args:
        row (sqlite3.Row): An applied encode row.
        stale (bool): The file on disk is no longer the encode's output.

    Returns:
        dict | None: `/api/movie`'s plan, or None for a record without a CRF
        (no search to tell). No estimate: the real size is in the history. A
        value the record does not hold is None.
    """
    if row["chosen_crf"] is None:
        return None
    return {
        "crf": row["chosen_crf"],
        "achieved_vmaf": row["achieved_vmaf"],
        "skipped_reason": None,
        "estimated_size": None,
        "tested_size": None,
        "tested_black_bars": None,
        # when the reused plan was measured. An encode call that had no stored
        # plan to reuse kept no time for its search: the record's own time then
        # places it at the conversion (no time would sort it as the oldest)
        "created_at": row["plan_created_at"] or row["encoded_at"],
        "encoder": row["encoder"],
        "encoder_preset": row["probe_encoder_preset"],
        "probe_encoder_preset": row["probe_encoder_preset"],
        "target_vmaf": row["target_vmaf"],
        # an encode row does not keep the threshold its search used
        "min_saving_percent": None,
        "stale": stale,
        "estimate_note": None,
        "probes": _plan_probes(row["probes"]),
        "best_probe_crf": None,
        "best_probe_vmaf": None,
    }


def _plan_probes(raw: str | None) -> list[dict]:
    """Parses a stored plan's probe trail (``[(crf, vmaf)]`` JSON).

    The plans table has carried the pairs since #98; the route exposes them as
    objects so the film page can tell a stored plan was measured (issue #631)
    and date its "Tested short pieces." line. A damaged or missing column is an
    empty trail, never a crash: the plan's chosen CRF and VMAF are the
    decision, and the trail is the evidence.

    Args:
        raw (str | None): The plans.probes JSON column.

    Returns:
        list[dict]: [{"crf": int, "vmaf": float}, ...] in stored order.
    """
    try:
        pairs = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    probes: list[dict] = []
    for pair in pairs:
        try:
            if len(pair) >= 4:
                crf, vmaf, measured_at, cached = pair[0], pair[1], pair[2], pair[3]
            elif len(pair) == 3:
                crf, vmaf, measured_at = pair
                cached = False
            else:
                crf, vmaf = pair
                measured_at = None
                cached = False
            probes.append(
                {
                    "crf": int(crf),
                    "vmaf": float(vmaf),
                    "measured_at": None if measured_at is None else str(measured_at),
                    "cached": bool(cached),
                }
            )
        except (TypeError, ValueError, IndexError):
            continue
    return probes


# how many recent encodes /api/status and /api/snapshot carry (issue #631):
# enough for a measured seconds-per-GB pace, small enough to be the "recent"
# window; no dashboard page reads them today
RECENT_ENCODES_LIMIT = 5


def _recent_encodes(
    connection: sqlite3.Connection, limit: int = RECENT_ENCODES_LIMIT
) -> list[dict]:
    """Returns the last real encodes by recency, newest first (issue #631).

    `/api/library` is ordered by category/name, so taking its last five measured
    titles gives an alphabetical window, not the newest five encodes. This reads
    the encodes table by `encoded_at` instead. Only applied rows are real
    encodes: a discarded attempt reclaimed nothing and is not a pace sample.

    Args:
        connection (sqlite3.Connection): The database connection.
        limit (int): How many rows to return.

    Returns:
        list[dict]: [{"encode_seconds": float, "input_size": int}, ...],
            newest first.
    """
    rows = connection.execute(
        """
        SELECT encode_seconds, input_size FROM encodes
        WHERE outcome = 'applied'
          AND encode_seconds IS NOT NULL
          AND input_size > 0
        ORDER BY encoded_at DESC, id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [
        {"encode_seconds": float(row["encode_seconds"]), "input_size": int(row["input_size"])}
        for row in rows
    ]


@dataclass(frozen=True)
class _HeldFolder:
    """A folder the boot walk left alone because a live encoder held its slot.

    Attributes:
        folder: The held folder.
        staged_names: The staging file names the retry is limited to when the
            folder was listed for a file link outside the walked tree only;
            None retries every staging file directly in the folder (a folder
            the walk itself covered).
    """

    folder: Path
    staged_names: tuple[str, ...] | None = None


def _recover_swaps_under(directories: list[Path]) -> list[_HeldFolder]:
    """Runs the first swap-recovery walk over each directory and logs it.

    The walk follows a file link only while its target folder lies inside one
    of `directories` (the allowed roots): a target outside them is logged
    with the command that restores it and never written to (issue #896).

    Args:
        directories (list[Path]): The trees to walk, and the allowed roots a
            linked target folder must lie inside.

    Returns:
        list[_HeldFolder]: The folders left alone because a live encoder held
        their slot (a folder whose slot cannot be taken at all is a failure,
        logged here, and not returned).
    """
    from shrinkray.engine.lock import try_encode_slot
    from shrinkray.replace import recover_directory

    held: list[_HeldFolder] = []
    for directory in directories:
        report = recover_directory(
            directory,
            claim_folder=lambda folder: try_encode_slot(folder, "swap-recovery"),
            allowed_roots=directories,
        )
        _log_recovery(report, held)
    return held


def _retry_held_folders(folders: Sequence[_HeldFolder]) -> list[_HeldFolder]:
    """Retries each folder a live lock held at the first walk, itself only.

    Not the subtree below it (issue #774 round 12): the first walk already
    recovered or reported every subfolder, and the worker runs by now and
    may hold one - the retry neither repeats the walk's lines nor claims a
    folder it has no business in. A folder the first walk listed for a file
    link outside the walked tree only is retried for that linked source only,
    and keeps that restriction if it is still held for a later retry (issue
    #896).

    Args:
        folders (Sequence[_HeldFolder]): The held folders and, for a
            linked-only folder, the staging names the retry is limited to.

    Returns:
        list[_HeldFolder]: The folders still held by a live encoder, with
        their staged-name restriction preserved.
    """
    from shrinkray.engine.lock import try_encode_slot
    from shrinkray.replace import recover_claimed_folder

    held: list[_HeldFolder] = []
    for item in folders:
        report = recover_claimed_folder(
            item.folder,
            claim_folder=lambda claimed: try_encode_slot(claimed, "swap-recovery"),
            staged_names=item.staged_names,
        )
        _log_recovery(report, held)
    return held


def _log_recovery(report: RecoveryReport, held: list[_HeldFolder]) -> None:
    """Logs one recovery report by full path and collects what it left.

    Every path recovery touched, and every path it could not, is logged with
    its full path (issue #774's criterion): an operator reading the log must
    be able to find each file without guessing its folder. A folder that
    cannot be listed (a system folder on a drive root, another user's
    trash) is a warning, not an error: the scan skips such folders silently.
    A linked target outside the allowed roots is named with the command that
    restores it (issue #896); a link that could not be inspected is an error.

    Args:
        report (RecoveryReport): The outcomes.
        held (list[_HeldFolder]): Collects the folders a live encoder held.
    """
    for source, outcome in report.resolved.items():
        log(f"swap recovery: '{source}' {outcome}")
    for path, reason in report.unchecked.items():
        log_error(f"swap recovery: '{path}' {reason}")
    for source, reason in report.outside.items():
        log_warning(
            f"swap recovery: '{source}' is {reason}; run: "
            f"{retained_recover_command(Path(source).parent)}"
        )
    for source, reason in report.failed.items():
        log_error(f"swap recovery: '{source}' {reason}")
        if Path(source) in report.left_empty:
            _record_empty_path(Path(source), reason)
    for path, reason in report.unreadable.items():
        log_warning(f"swap recovery skipped '{path}': {reason}")
    for folder, reason in report.held.items():
        log_warning(f"swap recovery left '{folder}' alone: {reason}")
        names = report.held_staged.get(folder)
        held.append(_HeldFolder(Path(folder), tuple(names) if names is not None else None))


def _record_empty_path(source: Path, reason: str) -> None:
    """Records a file that recovery could not put back as failed (issue #799).

    No run lists a file whose path stands empty, so no job can record it. The
    caller passes only sources in `RecoveryReport.left_empty`: a file that is
    there only has a leftover beside it, and one that could not be inspected
    may be there; the log names both. A link that leads nowhere is not an
    empty path either.

    Args:
        source (Path): The library file.
        reason (str): What stopped the recovery.
    """
    if state is None or os.path.lexists(source):
        return
    error = f"interrupted swap not recovered: {reason}"
    try:
        state.with_lock(
            lambda c: db.record_failure(c, source, error, path_empty=True, kind="swap_interrupted")
        )
    except sqlite3.Error as e:
        # the walk goes on: the other files still need it
        log_error(f"swap recovery: the failure of '{source}' could not be recorded: {e}")


def _recover_interrupted_swaps(
    stop: threading.Event,
    after_walk: Callable[[], object],
    *,
    start_worker: Callable[[], object],
    start_watcher: Callable[[], object],
) -> None:
    """Resolves swaps interrupted by a crash under every allowlisted root.

    An unattended daemon will be killed mid-swap eventually, so the recovery
    path is part of the feature, not a follow-up. `run_app` runs this in a
    background thread: a walk of a large library on a slow mount takes
    minutes (issue #774 round 4, finding 2), and the dashboard must answer -
    and the container's healthcheck pass - meanwhile.

    The walk follows a file link to its target folder only while that folder
    lies inside an allowed root; a target outside them is named with the
    `shrinkray retained recover --dir` command that restores it instead of
    being written to (issue #896).

    Encodes and the watcher wait for the first walk (issue #774 round 11).
    The order is: the interrupted jobs are resumed on the main thread before
    this thread starts (#622); then here the first walk, the boot backlog
    (`after_walk`), the job worker (`start_worker`) and the watcher
    (`start_watcher`); the retry of held folders comes later. So no encode
    of THIS app can restore a file in the middle of the walk unseen, and no
    watcher submission lands ahead of the backlog; within the app, what runs
    beside the walk is the dashboard and the API, which do not write to the
    library. Another process can: a one-shot `shrinkray encode` or
    `shrinkray retained recover` the operator runs during the walk may take
    a folder's slot and restore a file there first (issue #774 round 12).
    Every WRITE to a swap's siblings happens under the folder's encode slot:
    the walk takes it per folder (`try_encode_slot`), and every encode takes
    it before it stages or swaps and first recovers the folder
    (`guard_encodes`).

    The recovery creates no encode job of its own, on any path (round 23):
    every requeue it tried - after the first walk (round 18), after an
    encode's restore before the retry (round 19), after the retry's own
    restore (round 23) - duplicated a job that also reached the file in
    some timing window, and a duplicate encodes the file again after the
    first job was cancelled, failed or declined. A restored file is logged
    by full path, whoever restored it, and is encoded by whichever job lists
    it afterwards - a backlog (this start's, if its encode lists the folder
    once the file is back, or a later start's), an encode job resumed at
    this start, the watcher once the file changes - or by the operator. A
    file restored after the jobs that would list it have listed its folder
    is not encoded in this start; its data is safe - restored, nothing
    deleted - and not encoding is the safe direction. A job or `shrinkray
    encode` that names the file restores it through the slot before its
    first read and goes on with it (`engine.lock.restore_interrupted_source`,
    round 6) - when the slot can be taken, which a dead run's lock prevents
    for the stale window.

    A folder a live holder has at boot is retried once, after the lock's
    stale window - that folder itself, under its slot, never the subtree
    below it (`_retry_held_folders`, round 12): the first walk already
    recovered or reported every subfolder, and the worker runs by the retry
    and may hold one. A folder whose slot cannot be taken at all (an
    uninspectable lock, a stale one that cannot be taken) is not retried -
    nothing will release it - and its sources are logged as errors at once.
    A read-only folder (no lock file can be created, none exists) is
    recovered without the slot (round 24): its refused rename is an error at
    once, with no retry, naming the rename to do by hand. A folder held at the
    retry has a live holder, which recovered it on taking the slot; it is
    still named, with the command, in case that holder is a build that
    predates the recovery on acquisition.

    Each step after the walk is guarded on its own (issue #774 round 10): a
    backlog that cannot be enqueued, a start that fails or a retry that
    crashes is logged as an error naming what failed, and the remaining
    steps still run - above all the retry, which restores the held folders'
    sources. An exception escaping this daemon
    thread would reach stderr only.

    Args:
        stop (threading.Event): Set on shutdown; when set during the walk,
            nothing after it runs (no backlog, and the worker and the
            watcher never start); ends the wait for the retry.
        after_walk (Callable[[], object]): The boot backlog, started once
            the walk has returned.
        start_worker (Callable[[], object]): Starts the job worker.
        start_watcher (Callable[[], object]): Starts the watcher.
    """
    from shrinkray.engine.lock import stale_window_seconds

    held: list[_HeldFolder] = []
    try:
        held = _recover_swaps_under(list(_allowed_roots))
    except Exception as e:
        # a defect in the walk must not silently disable the boot backlog:
        # the failure is logged and the backlog still starts (no retry - the
        # held folders are unknown)
        log_error(f"swap recovery crashed: {e}")
    if stop.is_set():
        return
    try:
        after_walk()
    except Exception as e:
        # broad on purpose: this is a daemon thread, where an escaping
        # exception reaches stderr only - and the starts and the retry below
        # must still run, or a held folder's source stays missing
        log_error(f"swap recovery: the boot backlog could not be enqueued: {e}")
    for name, start in (("the job worker", start_worker), ("the watcher", start_watcher)):
        try:
            start()
        except Exception as e:
            # broad on purpose, as above: a failed start is an error the
            # operator sees, and the other start and the retry still run
            log_error(f"swap recovery: {name} could not be started: {e}")
    if not held:
        return
    log_warning(
        f"swap recovery retries {len(held)} held folder(s) in "
        f"{stale_window_seconds() / 60:.0f} min, once their encode locks can be judged"
    )
    if stop.wait(stale_window_seconds()):
        return
    still_held: list[_HeldFolder] = []
    try:
        still_held = _retry_held_folders(held)
    except Exception as e:
        # broad on purpose, as for the backlog above: the thread's exception
        # would reach stderr only, and the still-held folders are named below
        log_error(f"swap recovery: the retry crashed: {e}")
    for item in still_held:
        folder = item.folder
        log_warning(
            f"swap recovery: '{folder}' is still held by a live encoder after the "
            "retry; that holder recovers it on taking the slot - if a source there "
            f"is still missing, run: {retained_recover_command(folder)}"
        )


def _serve_forever(host: str, port: int) -> None:
    """Runs the ASGI server until it stops (the resident mode's blocking call).

    A module-level seam rather than an inline `uvicorn.Server(...)` so the tests
    patch a name this module owns instead of one uvicorn re-exports: patching
    `uvicorn.Server` failed on a fresh CI session with `AttributeError` while the
    same commit passed locally, because that attribute is a re-export from
    `uvicorn/__init__` and not always present when the patch runs (issue #373).

    One behaviour delta: a failure to construct the server now runs `run_app`'s
    shutdown cleanup, where the inline version constructed it outside the try. Cleanup
    on a failed boot is the better outcome, and it is stated here so the difference
    is not a surprise.
    """
    import uvicorn

    # The exit hook ARMS the shutdown only (issue #431 review round 6,
    # finding 2): uvicorn's handle_exit runs on the main thread inside signal
    # handling, so a join here - the worker's stop alone can block 60 s -
    # would defer the second Ctrl+C, uvicorn's force-quit escape, behind the
    # whole teardown. It sets the flag the SSE generator observes (the
    # streams end on their next tick) and the running job's cancel event
    # (the child terminates); the real teardown runs from run_app's finally,
    # after serve() returns, bounded by timeout_graceful_shutdown.
    class _ServerWithAppShutdown(uvicorn.Server):
        def handle_exit(self, sig: int, frame: FrameType | None) -> None:
            if state is not None:
                state.request_shutdown()
            super().handle_exit(sig, frame)

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        timeout_graceful_shutdown=15,
        # uvicorn's access line records the full request line, query string
        # included, and /api/events must accept the token as ?token= (an
        # EventSource cannot set a header): every dashboard visit would write
        # the token into the container log (issue #823). log_requests (above)
        # logs every /api request with the path only, and every refused
        # request on any path - the trace of a device trying the API without
        # the token, which uvicorn's line carried. The second line per request
        # of #782 goes with it.
        access_log=False,
    )
    _ServerWithAppShutdown(config).run()


@contextmanager
def _stop_signal_umbrella() -> Iterator[None]:
    """Ignores the stop signals for everything the app must survive.

    The window spans uvicorn's capture (its post-serve re-raise of a captured
    SIGTERM would otherwise hit the default disposition and kill the process
    before the armed teardown runs - review round 7, finding 2) AND
    run_app's finally (the teardown itself: without the umbrella staying in
    force, a second SIGTERM during the joins - a ceiling above 100 s, see
    docker-compose.yml's budget comment - kills the process mid-unwind;
    review round 8, finding 1). SIGBREAK rides along on Windows (uvicorn
    captures it there and re-raises it the same way; review round 8,
    finding 3 - the win32 path is verified by reading uvicorn and typeshed,
    not by a Windows run). SIGINT keeps its default so a KeyboardInterrupt
    still unwinds; the umbrella is restored after the teardown.
    """
    stops = [signal.SIGTERM]
    if sys.platform == "win32":
        stops.append(signal.SIGBREAK)
    # mirror uvicorn's main-thread guard (server.py:334): the umbrella is
    # opened in run_app, which an embedder may call off the main thread;
    # signal.signal would raise there where uvicorn would simply not capture
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.getsignal(sig) for sig in stops}
    for sig in stops:
        signal.signal(sig, signal.SIG_IGN)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


# the supervisor's cadence and restart backoff (issue #773): a dead worker
# or watcher thread is restarted, and a thread that dies again quickly waits
# longer each time so a persistent crash cannot become a hot restart loop
SUPERVISOR_INTERVAL_SECONDS = 30.0
SUPERVISOR_MAX_BACKOFF_SECONDS = 600.0
# healthy checks before a component's backoff resets to the base interval
SUPERVISOR_BACKOFF_RESET_CHECKS = 5


@dataclass
class _RestartMemory:
    """One supervised component's restart bookkeeping (issue #773)."""

    backoff: float = SUPERVISOR_INTERVAL_SECONDS
    streak: int = 0
    last_restart: float | None = None


def _supervise_cycle(
    state: "AppState",
    roots: list[Path],
    output_dir: Path | None,
    memory: dict[str, _RestartMemory],
    now: float,
) -> None:
    """Restarts each dead thread the backoff allows (one supervisor wake).

    Split from the loop so the tests can drive a wake with a synthetic clock
    instead of paying the interval.

    Args:
        state (AppState): The app state (worker, watch thread, shutdown flag).
        roots (list[Path]): The allowlisted folders the watcher watches.
        output_dir (Path | None): Where the watcher's encodes go, or None for
            in place.
        memory (dict[str, _RestartMemory]): Per-component bookkeeping
            ("worker" and "watcher"), mutated in place.
        now (float): time.monotonic() at the wake.
    """
    if state.app_shutdown.is_set():
        return
    for name in ("worker", "watcher"):
        entry = memory[name]
        thread = state.worker._thread if name == "worker" else state.watch_thread
        if thread is not None and thread.is_alive():
            entry.streak += 1
            if entry.streak >= SUPERVISOR_BACKOFF_RESET_CHECKS:
                entry.backoff = SUPERVISOR_INTERVAL_SECONDS
            continue
        if entry.last_restart is not None and now - entry.last_restart < entry.backoff:
            continue
        # shutdown can arm between the cycle's entry check and here: a fresh
        # worker started after the operator asked to stop would run until
        # stop()'s cancel ends it (issue #773 review, finding 6). The barrier
        # makes the check and the start one step under the start lock, as
        # for the boot's own starts (issue #774)
        if name == "worker":
            if not state.start_unless_shutting_down(state.worker.start):
                return
            log("Supervisor: restarted the dead job worker")
        else:
            if not state.start_unless_shutting_down(lambda: start_watch(state, roots, output_dir)):
                return
            # logged like the worker's restart (round 9): whether the new
            # thread then refuses (another watcher holds the lock) is known
            # only after the start returns, so watch() reports a refusal
            # itself, in the log and in WATCHER_ERROR
            log(
                "Supervisor: restarted the dead watcher (a refusal is logged by the"
                " watcher and kept in the status)"
            )
        entry.last_restart = now
        entry.streak = 0
        entry.backoff = min(entry.backoff * 2.0, SUPERVISOR_MAX_BACKOFF_SECONDS)


def _supervise_threads(
    state: "AppState",
    roots: list[Path],
    output_dir: Path | None,
) -> None:
    """Keeps the worker and watcher threads alive (issue #773).

    The issue offered restart-with-backoff or exit-non-zero; restart was
    chosen because it recovers the instance even when the container runs
    without a restart policy, where an exiting process would stay dead
    (docs/docker.md records the choice). A restart that does not survive
    waits longer each time instead of becoming a hot restart loop.

    Args:
        state (AppState): The app state; the loop ends when its shutdown flag
            is set.
        roots (list[Path]): The allowlisted folders the watcher watches.
        output_dir (Path | None): Where the watcher's encodes go, or None for
            in place.
    """
    memory = {"worker": _RestartMemory(), "watcher": _RestartMemory()}
    while not state.app_shutdown.wait(SUPERVISOR_INTERVAL_SECONDS):
        try:
            _supervise_cycle(state, roots, output_dir, memory, time.monotonic())
        except Exception as e:
            # a supervisor that dies leaves the instance in exactly #773's
            # broken state, minus the recovery this thread adds: log it and
            # keep the loop, the same shape the watch loop's wrapper uses
            log_error(f"Supervisor cycle failed: {e}")


def _start_watcher_and_supervisor(
    state: "AppState", roots: list[Path], output_dir: Path | None
) -> None:
    """The boot's watcher step: starts the watcher, then the supervisor.

    The supervisor restarts a worker or watcher thread that is not alive, so
    it must not run before their first start: started at boot it would take
    the worker, not yet started while the swap-recovery walk runs, for a dead
    one and start it beside the walk (issue #774 round 11's order; issue
    #773). It starts here, after the worker's step and the watcher's, even
    when the watcher's start raised - restarting it is the supervisor's job.
    Both go through the shutdown barrier. It ends the boot window: the
    state's `starting` flag is cleared here, whatever the starts did.

    Args:
        state (AppState): The app state.
        roots (list[Path]): The allowlisted folders the watcher watches.
        output_dir (Path | None): Where the encodes go, or None for in place.
    """
    try:
        state.start_unless_shutting_down(lambda: start_watch(state, roots, output_dir))
    finally:
        try:
            if roots:
                state.start_unless_shutting_down(
                    lambda: threading.Thread(
                        target=_supervise_threads,
                        args=(state, roots, output_dir),
                        name="supervisor",
                        daemon=True,
                    ).start()
                )
        finally:
            # both first starts have run (or raised, which the recovery
            # thread logs): from here "stopped" means stopped
            state.starting.clear()


class StartupRefusal(ValueError):
    """A deliberate startup refusal, not a bug in the resident app.

    The token, toolchain and root checks raise this so the CLI can render the
    answer as one logged line; every other ``ValueError`` keeps its traceback
    (hard invariant 5: a real failure must not read as a refusal).
    """


def run_app(
    db_file: Path,
    host: str = "127.0.0.1",
    port: int = 8420,
    allowed_roots: list[Path] | None = None,
    config_file: Path | None = None,
) -> None:
    """Boots the resident app (blocking; the server owns the process).

    Args:
        db_file (Path): The sqlite database file.
        host (str): The bind address (localhost by default).
        port (int): The bind port.
        allowed_roots (list[Path] | None): Folders the API may operate on.
            Required; there is no default.
        config_file (Path | None): The config.json path (None = next to
            the db, or $SHRINKRAY_CONFIG; the dashboard and the engine
            must read the same file, issue #58).

    Raises:
        ValueError: If the configured token contains characters outside ASCII
            (issue #943): HTTP headers carry bytes and arrive decoded as
            latin-1, so such a token cannot be matched reliably and every
            request would fail.
        ValueError: If the app is bound to a non-loopback address with no
            token: neither $SHRINKRAY_TOKEN nor $SHRINKRAY_TOKEN_FILE (issue #36,
            #249; the file is read, or generated when missing). An open dashboard on a
            LAN is reachable by every device on that LAN, so this is a
            startup failure, not a warning.
        ValueError: If the toolchain cannot measure VMAF or cannot encode AV1
            (issue #132). A resident process on such a host would accept jobs
            and fail them one by one; refusing at startup is the honest answer.
        ValueError: If no allowed root is given, or one is empty,
            whitespace-only or `.` (an unset shell variable): the resident app
            re-encodes eligible files under its roots, so it will not guess a
            default (issue #771). A named root is accepted even when it equals
            the working directory.
    """
    global _file_token
    env_token = os.environ.get(AUTH_TOKEN_ENV, "")
    token_file = os.environ.get(TOKEN_FILE_ENV, "")
    if not env_token and token_file:
        _file_token = ensure_token_file(Path(token_file))
    token = _configured_token()
    if token is not None and not token.isascii():
        if env_token:
            source = f"${AUTH_TOKEN_ENV}"
            remedy = "set it to an ASCII-only token (for example `openssl rand -hex 24`)."
        else:
            source = f"the token file '{token_file}' (${TOKEN_FILE_ENV})"
            remedy = (
                "write an ASCII-only token into it (for example `openssl rand -hex 24`), "
                "or delete it to have a new one generated."
            )
        raise StartupRefusal(
            f"refusing to start: the dashboard token in {source} contains characters "
            f"outside ASCII. HTTP headers carry bytes, so a token with such characters "
            f"cannot be matched reliably; {remedy}"
        )
    if not _is_loopback(host) and token is None:
        raise StartupRefusal(
            f"refusing to bind {host} without authentication: set "
            f"${AUTH_TOKEN_ENV} to a secret token, or bind 127.0.0.1. "
            "A published port with no auth is reachable by every device "
            "on the network (issue #36)."
        )
    from shrinkray.service import all_problems

    problems = all_problems()
    if problems:
        raise StartupRefusal(
            "refusing to start on an unusable toolchain:\n  "
            + "\n  ".join(problems)
            + "\nRun the doctor command to see this without starting the app."
        )
    global state
    # only the unset-variable accident is refused: `--root "$MEDIA"` with MEDIA
    # empty arrives as Path(".") (Path("") is Path(".")). A root the operator
    # named, even one equal to the working directory, is their consent (the
    # maintainer's decision on issue #771).
    refused_root = next(
        (root for root in allowed_roots or [] if str(root).strip() in {"", "."}), None
    )
    if not allowed_roots or refused_root is not None:
        if not allowed_roots:
            reason = "no --root was given"
        else:
            reason = f"--root '{refused_root}' names no folder (an empty --root arrives as '.')"
        raise StartupRefusal(
            f"refusing to start without a root: {reason}. The resident app "
            "re-encodes eligible files under every root it watches, so it must "
            "not guess a default (every drive on Windows, the working directory "
            "elsewhere). Pass --root once per folder; --root is repeatable. "
            "Example: shrinkray serve --root /media"
        )
    allow_roots(allowed_roots)
    # every refusal of the output folder happens before the database opens,
    # before swap recovery, the worker, the backlog and the watcher
    watch_output_path = _watch_output_folder()
    # the process policy is applied EXPLICITLY at the entry point (issue #97
    # phase 2): loading config.py no longer mutates process state as a side
    # effect. A refused config is a deliberate startup refusal naming the file
    # and the rule (issue #785), not a pydantic traceback, and it happens
    # before the database opens.
    try:
        apply_config(load_config(config_file=config_file))
    except ConfigError as error:
        raise StartupRefusal(f"refusing to start: {error}") from None
    # the consent line: the operator reads where encodes go before anything
    # runs. With $SHRINKRAY_WATCH_OUTPUT set the encodes go there, mirrored,
    # instead of swapping the source (issue #775), so "in place" would be false
    for root in allowed_roots:
        if watch_output_path is None:
            log(f"Watching '{root.resolve()}': eligible files under it are re-encoded in place.")
        else:
            log(
                f"Watching '{root.resolve()}': eligible files under it are re-encoded "
                f"into '{watch_output_path}' (from ${WATCH_OUTPUT_ENV}), not in place."
            )
    state = AppState(db_file, output_folder=watch_output_path)
    # the watched folders only change with a start
    state.with_lock(lambda c: db.drop_unwatched_failures(c, _allowed_roots))
    # the resume runs before the worker and before the backlog (issue #622):
    # an interrupted row is re-queued as the first work of this start, with no
    # dependence on app.auto_backlog. It runs before the recovery thread starts,
    # because that thread enqueues the backlog, and the backlog's dedupe (issue
    # #626) sees only queued and running rows - an interrupted row not yet
    # resumed would be stacked a second time (issue #774 round 8)
    state.resume_interrupted_jobs()
    # off the boot path: the walk can take minutes on a large library, and the
    # server must answer meanwhile. The backlog, the worker and the watcher
    # start from the thread once the first walk is done (issue #774 round 11),
    # so no encode or watcher submission runs beside it - each start through
    # the shutdown barrier, so a start never follows the teardown. The output
    # folder must reach the JOBS, not only the watcher (issue #775): the
    # backlog and the watcher enqueue encode jobs, and a job without the
    # folder stages inside the library - which a read-only mount refuses
    app_state = state  # bound now: the lambdas run later, in the thread
    # until the watcher's step has run, the worker and the watcher are
    # waiting for the walk, not dead (issue #773)
    state.starting.set()
    threading.Thread(
        target=_recover_interrupted_swaps,
        args=(
            state.app_shutdown,
            lambda: auto_backlog(
                app_state,
                list(_allowed_roots),
                enabled=load_config().auto_backlog,
                output_dir=watch_output_path,
            ),
        ),
        kwargs={
            "start_worker": lambda: app_state.start_unless_shutting_down(app_state.worker.start),
            "start_watcher": lambda: _start_watcher_and_supervisor(
                app_state, list(_allowed_roots), watch_output_path
            ),
        },
        name="swap-recovery",
        daemon=True,
    ).start()
    log(f"ShrinkRay app listening on http://{host}:{port}")

    def monitor_memory() -> None:
        """Logs the app's own RSS every 5 minutes (self-monitoring honesty).

        "We stay lean" is a claim only a number can back up: this thread
        reads the resident set size and logs it, so a slow leak becomes
        visible in the log instead of a user's dying NAS.
        """
        from shrinkray.tools.process import rss_mib

        while True:
            rss = rss_mib()
            if rss is not None:
                log(f"memory: resident {rss:.1f} MiB")
            threading.Event().wait(300)

    monitor = threading.Thread(target=monitor_memory, name="memory-monitor", daemon=True)
    monitor.start()

    with _stop_signal_umbrella():
        try:
            _serve_forever(host, port)
        finally:
            state.shutdown()
            log("app stopped")


def _watch_output_folder() -> Path | None:
    """Validates `$SHRINKRAY_WATCH_OUTPUT` at boot and returns it.

    Fail loudly at boot, not on the first encode: a path the operator typed
    wrong would otherwise surface as a crash INSIDE the watch thread hours
    later (issue #193's silent-loss failure mode). Runs after allow_roots.

    Returns:
        Path | None: The validated folder, resolved, or None when the
            variable is unset (the encodes go in place).

    Raises:
        SystemExit: The folder is not writable, overlaps an allowed root, or
            the roots share no common folder for the layout to mirror.
    """
    watch_output = os.environ.get(WATCH_OUTPUT_ENV, "") or None
    if watch_output is None:
        return None
    resolved = Path(watch_output).resolve()
    for root in _allowed_roots:
        # checked before the folder is made: a refused folder must not be
        # created inside the library, and a read-only library must get this
        # line, not a traceback from mkdir. An output folder inside a watched
        # folder, or above one, lets a
        # mirrored output path be ANOTHER source file, which the encode would
        # overwrite and a not-smaller result unlink (issue #775 review)
        if resolved.is_relative_to(root) or root.is_relative_to(resolved):
            log_error(
                f"${WATCH_OUTPUT_ENV}='{watch_output}' overlaps the watched folder "
                f"'{root}'; the output folder must be outside every watched folder."
            )
            sys.exit(1)
    for root in _allowed_roots:
        # the same folder under another path (a bind mount, a second share)
        # passes the path comparison above; identity does not
        if resolved.is_dir() and root.is_dir() and os.path.samefile(resolved, root):
            log_error(
                f"${WATCH_OUTPUT_ENV}='{watch_output}' is the watched folder '{root}' "
                "under another path; the output folder must be outside every watched folder."
            )
            sys.exit(1)
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        log_error(
            f"${WATCH_OUTPUT_ENV}='{watch_output}' cannot be created: {error}; "
            "the watcher cannot stage encodes there."
        )
        sys.exit(1)
    if not os.access(resolved, os.W_OK):
        log_error(
            f"${WATCH_OUTPUT_ENV}='{watch_output}' is not writable by this "
            "process; the watcher cannot stage encodes there."
        )
        sys.exit(1)
    if _allowed_roots:
        # the output folder mirrors the library below the roots' common
        # folder (issue #775); roots on different Windows drives have none
        try:
            library_root_of(list(_allowed_roots))
        except ValueError:
            log_error(
                f"${WATCH_OUTPUT_ENV} mirrors the library under one folder, but the "
                f"allowed roots {[str(r) for r in _allowed_roots]} share no common "
                "folder (different drives); pass --root folders on one drive."
            )
            sys.exit(1)
    log(f"Watch output directory: {resolved} (from ${WATCH_OUTPUT_ENV})")
    # the resolved folder, not the value as typed: it is persisted in job
    # payloads, and a relative value would resolve against a later working
    # directory that this boot never validated
    return resolved


def start_watch(state: "AppState", roots: list[Path], output_dir: Path | None) -> None:
    """Starts the watch loop as a daemon thread (the resident app's own work).

    The watcher is started by the APP on boot, not by a route: a status-only
    dashboard must not be able to start work, and a container must watch without
    a browser ever opening (issue #134).

    Args:
        state (AppState): The app state (the thread and stop event live there).
        roots (list[Path]): The allowlisted folders to watch.
        output_dir (Path | None): Where the encodes go, or None to encode in
            place.
    """
    if state.watch_thread is not None and state.watch_thread.is_alive():
        return
    if not roots:
        return
    from shrinkray.config import refresh_config
    from shrinkray.engine.plan import QualityResult
    from shrinkray.engine.watch import WatchSettings, watch
    from shrinkray.service import record_quality_results

    def record_watch_outcome(
        movie: Path, result: QualityResult, final_output: Path | None
    ) -> int | None:
        """Persists the watcher's encode outcome (issue #232).

        The engine layer cannot import the service layer (the import-linter
        contract), so the app passes the write in. The row's output_file is
        the artifact's real location in place (the source's own path) - the
        staging path a row used to carry was deleted seconds later, which
        made `doctor` report every in-place encode as vanished and broke the
        generation chain. The returned id lets a declined swap correct the
        row to 'discarded'.
        """
        outcome = state.with_lock(
            lambda connection: record_quality_results(
                connection,
                movie,
                result,
                refresh_config(),
                final_output=final_output,
            )
        )
        return outcome.encode_id

    def settings_for_next_file() -> WatchSettings:
        # a config saved while the watcher runs applies at its next file
        # (issue #247); an invalid edit keeps the previous settings
        config = refresh_config()
        apply_reloaded_config(config)
        return WatchSettings(
            max_threads=cap_threads(config.handbrake_max_threads),
            target_vmaf=config.target_vmaf,
            min_saving_percent=config.min_saving_percent,
            min_source_height=config.min_source_height,
            min_source_width=config.min_source_width,
            min_source_size_gb=config.min_source_size_gb,
            candidate_codecs=tuple(config.candidate_codecs),
            crop_sample_count=config.crop_sample_count,
            audio_languages=list(config.handbrake_audio_languages),
            subtitle_languages=list(config.handbrake_subtitle_languages),
            encode_window_start=config.encode_window_start,
            encode_window_end=config.encode_window_end,
        )

    def active_watch_paths() -> set[Path]:
        """Returns the paths films with a queued or running job name.

        The watcher's retry of a recorded kept-original failure reads this so
        a film whose job is still waiting or running (a file or a folder
        covering it) is not queued twice. A retry job that ends without
        replacing the plan does not get the film offered again in this watcher
        run: its plan id stays suppressed in the watcher's retried set (only
        changed bytes or a watcher restart offers it again; issue #1047).
        """
        found: set[Path] = set()
        for job in state.queue.queued_jobs():
            for path in payload_paths(job.payload):
                found.add(path)
                with suppress(OSError, RuntimeError):
                    found.add(path.resolve())
        return found

    def submit_watch_candidate(movie: Path) -> bool:
        """Enqueues one discovered file's encode job (issue #231).

        The watcher is a discovery loop, not a second engine: this is the
        enqueue seam the layer contract requires (the engine cannot import
        the server), and it hands the file to the SAME queue the boot backlog
        uses - one worker, one set of db rows, one job history the dashboard
        shows, and the queue's own retry semantics instead of the watcher's
        in-memory set. Another job may cover the same file: nothing here
        asks, because predicting which job reaches a file leaves files that
        none converts (issue #780). The encode job looks up at the file's turn
        whether it was decided since, and then leaves it. The payload carries the
        watcher's output folder (issue #775): without it the job stages
        inside the library, which a read-only mount refuses. It carries the
        watched roots too: the payload names one file, and the job mirrors
        it below the roots' common folder and refuses a target inside any
        of them (issue #775).
        """
        # `watcher` marks the one-file job for the job history (issue #799)
        payload: dict = {"paths": [str(movie)], "quality": True, "watcher": True}
        if output_dir is not None:
            payload["output_dir"] = str(output_dir)
            payload["roots"] = [str(root) for root in roots]
        state.queue.enqueue(Job(kind=JobKind.ENCODE, payload=payload))
        return True

    def run_watch() -> None:
        try:
            watch(
                roots,
                output_dir,
                once=False,
                poll_interval=60.0,
                stop_event=state.watch_stop,
                db_file=state.db_file,
                settings=settings_for_next_file,
                load_config=refresh_config,
                record=record_watch_outcome,
                submit=submit_watch_candidate,
                extensions=list(refresh_config().extensions),
                active_jobs=active_watch_paths,
            )
        except Exception as e:
            # a stopped watcher says why (issue #648): the crash reaches
            # /api/status instead of dying in the log alone
            watch_mod.WATCHER_ERROR = f"the watch loop crashed: {e}"
            log_error(f"watch loop crashed: {e}")

    state.watch_stop.clear()
    state.watch_thread = threading.Thread(target=run_watch, name="watcher", daemon=True)
    state.watch_thread.start()


def auto_backlog(
    state: "AppState",
    roots: list[Path],
    *,
    enabled: bool,
    output_dir: Path | None = None,
) -> list[str]:
    """Enqueues the scan -> plan -> encode backlog on boot, in that order.

    This is a SCHEDULER, not an engine: the job kinds and the worker's chaining
    already exist, so this only decides that a fresh container should start working
    without a client. It is off unless `app.auto_backlog` is set, because a
    developer's dashboard must not start encoding their library.

    On a fresh boot all three jobs are enqueued, not chained on completion:
    the queue is FIFO and the worker is single-threaded, so they run in this
    order by construction. On a restart the dedupe (issue #626) keeps an
    identical pending job (same kind and payload, queued or already running)
    instead of enqueueing it a second time. An interrupted job does not depend
    on this switch: the boot resume step re-queues the same row before this
    backlog runs, with or without `app.auto_backlog` (issue #622). A finished
    file is not re-encoded either, because the encode job consults the
    database and skips what it already recorded.

    Args:
        state (AppState): The app state (queue and validated roots).
        roots (list[Path]): The allowlisted folders to scan.
        enabled (bool): False when `app.auto_backlog` is off (the default).
        output_dir (Path | None): Where the encodes go (issue #775, from
            `$SHRINKRAY_WATCH_OUTPUT`), or None to encode in place. Rides
            the encode job's payload: without it the job stages inside the
            library, which a read-only mount refuses. The payload's paths
            are the roots, so the job builds its output layout from them
            without a separate roots key.

    Returns:
        list[str]: The enqueued job kinds, empty when disabled or when an
        identical backlog is already queued.
    """
    if not enabled or not roots:
        return []
    payload: dict = {"paths": [str(root) for root in roots]}
    encode_payload: dict = {**payload, "quality": True}
    if output_dir is not None:
        # only the encode job stages (issue #775): the scan and plan read
        # paths/quality and ignore the key, so their payloads - and the
        # restart dedupe's keys - stay free of it
        encode_payload["output_dir"] = str(output_dir)
    jobs = [
        Job(kind=JobKind.SCAN, payload=payload),
        Job(kind=JobKind.PLAN, payload={**payload, "quality": True}),
        Job(kind=JobKind.ENCODE, payload=encode_payload),
    ]
    # issue #626: a restart must not stack a second identical triple beside the
    # one the queue just restored from the database. The comparison reads the
    # persisted queue (queued AND running rows; the boot backlog runs before
    # the worker starts, issue #774 round 11, so a restored job is still
    # queued here) keyed on kind and payload (the payload is serialized for a
    # hashable key; sort_keys makes the comparison order-independent). A start
    # whose roots changed leaves the old queued triple in place: it covers the
    # roots it names.
    pending_keys = {
        (job.kind, json.dumps(job.payload, sort_keys=True)) for job in state.queue.queued_jobs()
    }
    enqueued: list[str] = []
    kept: list[str] = []
    for job in jobs:
        if (job.kind, json.dumps(job.payload, sort_keys=True)) in pending_keys:
            kept.append(job.kind.value)
        else:
            state.queue.enqueue(job)
            enqueued.append(job.kind.value)
    if enqueued and kept:
        log(
            f"Startup backlog: enqueued {', '.join(enqueued)}; "
            f"kept {', '.join(kept)} (already queued)."
        )
    elif kept:
        log(f"Startup backlog: kept {', '.join(kept)} (already queued); nothing enqueued.")
    else:
        log(
            "Startup backlog enqueued: scan -> plan -> encode over "
            f"{len(roots)} root{'s' if len(roots) != 1 else ''}."
        )
    return enqueued
