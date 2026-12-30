"""search: the CRF search engine (issue #97 phase 3, seam 3).

Moved verbatim from quality.py: the probe CACHE (content-addressed probe
measurements), the sample planning helper, the bracketing CRF bisect, the
per-CRF probe (mean-of-means decision statistic), the size-estimate probe
and the two search drivers (find_optimal_crf, find_optimal_crf_and_skip).
SampleProbe carries one probe's measurement; SkipEncode carries a decided
skip's evidence.

The engine decides "is this file bigger than its quality requires?" —
this module IS that question's machinery.
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from shrinkray.config import DEFAULT_TARGET_VMAF as DEFAULT_TARGET_VMAF
from shrinkray.config import MIN_TARGET_VMAF
from shrinkray.engine.progress import event as progress_event
from shrinkray.engine.progress import file_state
from shrinkray.engine.samples import (
    DEFAULT_SAMPLE_COUNT,
    DEFAULT_SAMPLE_EVERY,
    DEFAULT_SAMPLE_SECONDS,
    ProgressCallback,
    _check_cancel,
    extract_samples,
)
from shrinkray.logger import log
from shrinkray.tools.ffprobe import probe_duration_seconds
from shrinkray.tools.handbrake import build_encode_command
from shrinkray.tools.process import Cancelled, _run
from shrinkray.tools.vmaf import VmafRecipe, _tool_versions, measure_vmaf, vmaf_recipe

FFMPEG_BINARY = "ffmpeg"

# the decision statistic (issue #15): the mean of the per-sample
# VMAF means, not the minimum. A minimum is monotone non-increasing in
# the sample count, which punishes denser sampling (#14).
VMAF_STATISTIC = "mean"

# SVT-AV1 publishes 0-70 at 0.25 granularity (HandBrake's
# hb_video_quality_get_limits), a wider and finer scale than x265's.
# The bounds are the encoder's range, not a calibration claim (issue #315,
# measured 2026-11-06 on 7 real sources across 4 shapes plus a synthetic
# pattern, target 96): NO real source chose a CRF above 34 - the old 45 top
# never bound on real content, so this widening is headroom, not a measured
# saving. It matters for the outlier shape (a synthetic flat pattern still
# measures >= 96 at CRF 69) and it aligns the window with the encoder's real
# scale; the search's top is exclusive, so it probes up to 69 and never tries
# 70, the encoder's give-up end. The bottom stays 14: a grain-heavy source
# reads 95.3 at CRF 0, so its "target unreachable" verdict is its ceiling,
# not the floor. An over-wide range only costs probes - it cannot make the
# decision wrong in the safe direction.
DEFAULT_CRF_RANGE = (14, 70)


@dataclass
class SampleProbe:
    """One CRF probe: the measured quality across all samples.

    `cached` is true when every sample at this CRF came from `probe_cache`
    instead of being encoded now; `measured_at` is then the original
    measurement time (the maintainer's 2026-11-14 cache-provenance requirement,
    issue #631). A mixed probe is a live measurement (`cached=False`) because at
    least one sample was encoded now.
    """

    crf: int
    vmaf: float
    cached: bool = False
    measured_at: str | None = None


SAMPLE_EXTRACTION_TAG = "x264-crf12-veryfast"


def probe_cache_key(
    movie: Path,
    offset: float,
    seconds: float,
    crf: int,
    encoder: str,
    encoder_preset: str,
    crop: tuple[int, int, int, int] | None,
    encoder_threads: int | None,
    tool_versions: str,
    recipe: str,
    kind: str = "vmaf",
) -> str:
    """Computes the content-addressed key of one probe measurement.

    Every input that can change the probe's encoded bytes or its VMAF
    score belongs in the key: the sample's content identity (source size
    + mtime, window offset/length, extraction recipe), the encode
    (encoder, preset, CRF, crop rect, thread cap) and the measurement
    (tool versions, the measurement recipe). The source
    PATH is deliberately not part of the key: a moved-but-unmodified
    file's probes stay valid (a move preserves mtime and size).

    The recipe is required rather than optional: a caller that forgot it
    would silently reuse scores measured a different way (issue #308).

    Args:
        movie (Path): The source movie file (identity via size + mtime).
        offset (float): The sample window's start offset in seconds.
        seconds (float): The sample window's length in seconds.
        crf (int): The probed CRF.
        encoder (str): The effective video encoder.
        encoder_preset (str): The PROBE's speed preset (a measurement
            setting, issue #22).
        encoder_threads (int | None): The thread cap of the probe encode.
        tool_versions (str): The tool version string (HandBrake, libvmaf).
        recipe (str): The measurement recipe identifier
            (`tools.vmaf.VmafRecipe.identifier`): model, scale, pixel
            format and the recipe version.
        kind (str): 'vmaf' (a VMAF score) or 'size' (an encoded-size ratio).

    Returns:
        str: The sha256 hex digest of the joined key inputs.
    """
    stat = movie.stat()
    parts = [
        kind,
        str(stat.st_size),
        f"{stat.st_mtime:.6f}",
        f"{offset:.3f}",
        f"{seconds:.3f}",
        SAMPLE_EXTRACTION_TAG,
        crf,
        encoder,
        encoder_preset,
        "none" if crop is None else ",".join(str(v) for v in crop),
        "threads:" + ("all" if encoder_threads is None else str(encoder_threads)),
        tool_versions,
        recipe,
    ]
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _cached_or_none(
    db_file: Path | None, key: str
) -> tuple[float | None, int | None, sqlite3.Connection | None, str | None]:
    """Reads a probe-cache entry, returning the connection to keep it open on.

    Opening one short-lived connection per probe is cheap (WAL, single
    statements) and keeps probe_crf/estimate_size_factor connection-free
    like the rest of the engine. Returns (None, None, None) without a
    db_file: probing then runs uncached (CLI one-shots without a database).
    A database that cannot be opened or read is logged and also returns
    (None, None, None): it costs the cache, never the probe.

    Args:
        db_file (Path | None): The database file (None => no caching).
        key (str): The probe cache key.

    Returns:
        tuple: (cached score or None, the encoded byte size or None, the
            open connection for the cache write, the row's measured_at); (None,
            None, None, None) without a usable database. The size is None on
            pre-#314 rows - a size read misses rather than misleads. The
            caller owns the returned connection and closes it on every path.
    """
    if db_file is None:
        return None, None, None, None
    from shrinkray import db as _db

    connection: sqlite3.Connection | None = None
    try:
        connection = _db.connect(db_file)
        entry = _db.get_probe_entry(connection, key)
    except (OSError, sqlite3.Error) as e:
        # a damaged or unopenable metadata.db must not stop the job: probe
        # uncached and write nothing to it (issue #507, the #486 rule)
        if connection is not None:
            connection.close()
        log(f"The probe cache is unavailable ({e}); probing uncached.")
        return None, None, None, None
    except BaseException:
        # the caller never received it: closing it is ours (issue #480)
        if connection is not None:
            connection.close()
        raise
    if entry is None:
        return None, None, connection, None
    score, size = entry
    measured_at = _db.get_probe_measured_at(connection, key)
    return score, size, connection, measured_at


def _store_probe(
    connection: sqlite3.Connection | None, key: str, value: float, encoded_size: int | None = None
) -> None:
    """Stores one probe measurement (best-effort commit via db layer).

    The cache write is best-effort like the crop cache (#486) and the probe
    cache's read side (#507): a write that fails (disk full, a lock that
    outlasts the busy timeout, a damaged database) is logged and swallowed,
    so the measurement that already succeeded is used and only the next
    run's shortcut is lost. The connection stays open: its owner (the caller
    of _cached_or_none) closes it in a finally, so a failure anywhere in the
    probe closes it too.
    """
    if connection is None:
        return
    from shrinkray import db as _db

    try:
        _db.save_probe_score(connection, key, value, encoded_size)
    except (sqlite3.Error, OSError) as exc:
        log(
            f"The probe-cache write failed ({exc}); the measured value is "
            "used, the next run re-measures."
        )


def sample_count_for(
    duration: float | None,
    sample_every: float | None,
    sample_count: int | None = None,
) -> int:
    """Derives the probe window count from the runtime and the density.

    A count-based knob makes coverage inverse to runtime: the longer the movie,
    the more scenes it has and the less of it gets probed. Deriving the count
    from `sample_every` keeps the probed fraction fixed at
    `sample_seconds / sample_every` regardless of length, which is the
    "consistent experience across the file" property worth having.

    An explicit `sample_count` wins when set, so a latency-sensitive caller
    (watch mode) can still pin a fixed probe budget.

    Args:
        duration (float | None): The movie's runtime in seconds.
        sample_every (float | None): Seconds of runtime per probe window
            (None or 0 disables the density knob).
        sample_count (int | None): An explicit count that overrides the density.

    Returns:
        int: The number of probe windows (at least 1).
    """
    if sample_count is not None and sample_count > 0:
        return sample_count
    if duration is None or duration <= 0 or not sample_every or sample_every <= 0:
        return DEFAULT_SAMPLE_COUNT
    return max(1, math.ceil(duration / sample_every))


def _round_two_cut(crf: int, end: int) -> int:
    """Returns ab-av1's round-two guess: 60% of the way from crf to end.

    After the first (midpoint) probe only one side of the bracket is known,
    so the search moves to the 20%/80% point of the range instead of the far
    end: a search heading for an edge reaches it on round three, one heading
    for the middle gets both bounds by round two. When crf is adjacent to
    end there is nothing in between, so the end itself is next. (ab-av1
    moves the same way only when the range is wide enough; see below.)

    This cut is applied on EVERY range - a deliberate deviation from ab-av1,
    whose cut_on_iter2 skips it when the range is narrower than half its
    libsvtav1 default (issue #399's measured trade-off: the cut saves
    ~0.4-0.5 rounds per reachable file and costs 1 round per unreachable
    one - 11 real final CRFs: SDR 4.82 vs 5.09 rounds, HDR 5.00 vs 5.64 -
    so it wins unless roughly 30% of eligible files are unreachable).
    """
    if abs(end - crf) <= 1:
        return end
    return round(0.4 * crf + 0.6 * end)


def _interpolate(passing: tuple[int, float], failing: tuple[int, float], target: float) -> int:
    """Guesses the CRF meeting the target between a passing and a failing probe.

    Linear interpolation in VMAF space (issue #23), with two safeguards that
    keep the worst case at the plain bisect's: the guess is clamped strictly
    inside the bracket (interpolation can point outside on near-flat curves),
    and it must shrink the bracket by at least half - on a convex or
    step-like curve regula falsi crawls (its guesses hug the passing edge),
    so the midpoint is used whenever interpolation would shrink it slower.
    """
    lo, vmaf_lo = passing
    hi, vmaf_hi = failing
    span = vmaf_lo - vmaf_hi
    # a flat segment (equal scores) gives no direction => midpoint
    guess = round(lo + (hi - lo) * (vmaf_lo - target) / span) if span > 0 else (lo + hi) // 2
    guess = max(lo + 1, min(hi - 1, guess))
    if max(guess - lo, hi - guess) > (hi - lo + 1) // 2:
        guess = (lo + hi) // 2
    return guess


def bisect_crf(score: Callable[[int], float], lo: int, hi: int, target_vmaf: float) -> int:
    """Finds the largest CRF whose probe still meets the quality target.

    The search follows ab-av1's crf_search (issue #313, read at ab-av1
    ed5f5461f0aa) with ONE deliberate deviation (issue #399, the maintainer's
    2026-10-31 decision): while only one side is known, round two moves to
    the 20%/80% point (_round_two_cut) on EVERY range - ab-av1 skips that
    cut when the range is narrower than half its libsvtav1 default (5..70),
    which the old SDR default (14, 45) was; the calibrated (14, 70) is not, and the cut here is unconditional anyway, so it runs for every range - issue #315.
    The measured trade-off (issue #399): the cut saves ~0.4-0.5 rounds per
    reachable file and costs 1 round per unreachable one, so it wins unless
    roughly 30% or more of eligible files are unreachable (the maintainer's
    11 real final CRFs: SDR cut 4.82 vs no-cut 5.09 rounds; HDR 5.00 vs
    5.64). Later rounds go to the range's end; once a passing and a failing
    probe bracket the target, each round interpolates between them
    (_interpolate, issue #23). The range's ends are therefore probed only
    when the search heads there: "target unreachable" costs three rounds
    (midpoint, 20% point, lo), not a CRF-14 round on every file.

    An early stop accepts a passing probe whose score sits less than a
    tolerance above the target, where the tolerance doubles each round from
    0.1 (0.1, 0.2, 0.4, 0.8, ...) - ab-av1's formula for an encoder whose
    CRF moves in whole steps. The stop never accepts a probe below the
    target, and it fires only when the failing bound sits at most two CRF
    above the pass (issue #395): the one CRF between them is then the only
    one left unprobed, so the stop saves that round and gives away at most
    one CRF step (a slightly bigger file). Without that bracket a pass near
    the target says nothing about the CRFs above it: on a plateau-then-knee
    curve a pass at the 20% point stopped the search eight CRF below the
    largest passing one, and a file that would shrink there could come out
    as a "would not shrink" skip.

    Args:
        score (callable): Measurement score(crf) => float, the probe's VMAF
            at that CRF. Must be monotonic: high at low CRF, low at high
            CRF. Every CRF is measured at most once (cacheable inside the
            callable).
        lo (int): The lowest CRF to consider. Failing here is the "target
            unreachable" signal (callers skip the movie on it).
        hi (int): The highest CRF to consider (exclusive, never probed).

    Returns:
        int: A passing CRF in [lo, hi) - the largest one, or the one below
            it when the early stop fired - or lo if even lo fails (the
            caller should use it anyway as the best available quality). The
            returned CRF has always been probed, so the caller's achieved
            lookup finds it.

    Raises:
        ValueError: If the range [lo, hi) is empty.
    """
    if hi <= lo:
        raise ValueError(f"empty CRF range [{lo}, {hi})")
    top = hi - 1  # the highest CRF the search may return
    passing: tuple[int, float] | None = None  # the highest passing probe
    failing: tuple[int, float] | None = None  # the lowest failing probe
    crf = (lo + hi) // 2
    round_number = 0
    while True:
        round_number += 1
        value = score(crf)
        tolerance = 0.1 * 2 ** (round_number - 1)
        if value >= target_vmaf:
            passing = (crf, value)
            # the stop needs a failing bound at most two CRF above the pass
            # (issue #395): only then is a single unprobed CRF all it can
            # give away. A pass with no failing bound, or a distant one, is
            # the plateau-then-knee shape where an early stop gave away many
            # CRF steps (8 on #395's curve) and could pick a CRF where the
            # file GROWS.
            if failing is not None and failing[0] - crf <= 2 and value - target_vmaf < tolerance:
                return crf
            if failing is not None:
                if failing[0] == crf + 1:
                    return crf
                crf = _interpolate(passing, failing, target_vmaf)
            elif crf == top:
                return crf
            else:
                crf = _round_two_cut(crf, top) if round_number == 1 else top
        else:
            failing = (crf, value)
            if crf == lo:
                return lo
            if passing is not None:
                if passing[0] == crf - 1:
                    return passing[0]
                crf = _interpolate(passing, failing, target_vmaf)
            else:
                crf = _round_two_cut(crf, lo) if round_number == 1 else lo


def probe_crf(
    samples: list[tuple[Path, float]],
    crf: int,
    workdir: Path,
    handbrake: str,
    movie: Path,
    sample_seconds: float,
    encoder: str,
    probe_encoder_preset: str,
    recipe: VmafRecipe | None = None,
    crop: tuple[int, int, int, int] | None = None,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    use_probe_cache: bool = True,
    progress: ProgressCallback | None = None,
    probe_index: int | None = None,
    probe_count: int | None = None,
    cache_status: list[tuple[bool, str | None]] | None = None,
) -> float:
    """Encodes all samples at one CRF and returns their mean VMAF score.

    The MEAN of the per-sample means governs the decision. A minimum over
    samples is monotone non-increasing in the sample count: every window
    added can only lower it or leave it unchanged, which makes it
    structurally hostile to denser sampling (#14) - the better the
    coverage, the more likely one pathological window sinks the whole
    score and the film is reported 'unreachable' when it is encodable.

    What the mean gives up: 'every probed window meets the target' is no
    longer literally true. Denser sampling reduces how likely a genuinely
    bad scene hides behind good ones, but does not eliminate it.

    Per-sample measurements are cached (probe_cache table, content-addressed
    via probe_cache_key): a sample whose identity, encode settings and
    measurement mode all match a previous run is reused instead of being
    re-encoded. A cache hit IS a fresh measurement of unchanged inputs.

    Args:
        samples (list[tuple[Path, float]]): The sample files with their
            start offsets in seconds.
        crf (int): The CRF quality value to probe.
        workdir (Path): Working directory for probe files.
        handbrake (str): Path to the HandBrakeCLI binary.
        movie (Path): The source movie (cache identity: size + mtime).
        sample_seconds (float): The sample window's length in seconds.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        probe_encoder_preset (str): The PROBE's encoder speed preset (a
            measurement setting; the final encode's preset is a separate
            value, issue #22).
        recipe (VmafRecipe | None): The measurement recipe (model, scale,
            pixel format) - part of the cache key and of the
            measurement. None derives one with no dimensions known, which is the
            pre-#308 measurement; every engine caller passes a real one.
        crop (tuple | None): Crop bars applied to probes and measurements,
            so the decision matches the final encode.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file (caching and failure
            evidence; None => uncached probing).
        encoder_threads (int | None): Thread limit for the probe encodes
            (None = no limit; must match the final encode's cap).
        use_probe_cache (bool): False bypasses the cache entirely
            (force_reprobe: the caller asked to measure everything fresh).
        progress (callable | None): Callback progress(dict) for live step
            updates. One event per sample carries the probe's own sample
            position, so the dashboard can state how far the current probe has
            got (issue #690) — without it a running search showed no position
            at all for hours.
        probe_index (int | None): The probe's 1-based index in the search
            (the caller's count), for the structured progress event.
        probe_count (int | None): The search's known step count, when known.
        cache_status (list | None): Optional per-sample (cached, measured_at)
            collector for the caller's provenance decision (issue #631).

    Returns:
        float: The mean per-sample VMAF mean at this CRF.

    Raises:
        RuntimeError: If a sample encode or VMAF measurement failed.
        Cancelled: When the cancel event fires.
    """
    if recipe is None:
        recipe = vmaf_recipe(crop=crop)
    tool_versions = _tool_versions(handbrake)
    scores: list[float] = []
    for index, (sample, offset) in enumerate(samples):
        _check_cancel(cancel)
        # one event per sample: probe.index is the search's position (the
        # caller's probe index); the sample index in detail is the within-probe
        # position. The dashboard's ETA uses the probe's own pace, never the
        # job's elapsed — dividing the job's elapsed by a probe's fraction swung
        # the estimate by an order of magnitude on every new probe (issue #690 review)
        if progress:
            progress(
                progress_event(
                    "crf-search",
                    file=file_state(movie.name, str(movie), "crf-search"),
                    probe={
                        "index": probe_index,
                        "count": probe_count,
                        "crf": crf,
                        "vmaf": None,
                        "predicted_bytes": None,
                        "passed": None,
                        # the test piece at work at this CRF (issue #922)
                        "sample": index + 1,
                        "samples": len(samples),
                    },
                    detail=f"sample {index + 1}/{len(samples)} (CRF {crf})",
                )
            )
        key = probe_cache_key(
            movie,
            offset,
            sample_seconds,
            crf,
            encoder,
            probe_encoder_preset,
            crop,
            encoder_threads,
            tool_versions,
            recipe.identifier(),
        )
        cached, _cached_size, connection, measured_at = (None, None, None, None)
        if use_probe_cache:
            cached, _cached_size, connection, measured_at = _cached_or_none(db_file, key)
        # one finally closes the cache connection on every exit: a cancel or a
        # failed VMAF measurement mid-probe left it to the garbage collector
        # (issue #480)
        try:
            if cached is not None:
                log(f"probe cache hit (CRF {crf}, sample {index + 1}/{len(samples)})")
                if cache_status is not None:
                    cache_status.append((True, measured_at))
                scores.append(cached)
                continue
            encoded = workdir / f"probe_crf{crf}_{index}.mkv"
            command = build_encode_command(
                handbrake,
                sample,
                encoded,
                crf,
                encoder,
                probe_encoder_preset,
                crop=crop,
                encoder_threads=encoder_threads,
            )
            try:
                code, err = _run(command, cancel=cancel)
            except OSError as e:
                # the binary cannot spawn (missing after startup,
                # EMFILE/ENOMEM): the probe step's documented failure shape is
                # RuntimeError (issue #458; the runner stays unguarded per
                # #401's record)
                raise RuntimeError(f"probe encode cannot run '{handbrake}': {e}") from e
            if code == -1:
                raise Cancelled("cancelled during probe encode")
            if code != 0 or not encoded.is_file() or encoded.stat().st_size == 0:
                raise RuntimeError(f"probe encode failed (crf {crf}): {err[-400:]}")
            _check_cancel(cancel)
            score = measure_vmaf(
                encoded,
                sample,
                workdir,
                crop=crop,
                cancel=cancel,
                db_file=db_file,
                recipe=recipe,
            )
            _store_probe(connection, key, score, encoded.stat().st_size)
            encoded.unlink()
            if cache_status is not None:
                cache_status.append((False, None))
            scores.append(score)
        finally:
            if connection is not None:
                connection.close()
    return sum(scores) / len(scores)


def estimate_size_factor(
    samples: list[tuple[Path, float]],
    workdir: Path,
    handbrake: str,
    crf: int,
    movie: Path,
    sample_seconds: float,
    encoder: str,
    probe_encoder_preset: str,
    crop: tuple[int, int, int, int] | None = None,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    progress: ProgressCallback | None = None,
    use_probe_cache: bool = True,
) -> float:
    """Estimates the full-encode size relative to the source from one sample.

    Encodes the first sample at the given CRF and returns the size ratio
    (encoded / source). Values >= 1 mean the re-encode would not shrink the
    file => the movie is a skip candidate.

    The ratio is a byte count, so no VMAF measurement is made here: decoding
    both sides through libvmaf is the most expensive step in the probe pipeline
    and its result would be discarded. A missing or broken libvmaf must not stop
    a size-probe skip decision; movies that reach the CRF search still fail
    loudly in `probe_crf`.

    Args:
        samples (list[tuple[Path, float]]): The sample files with their
            start offsets in seconds.
        workdir (Path): Working directory for probe files.
        handbrake (str): Path to the HandBrakeCLI binary.
        crf (int): The CRF quality value to probe.
        movie (Path): The source movie (cache identity: size + mtime).
        sample_seconds (float): The sample window's length in seconds.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        probe_encoder_preset (str): The PROBE's encoder speed preset (a
            measurement setting, issue #22).
        crop (tuple | None): Crop bars applied to the probe encode.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file (caching; None => uncached).
        encoder_threads (int | None): Thread limit for the probe encode.
        progress (callable | None): Callback progress(dict) for live
            step updates (flow to the UI, never persisted).
        use_probe_cache (bool): False bypasses the probe cache.

    Returns:
        float: The size ratio of the probe encode (encoded / sample source).

    Raises:
        RuntimeError: If the probe encode failed.
        Cancelled: When the cancel event fires.
    """
    _check_cancel(cancel)
    sample, offset = samples[0]
    encoded = workdir / f"size_probe_crf{crf}.mkv"
    if progress:
        progress(
            progress_event(
                "crf-search",
                file=file_state(movie.name, str(movie), "crf-search"),
                detail=f"size probe (CRF {crf})",
            )
        )
    # the size ratio is measured without VMAF: the measurement inputs (the
    # recipe, libvmaf version) cannot change a byte count and stay out of the
    # key
    key = probe_cache_key(
        movie,
        offset,
        sample_seconds,
        crf,
        encoder,
        probe_encoder_preset,
        crop,
        encoder_threads=encoder_threads,
        tool_versions=_tool_versions(handbrake),
        recipe="",
        kind="size",
    )
    cached, _cached_size, connection, _measured_at = (None, None, None, None)
    if use_probe_cache:
        cached, _cached_size, connection, _measured_at = _cached_or_none(db_file, key)
    # one finally closes the cache connection on every exit (issue #480)
    try:
        if cached is not None:
            log(f"probe cache hit (size probe, CRF {crf})")
            return cached
        command = build_encode_command(
            handbrake,
            sample,
            encoded,
            crf,
            encoder,
            probe_encoder_preset,
            crop=crop,
            encoder_threads=encoder_threads,
        )
        try:
            code, err = _run(command, cancel=cancel)
        except OSError as e:
            raise RuntimeError(f"size probe encode cannot run '{handbrake}': {e}") from e
        if code == -1:
            raise Cancelled("cancelled during size probe")
        if code != 0 or not encoded.is_file() or encoded.stat().st_size == 0:
            raise RuntimeError(f"size probe encode failed (crf {crf}): {err[-400:]}")
        try:
            factor = encoded.stat().st_size / sample.stat().st_size
        finally:
            encoded.unlink()
        _store_probe(connection, key, factor)
        return factor
    finally:
        if connection is not None:
            connection.close()


def recorded_vmaf(score: float, target_vmaf: float) -> float:
    """Rounds a probe's score to the two decimals it is recorded with.

    The search judges the unrounded score (`bisect_crf`); everything after it -
    `target_unreachable`, the plan row, the log, the dashboard - reads the
    recorded one. Plain rounding can carry a score across the target (95.996
    against 96 records 96.0, a miss shown as a pass, issue #595), so a score
    whose rounding would cross is recorded as the next hundredth on its own
    side instead. Every other score is recorded exactly as `round(score, 2)`.

    Args:
        score (float): The measured, unrounded VMAF.
        target_vmaf (float): The VMAF quality floor the score was judged on.

    Returns:
        float: The score at two decimals, below the target exactly when the
            measurement was, and never more than 0.01 from it.
    """
    shown = round(score, 2)
    if (shown < target_vmaf) == (score < target_vmaf):
        return shown
    # a crossing puts score and target within half a hundredth of shown, so
    # one hundredth further lands 0.005 or more clear of the target on the
    # score's side - a margin no float error reaches, unlike floor(score * 100)
    # whose product can round onto the whole hundredth it should stay below
    step = 0.01 if score >= target_vmaf else -0.01
    return round(shown + step, 2)


def find_optimal_crf(
    movie: Path,
    workdir: Path,
    handbrake: str,
    target_vmaf: float = DEFAULT_TARGET_VMAF,
    crf_range: tuple[int, int] = DEFAULT_CRF_RANGE,
    sample_count: int | None = None,
    sample_seconds: float = DEFAULT_SAMPLE_SECONDS,
    sample_every: float | None = DEFAULT_SAMPLE_EVERY,
    encoder: str = "svt_av1",
    probe_encoder_preset: str = "5",
    recipe: VmafRecipe | None = None,
    crop: tuple[int, int, int, int] | None = None,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    progress: ProgressCallback | None = None,
    use_probe_cache: bool = True,
    samples: list[tuple[Path, float]] | None = None,
) -> tuple[int, float, list[SampleProbe]]:
    """Finds the largest CRF that still meets the VMAF target on samples.

    Args:
        movie (Path): The source movie file.
        workdir (Path): Working directory for samples and probes.
        handbrake (str): Path to the HandBrakeCLI binary.
        target_vmaf (float): The VMAF quality floor to meet.
        crf_range (tuple[int, int]): The (lowest, highest) CRF to search.
        sample_count (int): The number of samples to probe.
        sample_seconds (float): The length of each sample in seconds.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        probe_encoder_preset (str): The PROBE's encoder speed preset (a
            measurement setting, issue #22).
        recipe (VmafRecipe | None): The measurement recipe. None derives one
            with no dimensions known (the 1080p model at native size), which
            is the pre-#308 measurement.
        crop (tuple | None): Crop bars (top, bottom, left, right) applied to
            probes and the decision, matching the final encode.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file for failure-evidence logs.
        encoder_threads (int | None): Thread limit for the probe encodes
            (None = no limit; must match the final encode's cap).
        progress (callable | None): Callback progress(dict) for live
            step updates (flow to the UI, never persisted).

    Returns:
        tuple: The chosen CRF, the VMAF measured at that CRF and all probes.

    Raises:
        RuntimeError: If sampling or probing failed.
        Cancelled: When the cancel event fires.
    """
    if samples is None:
        samples = [
            (s.resolve(), offset)
            for s, offset in extract_samples(
                movie,
                workdir,
                sample_count_for(probe_duration_seconds(movie), sample_every, sample_count),
                sample_seconds,
                cancel=cancel,
                progress=progress,
            )
        ]

    probes: list[SampleProbe] = []
    if recipe is None:
        recipe = vmaf_recipe(crop=crop)

    def check(crf: int) -> float:
        _check_cancel(cancel)
        probe_index = len(probes) + 1
        # the total is unknowable while the search still runs: a future pass
        # can early-stop on its own tolerance ladder, so any number here would
        # be invented (issue #631's count, `null` when unknown)
        probe_count = None
        cache_status: list[tuple[bool, str | None]] = []
        if progress:
            progress(
                progress_event(
                    "crf-search",
                    file=file_state(movie.name, str(movie), "crf-search"),
                    probe={
                        "index": probe_index,
                        "count": probe_count,
                        "crf": crf,
                        "vmaf": None,
                        "predicted_bytes": None,
                        "passed": None,
                    },
                    detail=f"probe encode (CRF {crf})",
                )
            )
        vmaf = probe_crf(
            samples,
            crf,
            workdir,
            handbrake,
            movie,
            sample_seconds,
            encoder,
            probe_encoder_preset,
            recipe,
            crop=crop,
            cancel=cancel,
            db_file=db_file,
            encoder_threads=encoder_threads,
            use_probe_cache=use_probe_cache,
            progress=progress,
            probe_index=probe_index,
            probe_count=probe_count,
            cache_status=cache_status,
        )
        # the recorded score keeps the verdict bisect_crf reaches on the
        # unrounded one (issue #595): target_unreachable reads it back
        shown = recorded_vmaf(vmaf, target_vmaf)
        cached = bool(cache_status) and all(hit for hit, _ in cache_status)
        measured_at = min(t for hit, t in cache_status if hit and t) if cached else None
        probes.append(SampleProbe(crf=crf, vmaf=shown, cached=cached, measured_at=measured_at))
        passed = shown >= target_vmaf
        # one line per probe in the transcript (issue #325): during the
        # search the operator saw only 'Probing ...' for minutes with no
        # sign of convergence - the progress event reaches the CLI's bar
        # (transient) and the daemon log, but neither is a transcript line
        log(f"'{movie.name}' probe CRF {crf}: VMAF {shown} (probe {len(probes)})")
        if progress:
            progress(
                progress_event(
                    "crf-search",
                    file=file_state(movie.name, str(movie), "crf-search"),
                    target_vmaf=target_vmaf,
                    probe={
                        "index": len(probes),
                        "count": None,
                        "crf": crf,
                        "vmaf": shown,
                        "predicted_bytes": None,
                        "passed": passed,
                        "cached": cached,
                        "measured_at": measured_at,
                    },
                    detail=f"CRF {crf}: VMAF {shown}",
                )
            )
        return vmaf

    lo, hi = crf_range
    chosen = bisect_crf(check, lo, hi, target_vmaf)
    achieved = next(p.vmaf for p in reversed(probes) if p.crf == chosen)
    if progress and probes:
        # the search knows its actual step count only when it has finished;
        # the final probe event carries it (the issue's count, not a bracket).
        # Its `probe` is the REAL last probe: the merge replaces probes by
        # index, so writing the chosen probe here would delete the last measured
        # row and duplicate the chosen one when chosen != last. The decision
        # rides ONLY in `chosen`, which the UI renders as the chosen line.
        last = probes[-1]
        progress(
            progress_event(
                "crf-search",
                file=file_state(movie.name, str(movie), "crf-search"),
                target_vmaf=target_vmaf,
                probe={
                    "index": len(probes),
                    "count": len(probes),
                    "crf": last.crf,
                    "vmaf": last.vmaf,
                    "predicted_bytes": None,
                    "passed": last.vmaf >= target_vmaf,
                    "cached": last.cached,
                    "measured_at": last.measured_at,
                },
                chosen={
                    "crf": chosen,
                    "vmaf": achieved,
                    "predicted_bytes": None,
                    "reason": None,
                    "source": probe_source(probes),
                },
                source=probe_source(probes),
                measured_at=probe_measured_at(probes),
                detail=f"search complete: {len(probes)} probes",
            )
        )
    return chosen, achieved, probes


def probe_source(probes: list[SampleProbe]) -> str:
    """Returns 'cache' when every probe was reused, else 'measured' (issue #631).

    A mixed search measured at least one sample now, so it is not a cached
    replay even though some rows came from the cache.
    """
    return "cache" if probes and all(p.cached for p in probes) else "measured"


def probe_measured_at(probes: list[SampleProbe]) -> str | None:
    """Returns the original measurement time of a cached replay (issue #631).

    The earliest cached measurement is the batch's "measured <date>"; None for a
    live or mixed search, which has no single original time.
    """
    if not probes or not all(p.cached for p in probes):
        return None
    times = [p.measured_at for p in probes if p.measured_at]
    return min(times) if times else None


def target_unreachable(
    chosen: int, achieved: float, target_vmaf: float, crf_range: tuple[int, int]
) -> bool:
    """Tells whether a finished search missed the target at the CRF floor.

    The one home of gate 7's verdict (issue #591): the search driver, the
    plan and the encode all ask it, so their order cannot drift apart. It
    reads the recorded score, which `recorded_vmaf` keeps on the side of the
    target the search judged the unrounded one on (issue #595).

    Args:
        chosen (int): The CRF the search returned.
        achieved (float): The VMAF measured at that CRF.
        target_vmaf (float): The VMAF quality floor the search aimed at.
        crf_range (tuple[int, int]): The (lowest, highest) CRF searched.

    Returns:
        bool: True when even the lowest CRF of the range scores below the
            target, so no CRF in the range can meet it.
    """
    return achieved < target_vmaf and chosen == crf_range[0]


def best_probe(pairs: Iterable[tuple[int, float]]) -> tuple[int, float] | None:
    """Returns the probe with the highest measured VMAF, as (crf, vmaf).

    Built from a search's probes list for the `target unreachable` skip's
    measured facts (issue #820). A tie goes to the lower CRF, the safer
    quality side, so the choice does not depend on probe order. An empty
    list has no probe and returns None - never an invented pair.

    Args:
        pairs (Iterable[tuple[int, float]]): The probes as (crf, vmaf).

    Returns:
        tuple[int, float] | None: (crf, vmaf) of the best probe, or None.
    """
    best: tuple[int, float] | None = None
    for crf, vmaf in pairs:
        if best is None or vmaf > best[1] or (vmaf == best[1] and crf < best[0]):
            best = (int(crf), float(vmaf))
    return best


def unreachable_example_target(best_vmaf: float) -> float | None:
    """Returns a one-decimal required VMAF below `best_vmaf`, or None.

    Only a best probe whose displayed two-decimal score is above the refusal
    floor (`MIN_TARGET_VMAF`, 80) gets a suggestion (the maintainer's
    2026-12-29 decision, issue #820). The example is the largest one-decimal
    value strictly below the recorded score, clamped to the floor, so it is
    never below the refusal floor or self-contradictory with the displayed
    score.

    Args:
        best_vmaf (float): The best probe's recorded VMAF.

    Returns:
        float | None: The suggested one-decimal target, or None when the
            suggestion must be omitted.
    """
    if round(best_vmaf, 2) <= MIN_TARGET_VMAF:
        return None
    cents = round(best_vmaf * 100) - 1
    return max(MIN_TARGET_VMAF, (cents // 10) / 10.0)


def unreachable_skip_text(target_vmaf: float, best_crf: int, best_vmaf: float) -> str:
    """The operator-facing sentence for a `target unreachable` skip (issue #820).

    Reports only measured facts from the best probe - its VMAF and CRF and
    that no size was measured at that CRF. The lower-target suggestion is
    included only when the best measured VMAF is above the refusal floor of
    80 (`MIN_TARGET_VMAF`), and names the control (`shrinkray setup` or
    `--target-vmaf`) and the rerun that makes ShrinkRay test the file again;
    a savings percentage or the CRF-70 size factor is never printed here,
    because the pipeline measured no size at the chosen CRF. The text starts
    after the "Skipped: " label the CLI prints.

    Args:
        target_vmaf (float): The required VMAF the search aimed at.
        best_crf (int): The best probe's CRF.
        best_vmaf (float): The best probe's recorded VMAF.

    Returns:
        str: The sentence, without a leading "Skipped: " label.
    """
    text = (
        f"target VMAF {target_vmaf:.1f} unreachable. "
        f"Best probe VMAF {best_vmaf:.2f} at CRF {best_crf}. "
        f"No size was measured at CRF {best_crf}."
    )
    example = unreachable_example_target(best_vmaf)
    if example is not None:
        text += (
            f" Set Required VMAF in shrinkray setup (or pass --target-vmaf) below "
            f"{best_vmaf:.2f} (for example {example:.1f}), then run shrinkray plan or "
            "encode again to let ShrinkRay measure whether the file can be encoded."
        )
    return text


def find_optimal_crf_and_skip(
    movie: Path,
    workdir: Path,
    handbrake: str,
    target_vmaf: float = DEFAULT_TARGET_VMAF,
    crf_range: tuple[int, int] = DEFAULT_CRF_RANGE,
    sample_count: int | None = None,
    sample_seconds: float = DEFAULT_SAMPLE_SECONDS,
    sample_every: float | None = DEFAULT_SAMPLE_EVERY,
    encoder: str = "svt_av1",
    probe_encoder_preset: str = "5",
    recipe: VmafRecipe | None = None,
    crop: tuple[int, int, int, int] | None = None,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    progress: ProgressCallback | None = None,
    use_probe_cache: bool = True,
    samples: list[tuple[Path, float]] | None = None,
) -> tuple[int, float, list[SampleProbe], bool, float]:
    """Finds the optimal CRF and predicts whether the encode is worthwhile.

    Before the quality bisect, a single size probe estimates whether the
    re-encode can shrink the file at all (e.g. an already-efficient HEVC
    source may grow). For such titles the expensive search is skipped.

    Args:
        movie (Path): The source movie file.
        workdir (Path): Working directory for samples and probes.
        handbrake (str): Path to the HandBrakeCLI binary.
        target_vmaf (float): The VMAF quality floor to meet.
        crf_range (tuple[int, int]): The (lowest, highest) CRF to search.
        sample_count (int): The number of samples to probe.
        sample_seconds (float): The length of each sample in seconds.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        probe_encoder_preset (str): The PROBE's encoder speed preset (a
            measurement setting, issue #22).
        recipe (VmafRecipe | None): The measurement recipe (model, scale,
            pixel format); None derives the pre-#308 one.
        crop (tuple | None): Crop bars (top, bottom, left, right) applied to
            probes and the decision, matching the final encode.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file for failure-evidence logs.
        encoder_threads (int | None): Thread limit for the probe encodes
            (None = no limit; must match the final encode's cap).
        use_probe_cache (bool): False bypasses the probe-encode cache
            (force_reprobe: the caller asked to measure everything fresh).

    Returns:
        tuple: The chosen CRF, the VMAF at that CRF, all probes, a flag that
            is True when the movie should NOT be re-encoded, and the size
            factor the decision computed for the returned CRF (all-window
            when the cache carries every window's size, the one-window
            fallback otherwise; the top-of-range bound factor when the
            bound itself skipped, or when the search ended unreachable -
            `target_unreachable` - and no size was measured at the chosen
            CRF). The plan reports its estimate from this factor (issue
            #388) instead of re-probing a window of its own. Callers report
            an unreachable search before any size verdict (issue #591).
    """
    if samples is None:
        samples = [
            (s.resolve(), offset)
            for s, offset in extract_samples(
                movie,
                workdir,
                sample_count_for(probe_duration_seconds(movie), sample_every, sample_count),
                sample_seconds,
                cancel=cancel,
                progress=progress,
            )
        ]
    if recipe is None:
        recipe = vmaf_recipe(crop=crop)

    # highest CRF (smallest size) of the search range as the pessimistic
    # bound: if even the most aggressive setting cannot shrink the file,
    # no CRF in the range can
    factor = estimate_size_factor(
        samples,
        workdir,
        handbrake,
        crf_range[1],
        movie,
        sample_seconds,
        encoder,
        probe_encoder_preset,
        crop=crop,
        cancel=cancel,
        db_file=db_file,
        encoder_threads=encoder_threads,
        progress=progress,
        use_probe_cache=use_probe_cache,
    )
    if factor >= 1.0:
        log(
            f"Skipping '{movie.name}': no size gain (re-encode would not "
            f"shrink it, probe factor {factor:.2f} at CRF {crf_range[1]})."
        )
        return crf_range[1], 0.0, [], True, factor

    chosen, achieved, probes = find_optimal_crf(
        movie,
        workdir,
        handbrake,
        target_vmaf=target_vmaf,
        crf_range=crf_range,
        sample_count=sample_count,
        sample_seconds=sample_seconds,
        encoder=encoder,
        probe_encoder_preset=probe_encoder_preset,
        recipe=recipe,
        samples=samples,
        crop=crop,
        cancel=cancel,
        db_file=db_file,
        encoder_threads=encoder_threads,
        progress=progress,
        use_probe_cache=use_probe_cache,
    )
    # gate 7 before gate 8 (issue #591, docs/encode-decision.md "The pipeline,
    # in order"): a search that ended below the target at the floor is skipped
    # for its quality, whatever the size there, so the size is not measured.
    # skip=True is the safe direction: a caller that missed the reason check
    # would mislabel the skip, never encode a file below the target.
    if target_unreachable(chosen, achieved, target_vmaf, crf_range):
        return chosen, achieved, probes, True, factor
    # the bound above answered "can ANY CRF in the range shrink this file?".
    # The product asks a narrower question: would THIS file, at the CRF the
    # search picked, actually get smaller? The chosen CRF sits far below the
    # range's top, so the file there is much bigger and can still grow.
    chosen_factor = check_chosen_crf_shrinks(
        samples,
        workdir,
        handbrake,
        chosen,
        movie,
        sample_seconds,
        encoder,
        probe_encoder_preset,
        recipe,
        crop=crop,
        cancel=cancel,
        db_file=db_file,
        encoder_threads=encoder_threads,
        progress=progress,
        use_probe_cache=use_probe_cache,
    )
    if chosen_factor >= 1.0:
        log(
            f"Skipping '{movie.name}': no size gain (re-encode would not "
            f"shrink it, probe factor {chosen_factor:.2f} at the chosen CRF {chosen})."
        )
        return chosen, achieved, probes, True, chosen_factor
    return chosen, achieved, probes, False, chosen_factor


def check_chosen_crf_shrinks(
    samples: list[tuple[Path, float]],
    workdir: Path,
    handbrake: str,
    chosen: int,
    movie: Path,
    sample_seconds: float,
    encoder: str,
    probe_encoder_preset: str,
    recipe: VmafRecipe | None = None,
    crop: tuple[int, int, int, int] | None = None,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    progress: ProgressCallback | None = None,
    use_probe_cache: bool = True,
) -> float:
    """Returns the size factor at the CRF the search actually chose.

    The top-of-range probe (crf_range[1]) is a *bound*: it answers "can any CRF
    in the range shrink this file?". It is not the question the product asks.
    crf_range[1] is far below the VMAF target, so the file there is tiny; the
    chosen CRF is much lower and the file much bigger. A title can pass the bound
    and still grow at the CRF that gets encoded.

    This used to cost one sample encode; since issue #314 the VMAF probes'
    encoded byte counts live in the cache beside their scores, so the factor
    is the total over ALL windows when every window's entry carries a size
    (ab-av1's estimate over all samples). A missing entry (pre-#314 rows, no
    database, cache bypass) falls back to the single-window encode below -
    a miss degrades to the old behaviour, never to a guess. The bypass is
    ENTIRE (issue #391): use_probe_cache=False means the stored sizes are
    not read either - the caller (--replan) wants independence from
    everything stored, and one fresh window encode buys it.

    Args:
        samples (list[tuple[Path, float]]): The sample windows.
        workdir (Path): Working directory for probe files.
        handbrake (str): Path to the HandBrakeCLI binary.
        chosen (int): The CRF the search selected.
        movie (Path): The source movie (cache identity).
        sample_seconds (float): The sample window's length in seconds.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        probe_encoder_preset (str): The PROBE's speed preset.
        recipe (VmafRecipe | None): The measurement recipe (part of the
            cache key the probe rows were stored under). None derives one with
            no dimensions known, which cannot match a row the search stored.
        crop (tuple | None): Crop bars applied to the probe encode.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file for failure-evidence logs.
        encoder_threads (int | None): Thread limit for the probe encode.
        progress (ProgressCallback | None): Live-progress callback.
        use_probe_cache (bool): False bypasses the probe cache.

    Returns:
        float: The encoded/source size ratio at the chosen CRF.
    """
    if recipe is None:
        recipe = vmaf_recipe(crop=crop)
    # issue #314: the chosen-CRF size decision comes from ALL windows' probe
    # encodes - the VMAF probes already encoded every window at the chosen
    # CRF and the cache now records each encoded byte count beside its
    # score. When every window's entry carries a size, the factor is the
    # total encoded over the total sample bytes (ab-av1's estimate over all
    # samples); when ANY window misses (pre-#314 cache rows, no database,
    # cache bypass, a database that cannot be opened or read - issue #507)
    # the decision falls back to the single-window encode - a miss degrades
    # to the old behaviour, never to a guess.
    if db_file is not None and use_probe_cache:
        from shrinkray import db as _db

        tool_versions = _tool_versions(handbrake)
        keys = [
            probe_cache_key(
                movie,
                offset,
                sample_seconds,
                chosen,
                encoder,
                probe_encoder_preset,
                crop,
                encoder_threads,
                tool_versions,
                recipe.identifier(),
            )
            for _sample, offset in samples
        ]
        sizes: list[int] = []
        connection: sqlite3.Connection | None = None
        try:
            connection = _db.connect(db_file)
            for key in keys:
                entry = _db.get_probe_entry(connection, key)
                if entry is None or entry[1] is None:
                    break
                sizes.append(entry[1])
        except (OSError, sqlite3.Error) as e:
            # only the database failures are caught here: a missing sample
            # or binary still fails as itself, outside this block
            log(f"The probe cache is unavailable ({e}); sizing from one window.")
            sizes = []
        finally:
            if connection is not None:
                connection.close()
        if sizes and len(sizes) == len(samples):
            sample_total = sum(sample.stat().st_size for sample, _offset in samples)
            if sample_total > 0:
                log(
                    f"size at chosen CRF {chosen}: all {len(samples)} probe "
                    "windows' encoded bytes reused (issue #314)"
                )
                return sum(sizes) / sample_total
    return estimate_size_factor(
        samples,
        workdir,
        handbrake,
        chosen,
        movie,
        sample_seconds,
        encoder,
        probe_encoder_preset,
        crop=crop,
        cancel=cancel,
        db_file=db_file,
        encoder_threads=encoder_threads,
        progress=progress,
        use_probe_cache=use_probe_cache,
    )


class SkipEncode(Exception):
    """Raised when the probing decides a movie should not be encoded.

    The skip carries its evidence - the best CRF, the VMAF measured
    there and how many probes were spent - so a later run can tell
    'already probed at the floor and failed' from 'never probed'
    instead of re-deriving the same verdict every run.

    Attributes:
        chosen_crf (int | None): The best CRF the search reached.
        achieved_vmaf (float | None): The VMAF measured there.
        probe_count (int): How many CRF probes were spent.
        best_probe_crf (int | None): On a `target unreachable` skip, the CRF
            of the probe with the highest recorded VMAF, built from the probes
            list (issue #820).
        best_probe_vmaf (float | None): The recorded VMAF of that best probe.
        probes (list[SampleProbe]): The probes the search measured, so the
            encode path can record the skip's plan with them (issue #820).
        crop (tuple[int, int, int, int] | None): The bars the search detected
            (the plan fingerprint's crop).
        vmaf_recipe (str): The measurement recipe's fingerprint (the plan
            fingerprint's recipe).
    """

    def __init__(
        self,
        message: str,
        chosen_crf: int | None = None,
        achieved_vmaf: float | None = None,
        probe_count: int = 0,
        best_probe_vmaf: float | None = None,
        best_probe_crf: int | None = None,
        probes: list[SampleProbe] | None = None,
        crop: tuple[int, int, int, int] | None = None,
        vmaf_recipe: str = "",
    ) -> None:
        super().__init__(message)
        self.chosen_crf = chosen_crf
        self.achieved_vmaf = achieved_vmaf
        self.probe_count = probe_count
        self.best_probe_vmaf = best_probe_vmaf
        self.best_probe_crf = best_probe_crf
        self.probes = list(probes) if probes is not None else []
        self.crop = crop
        self.vmaf_recipe = vmaf_recipe
