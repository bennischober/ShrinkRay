"""The Prometheus text exposition format for the resident app (issue #168).

ShrinkRay is an observable source, not its own sink: this module renders the
numbers, and the operator points their own Prometheus/Grafana at `/metrics`. The
format is hand-rolled because the metric set below is small and fixed - a comment
plus `name value` lines per family - so `prometheus-client` would be a dependency
bought for a handful of string concatenations.

Nothing here measures anything new. Every value is a query over state that already
exists (the jobs table, the encodes table, the retained ledger, the catalog), which
is what keeps this surface from changing what an encode does.
"""

import os
import shutil
import sqlite3
from pathlib import Path

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_STATES = ("queued", "running", "done", "failed", "cancelled", "interrupted")


def _family(name: str, kind: str, help_text: str, samples: list[str]) -> list[str]:
    return [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}", *samples]


def render_metrics(
    connection: sqlite3.Connection,
    library_root: Path | None = None,
    liveness: dict[str, int] | None = None,
) -> str:
    """Renders the exposition body for `/metrics`.

    A `gauge` is used for every count that can fall as well as rise - the job
    state counts, because `_prune_history` deletes terminated rows, and the
    retained totals, because the operator removes originals by hand. Only the two
    never-deleted aggregates are counters.

    Args:
        connection (sqlite3.Connection): The app's database connection.
        library_root (Path | None): The filesystem the disk-free gauge reports
            on. None omits the gauge rather than reporting a misleading zero.
        liveness (dict[str, int] | None): The worker's and the watcher's
            liveness, the pause and the boot window as 0/1 samples
            ("worker", "watcher", "paused", "starting"; issue #773), from the
            app state. None omits the
            families rather than reporting a misleading zero.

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

    discarded = connection.execute(
        "SELECT COUNT(*) AS n FROM encodes WHERE outcome = 'discarded'"
    ).fetchone()["n"]
    out += _family(
        "shrinkray_encodes_discarded_total",
        "counter",
        "Measured encodes whose swap was declined (issue #625).",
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

    retained_rows = connection.execute("SELECT retained_path, size_before FROM retained").fetchall()
    retained_on_disk, unreadable = _retained_on_disk(retained_rows)
    if not unreadable:
        out += _family(
            "shrinkray_retained_originals",
            "gauge",
            "Originals a verified swap kept that the disk still holds; the operator"
            " reclaims them (issue #790: a row without its file no longer counts).",
            [f"shrinkray_retained_originals {len(retained_on_disk)}"],
        )
        out += _family(
            "shrinkray_retained_bytes",
            "gauge",
            "Bytes held by those retained originals.",
            [
                "shrinkray_retained_bytes "
                f"{sum(int(row['size_before']) for row in retained_on_disk)}"
            ],
        )

    files = connection.execute("SELECT COUNT(*) AS n FROM files").fetchone()["n"]
    out += _family(
        "shrinkray_library_files",
        "gauge",
        "Files in the catalog.",
        [f"shrinkray_library_files {files}"],
    )

    if library_root is not None:
        out += _family(
            "shrinkray_disk_free_bytes",
            "gauge",
            "Free bytes on the library filesystem.",
            _disk_free_sample(library_root),
        )

    return "\n".join(out) + "\n"


def _retained_on_disk(rows: list[sqlite3.Row]) -> tuple[list[sqlite3.Row], bool]:
    """Splits the retained ledger rows into those whose file still exists and the rest.

    Args:
        rows (list[sqlite3.Row]): The ledger rows.

    Returns:
        tuple[list[sqlite3.Row], bool]: The rows whose retained_path still
            exists, and whether a stat failed with an error other than a
            missing file - an unreadable media mount. The caller omits the
            gauges then: every row would read as missing and the gauges would
            report a misleading zero (issue #790, the disk-free gauge's rule).
    """
    existing: list[sqlite3.Row] = []
    unreadable = False
    for row in rows:
        try:
            os.stat(row["retained_path"])
        except FileNotFoundError:
            continue
        except OSError:
            unreadable = True
            continue
        existing.append(row)
    return existing, unreadable


def _disk_free_sample(library_root: Path) -> list[str]:
    """Renders the disk-free sample, omitting it when the filesystem cannot be read.

    An unreadable filesystem (an offline network share) must not be reported as
    zero free space: that reads as a full disk and would page an operator over a
    mount that is merely absent. The family header stays, the sample does not.

    Args:
        library_root (Path): The filesystem to measure.

    Returns:
        list[str]: One sample line, or a comment explaining the omission.
    """
    try:
        free = shutil.disk_usage(library_root).free
    except OSError as e:
        return [f"# disk free unavailable: {e}"]
    return [f"shrinkray_disk_free_bytes {free}"]
