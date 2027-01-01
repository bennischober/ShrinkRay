"""plan: the stored plan's persisted shape (issue #97 phase 3, seam 4).

Moved verbatim from quality.py: the readers that rebuild a stored plan
row into live objects (the crop rect, the probe list, the fingerprint
lookup). plan_quality itself moves with the pipeline seam (it returns
QualityResult, which lands in pipeline).
"""

import json
import shutil
import sqlite3
import stat
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from shrinkray.config import (
    DEFAULT_ENCODER_PRESET,
    DEFAULT_MIN_SOURCE_HEIGHT,
    DEFAULT_MIN_SOURCE_WIDTH,
)
from shrinkray.engine.crop import (
    DEFAULT_CROP_SAMPLE_COUNT,
    crop_bars_or_fallback,
    detect_crop_rect,
    detect_crop_summary_cached,
)
from shrinkray.engine.encoders import (
    DEFAULT_ENCODER,
    encoder_for,
)
from shrinkray.engine.identity import (
    RunIdentity,
    capture_run_identity,
    ensure_unchanged,
    probe_scratch_prefix,
)
from shrinkray.engine.progress import event as progress_event
from shrinkray.engine.progress import file_state
from shrinkray.engine.samples import (
    DEFAULT_SAMPLE_COUNT,
    DEFAULT_SAMPLE_EVERY,
    DEFAULT_SAMPLE_SECONDS,
    ProgressCallback,
    extract_samples,
)
from shrinkray.engine.search import (
    DEFAULT_CRF_RANGE,
    DEFAULT_TARGET_VMAF,
    VMAF_STATISTIC,
    SampleProbe,
    best_probe,
    find_optimal_crf_and_skip,
    probe_measured_at,
    probe_source,
    sample_count_for,
    target_unreachable,
    unreachable_skip_text,
)
from shrinkray.logger import log, log_error
from shrinkray.tools.ffprobe import (
    StreamSizeBreakdown,
    get_data,
    probe_duration_seconds,
    stream_size_breakdown,
)
from shrinkray.tools.handbrake import HANDBRAKE_BINARY, find_handbrake
from shrinkray.tools.process import Cancelled
from shrinkray.tools.vmaf import vmaf_recipe

# the codec gate: which source codecs are candidates at all (issue #21).
# One whitelist, spelled out: an operator's config extends it (candidate_codecs),
# never replaces it - the product rules, not the config file, own the floor.
# VP9 is newer than H.264 in every sense that matters here (efficiency, decoder
# support) and was excluded only because the old two-list shape predates the
# decision that made this a whitelist (issue #233).
# av1 is NOT a candidate (issue #650, the maintainer's decision
# 2026-11-14): AV1 is the output format and never a source - ShrinkRay must
# never re-encode its own output, and third-party AV1 files are excluded by
# the same rule (the docs' "Exclude AV1" option). The config cannot re-add
# it: the candidate_codecs validator rejects av1 at load.
SOURCE_CODECS = ("h264", "hevc", "vp9")
CANDIDATE_CODECS = SOURCE_CODECS

# files shorter than this are not treated as encodable movies
MIN_ENCODE_SECONDS = 90.0

# the skip reason for a restored original the operator explicitly kept (issue
# #776): it is left alone until its bytes change, in plan and encode alike
KEPT_ORIGINAL_REASON = "operator kept original"
# a database that exists for the keep lookup but cannot be read: the file is
# left alone and reported, never encoded on a failed lookup (invariant 5)
KEPT_ORIGINAL_UNREADABLE_REASON = "kept-original check failed"
KEPT_ORIGINAL_ERROR = (
    "the operator kept the original of this file; ShrinkRay leaves it alone until its bytes change"
)
KEPT_ORIGINAL_UNREADABLE_ERROR = (
    "the kept-original record could not be read; "
    "ShrinkRay leaves the file alone until the database can be checked"
)


def kept_original_error(reason: str) -> str:
    """Returns the result error text for a kept-original skip reason.

    Args:
        reason (str): The skip reason returned by `kept_original_skip`.

    Returns:
        str: The operator-facing explanation.
    """
    if reason == KEPT_ORIGINAL_REASON:
        return KEPT_ORIGINAL_ERROR
    return KEPT_ORIGINAL_UNREADABLE_ERROR


def _database_file_present(path: Path) -> bool:
    """Whether a regular database file stands at a path.

    True for a regular file; False when no regular file stands at the path
    (nothing is there, or a non-regular entry such as a directory or FIFO).
    Only absence (ENOENT/ENOTDIR) is treated as a missing path. Any other stat
    error - an unreadable folder, a stale network handle - propagates so the
    keep lookup fails closed instead of reading the database as absent
    (issue #1036).

    Args:
        path (Path): The database path to inspect.

    Returns:
        bool: True for a regular file, False when no regular file stands at
            the path (nothing there, or a non-regular entry).

    Raises:
        OSError: When the path cannot be inspected for a reason other than
            absence.
        ValueError: When the path cannot be represented as a system path
            (for example an embedded NUL).
    """
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISREG(mode)


def _instance_kept_db() -> Path | None:
    """Returns the instance database the keep lookup may read, when it exists.

    A stateless run creates no database, but a restore records its keep in the
    instance database - the folder of `$SHRINKRAY_CONFIG`, else `metadata.db` in
    the working directory, the way `retained` and `doctor` resolve it. The
    lookup is read-only; an absent database is simply no record.

    Returns:
        Path | None: The existing instance database, or None when none is
            there.

    Raises:
        OSError: When the database path cannot be inspected for a reason other
            than absence.
        ValueError: When the database path cannot be represented as a system
            path.
    """
    from shrinkray.engine.pause import state_dir_for_cli

    state_dir = state_dir_for_cli(None)
    candidate = state_dir / "metadata.db" if state_dir is not None else Path("metadata.db")
    return candidate if _database_file_present(candidate) else None


