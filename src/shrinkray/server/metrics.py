"""The Prometheus text exposition format for the resident app (issue #168).

ShrinkRay is an observable source, not its own sink: this module renders the
numbers, and the operator points their own Prometheus/Grafana at `/metrics`. The
format is hand-rolled because the metric set below is small and fixed - a comment
plus `name value` lines per family - so `prometheus-client` would be a dependency
bought for a handful of string concatenations.

Nothing here measures a video. Every value is a query over state that already exists
(the jobs table, the encodes table, the catalog), the free space on the filesystem
conversions are written to, or whether a retained original is still on disk, which is
what keeps this surface from changing what an encode does.
"""

import shutil
import sqlite3
from pathlib import Path

from shrinkray.service import ENDED_BEFORE_OUTPUT, RetainedState

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_STATES = ("queued", "running", "done", "failed", "cancelled", "interrupted")


def _family(name: str, kind: str, help_text: str, samples: list[str]) -> list[str]:
    return [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}", *samples]


def render_metrics(
    connection: sqlite3.Connection,
    disk_root: Path | None = None,
    liveness: dict[str, int] | None = None,
    retained: list[RetainedState] | None = None,
) -> str:
    """Renders the exposition body for `/metrics`.

    A `gauge` is used for every count that can fall as well as rise - the job
    state counts, because `_prune_history` deletes terminated rows, and the
    retained totals, because the operator removes originals by hand. Only the two
    never-deleted aggregates are counters.

    Args:
        connection (sqlite3.Connection): The app's database connection.
        disk_root (Path | None): The folder whose filesystem the disk-free
            gauge reports on - the output folder when conversions are written
            elsewhere, otherwise a watched library folder. None omits the
            gauge rather than reporting a misleading zero.
        liveness (dict[str, int] | None): The worker's and the watcher's
            liveness, the pause and the boot window as 0/1 samples
            ("worker", "watcher", "paused", "starting"; issue #773), from the
            app state. None omits the
            families rather than reporting a misleading zero.
        retained (list[RetainedState] | None): The retained ledger checked
            against the disk (`service.retained_states`), which the caller
            does outside the database lock. None omits the families.

    Returns:
        str: The exposition text, newline-terminated.
    """
    out: list[str] = []

    by_state = {
        row["state"]: row["n"]
        for row in connection.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")
    }
    out += _family(
        "shrinkray_jobs",
        "gauge",
        "Jobs currently recorded, by lifecycle state.",
        [f'shrinkray_jobs{{state="{st}"}} {by_state.get(st, 0)}' for st in _STATES],
    )

    by_kind = {
        row["kind"]: row["n"]
        for row in connection.execute("SELECT kind, COUNT(*) AS n FROM jobs GROUP BY kind")
    }
    out += _family(
        "shrinkray_jobs_by_kind",
        "gauge",
        "Jobs currently recorded, by kind.",
        [f'shrinkray_jobs_by_kind{{kind="{k}"}} {by_kind[k]}' for k in sorted(by_kind)],
    )

    out += _family(
        "shrinkray_queue_depth",
        "gauge",
        "Jobs waiting for the worker.",
        [f"shrinkray_queue_depth {by_state.get('queued', 0)}"],
    )
    out += _family(
        "shrinkray_job_running",
        "gauge",
        "1 while a job is executing, 0 when the worker is idle.",
        [f"shrinkray_job_running {1 if by_state.get('running', 0) else 0}"],
    )

    if liveness is not None:
        out += _family(
            "shrinkray_starting",
            "gauge",
            "1 while the boot's interrupted-swap recovery walk holds the job worker"
            " and the watcher back; worker_up and watcher_up read 0 then without a"
            " failure (issue #773).",
            [f"shrinkray_starting {liveness['starting']}"],
        )
        out += _family(
            "shrinkray_worker_up",
            "gauge",
            "1 while the job worker thread runs and has not given up (issue #773).",
            [f"shrinkray_worker_up {liveness['worker']}"],
        )
        out += _family(
            "shrinkray_watcher_up",
            "gauge",
            "1 while the watch loop's thread runs (issue #773).",
            [f"shrinkray_watcher_up {liveness['watcher']}"],
        )
        out += _family(
            "shrinkray_paused",
            "gauge",
            "1 while new jobs are held back - the operator's pause flag or a"
            " running manual encode (issue #250).",
            [f"shrinkray_paused {liveness['paused']}"],
        )

    encodes = connection.execute(
        "SELECT COUNT(*) AS n FROM encodes WHERE outcome = 'applied'"
    ).fetchone()["n"]
    out += _family(
        "shrinkray_encodes_total",
        "gauge",
        "Encodes applied to the library (encode rows are never pruned; a"
        " discarded attempt is not an encode - issue #625). The value can"
        " FALL when a recorded encode's swap is declined.",
        [f"shrinkray_encodes_total {encodes}"],
    )

    # without the encodes that wait for their move, or were killed before it:
    # they can still be applied, and a counter must not fall
    discarded = connection.execute(
        "SELECT COUNT(*) AS n FROM encodes WHERE outcome = 'discarded' AND outcome_reason IS NOT ?",
        (ENDED_BEFORE_OUTPUT,),
    ).fetchone()["n"]
    out += _family(
        "shrinkray_encodes_discarded_total",
        "counter",
        "Measured encodes whose swap or move to the output path was declined (issue #625).",
        [f"shrinkray_encodes_discarded_total {discarded}"],
    )

    reclaimed = connection.execute(
        "SELECT COALESCE(SUM(input_size - output_size), 0) AS b FROM encodes"
        " WHERE outcome = 'applied' AND EXISTS ("
        "SELECT 1 FROM files f WHERE f.id = encodes.file_id"
        " AND f.missing_scans = 0"
        " AND (encodes.output_file IS NULL OR encodes.output_file != f.path"
        " OR f.size = encodes.output_size))"
    ).fetchone()["b"]
    out += _family(
        "shrinkray_bytes_reclaimed_total",
        "gauge",
        "Bytes the applied encodes saved that the library's records still"
        " corroborate (issue #647: an in-place encode counts while the"
        " file's size matches the record and the file is not missing; an"
        " output-dir encode counts - its artifact lives outside the library"
        " and is not verifiable from the database; a legacy row with no"
        " path claim counts; issue #625: a discarded"
        " attempt reclaims nothing). The value can FALL on a decline or a"
        " restore.",
        [f"shrinkray_bytes_reclaimed_total {int(reclaimed)}"],
    )

    stalled = connection.execute(
        """
        SELECT COUNT(*) AS n
        FROM jobs, json_each(jobs.result, '$.outcomes')
        WHERE json_extract(json_each.value, '$.error') LIKE 'stalled%'
        """
    ).fetchone()["n"]
    out += _family(
        "shrinkray_encodes_stalled_total",
        "counter",
        "Encodes the stall watchdog terminated (a hung child, never retried).",
        [f"shrinkray_encodes_stalled_total {stalled}"],
    )

    if retained is not None:
        held = [state.size for state in retained if state.status == "held"]
        for name, help_text, value in (
            (
                "shrinkray_retained_originals",
                "Originals a verified swap kept that are still on disk; the operator reclaims them.",
                len(held),
            ),
            (
                "shrinkray_retained_bytes",
                "Bytes held by those retained originals.",
                sum(held),
            ),
        ):
            out += _family(name, "gauge", help_text, _retained_sample(name, value, retained))

    files = connection.execute("SELECT COUNT(*) AS n FROM files").fetchone()["n"]
    out += _family(
        "shrinkray_library_files",
        "gauge",
        "Files in the catalog.",
        [f"shrinkray_library_files {files}"],
    )

    if disk_root is not None:
        out += _family(
            "shrinkray_disk_free_bytes",
            "gauge",
            "Free bytes on the filesystem conversions are written to.",
            _disk_free_sample(disk_root),
        )

    return "\n".join(out) + "\n"


def _retained_sample(name: str, value: int, retained: list[RetainedState]) -> list[str]:
    """Renders a retained gauge's sample, omitting it when an original is unchecked.

    A folder that cannot be read must not lower the number: that reads as space
    the operator reclaimed (issue #790). The family header stays, as for the
    disk-free gauge.

    Args:
        name (str): The gauge.
        value (int): Its value over the originals that are on disk.
        retained (list[RetainedState]): Every ledger row's state.

    Returns:
        list[str]: One sample line, or a comment explaining the omission.
    """
    errors = [state.error for state in retained if state.status == "unchecked"]
    if errors:
        return [
            f"# retained originals unavailable: {len(errors)} ledger row(s) could not be "
            f"checked ({errors[0]})"
        ]
    return [f"{name} {value}"]


def _disk_free_sample(root: Path) -> list[str]:
    """Renders the disk-free sample, omitting it when the filesystem cannot be read.

    An unreadable filesystem (an offline network share) must not be reported as
    zero free space: that reads as a full disk and would page an operator over a
    mount that is merely absent. The family header stays, the sample does not.

    Args:
        root (Path): The folder whose filesystem to measure.

    Returns:
        list[str]: One sample line, or a comment explaining the omission.
    """
    try:
        free = shutil.disk_usage(root).free
    except OSError as e:
        return [f"# disk free unavailable: {e}"]
    return [f"shrinkray_disk_free_bytes {free}"]