def kept_original_skip(input_file: Path, db_file: Path | None) -> str | None:
    """Returns the kept-original skip reason while the file's bytes match one.

    An explicit `db_file` is used when a regular file exists there (opened
    with schema setup as before). Without one the run creates and writes no
    database, but an existing instance database is still consulted read-only
    for a keep recorded by `shrinkray retained restore`. A missing path
    (ENOENT/ENOTDIR) or a non-regular entry at the database name is no record;
    a database that cannot be inspected (any other stat error, or an
    unrepresentable path) or read is logged and reported as
    KEPT_ORIGINAL_UNREADABLE_REASON: the file is left alone (invariant 5)
    rather than encoded on a failed lookup.

    Args:
        input_file (Path): The movie file being decided.
        db_file (Path | None): The database file; None for a stateless run.

    Returns:
        str | None: KEPT_ORIGINAL_REASON when the operator kept these bytes,
            KEPT_ORIGINAL_UNREADABLE_REASON when the record could not be read,
            otherwise None.
    """
    from shrinkray import db as _db

    if db_file is not None:
        try:
            present = _database_file_present(db_file)
        except (OSError, ValueError) as e:
            log_error(
                f"Looking up whether '{_db.escaped_text(input_file.name)}' is a kept original "
                f"failed: {e} => leaving the file alone until the database can be checked."
            )
            return KEPT_ORIGINAL_UNREADABLE_REASON
        if not present:
            return None
        connection = None
        try:
            connection = _db.connect(db_file)
            if _db.kept_original_active(connection, input_file) is not None:
                return KEPT_ORIGINAL_REASON
        except (OSError, sqlite3.Error) as e:
            log_error(
                f"Looking up whether '{_db.escaped_text(input_file.name)}' is a kept original "
                f"failed: {e} => leaving the file alone until the database can be checked."
            )
            return KEPT_ORIGINAL_UNREADABLE_REASON
        finally:
            if connection is not None:
                connection.close()
        return None
    try:
        lookup = _instance_kept_db()
    except (OSError, ValueError) as e:
        log_error(
            f"Looking up whether '{_db.escaped_text(input_file.name)}' is a kept original "
            f"failed: {e} => leaving the file alone until the database can be checked."
        )
        return KEPT_ORIGINAL_UNREADABLE_REASON
    if lookup is None:
        return None
    try:
        if _db.kept_original_active_in(lookup, input_file):
            return KEPT_ORIGINAL_REASON
    except (OSError, sqlite3.Error) as e:
        log_error(
            f"Looking up whether '{_db.escaped_text(input_file.name)}' is a kept original "
            f"in '{_db.escaped_text(str(lookup))}' failed: {e}"
            " => leaving the file alone until the database can be checked."
        )
        return KEPT_ORIGINAL_UNREADABLE_REASON
    return None


def _plan_crop(plan: sqlite3.Row) -> tuple[int, int, int, int] | None:
    """Parses a stored plan's crop rect ('top,bottom,left,right').

    Args:
        plan (sqlite3.Row): The plan row.

    Returns:
        tuple[int, int, int, int] | None: The crop rect, or None.
    """
    raw = plan["crop"]
    if not raw:
        return None
    parts = [int(v) for v in str(raw).split(",")]
    if len(parts) != 4:
        return None
    return (parts[0], parts[1], parts[2], parts[3])


def encode_fingerprint(
    identity: RunIdentity,
    *,
    crf: int,
    encoder: str,
    encoder_preset: str,
    crop: tuple[int, int, int, int] | None,
    audio_languages: list[str] | None,
    subtitle_languages: list[str] | None,
) -> str:
    """Names everything that shapes the final encode's output, to be compared.

    An encode that did not shrink its file says nothing about an encode of other
    bytes, or with another speed preset, crop or set of tracks (issue #780). The
    thread limit is left out, as in the plan's fingerprint.

    Args:
        identity (RunIdentity): The source's size and modification time.
        crf (int): The CRF quality value.
        encoder (str): The video encoder.
        encoder_preset (str): The final encode's speed preset.
        crop (tuple | None): The crop bars; None keeps the frame.
        audio_languages (list | None): The languages kept; None or empty keeps all.
        subtitle_languages (list | None): Same, for subtitle tracks.

    Returns:
        str: The fingerprint as JSON.
    """
    return json.dumps(
        {
            "size": identity.size,
            "mtime": identity.mtime,
            "crf": crf,
            "encoder": encoder,
            "encoder_preset": encoder_preset,
            "crop": crop,
            "audio_languages": audio_languages or [],
            "subtitle_languages": subtitle_languages or [],
        }
    )


def _plan_probes(plan: sqlite3.Row) -> list[SampleProbe]:
    """Restores a stored plan's probe list from its JSON column.

    Args:
        plan (sqlite3.Row): The plan row.

    Returns:
        list[SampleProbe]: The probes that backed the plan's decision.
    """
    try:
        pairs = json.loads(plan["probes"] or "[]")
    except (TypeError, ValueError):
        return []
    probes: list[SampleProbe] = []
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
                SampleProbe(
                    crf=int(crf),
                    vmaf=float(vmaf),
                    cached=bool(cached),
                    measured_at=None if measured_at is None else str(measured_at),
                )
            )
        except (TypeError, ValueError, IndexError):
            continue
    return probes


def _lookup_plan(
    db_file: Path,
    input_file: Path,
    *,
    encoder: str,
    encoder_preset: str,
    target_vmaf: float,
    crf_range: tuple[int, int],
    sample_count: int,
    sample_seconds: float,
    crop_sample_count: int = DEFAULT_CROP_SAMPLE_COUNT,
    vmaf_recipe: str = "",
    min_saving_percent: int = 0,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> sqlite3.Row | None:
    """Consults the plan cache for a valid plan of this movie+settings.

    Opens a short-lived read connection (the engine stays connection-free;
    db_file already locates the logs dir, so it already knows the db).
    Any mismatch, missing file row or vanished movie returns None — the
    caller re-probes, never guesses. So does a database that cannot be
    opened or read (logged): the plan cache only saves time.

    Args:
        db_file (Path): The database file.
        input_file (Path): The movie to encode.
        encoder (str): The pending encode's effective encoder.
        encoder_preset (str): The pending encode's preset.
        target_vmaf (float): The encode's target VMAF.
        min_saving_percent (int): The pending encode's minimum-saving
            threshold (issue #316).
        crf_range (tuple[int, int]): The encode's CRF range.
        sample_count (int): The pending encode's sample count.
        sample_seconds (float): The pending encode's sample length.
        crop_sample_count (int): The pending encode's crop sample count.
        vmaf_recipe (str): The crop-independent part of the measurement
            recipe (`VmafRecipe.fingerprint`, issue #308). A stored plan
            without one never matches (`db.get_valid_plan`).
        audio_languages (list[str] | None): The configured audio language
            filter (fingerprint, issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.

    Returns:
        sqlite3.Row | None: The valid plan row, or None.
    """
    from shrinkray import db as _db

    if not input_file.is_file():
        return None
    connection: sqlite3.Connection | None = None
    try:
        connection = _db.connect(db_file)
        return _db.get_valid_plan(
            connection,
            input_file,
            encoder=encoder,
            encoder_preset=encoder_preset,
            target_vmaf=target_vmaf,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            crop_sample_count=crop_sample_count,
            vmaf_statistic=VMAF_STATISTIC,
            vmaf_recipe=vmaf_recipe,
            min_saving_percent=min_saving_percent,
            audio_languages=audio_languages,
            subtitle_languages=subtitle_languages,
        )
    except (OSError, sqlite3.Error) as e:
        # a damaged or unopenable metadata.db must not stop the job: no
        # reuse, the caller probes (issue #507, the #486 rule)
        log(f"The plan cache is unavailable ({e}); probing instead of reusing a plan.")
        return None
    finally:
        if connection is not None:
            connection.close()


def source_codec(movie: Path) -> str | None:
    """Reads the source's video codec name for the codec gate.

    The value is ffprobe's own codec_name (h264, hevc, mpeg2video, vc1,
    av1, ...), so the gate compares against what ffprobe reports rather
    than a normalized spelling.

    Returns None when the codec cannot be determined, so the gate can treat
    "unknown" as "do not skip": an unreadable codec must never silently
    exclude a file the operator expected to be considered.

    Args:
        movie (Path): The movie file.

    Returns:
        str | None: The video stream's codec name, or None.
    """
    from shrinkray.config import load_config

    try:
        data = get_data(movie, load_config())
    except (RuntimeError, OSError, ValueError):
        return None
    codec = data.get("codec")
    if codec is None:
        return None
    return str(codec)


def _source_dimensions(movie: Path) -> dict | None:
    """Reads the source's width/height once, for both resolution helpers.

    Args:
        movie (Path): The movie file.

    Returns:
        dict | None: The dimensions dict ("width"/"height" keys), or None
            when the probe fails.
    """
    from shrinkray.config import load_config

    try:
        data = get_data(movie, load_config())
    except (RuntimeError, OSError, ValueError):
        return None
    dimensions = data.get("dimensions") or {}
    return dimensions or None


def is_1080p_class(
    width: int | None,
    height: int | None,
    min_width: int | None = None,
    min_height: int | None = None,
) -> bool:
    """Decides whether a resolution is at least the 1080p class (issue #233).

    The product rule is "1080p", not "1080 tall": a 2.39:1 scope film is a
    1080p-class master at 1920x800, and a height-only floor skipped exactly
    the widescreen sources this tool exists to shrink. Either dimension at
    class size qualifies. The floors default to the product's (1920/1080) and
    may be raised by a caller; they can never be lowered below it, which the
    config validators enforce and this signature cannot bypass.

    Args:
        width (int | None): The source's width in pixels (None when unknown).
        height (int | None): The source's height in pixels (None when unknown).
        min_width (int | None): The width floor to apply (None: the product's).
        min_height (int | None): The height floor to apply (None: the product's).

    Returns:
        bool: True when either dimension meets the class floor.
    """
    width_floor = (
        DEFAULT_MIN_SOURCE_WIDTH if min_width is None else max(min_width, DEFAULT_MIN_SOURCE_WIDTH)
    )
    height_floor = (
        DEFAULT_MIN_SOURCE_HEIGHT
        if min_height is None
        else max(min_height, DEFAULT_MIN_SOURCE_HEIGHT)
    )
    if width is not None and width >= width_floor:
        return True
    return height is not None and height >= height_floor


def is_hdr_file(movie: Path) -> bool:
    """Checks whether a movie file is HDR.

    Reuses the scan's detection (media.get_data computes the hdr flag from
    the code-fixed transfer set, issue #518) so both paths always agree.

    Args:
        movie (Path): The movie file.

    Returns:
        bool: True if the video stream is detected as HDR.
    """
    from shrinkray.config import load_config

    try:
        data = get_data(movie, load_config())
    except (RuntimeError, OSError, ValueError):
        return False
    return bool(data.get("hdr"))


def source_bit_depth(movie: Path) -> int | None:
    """Reads the source's bit depth for the encoder choice (issue #234).

    Reuses the scan's probe (get_data computes bit_depth from
    bits_per_raw_sample / pix_fmt) so both paths always agree. None when
    the depth cannot be determined — the encoder choice then falls back to
    the HDR answer instead of silently truncating an unreadable depth.

    Args:
        movie (Path): The movie file.

    Returns:
        int | None: The video stream's bit depth, or None.
    """
    from shrinkray.config import load_config

    try:
        data = get_data(movie, load_config())
    except (RuntimeError, OSError, ValueError):
        return None
    return data.get("bit_depth")


@dataclass
class QualityResult:
    """Result of a quality-optimized encode.

    Attributes:
        input (Path): The input file.
        output (Path): The output file.
        success (bool): True if the encode succeeded.
        target_vmaf (float): The effective VMAF quality floor that was met:
            the requested one.
        min_saving_percent (int): The minimum-saving threshold the verdict
            was decided under (issue #316; part of the plan fingerprint).
        chosen_crf (int | None): The CRF selected by the bisect.
        achieved_vmaf (float | None): The mean per-sample VMAF measured at
            the chosen CRF (None if no probe was possible). Not the worst
            window: a mean is robust against a single pathological sample,
            which is why the decision statistic is the mean (issue #15).
        probes (list[SampleProbe]): All CRF probes performed during the search.
        input_size (int): Size of the input file in bytes.
        output_size (int): Size of the output file in bytes.
        tested_size (int | None): The output size the search measured at the
            chosen CRF when the film was left alone after a test (issue #946).
            None when no size at a quality-passing CRF was measured (a gate
            skip, an unreachable search, or the top-of-range growth probe).
        error (str | None): The error message if the encode failed.
        input_bit_depth (int | None): The source's bit depth (issue #234).
        input_mtime (float | None): The run-start st_mtime (issue #436): the
            plan fingerprint commits from the stat the run DECIDED about,
            not a commit-time re-read; None when the caller carries none
            (a result built outside the engine's capture).
        encode_fingerprint (str | None): What the finished encode was made
            from and with (`encode_fingerprint`), when its size is the reason of the skip.
        audio_languages (list[str] | None): The audio language filter the
            decision was made under (None/empty keeps every track); part of
            the plan fingerprint (issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.
        best_probe_crf (int | None): On a `target unreachable` skip, the CRF
            of the probe with the highest measured VMAF, built from the probes
            list (issue #820).
        best_probe_vmaf (float | None): The recorded VMAF of that best probe.
    """

    input: Path
    output: Path
    success: bool
    target_vmaf: float = DEFAULT_TARGET_VMAF
    min_saving_percent: int = 0
    chosen_crf: int | None = None
    achieved_vmaf: float | None = None
    probes: list[SampleProbe] = field(default_factory=list)
    input_size: int = 0
    output_size: int = 0
    tested_size: int | None = None
    error: str | None = None
    skipped_reason: str | None = None
    encoder_preset: str | None = None
    probe_encoder_preset: str | None = None
    encode_seconds: float | None = None
    probe_seconds: float | None = None
    hdr: bool = False
    tool_versions: str | None = None
    input_mtime: float | None = None
    input_width: int | None = None
    input_height: int | None = None
    input_codec: str | None = None
    input_duration: float | None = None
    input_bitrate: float | None = None
    output_bitrate: float | None = None
    input_bit_depth: int | None = None
    # the probing pipeline's effective decision inputs (fingerprint of a
    # stored plan): the effective values the decision was made against
    crop: tuple[int, int, int, int] | None = None
    crf_range: tuple[int, int] = DEFAULT_CRF_RANGE
    sample_count: int = DEFAULT_SAMPLE_COUNT
    sample_seconds: float = DEFAULT_SAMPLE_SECONDS
    crop_sample_count: int = DEFAULT_CROP_SAMPLE_COUNT
    # which aggregation produced achieved_vmaf: "mean" is the decision
    # statistic (issue #15), "min" marks a plan measured before it
    vmaf_statistic: str = "mean"
    # how the VMAF scores were measured (issue #308): model, scale, pixel
    # format and the recipe version. Part of the plan fingerprint, so
    # a changed measurement re-probes instead of reusing stored scores. None for
    # a plan that measured nothing (a gate skip).
    vmaf_recipe: str | None = None
    # provenance of the CRF decision ('plan' when reused from a stored
    # plan, 'probe' when measured now, None when not applicable)
    crf_source: str | None = None
    plan_created_at: str | None = None
    # the encoder the decision was made against - one source of truth for
    # the record and the plan cache
    encoder: str = DEFAULT_ENCODER
    encode_fingerprint: str | None = None
    audio_languages: list[str] | None = None
    subtitle_languages: list[str] | None = None
    # set when the space check before the encode refused it (issue #923)
    disk_free_bytes: int | None = None
    disk_needed_bytes: int | None = None
    # a 'target unreachable' skip's measured facts, built from the probes
    # list (issue #820); None on every other outcome
    best_probe_crf: int | None = None
    best_probe_vmaf: float | None = None

    @property
    def saved_percent(self) -> float:
        """Percentage of disk space saved by the encode."""
        if self.input_size <= 0 or self.output_size <= 0:
            return 0.0
        return round((1 - self.output_size / self.input_size) * 100, 2)


@dataclass
class Decision:
    """The eligibility gates' verdict for one file (issue #602).

    A decision is the first stage of the per-file pipeline and a job kind of
    its own: nothing here measures or encodes, so the dashboard can show whether
    a file is a candidate before the expensive work starts.

    Attributes:
        input (Path): The file the decision is about.
        eligible (bool): True when every gate passed.
        skipped_reason (str | None): The gate that rejected the file, worded
            as plan_quality reported it before the split.
        error (str | None): The operator-facing explanation of a rejection.
        identity (RunIdentity | None): The run-start identity the search and
            the encode commit under (issue #436).
        hdr (bool): Whether the source carries an HDR transfer.
        encoder (str): The encoder the source's bit depth selects.
        duration (float | None): The probed duration in seconds.
        width (int | None): The probed width.
        height (int | None): The probed height.
        crf_range (tuple[int, int]): The search window the decision carries.
        sample_count (int): The sample count the decision carries.
        sample_seconds (float): The sample length the decision carries.
        bit_depth (int | None): The source's bit depth, the recipe's last
            input (issue #308), so the stored-plan lookup can rebuild it
            without probing again.
    """

    input: Path
    eligible: bool
    skipped_reason: str | None = None
    error: str | None = None
    identity: RunIdentity | None = None
    hdr: bool = False
    encoder: str = DEFAULT_ENCODER
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    crf_range: tuple[int, int] = DEFAULT_CRF_RANGE
    sample_count: int = DEFAULT_SAMPLE_COUNT
    sample_seconds: float = DEFAULT_SAMPLE_SECONDS
    bit_depth: int | None = None


def decide_quality(
    input_file: Path,
    crf_range: tuple[int, int] = DEFAULT_CRF_RANGE,
    sample_count: int | None = None,
    sample_seconds: float = DEFAULT_SAMPLE_SECONDS,
    sample_every: float | None = DEFAULT_SAMPLE_EVERY,
    min_source_height: int = DEFAULT_MIN_SOURCE_HEIGHT,
    min_source_width: int = DEFAULT_MIN_SOURCE_WIDTH,
    min_source_size_gb: float = 0.0,
    candidate_codecs: tuple[str, ...] = CANDIDATE_CODECS,
    db_file: Path | None = None,
) -> Decision:
    """Runs the eligibility gates for one file, measuring nothing.

    The first stage of the per-file pipeline and a job kind of its own (issue
    #602): it captures the run identity and applies the gates in their
    cheapest-first order - HDR transfer, duration, resolution class, size floor,
    codec whitelist. A rejecting gate returns the same skipped_reason and error
    text plan_quality reported before the split; an eligible file returns the
    identity and the probe metadata the search and the encode carry.

    Args:
        input_file (Path): The file to decide.
        crf_range (tuple[int, int]): The (lowest, highest) CRF the decision
            carries to the search.
        sample_count (int): The fixed sample count (None = derived from
            sample_every and the duration).
        sample_seconds (float): The length of each sample in seconds.
        sample_every (float | None): The sample density (None = the fixed
            count).
        min_source_height (int): Skip sources whose height AND width are both
            below these floors (issue #233: either dimension at class size
            qualifies).
        min_source_width (int): The width floor (see min_source_height).
        min_source_size_gb (float): Skip sources below this size (0 = off).
        candidate_codecs (tuple[str, ...]): Source codecs accepted beyond the
            product whitelist SOURCE_CODECS (issue #271).
        db_file (Path | None): The database file, used to look up whether the
            operator kept these bytes (issue #776; None checks an existing
            instance database read-only); None for a stateless run.

    Returns:
        Decision: eligible=False with the gate's reason, or eligible=True
            carrying the captured identity and the probe metadata.

    Raises:
        FileNotFoundError: If the input file does not exist.
    """
    if not input_file.is_file():
        raise FileNotFoundError(f"Input file '{input_file}' does not exist!")

    # the run's identity, captured ONCE before any gate or sample (issue
    # #436): every decision this run makes is about THESE bytes, and the
    # record-time rechecks below compare against this capture - not against
    # an ad hoc stat per stage
    identity = capture_run_identity(input_file)

    kept = kept_original_skip(input_file, db_file)
    if kept is not None:
        from shrinkray import db as _db

        log(f"Plan for '{_db.escaped_text(input_file.name)}': skip ({kept})")
        return Decision(
            input=input_file,
            eligible=False,
            error=kept_original_error(kept),
            skipped_reason=kept,
            identity=identity,
            crf_range=crf_range,
            sample_seconds=sample_seconds,
        )

    hdr = is_hdr_file(input_file)
    # The encoder follows the SOURCE's bit depth (issue #234): a 10-bit
    # SDR master keeps its depth. The choice runs for every file - the
    # skip result below still records it (issue #518). Captured once: the
    # recipe the stored-plan lookup rebuilds keys on it (issue #602).
    bit_depth = source_bit_depth(input_file)
    effective_encoder = encoder_for(bit_depth)

    duration = probe_duration_seconds(input_file)
    sample_count = sample_count_for(duration, sample_every, sample_count)
    if hdr:
        # the maintainer's decision (issue #340, 2026-10-31; issue #518): HDR
        # is not supported yet - the tone-mapped SDR measurement is not valid
        # for HDR (libvmaf's docs: an SDR model on HDR pictures "is not
        # meaningful"). Support returns with libvmaf's HDR models (#519).
        log(f"Plan for '{input_file.name}': skip (hdr not supported)")
        return Decision(
            input=input_file,
            eligible=False,
            error="HDR: not supported yet (no validated quality measurement); tracked in issue #519",
            skipped_reason="hdr not supported",
            identity=identity,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            hdr=hdr,
            encoder=effective_encoder,
        )
    if duration is not None and duration < MIN_ENCODE_SECONDS:
        # the plan's verdict line (issue #471): the decision exists in the
        # row and the dashboard, but docker logs must say it too
        log(f"Plan for '{input_file.name}': skip (too short)")
        # every return carries the run's identity (issue #436): a row that
        # commits a verdict must commit the facts of the bytes it decided
        # about, never a commit-time stat
        return Decision(
            input=input_file,
            eligible=False,
            error=f"duration {duration:.0f}s is below the {MIN_ENCODE_SECONDS:.0f}s minimum",
            skipped_reason="too short",
            identity=identity,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            hdr=hdr,
            encoder=effective_encoder,
        )

    dimensions = _source_dimensions(input_file)
    width = (dimensions or {}).get("width")
    height = (dimensions or {}).get("height")
    known_below_class = (width is not None or height is not None) and not is_1080p_class(
        width, height, min_width=min_source_width, min_height=min_source_height
    )
    if known_below_class:
        # at least one dimension was read and neither reaches the class floor;
        # an unreadable probe stays eligible (the "unknown is not a skip" rule).
        # The message names the caller's floors, not the product defaults: an
        # operator who raised them to 4K must read "4K" in the skip reason.
        shown = (
            f"{width}x{height}"
            if width is not None and height is not None
            else (f"width {width}px" if width is not None else f"height {height}px")
        )
        log(f"Plan for '{input_file.name}': skip (resolution too low)")
        return Decision(
            input=input_file,
            eligible=False,
            error=(
                f"resolution {shown} is below the {min_source_width}x"
                f"{min_source_height} 1080p class minimum "
                "(a lower-resolution source saves too little to be worth the probe)"
            ),
            skipped_reason="resolution too low",
            identity=identity,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            hdr=hdr,
            encoder=effective_encoder,
        )

    # the size gate is the cheapest of the remaining checks: it reads one
    # stat, and probe cost is roughly constant while the payoff scales with
    # the file's size
    size_gb = input_file.stat().st_size / (1024**3)
    if min_source_size_gb > 0 and size_gb < min_source_size_gb:
        log(f"Plan for '{input_file.name}': skip (below min size)")
        return Decision(
            input=input_file,
            eligible=False,
            error=(
                f"size {size_gb:.2f} GB is below the {min_source_size_gb:.2f} GB "
                "minimum (too little to save for the probe cost)"
            ),
            skipped_reason="below min size",
            identity=identity,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            hdr=hdr,
            encoder=effective_encoder,
        )

    # every eligible file is probed; whether to encode is decided by size
    # alone. The codec whitelist below is the only codec rule left: a source
    # codec outside it is never re-encoded, and the operator's config extends
    # the product list but never shrinks it (docs/encode-decision.md). An
    # unknown codec is probed, never excluded - an unreadable value must not
    # silently drop a file.
    codec = source_codec(input_file)

    allowed = allowed_codecs(candidate_codecs)
    if codec == "av1":
        # the output format is never a source (issue #650): a specific
        # reason, so the dashboard and the plan output say WHY this file is
        # skipped rather than a generic not-a-candidate
        log(f"Plan for '{input_file.name}': skip (already AV1 - the output format)")
        return Decision(
            input=input_file,
            eligible=False,
            error=(
                "AV1 is the output format and never a source (issue #650): "
                "re-encoding an AV1 source to AV1 buys no codec generation "
                "gain"
            ),
            skipped_reason="already AV1 (the output format)",
            identity=identity,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            hdr=hdr,
            encoder=effective_encoder,
        )
    if codec is not None and codec not in allowed:
        log(f"Plan for '{input_file.name}': skip (source codec not a candidate)")
        return Decision(
            input=input_file,
            eligible=False,
            error=(
                f"source codec '{codec}' is not in the candidate codec list "
                f"({', '.join(allowed)}) - a source outside it is "
                "never re-encoded"
            ),
            skipped_reason="source codec not a candidate",
            identity=identity,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            hdr=hdr,
            encoder=effective_encoder,
        )

    return Decision(
        input=input_file,
        eligible=True,
        identity=identity,
        hdr=hdr,
        encoder=effective_encoder,
        duration=duration,
        width=width,
        height=height,
        crf_range=crf_range,
        sample_count=sample_count,
        sample_seconds=sample_seconds,
        bit_depth=bit_depth,
    )


def skipped_result(decision: Decision, target_vmaf: float) -> QualityResult:
    """Rebuilds a rejecting decision as the result plan_quality returns.

    Args:
        decision (Decision): The rejecting decision.
        target_vmaf (float): The requested VMAF floor.

    Returns:
        QualityResult: success=False carrying the gate's reason.
    """
    identity = decision.identity
    assert identity is not None  # decide_quality captures it before every return
    return QualityResult(
        input=decision.input,
        output=decision.input,
        success=False,
        target_vmaf=target_vmaf,
        error=decision.error,
        skipped_reason=decision.skipped_reason,
        input_size=identity.size,
        input_mtime=identity.mtime,
        crf_range=decision.crf_range,
        sample_count=decision.sample_count,
        sample_seconds=decision.sample_seconds,
        hdr=decision.hdr,
        encoder=decision.encoder,
    )


def stored_plan_row(
    input_file: Path,
    decision: Decision,
    *,
    target_vmaf: float,
    min_saving_percent: int,
    probe_encoder_preset: str,
    crop_sample_count: int,
    db_file: Path | None,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> sqlite3.Row | None:
    """Reads the stored plan an eligible decision may reuse.

    The encode boundary and the resident search both consult this (issue #602):
    a valid stored plan means the measurement already ran for these bytes and
    these settings, so the search is not repeated. Any mismatch returns None
    and the caller measures, never guesses (the fingerprint rule lives in
    `db.get_valid_plan`).

    Args:
        input_file (Path): The eligible file.
        decision (Decision): The eligibility verdict (its width, height, bit
            depth and sample settings are the fingerprint inputs).
        target_vmaf (float): The encode's target VMAF.
        min_saving_percent (int): The encode's minimum-saving threshold.
        probe_encoder_preset (str): The probe preset the plan was measured
            with (the fingerprint keys on it, issue #22).
        crop_sample_count (int): The stored plan's crop sample count.
        db_file (Path | None): The database file (None = no cache).
        audio_languages (list[str] | None): The configured audio language
            filter (fingerprint, issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.

    Returns:
        sqlite3.Row | None: The valid plan row, or None.
    """
    if db_file is None:
        return None
    recipe = vmaf_recipe(
        # the fingerprint is crop-independent (issue #308): the crop pass
        # does not have to run before this lookup
        crop=None,
        width=decision.width,
        height=decision.height,
        bit_depth=decision.bit_depth,
    )
    return _lookup_plan(
        db_file,
        input_file,
        encoder=decision.encoder,
        encoder_preset=probe_encoder_preset,
        target_vmaf=target_vmaf,
        crf_range=decision.crf_range,
        sample_count=decision.sample_count,
        sample_seconds=decision.sample_seconds,
        crop_sample_count=crop_sample_count,
        vmaf_recipe=recipe.fingerprint(),
        min_saving_percent=min_saving_percent,
        audio_languages=audio_languages,
        subtitle_languages=subtitle_languages,
    )


def source_stream_split(
    input_file: Path,
    input_size: int,
    *,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
    cancel: threading.Event | None = None,
) -> StreamSizeBreakdown | None:
    """Measures the source's video and copied-stream bytes (issue #778).

    The one gate-8 split call: the run-start size is handed to the split so
    the video fallback and the copied-bytes guard use the same bytes the
    decision was made about, and the cancel event interrupts the packet read.

    Args:
        input_file (Path): The source movie file.
        input_size (int): The source file's total size in bytes (the run
            identity's size).
        audio_languages (list[str] | None): The configured audio filter.
        subtitle_languages (list[str] | None): The configured subtitle filter.
        cancel (threading.Event | None): Cooperative cancellation.

    Returns:
        StreamSizeBreakdown | None: The split, or None when unmeasurable.

    Raises:
        Cancelled: When the cancel event fires.
        RuntimeError: If an ffprobe read fails.
        OSError: If the file cannot be stat'ed.
    """
    return stream_size_breakdown(
        input_file,
        total_size=input_size,
        audio_languages=audio_languages,
        subtitle_languages=subtitle_languages,
        cancel=cancel,
    )


def predicted_size_from_split(split: StreamSizeBreakdown, factor: float) -> int:
    """Applies the video-only factor to the video bytes and adds copied bytes.

    Args:
        split (StreamSizeBreakdown): The measured source split.
        factor (float): The video-only size factor at the chosen CRF.

    Returns:
        int: The predicted whole-file size in bytes.
    """
    return int(split.video_bytes * factor + split.copied_bytes)


def search_quality(
    decision: Decision,
    *,
    target_vmaf: float = DEFAULT_TARGET_VMAF,
    min_saving_percent: int = 15,
    probe_encoder_preset: str = "5",
    encoder_preset: str = DEFAULT_ENCODER_PRESET,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    progress: ProgressCallback | None = None,
    use_probe_cache: bool = True,
    crop_sample_count: int = DEFAULT_CROP_SAMPLE_COUNT,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> QualityResult:
    """Runs the bar pass, the sample extraction and the CRF search.

    The second stage of the per-file pipeline and a job kind of its own (issue
    #602): starting from an eligible Decision it measures the bars, extracts the
    sample windows, bisects the CRF and stops before the full encode. The
    prediction it returns carries the chosen CRF and the size factor the encode
    re-validates at its boundary.

    Args:
        decision (Decision): The eligibility verdict this search runs under
            (its identity is the run-start stat every verdict commits under).
        target_vmaf (float): The VMAF quality floor to meet.
        min_saving_percent (int): The minimum predicted saving the decision
            demands (issue #316; 0 = any real shrink).
        probe_encoder_preset (str): The PROBE's encoder speed preset (issue
            #22); the plan's fingerprint keys on this value.
        encoder_preset (str): The FINAL encode's speed preset, recorded for
            provenance only.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file, used to locate the logs
            directory for failure evidence.
        encoder_threads (int | None): Thread limit for the probe encodes.
        progress (callable | None): Callback progress(dict) for live updates.
        use_probe_cache (bool): Reuse stored probe scores (issue #29).
        crop_sample_count (int): cropdetect windows per movie; more samples
            can only shrink the crop (issue #181).
        audio_languages (list[str] | None): The configured audio language
            filter; the copied-share prediction counts only the tracks the
            encode keeps (issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.

    Returns:
        QualityResult: The prediction (success=False with a skipped_reason
            for the search's own skip verdicts).

    Raises:
        RuntimeError: If HandBrakeCLI is not installed or probing failed.
        Cancelled: When the cancel event fires.
    """
    input_file = decision.input
    identity = decision.identity
    if identity is None:  # only an eligible decision reaches the search
        raise RuntimeError("search_quality needs an eligible decision")
    width, height = decision.width, decision.height
    hdr = decision.hdr
    effective_encoder = decision.encoder
    sample_count = decision.sample_count
    sample_seconds = decision.sample_seconds
    crf_range = decision.crf_range
    handbrake = find_handbrake()
    if handbrake is None:
        raise RuntimeError(
            f"'{HANDBRAKE_BINARY}' not found! Install HandBrake CLI "
            "(https://handbrake.fr/docs/en/latest/cli/cli-options.html)"
        )

    workdir = Path(tempfile.mkdtemp(prefix=probe_scratch_prefix(input_file)))
    try:
        if progress:
            progress(
                progress_event(
                    "bars",
                    file=file_state(input_file.name, str(input_file), "bars"),
                    detail="measuring black bars",
                )
            )
        # bar detection is part of every re-encode, never optional: a re-encode
        # is the only moment the picture can be corrected for free, and keeping
        # bars in a smaller file is strictly worse than the source
        # (docs/encode-decision.md). No bars is a normal outcome, not a skip.
        # The timeline detector is the one bar measurement (issue #181): it is
        # cached per file version in the db, so the keyframe-only pass runs
        # once per file. The sampled fallback runs only for a pass that
        # learned nothing (issue #525), stateless or not.
        summary = detect_crop_summary_cached(
            input_file, db_file, cancel=cancel, bit_depth=decision.bit_depth
        )
        # the measured "no common bars" verdict stands (issue #525): the
        # sampled detector runs only for a pass that learned nothing
        crop = crop_bars_or_fallback(
            summary,
            lambda: detect_crop_rect(
                input_file,
                workdir,
                count=crop_sample_count,
                cancel=cancel,
                bit_depth=decision.bit_depth,
            ),
        )
        if progress:
            progress(
                progress_event(
                    "bars",
                    file=file_state(input_file.name, str(input_file), "bars"),
                    detail=(
                        f"cropping top {crop[0]}, bottom {crop[1]}, left {crop[2]}, right {crop[3]}"
                        if crop is not None
                        else "no stable black bars"
                    ),
                )
            )
        # the measurement recipe follows the source's dimensions (for the model
        # and the scale, through the crop) and its bit depth (the analysis pixel
        # format). Derived once here so the probes and the recorded fingerprint
        # cannot disagree (issue #308).
        recipe = vmaf_recipe(
            crop=crop,
            width=width,
            height=height,
            bit_depth=source_bit_depth(input_file),
        )
        # gate 8's source split is measured BEFORE the samples and the CRF
        # search (issue #778): a file whose copied streams cannot be measured
        # is reported at once instead of spending minutes of probe encodes
        # only to be left alone. A probe failure raises (never a stored skip):
        # a transient error is reported as a failure and retried.
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled by user")
        split = source_stream_split(
            input_file,
            identity.size,
            audio_languages=audio_languages,
            subtitle_languages=subtitle_languages,
            cancel=cancel,
        )
        if split is None:
            if progress:
                progress(
                    progress_event(
                        "crf-search",
                        file=file_state(input_file.name, str(input_file), "crf-search"),
                        target_vmaf=target_vmaf,
                        chosen={
                            "crf": None,
                            "vmaf": None,
                            "predicted_bytes": None,
                            "reason": "size unmeasured",
                            "source": probe_source([]),
                        },
                        source=probe_source([]),
                        measured_at=None,
                    )
                )
            ensure_unchanged(input_file, identity, "plan")
            log(f"Plan for '{input_file.name}': skip (size unmeasured)")
            return QualityResult(
                input=input_file,
                output=input_file,
                success=False,
                target_vmaf=target_vmaf,
                min_saving_percent=min_saving_percent,
                chosen_crf=None,
                achieved_vmaf=None,
                probes=[],
                input_size=identity.size,
                output_size=identity.size,
                error=(
                    "skipped: size prediction unmeasured "
                    "(copied stream bytes could not be measured)"
                ),
                skipped_reason="size unmeasured",
                input_mtime=identity.mtime,
                encoder_preset=encoder_preset,
                probe_encoder_preset=probe_encoder_preset,
                crop=crop,
                crf_range=crf_range,
                sample_count=sample_count,
                sample_seconds=sample_seconds,
                hdr=hdr,
                encoder=effective_encoder,
                vmaf_recipe=recipe.fingerprint(),
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
            )
        log(f"Probing '{input_file.name}' (target VMAF {target_vmaf})...")
        # extract the windows once and hand the same list to the search and
        # the reported size factor: each extraction decodes and writes every
        # sample, so doing it per phase encoded each window three times
        samples = [
            (s.resolve(), offset)
            for s, offset in extract_samples(
                input_file, workdir, sample_count, sample_seconds, cancel=cancel, progress=progress
            )
        ]
        crf, achieved, probes, skip, factor = find_optimal_crf_and_skip(
            input_file,
            workdir,
            handbrake,
            target_vmaf=target_vmaf,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            encoder=effective_encoder,
            probe_encoder_preset=probe_encoder_preset,
            recipe=recipe,
            crop=crop,
            cancel=cancel,
            db_file=db_file,
            encoder_threads=encoder_threads,
            progress=progress,
            use_probe_cache=use_probe_cache,
            samples=samples,
        )

        if target_unreachable(crf, achieved, target_vmaf, crf_range):
            if progress:
                progress(
                    progress_event(
                        "crf-search",
                        file=file_state(input_file.name, str(input_file), "crf-search"),
                        target_vmaf=target_vmaf,
                        chosen={
                            "crf": crf,
                            "vmaf": achieved,
                            "predicted_bytes": None,
                            "reason": "target unreachable",
                            "source": probe_source(probes),
                        },
                        source=probe_source(probes),
                        measured_at=probe_measured_at(probes),
                    )
                )
            # gate 7 before gate 8 (issue #591): an unreachable search is
            # skipped for its quality, whatever the size at the floor CRF (the
            # search measured none). The verdict is recorded like a skip (issue
            # #436): the same record-time recheck applies
            ensure_unchanged(input_file, identity, "plan")
            log(f"Plan for '{input_file.name}': skip (target unreachable)")
            best_probe_crf: int | None = None
            best_probe_vmaf: float | None = None
            best = best_probe((probe.crf, probe.vmaf) for probe in probes)
            if best is not None:
                best_probe_crf, best_probe_vmaf = best
                error = (
                    f"skipped: "
                    f"{unreachable_skip_text(target_vmaf, best_probe_crf, best_probe_vmaf)}"
                )
            else:
                error = (
                    f"skipped: target VMAF {target_vmaf} unreachable "
                    f"(best {achieved} at CRF {crf_range[0]})"
                )
            return QualityResult(
                input=input_file,
                output=input_file,
                success=False,
                target_vmaf=target_vmaf,
                min_saving_percent=min_saving_percent,
                chosen_crf=crf,
                achieved_vmaf=achieved,
                probes=probes,
                input_size=identity.size,
                output_size=identity.size,
                error=error,
                skipped_reason="target unreachable",
                best_probe_crf=best_probe_crf,
                best_probe_vmaf=best_probe_vmaf,
                input_mtime=identity.mtime,
                encoder_preset=encoder_preset,
                probe_encoder_preset=probe_encoder_preset,
                crop=crop,
                crf_range=crf_range,
                sample_count=sample_count,
                sample_seconds=sample_seconds,
                hdr=hdr,
                encoder=effective_encoder,
                vmaf_recipe=recipe.fingerprint(),
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
            )

        # the minimum-saving threshold (issue #316, the maintainer's
        # 2026-10-31 decision): the decision to SPEND the encode demands more
        # than "smaller" - the all-window factor the search decided with (the
        # fifth element above) is the prediction, and a saving below the
        # configured threshold is not worth the encode's cost. 0 reproduces
        # the old rule. The search's own would-not-shrink skip (factor >= 1.0)
        # needs no threshold. Gate 8 judges the WHOLE-file prediction (issue
        # #778): the factor applies to the video stream's bytes only, copied
        # audio and subtitle streams keep their bytes. `split` is non-None
        # here (the unmeasured case returned above) and the prediction is a
        # pure multiplication, so it is computed once for both the gate and
        # the success result.
        predicted_size = predicted_size_from_split(split, factor)
        saving_percent = (1.0 - predicted_size / identity.size) * 100.0
        if not skip and saving_percent < min_saving_percent:
            if progress:
                progress(
                    progress_event(
                        "crf-search",
                        file=file_state(input_file.name, str(input_file), "crf-search"),
                        target_vmaf=target_vmaf,
                        chosen={
                            "crf": crf,
                            "vmaf": achieved,
                            "predicted_bytes": None,
                            "reason": "saving below minimum",
                            "source": probe_source(probes),
                        },
                        source=probe_source(probes),
                        measured_at=probe_measured_at(probes),
                    )
                )
            ensure_unchanged(input_file, identity, "plan")
            log(
                f"Plan for '{input_file.name}': skip (predicted saving "
                f"{saving_percent:.1f}% < required {min_saving_percent}%)"
            )
            return QualityResult(
                input=input_file,
                output=input_file,
                success=False,
                target_vmaf=target_vmaf,
                min_saving_percent=min_saving_percent,
                chosen_crf=crf,
                achieved_vmaf=achieved,
                probes=probes,
                input_size=identity.size,
                output_size=identity.size,
                tested_size=predicted_size,
                error=(
                    f"skipped: predicted saving {saving_percent:.1f}% "
                    f"< required {min_saving_percent}%"
                ),
                skipped_reason="saving below minimum",
                input_mtime=identity.mtime,
                encoder_preset=encoder_preset,
                probe_encoder_preset=probe_encoder_preset,
                crop=crop,
                crf_range=crf_range,
                sample_count=sample_count,
                sample_seconds=sample_seconds,
                hdr=hdr,
                encoder=effective_encoder,
                vmaf_recipe=recipe.fingerprint(),
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
            )

        if skip:
            if progress:
                progress(
                    progress_event(
                        "crf-search",
                        file=file_state(input_file.name, str(input_file), "crf-search"),
                        target_vmaf=target_vmaf,
                        chosen={
                            "crf": crf,
                            "vmaf": achieved,
                            "predicted_bytes": None,
                            "reason": "no size gain",
                            "source": probe_source(probes),
                        },
                        source=probe_source(probes),
                        measured_at=probe_measured_at(probes),
                    )
                )
            # the record-time recheck (issue #436): the skip verdict rides the
            # plans row and is trusted without re-probing later, so it must
            # not commit for bytes the run no longer sees. Loud abort, the
            # caller reports it (the entry points catch RuntimeError).
            # NO verdict line here: the search layer already logged the
            # would-not-shrink skip (issue #471's no-duplicate rule)
            ensure_unchanged(input_file, identity, "plan")
            return QualityResult(
                input=input_file,
                output=input_file,
                success=False,
                target_vmaf=target_vmaf,
                min_saving_percent=min_saving_percent,
                chosen_crf=crf,
                achieved_vmaf=achieved,
                probes=probes,
                input_size=identity.size,
                output_size=identity.size,
                # the bound probe (top CRF) measures no VMAF, so no size at a
                # quality-passing CRF exists; a chosen-CRF growth does
                tested_size=(predicted_size if achieved > 0 and achieved >= target_vmaf else None),
                error="skipped: re-encode would not shrink the file",
                skipped_reason="no size gain",
                input_mtime=identity.mtime,
                encoder_preset=encoder_preset,
                probe_encoder_preset=probe_encoder_preset,
                crop=crop,
                crf_range=crf_range,
                sample_count=sample_count,
                sample_seconds=sample_seconds,
                hdr=hdr,
                encoder=effective_encoder,
                vmaf_recipe=recipe.fingerprint(),
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
            )
        # the record-time recheck on the SUCCESS path too (issue #436): the
        # chosen CRF and the size estimate are decisions about these bytes,
        # and the fingerprint they commit under must be the run-start stat
        ensure_unchanged(input_file, identity, "plan")
        # worded as a prediction, never a promise (issue #471): the swap is
        # a later, separately-reported step
        log(
            f"Plan for '{input_file.name}': encode at CRF {crf} "
            f"(predicted {predicted_size / identity.size:.2f}x of source)"
        )
        if progress:
            progress(
                progress_event(
                    "crf-search",
                    file=file_state(input_file.name, str(input_file), "crf-search"),
                    target_vmaf=target_vmaf,
                    chosen={
                        "crf": crf,
                        "vmaf": achieved,
                        "predicted_bytes": predicted_size,
                        "reason": None,
                        "source": probe_source(probes),
                    },
                    source=probe_source(probes),
                    measured_at=probe_measured_at(probes),
                )
            )
        return QualityResult(
            input=input_file,
            output=input_file,
            success=True,
            target_vmaf=target_vmaf,
            min_saving_percent=min_saving_percent,
            chosen_crf=crf,
            achieved_vmaf=achieved,
            probes=probes,
            input_size=identity.size,
            output_size=predicted_size,
            input_mtime=identity.mtime,
            error=None,
            encoder_preset=encoder_preset,
            probe_encoder_preset=probe_encoder_preset,
            crop=crop,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            hdr=hdr,
            encoder=effective_encoder,
            vmaf_recipe=recipe.fingerprint(),
            audio_languages=audio_languages,
            subtitle_languages=subtitle_languages,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def plan_quality(
    input_file: Path,
    target_vmaf: float = DEFAULT_TARGET_VMAF,
    min_saving_percent: int = 15,
    crf_range: tuple[int, int] = DEFAULT_CRF_RANGE,
    sample_count: int | None = None,
    sample_seconds: float = DEFAULT_SAMPLE_SECONDS,
    sample_every: float | None = DEFAULT_SAMPLE_EVERY,
    probe_encoder_preset: str = "5",
    encoder_preset: str = DEFAULT_ENCODER_PRESET,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    progress: ProgressCallback | None = None,
    use_probe_cache: bool = True,
    min_source_height: int = DEFAULT_MIN_SOURCE_HEIGHT,
    min_source_width: int = DEFAULT_MIN_SOURCE_WIDTH,
    min_source_size_gb: float = 0.0,
    candidate_codecs: tuple[str, ...] = CANDIDATE_CODECS,
    crop_sample_count: int = DEFAULT_CROP_SAMPLE_COUNT,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> QualityResult:
    """Probes a movie and predicts the outcome without encoding it.

    Runs the exact same probing pipeline as encode_with_quality (samples,
    size estimate, CRF bisect) but stops before the full encode. The result
    carries the predicted CRF, the measured VMAF and a size estimate based
    on the sample probes.

    Args:
        input_file (Path): The file to analyze.
        target_vmaf (float): The VMAF quality floor to meet.
        min_saving_percent (int): The minimum predicted saving (percent)
            the decision demands (issue #316; 0 = any real shrink). Part of
            the stored plan fingerprint.
        crf_range (tuple[int, int]): The (lowest, highest) CRF to search.
        sample_count (int): The number of samples to probe.
        sample_seconds (float): The length of each sample in seconds.
        probe_encoder_preset (str): The PROBE's encoder speed preset (a
            measurement setting, issue #22); the plan's fingerprint keys
            on this value.
        encoder_preset (str): The FINAL encode's speed preset (an output
            setting, issue #22); plan never encodes, so this is recorded
            on the result for provenance only.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file, used to check whether the
            operator kept these bytes (issue #776; None checks an existing
            instance database read-only) and to locate the logs directory for
            failure evidence (None => cwd metadata.db).
        encoder_threads (int | None): Thread limit for the probe encodes
            (None = no limit; must match a later encode's cap).
        progress (callable | None): Callback progress(dict) for live step
            updates of the probing pipeline (flow to the UI, never
            persisted — the same events the console prints as log lines).
        min_source_height (int): Skip sources whose height AND width are both
            below the 1080p-class floors (1080/1920 by default; a caller may
            raise them, never lower them). Either dimension at class size
            qualifies: a 1920x800 scope film is a 1080p-class master
            (issue #233). A lower-resolution source has too few pixels to
            save meaningfully, so the probe cost buys nothing.
        min_source_size_gb (float): Skip sources below this size (0 = gate
            off). Probe cost is roughly constant per file while the payoff
            scales with size, so the smallest files have the worst
            cost/benefit ratio.
        candidate_codecs (tuple[str, ...]): Source codecs accepted beyond the
            product whitelist SOURCE_CODECS (the config's extras). The gate
            always applies the whitelist too, so this extends it, never
            replaces it (issue #271).
        crop_sample_count (int): cropdetect windows per movie. More
            samples can only shrink the crop once the bars are the ones
            common to every sample, the safe direction for an
            irreversible crop.
        audio_languages (list[str] | None): The configured audio language
            filter; the copied-share prediction counts only the tracks the
            encode keeps (issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.

    Returns:
        QualityResult: The prediction (success=False with a skipped_reason
            for skip decisions; output_size carries the whole-file size
            estimate: the video stream's bytes times the estimated factor
            plus the copied audio and subtitle streams' bytes, issue #778).

    Raises:
        FileNotFoundError: If the input file does not exist.
        RuntimeError: If HandBrakeCLI is not installed or probing failed.
        Cancelled: When the cancel event fires.
    """
    decision = decide_quality(
        input_file,
        crf_range=crf_range,
        sample_count=sample_count,
        sample_seconds=sample_seconds,
        sample_every=sample_every,
        min_source_height=min_source_height,
        min_source_width=min_source_width,
        min_source_size_gb=min_source_size_gb,
        candidate_codecs=candidate_codecs,
        db_file=db_file,
    )
    if not decision.eligible:
        return skipped_result(decision, target_vmaf)
    return search_quality(
        decision,
        target_vmaf=target_vmaf,
        min_saving_percent=min_saving_percent,
        probe_encoder_preset=probe_encoder_preset,
        encoder_preset=encoder_preset,
        cancel=cancel,
        db_file=db_file,
        encoder_threads=encoder_threads,
        progress=progress,
        use_probe_cache=use_probe_cache,
        crop_sample_count=crop_sample_count,
        audio_languages=audio_languages,
        subtitle_languages=subtitle_languages,
    )


def allowed_codecs(extra: tuple[str, ...]) -> tuple[str, ...]:
    """Returns the codec whitelist with an operator's extras appended.

    The gate itself applies the product whitelist, so a caller can only ever
    extend it: passing the config's `candidate_codecs` (the operator's EXTRA
    codecs, empty by default) once replaced the whole list and made every
    source ineligible (issue #271).

    Args:
        extra (tuple[str, ...]): Codecs to accept beyond SOURCE_CODECS (a list
            that repeats the whitelist is fine).

    Returns:
        tuple[str, ...]: SOURCE_CODECS followed by the extras not already in it.
    """
    return SOURCE_CODECS + tuple(c for c in dict.fromkeys(extra) if c not in SOURCE_CODECS)
