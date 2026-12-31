"""The encode pipeline: from movie list to verified output.

Moved verbatim from encode.py (issue #97 phase 3): the command runner
(_encode_with_command), the disk guard (check_disk_space/disk_free_bytes)
and the result type. The stall watchdog and its configuration stay in
tools/process.py; the command builders stay in tools/handbrake.py.
The fixed-preset batch encoders were deleted with the fixed path itself
(issue #329): the measured quality search is the only encode mode (issue
#202, invariant 6).
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from shrinkray.config import (
    DEFAULT_ENCODER_PRESET,
    DEFAULT_MIN_SOURCE_HEIGHT,
    DEFAULT_MIN_SOURCE_WIDTH,
)
from shrinkray.db import OUTPUT_NOT_SMALLER, escaped_text
from shrinkray.engine.crop import (
    CROP_DETECT_LIMIT as CROP_DETECT_LIMIT,
)
from shrinkray.engine.crop import (
    DEFAULT_CROP_SAMPLE_COUNT as DEFAULT_CROP_SAMPLE_COUNT,
)
from shrinkray.engine.crop import (
    MIN_BAR_PERCENT as MIN_BAR_PERCENT,
)
from shrinkray.engine.crop import (
    crop_bars_or_fallback,
)
from shrinkray.engine.crop import (
    detect_crop_rect as detect_crop_rect,
)
from shrinkray.engine.crop import (
    detect_crop_summary_cached as detect_crop_summary_cached,
)
from shrinkray.engine.encoders import (
    DEFAULT_ENCODER as DEFAULT_ENCODER,
)
from shrinkray.engine.encoders import (
    encoder_for as encoder_for,
)
from shrinkray.engine.identity import (
    capture_run_identity as capture_run_identity,
)
from shrinkray.engine.identity import (
    ensure_unchanged as ensure_unchanged,
)
from shrinkray.engine.identity import (
    probe_scratch_prefix as probe_scratch_prefix,
)
from shrinkray.engine.plan import (
    CANDIDATE_CODECS as CANDIDATE_CODECS,
)
from shrinkray.engine.plan import (
    KEPT_ORIGINAL_REASON as KEPT_ORIGINAL_REASON,
)
from shrinkray.engine.plan import (
    MIN_ENCODE_SECONDS as MIN_ENCODE_SECONDS,
)
from shrinkray.engine.plan import (
    QualityResult as QualityResult,
)
from shrinkray.engine.plan import (
    _lookup_plan as _lookup_plan,
)
from shrinkray.engine.plan import (
    _plan_crop as _plan_crop,
)
from shrinkray.engine.plan import (
    _plan_probes as _plan_probes,
)
from shrinkray.engine.plan import (
    allowed_codecs as allowed_codecs,
)
from shrinkray.engine.plan import (
    encode_fingerprint,
    kept_original_error,
    predicted_size_from_split,
    source_stream_split,
)
from shrinkray.engine.plan import (
    is_1080p_class as is_1080p_class,
)
from shrinkray.engine.plan import (
    kept_original_skip as kept_original_skip,
)
from shrinkray.engine.plan import (
    plan_quality as plan_quality,
)
from shrinkray.engine.plan import (
    source_bit_depth as source_bit_depth,
)
from shrinkray.engine.plan import (
    source_codec as source_codec,
)
from shrinkray.engine.progress import event as progress_event
from shrinkray.engine.progress import file_state
from shrinkray.engine.samples import (
    DEFAULT_SAMPLE_EVERY as DEFAULT_SAMPLE_EVERY,
)
from shrinkray.engine.samples import (
    DEFAULT_SAMPLE_SECONDS as DEFAULT_SAMPLE_SECONDS,
)
from shrinkray.engine.samples import (
    ProgressCallback as ProgressCallback,
)
from shrinkray.engine.samples import (
    extract_samples as extract_samples,
)
from shrinkray.engine.search import (
    DEFAULT_CRF_RANGE as DEFAULT_CRF_RANGE,
)
from shrinkray.engine.search import (
    DEFAULT_TARGET_VMAF as DEFAULT_TARGET_VMAF,
)
from shrinkray.engine.search import (
    SampleProbe as SampleProbe,
)
from shrinkray.engine.search import (
    SkipEncode as SkipEncode,
)
from shrinkray.engine.search import (
    _cached_or_none as _cached_or_none,
)
from shrinkray.engine.search import (
    _store_probe as _store_probe,
)
from shrinkray.engine.search import (
    best_probe as best_probe,
)
from shrinkray.engine.search import (
    estimate_size_factor as estimate_size_factor,
)
from shrinkray.engine.search import (
    find_optimal_crf as find_optimal_crf,
)
from shrinkray.engine.search import (
    find_optimal_crf_and_skip as find_optimal_crf_and_skip,
)
from shrinkray.engine.search import (
    probe_cache_key as probe_cache_key,
)
from shrinkray.engine.search import (
    probe_crf as probe_crf,
)
from shrinkray.engine.search import (
    probe_measured_at as probe_measured_at,
)
from shrinkray.engine.search import (
    probe_source as probe_source,
)
from shrinkray.engine.search import (
    sample_count_for as sample_count_for,
)
from shrinkray.engine.search import target_unreachable, unreachable_skip_text
from shrinkray.logger import log, log_error
from shrinkray.tools import process as resources
from shrinkray.tools.ffprobe import (
    probe_duration_seconds as probe_duration_seconds,
)
from shrinkray.tools.ffprobe import (
    run_ffprobe as run_ffprobe,
)
from shrinkray.tools.handbrake import (
    HANDBRAKE_BINARY as HANDBRAKE_BINARY,
)
from shrinkray.tools.handbrake import (
    build_encode_command as build_encode_command,
)
from shrinkray.tools.handbrake import (
    canonical_language as canonical_language,
)
from shrinkray.tools.handbrake import (
    find_handbrake as find_handbrake,
)
from shrinkray.tools.handbrake import (
    output_muxer as output_muxer,
)
from shrinkray.tools.handbrake import (
    parse_progress_line as parse_progress_line,
)
from shrinkray.tools.handbrake import (
    resolved_language_filter as resolved_language_filter,
)
from shrinkray.tools.handbrake import (
    tag_lookup_language as tag_lookup_language,
)
from shrinkray.tools.process import (
    DEFAULT_STALL_MINUTES as DEFAULT_STALL_MINUTES,
)
from shrinkray.tools.process import (
    Cancelled as Cancelled,
)
from shrinkray.tools.process import (
    configure_stall as configure_stall,
)
from shrinkray.tools.process import (
    spawn_kwargs as spawn_kwargs,
)
from shrinkray.tools.process import (
    stall_timeout_seconds as stall_timeout_seconds,
)
from shrinkray.tools.process import (
    terminate_tree as terminate_tree,
)
from shrinkray.tools.vmaf import (
    _tool_versions as _tool_versions,
)
from shrinkray.tools.vmaf import (
    remux_subtitle_dispositions as remux_subtitle_dispositions,
)
from shrinkray.tools.vmaf import (
    vmaf_recipe as vmaf_recipe,
)

# full-file verification was removed in v0.8.0 (issue #605): the probe
# sampling is the quality evidence, and the artifact checks stay


def cap_threads(max_threads: int | None) -> int | None:
    """Normalizes a configured thread cap into an encoder thread count.

    Args:
        max_threads (int | None): The configured cap (0 or None = no cap;
            negative values are also treated as no cap).

    Returns:
        int | None: The thread count for HandBrake's ``--encopts pin=N``
            option (the SVT-AV1 pin; None when uncapped).
    """
    if max_threads is None or max_threads <= 0:
        return None
    return max_threads


def check_disk_space(target_dir: Path, required_bytes: int) -> tuple[bool, str, int | None]:
    """Checks whether the target's drive can hold the required bytes.

    The honest worst-case bound for a re-encode run is the SUM of the
    pending inputs (the estimate can be wrong; the inputs exist and can
    not shrink below themselves). Returns a problem description instead
    of raising so callers can choose error vs warning.

    Args:
        target_dir (Path): The directory the encodes write into (its drive
            is checked; created if missing).
        required_bytes (int): The worst-case bytes needed.

    Returns:
        tuple[bool, str, int | None]: (ok, message, free bytes). ok=False =>
            the encode cannot finish; ok=True with a non-empty message => tight
            but possible (the caller warns); ok=True with an empty message =>
            plenty. The free bytes are None when the drive could not be read.
    """
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(target_dir).free
    except OSError as e:
        # unreadable drive (network share without statvfs etc.): degrade
        # gracefully - never block an encode on a broken probe
        return True, f"disk space could not be checked ({e})", None
    if free < required_bytes:
        return (
            False,
            f"not enough disk space on '{target_dir}': "
            f"{free / (1024**3):.1f} GB free, need up to {required_bytes / (1024**3):.1f} GB "
            f"(worst case = the pending inputs' total size)",
            free,
        )
    if free < required_bytes * 1.5:
        return (
            True,
            f"disk space is tight on '{target_dir}': {free / (1024**3):.1f} GB free, "
            f"up to {required_bytes / (1024**3):.1f} GB needed",
            free,
        )
    return True, "", free


DISK_FREE_FLOOR_BYTES = 1 * 1024**3


class DiskFull(Cancelled):
    """The disk watchdog ended the final encode: nobody asked for a cancel."""


def _terminate(popen: subprocess.Popen) -> None:
    """Terminates a child INCLUDING its descendants (tree-safe).

    Args:
        popen (subprocess.Popen): The child to stop.
    """
    resources.terminate_tree(popen)


def disk_free_bytes(target_dir: Path) -> int | None:
    """Reads the free bytes on the drive of target_dir (None if unreadable).

    Args:
        target_dir (Path): Any directory on the drive to check.

    Returns:
        int | None: Free bytes, or None when the drive cannot be probed
            (the watchdog must never crash an encode on a broken statvfs).
    """
    try:
        return shutil.disk_usage(target_dir).free
    except OSError:
        return None


@dataclass
class EncodeResult:
    """Result of a HandBrake encode.

    Attributes:
        input (Path): The input file.
        output (Path): The output file.
        success (bool): True if the encode succeeded.
        input_size (int): Size of the input file in bytes.
        output_size (int): Size of the output file in bytes.
        error (str | None): The error message if the encode failed.
        cancelled (bool): True when the encode was aborted by the job's
            cancel event (the output is partial and was removed).
        disk_full (bool): The cancel came from the disk watchdog.
    """

    input: Path
    output: Path
    success: bool
    input_size: int = 0
    output_size: int = 0
    error: str | None = None
    cancelled: bool = False
    disk_full: bool = False
    input_width: int | None = None
    input_height: int | None = None
    input_codec: str | None = None
    input_duration: float | None = None

    @property
    def saved_percent(self) -> float:
        """Percentage of disk space saved by the encode."""
        if self.input_size <= 0 or self.output_size <= 0:
            return 0.0
        return round((1 - self.output_size / self.input_size) * 100, 2)


@dataclass(frozen=True)
class _TrackInfo:
    """One audio or subtitle stream's kind, language, flags and title."""

    kind: str
    language: str
    default: bool
    forced: bool
    name: str = ""


def _same_language(first: str, second: str) -> bool:
    """Whether two tags name the same language as HandBrake resolves them.

    Both sides go through HandBrake's lang_for_code2 rule: ISO 639-2/T and /B
    spellings unify, while 2-letter tags, BCP 47 tags whose first three
    characters are not a 639-2 code (such as "en-US") and unknown 3-letter
    codes resolve to "und" (the code HandBrake writes for them). A 639-2
    prefix such as "eng-US" resolves to that language.
    """
    return canonical_language(first) == canonical_language(second)


def _kept_tracks(
    tracks: list[_TrackInfo], kind: str, languages: list[str] | None
) -> list[_TrackInfo]:
    """Returns the tracks of one kind the configured language filter keeps.

    With no filter (or only blank entries) every track of that kind is kept.
    Otherwise the filter resolves once through resolved_language_filter (the
    same codes HandBrake receives: ISO 639-2/T or "any" for an unknown entry)
    and a track in the file's own order is kept when HandBrake's scan finds
    its language, or when the raw tag itself names a filtered language even
    though HandBrake's lang_for_code2 scan turns it into "und" (a 2-letter
    tag such as "en", a BCP 47 tag whose first three characters are not a
    639-2 code such as "en-US", or an obsolete 2-letter code such as "iw").
    Keeping that expectation visible is what makes HandBrake dropping such a
    track a reported lost track instead of a silently approved drop. Tracks
    without a language tag count as "und" and a filter that does not list
    "und" may drop them.

    Args:
        tracks (list): The probed tracks.
        kind (str): 'audio' or 'subtitle'.
        languages (list | None): The configured filter, None/empty for all.

    Returns:
        list[_TrackInfo]: The kept tracks in file order.
    """
    selected = [track for track in tracks if track.kind == kind]
    wanted = set(resolved_language_filter(languages))
    if not wanted or "any" in wanted:
        return selected
    return [
        track
        for track in selected
        if canonical_language(track.language) in wanted
        or tag_lookup_language(track.language) in wanted
    ]


def _match_source_track(
    expected: list[_TrackInfo], used: set[int], output: _TrackInfo
) -> int | None:
    """Returns the next unused source track index matching the output's language."""
    for index, source in enumerate(expected):
        if index not in used and _same_language(source.language, output.language):
            return index
    return None


def _pair_subtitle_tracks(
    expected: list[_TrackInfo], output_subs: list[_TrackInfo]
) -> list[tuple[_TrackInfo, _TrackInfo]] | None:
    """Pairs each output subtitle stream with its source track by language.

    HandBrake's --subtitle-lang-list emits kept tracks grouped by the filter's
    language order while the source keeps its own order, so matching each
    output stream to the next unused source track of the same HandBrake
    language (source order within one language) pairs them independently of
    that emission order. Returns None when the counts differ or a stream has
    no unused counterpart (HandBrake lost or added a track).

    Args:
        expected (list): The source subtitle tracks the filter keeps.
        output_subs (list): The output's subtitle streams in container order.

    Returns:
        list[tuple[_TrackInfo, _TrackInfo]] | None: (source, output) pairs in
            output stream order, or None when the streams cannot be paired.
    """
    if len(expected) != len(output_subs):
        return None
    used: set[int] = set()
    pairs: list[tuple[_TrackInfo, _TrackInfo]] = []
    for output in output_subs:
        match = _match_source_track(expected, used, output)
        if match is None:
            return None
        used.add(match)
        pairs.append((expected[match], output))
    return pairs


def _subtitle_pairing_detail(expected: list[_TrackInfo], output_subs: list[_TrackInfo]) -> str:
    """Explains why the output's subtitle streams could not be paired."""
    if len(expected) != len(output_subs):
        return (
            "unverifiable: subtitle tracks could not be matched for the flag check "
            f"(expected {len(expected)} subtitle track(s), found {len(output_subs)})"
        )
    used: set[int] = set()
    for index, output in enumerate(output_subs, 1):
        match = _match_source_track(expected, used, output)
        if match is None:
            remaining = next((source for i, source in enumerate(expected) if i not in used), None)
            source_tag = escaped_text(remaining.language) if remaining is not None else "?"
            return (
                "unverifiable: subtitle tracks could not be matched for the flag check "
                f"(track {index}: source '{source_tag}', output '{escaped_text(output.language)}')"
            )
        used.add(match)
    return (
        "unverifiable: subtitle tracks could not be matched for the flag check "
        f"(expected {len(expected)} subtitle track(s), found {len(output_subs)})"
    )


def _desired_subtitle_flags(
    pairs: list[tuple[_TrackInfo, _TrackInfo]], output_file: Path
) -> tuple[list[tuple[bool, bool]], bool]:
    """Returns the desired (default, forced) flags and the container-default flag.

    The source track's flags, except that a container whose muxer always
    enables the first subtitle track (MP4/MOV family; HandBrake's MP4 output)
    requires default on the first subtitle stream when no source subtitle is
    default, so that container-required default is accepted as the desired
    value there. The second return value says whether that rule replaced the
    source flags, so the log line and the desired flags come from the same
    rule.

    Args:
        pairs (list): (source, output) subtitle pairs in output stream order.
        output_file (Path): The output file (its extension names the container).

    Returns:
        tuple[list[tuple[bool, bool]], bool]: Desired (default, forced) flags
            per output subtitle stream, and whether the container-required
            first-subtitle default was applied.
    """
    desired = [(source.default, source.forced) for source, _ in pairs]
    container_default = (
        _is_isobff(output_file) and bool(desired) and not any(default for default, _ in desired)
    )
    if container_default:
        desired[0] = (True, desired[0][1])
    return desired, container_default


def _stream_tracks(file: Path) -> list[_TrackInfo]:
    """Reads audio/subtitle stream languages, flags and names via ffprobe.

    tools.ffprobe.run_ffprobe is the one ffprobe implementation (review
    finding 5: no second subprocess copy in the engine); its RuntimeError
    (missing binary, timeout, bad json) is the caller's unverifiable case.
    The language is the raw tag lowercased ("und" when ffprobe tags none);
    the HandBrake lang_for_code2 normalization happens in canonical_language
    when tracks are paired. Any control characters in the tag are escaped
    where it enters a message (issue #889 review). The disposition flags come
    from the same probe, so track counts and the issue #889 flag check read
    one external fact. The name is the stream's title metadata as ffprobe
    exposes it (the `name` tag of an MP4 track, or `title`), used to keep
    HandBrake's track names across the disposition remux.

    Args:
        file (Path): The media file to probe.

    Returns:
        list[_TrackInfo]: The audio and subtitle tracks in stream order.
    """
    streams = run_ffprobe(file).get("streams", [])
    tracks: list[_TrackInfo] = []
    for stream in streams:
        kind = stream.get("codec_type")
        if kind not in ("audio", "subtitle"):
            continue
        tags = stream.get("tags") or {}
        language = (tags.get("language") or "und").strip().lower()
        name = str(tags.get("name") or tags.get("title") or "")
        disposition = stream.get("disposition") or {}
        tracks.append(
            _TrackInfo(
                kind=kind,
                language=language,
                default=bool(disposition.get("default")),
                forced=bool(disposition.get("forced")),
                name=name,
            )
        )
    return tracks


@dataclass(frozen=True)
class _StreamLayout:
    """Content stream counts per kind and chapter count of one file."""

    streams: dict[str, int]
    chapters: int


# the remux command maps exactly these content stream kinds (data streams
# such as an MP4 chapter track are not mapped; -map_chapters 0 rewrites the
# chapters), so these are the counts its verification compares
_REMUX_STREAM_KINDS = ("video", "audio", "subtitle", "attachment")


def _stream_layout(file: Path) -> _StreamLayout:
    """Counts content streams per kind and chapters via one ffprobe call.

    The disposition remux copies video, audio, subtitle and attachment
    streams and rewrites the chapter list; comparing these counts between
    the output and the remuxed temp file catches a remux that dropped a
    chapter or track even when ffmpeg exits 0 (issue #889 review).

    Args:
        file (Path): The media file to probe.

    Returns:
        _StreamLayout: Content stream counts per kind and chapter count.
    """
    data = run_ffprobe(file)
    counts: dict[str, int] = {}
    for stream in data.get("streams", []):
        kind = stream.get("codec_type")
        if kind in _REMUX_STREAM_KINDS:
            counts[kind] = counts.get(kind, 0) + 1
    return _StreamLayout(counts, len(data.get("chapters") or []))


def _is_isobff(path: Path) -> bool:
    """Whether HandBrake writes this output's container as ISO base media (MP4/MOV)."""
    return output_muxer(path) == "mp4"


FLAGS_TEMP_PREFIX = ".shrinkray-flags-"

# a same-container stream copy keeps every packet and differs only in a tiny
# amount of container overhead (measured 0-40 bytes on Matroska/MP4 remuxes);
# a drop of 2% or more means a truncated file whose header still states the
# full duration (MKV and faststart MP4 keep the duration in the header).
REMUX_MIN_SIZE_RATIO = 0.98


def flags_temp_path(output: Path) -> Path:
    """Returns the deterministic sibling temp name restore_subtitle_flags uses.

    A fixed-length name derived from the output name (a 16-hex digest) keeps
    it unique per output, short enough for long file names, and findable by
    recovery after a kill mid-remux (clear_stale_partial/clear_interrupted).
    The output's suffix is kept so the temp looks like the output it belongs
    to; the remux pins its muxer with -f rather than relying on the suffix.

    Args:
        output (Path): The encoded output being rewritten.

    Returns:
        Path: `.shrinkray-flags-<16 hex digits><suffix>` beside `output`.
    """
    digest = hashlib.sha256(os.fsencode(output.name)).hexdigest()[:16]
    return output.with_name(f"{FLAGS_TEMP_PREFIX}{digest}{output.suffix}")


def _remove_quietly(path: Path) -> None:
    """Removes a restore temp/output without masking the original failure."""
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        log_error(f"Could not remove '{path}' while restoring subtitle flags: {e}")


def restore_subtitle_flags(
    input_file: Path,
    output_file: Path,
    subtitle_languages: list[str] | None = None,
    cancel: threading.Event | None = None,
) -> str | None:
    """Restores the source's subtitle default/forced flags on an encoded output.

    HandBrake 1.11.2's muxer sets AV_DISPOSITION_FORCED on every pass-through
    subtitle whose output config is marked default and never writes a source
    forced flag as a disposition (libhb/muxavformat.c and libhb/stream.c,
    issue #889), and no CLI option separates the two. When the output's kept
    subtitle tracks differ from the source's flags, one ffmpeg stream-copy
    remux writes the source flags into the deterministic sibling temporary
    file and atomically replaces the output after verifying the temp file's
    duration, size (a same-container stream copy is nearly identical, so a
    big drop is a truncated file whose header still states the full duration),
    chapter count, content stream counts and subtitle flags, and preserving
    the output's mode and the MP4 brand and track names HandBrake wrote. In
    an MP4/MOV-family container whose
    muxer requires an enabled first subtitle track, a source with no default
    subtitle keeps that container-required default (logged). The 1:1 check
    that follows verifies the result; a restore that cannot run leaves the
    output as HandBrake wrote it and returns the cause, which the 1:1 check
    carries in its finding (which declines the swap).

    Args:
        input_file (Path): The source file (the flags to restore).
        output_file (Path): The encoded output to rewrite in place.
        subtitle_languages (list | None): The configured subtitle language
            filter (same meaning as tracks_survived).
        cancel (threading.Event | None): Cooperative cancellation.

    Returns:
        str | None: None when the flags already match or were restored; the
            cause when the restore could not run.

    Raises:
        Cancelled: When the cancel event fires during the remux; the partial
            temp file and the unverified output are removed first.
    """
    try:
        tracks_in = _stream_tracks(input_file)
        tracks_out = _stream_tracks(output_file)
    except (RuntimeError, OSError, ValueError):
        # tracks_survived probes again and reports the unverifiable artifact
        return None
    expected = _kept_tracks(tracks_in, "subtitle", subtitle_languages)
    output_subs = [track for track in tracks_out if track.kind == "subtitle"]
    pairs = _pair_subtitle_tracks(expected, output_subs)
    if pairs is None:
        return None
    desired, container_default = _desired_subtitle_flags(pairs, output_file)
    if container_default:
        log(
            "MP4/MOV enables the first subtitle track; the source had no "
            f"default subtitle on '{escaped_text(input_file.name)}'"
        )
    if desired == [(track.default, track.forced) for track in output_subs]:
        return None
    stream_titles: list[tuple[str, int, str]] = []
    for kind in ("audio", "subtitle"):
        ordinal = 0
        for track in tracks_out:
            if track.kind != kind:
                continue
            if track.name:
                stream_titles.append((kind, ordinal, track.name))
            ordinal += 1
    try:
        info = output_file.stat()
    except OSError as e:
        return f"cannot read the encoded output: {e}"
    size = info.st_size
    mode = info.st_mode & 0o777
    free = disk_free_bytes(output_file.parent)
    if free is not None and free < size + DISK_FREE_FLOOR_BYTES:
        return (
            f"not enough disk space: {size / (1024**3):.1f} GB needed plus the "
            f"{DISK_FREE_FLOOR_BYTES / (1024**3):.1f} GB free-space reserve, "
            f"{free / (1024**3):.1f} GB free"
        )
    temp_path = flags_temp_path(output_file)
    try:
        temp_path.unlink(missing_ok=True)
        fd = os.open(temp_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
    except OSError as e:
        return f"cannot create the temporary file: {e}"
    try:
        remux_subtitle_dispositions(
            output_file, temp_path, desired, cancel=cancel, stream_titles=stream_titles
        )
        if not durations_match(input_file, temp_path):
            raise RuntimeError("the remuxed file is truncated (duration mismatch)")
        remux_size = temp_path.stat().st_size
        if remux_size < size * REMUX_MIN_SIZE_RATIO:
            raise RuntimeError(
                f"the remuxed file is truncated or incomplete ({remux_size} bytes, "
                f"expected about {size})"
            )
        try:
            expected_layout = _stream_layout(output_file)
            remuxed_layout = _stream_layout(temp_path)
        except (RuntimeError, OSError, ValueError) as e:
            raise RuntimeError(f"could not verify the remuxed file: {e}") from e
        if remuxed_layout.chapters != expected_layout.chapters:
            raise RuntimeError(
                f"the remuxed file has {remuxed_layout.chapters} chapter(s), "
                f"expected {expected_layout.chapters}"
            )
        changed_streams = [
            f"{kind}: {remuxed_layout.streams.get(kind, 0)} "
            f"(expected {expected_layout.streams.get(kind, 0)})"
            for kind in _REMUX_STREAM_KINDS
            if remuxed_layout.streams.get(kind, 0) != expected_layout.streams.get(kind, 0)
        ]
        if changed_streams:
            raise RuntimeError(
                "the remuxed file changed the stream counts: " + ", ".join(changed_streams)
            )
        try:
            remuxed = _stream_tracks(temp_path)
        except (RuntimeError, OSError, ValueError) as e:
            raise RuntimeError(f"could not verify the remuxed file: {e}") from e
        remuxed_subs = [track for track in remuxed if track.kind == "subtitle"]
        if len(remuxed_subs) != len(desired):
            raise RuntimeError(
                f"the remuxed file has {len(remuxed_subs)} subtitle track(s), "
                f"expected {len(desired)}"
            )
        mismatches: list[str] = []
        for index, (want, got) in enumerate(zip(desired, remuxed_subs, strict=True), 1):
            if (got.default, got.forced) != want:
                mismatches.append(
                    f"track {index} ({escaped_text(got.language)}): "
                    f"wanted default {int(want[0])} forced {int(want[1])}, "
                    f"got default {int(got.default)} forced {int(got.forced)}"
                )
        if mismatches:
            raise RuntimeError(
                "the remuxed file did not take the requested subtitle flags: "
                + "; ".join(mismatches)
            )
        os.chmod(temp_path, mode)
        with temp_path.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temp_path, output_file)
    except Cancelled:
        _remove_quietly(temp_path)
        _remove_quietly(output_file)
        raise
    except RuntimeError as e:
        _remove_quietly(temp_path)
        return str(e)
    except OSError as e:
        _remove_quietly(temp_path)
        return f"could not write the restored output: {e}"
    log(f"Restored subtitle flags from the source on '{escaped_text(input_file.name)}'")
    return None


def _subtitle_flags_restore_planned(input_file: Path, subtitle_languages: list[str] | None) -> bool:
    """Whether HandBrake is expected to need the subtitle-flag remux.

    HandBrake 1.11.2 sets forced on every source-default subtitle and drops a
    source forced flag, so any kept subtitle track with a default or forced
    flag is expected to need the stream-copy remux. A probe failure answers
    False: the preflight only budgets the extra output-sized copy when the
    remux is expected, and the restore itself reports its real outcome later.

    Args:
        input_file (Path): The source file.
        subtitle_languages (list | None): The configured subtitle filter.

    Returns:
        bool: True when a kept subtitle track carries a default or forced flag.
    """
    try:
        tracks = _stream_tracks(input_file)
    except (RuntimeError, OSError, ValueError):
        return False
    return any(
        track.default or track.forced
        for track in _kept_tracks(tracks, "subtitle", subtitle_languages)
    )


def tracks_survived(
    input_file: Path,
    output_file: Path,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> tuple[bool, str]:
    """Checks that the encoded output kept every track the encode must keep.

    "Audio and subtitles are copied 1:1" is a claim this function makes
    testable (issue #240): HandBrake drops tracks silently when the muxer
    cannot carry them (PGS/DVB subtitles on MP4) or a filter removes them.
    A mismatch is a FAILURE of the 1:1 promise, reported per track kind.
    Subtitle default and forced flags are part of that promise (issue #889):
    HandBrake 1.11.2 marks a pass-through default subtitle forced and drops a
    source forced flag on a non-default track, so a changed flag is reported
    as a verification finding too. An MP4/MOV-family output whose muxer
    enables the first subtitle track when the source has no default subtitle
    keeps that container-required default: _desired_subtitle_flags accepts
    it (restore_subtitle_flags logs the difference) instead of refusing the
    film after a full encode.

    The configured language filters (issue #240) set what the encode is
    ALLOWED to drop: a track whose language is outside an active filter is
    expected missing and never flags the check (review finding 2) - only a
    track the filter should have kept can be lost. A filter that matches no
    track at all is still honoured: the operator asked for it.

    Args:
        input_file (Path): The source file.
        output_file (Path): The encoded file.
        audio_languages (list | None): The configured audio filter (None or
            empty: every language must survive).
        subtitle_languages (list | None): Same, for subtitle tracks.

    Returns:
        tuple: (True, "") when every track survived with its subtitle
            default/forced flags; (False, detail) naming the missing tracks
            or changed subtitle flags; (False, "unverifiable: ...") when the
            streams could not be read (a swap caller must treat that like a
            failure - an unverified artifact does not enter the library).
    """
    try:
        tracks_in = _stream_tracks(input_file)
        tracks_out = _stream_tracks(output_file)
    except (RuntimeError, OSError, ValueError) as e:
        # ffprobe missing/timed out/failed: unmeasured, not "passed" (review
        # finding 4) - and never a crash after the encode completed
        return False, f"unverifiable: {e}"
    missing: list[str] = []
    misread: list[str] = []
    seen_misread: set[tuple[str, str]] = set()
    for kind, kept_languages in (
        ("audio", audio_languages),
        ("subtitle", subtitle_languages),
    ):
        # the filter narrows the promise: a language outside it may be
        # dropped; a language inside it (B/T code spellings both) must
        # survive. Tracks without a language tag count as "und" and a
        # filter that does not list "und" may drop them. A track whose raw
        # tag names a filtered language while HandBrake's scan reads it as
        # "und" (a 2-letter tag, a BCP 47 tag without a 639-2 prefix, or an
        # obsolete 2-letter code) is expected, so HandBrake dropping it is
        # reported with the tag and what to change.
        expected_tracks = _kept_tracks(tracks_in, kind, kept_languages)
        got_out = len(_kept_tracks(tracks_out, kind, kept_languages))
        if got_out < len(expected_tracks):
            missing.append(f"{len(expected_tracks) - got_out} {kind} track(s)")
            wanted = set(resolved_language_filter(kept_languages))
            if wanted and "any" not in wanted:
                for track in expected_tracks:
                    key = (kind, track.language)
                    if canonical_language(track.language) not in wanted and key not in seen_misread:
                        seen_misread.add(key)
                        misread.append(
                            f"{kind} tag '{escaped_text(track.language)}' is read as 'und' by "
                            "HandBrake; re-tag the track as a 3-letter ISO 639-2 code or "
                            "change the language filter"
                        )
    if missing:
        detail = "output lost " + " and ".join(missing)
        if misread:
            detail += " (" + "; ".join(misread) + ")"
        return False, detail
    expected_subs = _kept_tracks(tracks_in, "subtitle", subtitle_languages)
    got_subs = [track for track in tracks_out if track.kind == "subtitle"]
    pairs = _pair_subtitle_tracks(expected_subs, got_subs)
    if pairs is None:
        return False, _subtitle_pairing_detail(expected_subs, got_subs)
    desired, _ = _desired_subtitle_flags(pairs, output_file)
    changes: list[str] = []
    for index, ((source, output), want) in enumerate(zip(pairs, desired, strict=True), 1):
        if want == (output.default, output.forced):
            continue
        changed: list[str] = []
        if want[0] != output.default:
            changed.append(f"default {int(want[0])}->{int(output.default)}")
        if want[1] != output.forced:
            changed.append(f"forced {int(want[1])}->{int(output.forced)}")
        changes.append(f"track {index} ({escaped_text(source.language)}): {', '.join(changed)}")
    if changes:
        return False, "output changed subtitle flags: " + "; ".join(changes)
    return True, ""


def durations_match(input_file: Path, output_file: Path) -> bool:
    """Checks that the encoded output has (almost) the input duration.

    HandBrake may exit with 0 even for an interrupted encode that only wrote
    part of the file. A truncated output is shorter or has no readable
    duration at all.

    Args:
        input_file (Path): The source file.
        output_file (Path): The encoded file.

    Returns:
        bool: True if the durations match within a small tolerance.
    """
    source = probe_duration_seconds(input_file)
    encoded = probe_duration_seconds(output_file)
    if source is None and encoded is None:
        # cannot verify at all (e.g. ffprobe missing) => do not report failure
        return True
    if encoded is None:
        # source readable but output unreadable => genuinely broken
        return False
    if source is None:
        return True
    return _same_length(source, encoded)


def _same_length(source: float, encoded: float) -> bool:
    # tolerate frame rounding; 1% or 2s, whichever is larger
    return abs(source - encoded) <= max(2.0, source * 0.01)


def is_whole(output_file: Path, input_seconds: float | None) -> bool | None:
    """Whether an encode has the length of its source, which is gone by now.

    Args:
        output_file (Path): The encoded file.
        input_seconds (float | None): The source's duration as read before the
            encode.

    Returns:
        bool | None: None when either length is unknown.
    """
    encoded = probe_duration_seconds(output_file)
    if input_seconds is None or encoded is None:
        return None
    return _same_length(input_seconds, encoded)


def _encode_with_command(
    input_file: Path,
    output_file: Path,
    command: list[str],
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
) -> EncodeResult:
    """Runs one HandBrake command and verifies its output.

    With a progress callback, HandBrake's stdout is streamed and its
    percentage lines ('Encoding: task 1 of 1, 42.31 %') are reported live
    as {'stage': 'encode', 'percent': 42.31, 'movie': name}. With a cancel
    event, the streamed loop aborts and the process is terminated.

    The streamed loop is also the disk watchdog: on every percent line the
    free space on the output drive is checked, and when it drops to the
    floor (DISK_FREE_FLOOR_BYTES) the encode is cancelled before the drive
    fills - the preflight's prediction can be wrong (size estimate, a
    co-tenant consuming space concurrently).

    On any cancellation (cancel event or disk watchdog) the partial output
    file is removed: it is truncated debris by definition (A1 semantics),
    and it is OUR product from THIS run - never a pre-existing file. A stall
    (no child output for stall_minutes) is self-terminated too, but recorded
    as a FAILURE: a hung encode must not be retried by the watch loop.

    Args:
        input_file (Path): The source file.
        output_file (Path): The target file.
        command (list[str]): The full HandBrakeCLI command.
        progress (callable | None): Callback progress(dict) for live updates.
            MUST be a callable taking one dict (a rich Progress object is
            NOT callable and would crash on the first percent line); pass
            None only when neither progress nor the disk watchdog is wanted
            (non-streamed blocking run).
        db_file (Path | None): The database file, used to locate logs/ for
            the stall failure bundle (None: caller without a DB skips
            telemetry — CLI one-shots already print the reason).

    Returns:
        EncodeResult: The result of the encode.
    """
    stderr = ""
    returncode: int
    stderr_bytes: bytes | None = None
    cancelled = False
    stall_failed = False
    cancel_reason = "cancelled by user"
    disk_full = False
    stderr_chunks: list[bytes] = []
    try:
        if progress is None:
            # Fallback decision (issue #62): when the operator disables the
            # stall watchdog (handbrake.stall_minutes = 0) AND no progress /
            # cancellation is requested, this blocking run intentionally has
            # no timeout — encodes legitimately take hours, so a fixed
            # timeout would kill healthy work, and the operator has
            # explicitly opted out of stall protection. "Watchdog off"
            # means no protection; the streaming path below is the protected
            # shape and is what every product entry point uses.
            proc = subprocess.run(command, capture_output=True, **resources.spawn_kwargs())
            returncode = proc.returncode
            stderr_bytes = proc.stderr
        else:
            # bufsize=0: UNBUFFERED pipes. The default (~8KB buffered reader)
            # would make stream.read(4096) block until the buffer fills —
            # HandBrake's ~30-byte \r-updates never do, and the stall
            # watchdog would kill a healthy encode again (the round-6.11
            # false positive had two layers: readline() waiting for \n AND
            # the buffered read waiting for a full buffer; raw os.read on
            # the real binary showed updates every ~0.2s).
            popen = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                **resources.session_kwargs(),
                **resources.spawn_kwargs(),
            )
            assert popen.stdout is not None and popen.stderr is not None

            # stderr must be drained WHILE stdout is being read: HandBrake
            # writes work warnings to stderr and would block on a full pipe
            # buffer even though we keep reading stdout (the classic
            # communicate-vs-stream deadlock)
            def _drain_stderr() -> None:
                """Reads the stderr pipe to EOF into stderr_chunks."""
                stream = popen.stderr
                if stream is None:
                    return
                try:
                    for chunk in iter(lambda: stream.read(4096), b""):
                        stderr_chunks.append(chunk)
                except (ValueError, OSError):
                    pass  # pipe closed during shutdown (cancellation race)

            stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
            stderr_thread.start()

            # stdout is read by a dedicated thread into a queue: the main
            # loop polls with a timeout, so cancellation and the stall
            # watchdog are checked EVERY 0.2s - even while HandBrake is
            # silent. The old `for raw in iter(readline, b"")` blocked
            # inside readline() when the child hung: the cancel event was
            # never consulted (it is only checked between lines), so even
            # an explicit user cancel could not interrupt a stuck encode.
            stdout_queue: queue.Queue[bytes | None] = queue.Queue()

            def _pump_stdout() -> None:
                """Reads raw stdout chunks into the queue until EOF (None
                sentinel).

                Chunk reads (read1), NOT readline(): HandBrake's piped
                progress is \r-separated and never contains a \n (measured
                live: ~14k chunks/120s, every one CR-only, largest gap
                0.27s). readline() blocked forever between such updates, so
                a HEALTHY encode looked silent and the stall watchdog
                killed it after 10 minutes (the round-6.11 false positive:
                a real encode died mid-run with cores fully busy).
                """
                stream = popen.stdout
                if stream is None:
                    return
                try:
                    while True:
                        chunk = stream.read(4096)
                        if not chunk:
                            break
                        stdout_queue.put(chunk)
                except (ValueError, OSError):
                    pass  # pipe closed during shutdown (cancellation race)
                finally:
                    stdout_queue.put(None)

            stdout_thread = threading.Thread(target=_pump_stdout, daemon=True)
            stdout_thread.start()

            last_output = time.monotonic()
            stall_seconds = stall_timeout_seconds()
            pending = b""  # raw tail: a percent value may span chunks

            def _stdout_lines(chunk: bytes) -> list[str]:
                """Splits one raw stdout chunk into complete lines.

                Both \r and \n end a line (HandBrake overwrites its
                progress line with \r; its log lines end \r\n). The
                incomplete tail is kept for the next chunk — a percent
                value can be split mid-number across writes.

                Args:
                    chunk (bytes): The raw bytes just read from stdout.

                Returns:
                    list[str]: The complete lines, decoded and stripped.
                """
                nonlocal pending
                pending += chunk
                *complete, pending = re.split(rb"[\r\n]", pending)
                return [p.decode(errors="replace").strip() for p in complete]

            def _on_percent(line: str) -> bool:
                """Handles one progress line: disk watchdog, live event.

                Args:
                    line (str): The decoded stdout line.

                Returns:
                    bool: True when the encode must abort (disk floor hit);
                    the main loop breaks then.
                """
                nonlocal cancelled, returncode, cancel_reason, stderr_bytes, disk_full
                parsed = parse_progress_line(line)
                if parsed is None:
                    return False
                # disk watchdog: the preflight's prediction can be wrong
                # (size estimate, another process consuming the
                # drive). When free space drops to the
                # floor, cancel the encode rather than fill a shared
                # disk. One statvfs per percent line is effectively free.
                free = disk_free_bytes(output_file.parent)
                if free is not None and free < DISK_FREE_FLOOR_BYTES:
                    log(
                        f"Disk watchdog: only {free / (1024**3):.1f} GB free on "
                        f"'{output_file.parent}' => cancelling the encode of "
                        f"'{input_file.name}' before the drive fills."
                    )
                    resources.terminate_tree(popen)
                    cancelled = True
                    returncode = -1
                    cancel_reason = "cancelled: disk space exhausted"
                    disk_full = True
                    stderr_bytes = b"cancelled: disk space exhausted"
                    return True
                progress(
                    progress_event(
                        "encode",
                        file=file_state(input_file.name, str(input_file), "encode"),
                        encode=parsed,
                    )
                )
                return False

            def _consume(raw: bytes) -> bool:
                """Scans one chunk for percent updates.

                Args:
                    raw (bytes): The raw chunk from the pump thread.

                Returns:
                    bool: True when the encode must abort (disk floor hit).
                """
                return any(_on_percent(line) for line in _stdout_lines(raw))

            while True:
                # cooperative cancel: checked every tick, silent child or not
                if cancel is not None and cancel.is_set():
                    _terminate(popen)
                    cancelled = True
                    returncode = -1
                    cancel_reason = "cancelled by user"
                    stderr_bytes = b"cancelled by user"
                    break  # stall watchdog: a healthy HandBrake reports at least once
                # per second; long silences mean a hung child (deadlocked
                # muxer, stuck network source). Self-termination after
                # stall_seconds - a cancel the process sets ITSELF. Recorded
                # as a FAILURE (cancelled=False): watch mode must not retry
                # a stalled encode (it would stall again).
                if stall_seconds is not None and time.monotonic() - last_output > stall_seconds:
                    log_error(
                        f"Stall watchdog: no HandBrake output for "
                        f"{stall_seconds / 60:.0f} min => terminating the encode of "
                        f"'{input_file.name}' (hung child)."
                    )
                    _terminate(popen)
                    returncode = -1
                    # keep the child's own collected stderr as evidence —
                    # the one-line stall message goes in FRONT of it (the
                    # pre-2026-10-23 code OVERWROTE the collected stderr
                    # here, discarding the evidence of what the child was
                    # doing when it looked hung)
                    collected = b"".join(stderr_chunks)
                    stderr_bytes = (
                        b"stalled: no HandBrake output for "
                        + f"{stall_seconds / 60:.0f} min".encode()
                        + b"\n--- child stderr (last output before termination) ---\n"
                        + collected
                    )
                    stall_failed = True
                    break
                try:
                    raw = stdout_queue.get(timeout=0.2)
                except queue.Empty:
                    continue  # silent child: re-check cancel/stall on the next tick
                if raw is None:  # EOF sentinel: the child exited
                    break
                last_output = (
                    time.monotonic()
                )  # ANY bytes count: a working HandBrake streams \r-updates
                if _consume(raw):
                    break
            # EOF flush: the last progress line may lack its terminator.
            # Only the event fires here — the disk watchdog ran on every
            # prior percent line, and terminating an already-exited child
            # would turn a finished encode into a failure.
            if pending and not cancelled and not stall_failed:
                parsed = parse_progress_line(pending.decode(errors="replace"))
                if parsed is not None:
                    progress(
                        progress_event(
                            "encode",
                            file=file_state(input_file.name, str(input_file), "encode"),
                            encode=parsed,
                        )
                    )
            if not cancelled and not stall_failed:
                # close FIRST, join second: closing our read-end breaks a
                # reader blocked in read() (and EOF cannot depend on an
                # orphaned grandchild still holding the write-end - the
                # join() with a timeout below is bounded regardless)
                popen.stdout.close()
                stdout_thread.join(timeout=5)
                stderr_thread.join(timeout=5)
                stderr_bytes = b"".join(stderr_chunks)
                # Popen.returncode is None until the process is reaped:
                # pipes at EOF mean HandBrake has exited, but without an
                # explicit wait() the attribute never gets set and a
                # successful encode read as `None != 0` => failed with the
                # whole log as its error (first full streamed encode, job
                # #20, exposed this)
                try:
                    returncode = popen.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    popen.kill()
                    returncode = popen.wait(timeout=10)
                # wait() reaps the child but closes NO pipe object: the
                # reader threads reached EOF (the loop ended on the
                # sentinel), so their FileIO objects stay open and the GC
                # raises `ResourceWarning: unclosed file` at the call site -
                # one leak per clean streamed encode, test and product paths
                # alike (issue #510). stdout is already closed above; stderr
                # is the leak. NORMALLY at EOF when we get here — but an
                # orphan grandchild holding stderr's write end can keep the
                # drain thread blocked in read() past this call (measured,
                # review finding 2): the bounded join may time out, the
                # close below still closes the FileIO (the warning is gone),
                # and the blocked reader then exits EITHER at its EOF
                # sentinel (the orphan exits without writing) or through its
                # except (ValueError, OSError) (the orphan writes after our
                # close) — measured both shapes, round-2 review finding 3.
                stderr_thread.join(timeout=5)
                popen.stderr.close()
            else:
                # terminated mid-stream: close our pipe ends so the reader
                # threads unblock even if an orphan still holds the write
                # end (bounded joins, daemon threads: tidy, never hanging)
                popen.stdout.close()
                popen.stderr.close()
                stdout_thread.join(timeout=5)
                stderr_thread.join(timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        return EncodeResult(input=input_file, output=output_file, success=False, error=str(e))

    if cancelled:
        # a killed HandBrake leaves a truncated partial: OUR product from
        # THIS run, debris by definition => remove it immediately (never a
        # pre-existing file)
        output_file.unlink(missing_ok=True)
        return EncodeResult(
            input=input_file,
            output=output_file,
            success=False,
            cancelled=True,
            disk_full=disk_full,
            error=cancel_reason,
        )
    if stall_failed:
        # the stall watchdog fired: same partial-output semantics as any
        # termination, but NOT a cancel - the caller must not retry it.
        # Telemetry: a stall kill is a diagnosis problem (was the child
        # really hung?) - leave the same evidence bundle as any other
        # failure (pre-2026-10-23 the path returned silently, logs/ never
        # even existed after one)
        output_file.unlink(missing_ok=True)
        if db_file is not None:
            from shrinkray.telemetry import save_failure

            save_failure(
                db_file=db_file,
                kind="encode-stall",
                command=command,
                stderr=(stderr_bytes or b"").decode(errors="replace").strip(),
                context={
                    "movie": input_file.name,
                    "output": str(output_file),
                    "stall_minutes": stall_seconds / 60.0 if stall_seconds else None,
                },
            )
        return EncodeResult(
            input=input_file,
            output=output_file,
            success=False,
            cancelled=False,
            error=(stderr_bytes or b"").decode(errors="replace").strip() or "stalled",
        )

    stderr = (stderr_bytes or b"").decode(errors="replace").strip()
    if returncode is None or returncode != 0:
        return EncodeResult(input=input_file, output=output_file, success=False, error=stderr)

    # HandBrake may exit with 0 even if the encode failed => the output file
    # must exist, be non-empty and have the full duration
    if not output_file.is_file() or output_file.stat().st_size == 0:
        return EncodeResult(
            input=input_file,
            output=output_file,
            success=False,
            error=stderr or "no output file was written",
        )
    if not durations_match(input_file, output_file):
        return EncodeResult(
            input=input_file,
            output=output_file,
            success=False,
            error="output is truncated (duration mismatch)",
        )

    # encode succeeded => collect sizes + the source snapshot
    snapshot = _source_snapshot(input_file)
    return EncodeResult(
        input=input_file,
        output=output_file,
        success=True,
        input_size=input_file.stat().st_size,
        output_size=output_file.stat().st_size,
        input_width=snapshot["width"],
        input_height=snapshot["height"],
        input_codec=snapshot["codec"],
        input_duration=snapshot["duration"],
    )


def _source_snapshot(movie: Path) -> dict:
    """Reads the source file's resolution/codec/duration/bitrate/depth for encode records.

    The encode record must be self-contained: the files table row can change
    on a later re-scan, so the benchmark data snapshots what was true at
    encode time. The bitrate feeds the generation-drift documentation
    (input_bitrate/output_bitrate on the encodes row); the bit depth is the
    decision input the encoder choice followed (issue #234).

    Args:
        movie (Path): The source file.

    Returns:
        dict: width/height/codec/duration/bitrate/bit_depth (None where
            unknown).
    """
    from shrinkray.tools.ffprobe import bit_depth, probe_duration_seconds

    duration = probe_duration_seconds(movie)
    width = height = None
    codec = None
    bitrate = None
    depth = None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_streams",
                "-show_format",
                str(movie),
            ],
            capture_output=True,
            timeout=30,
        )
        if proc.returncode == 0:
            data = json.loads(proc.stdout.decode())
            streams = data.get("streams", [])
            video: dict = next((s for s in streams if s.get("codec_type") == "video"), {})
            width = video.get("width")
            height = video.get("height")
            codec = video.get("codec_name")
            depth = bit_depth(video)
            # the file bitrate (video+audio+containers); the video stream's
            # own bit_rate is often absent => fall back to the format level
            raw = video.get("bit_rate") or data.get("format", {}).get("bit_rate")
            if raw:
                bitrate = round(float(raw) / 1_000_000, 2)
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return {
        "width": width,
        "height": height,
        "codec": codec,
        "duration": duration,
        "bitrate": bitrate,
        "bit_depth": depth,
    }


def _output_bitrate(output_file: Path, duration: float | None) -> float | None:
    """Computes the output bitrate in MBit/s from size and duration.

    Size/duration is the honest number for the drift chain (a ffprobe of
    the output would re-read the container and return the same sum).

    Args:
        output_file (Path): The encoded file.
        duration (float | None): The duration in seconds (shared by both
            sides — the truncation check above verified equality).

    Returns:
        float | None: Bitrate in MBit/s, None when unknowable.
    """
    if not duration or duration <= 0 or not output_file.is_file():
        return None
    return round(output_file.stat().st_size * 8 / duration / 1_000_000, 2)


def _probe_movie(
    input_file: Path,
    target_vmaf: float,
    min_saving_percent: int,
    crf_range: tuple[int, int],
    sample_count: int,
    sample_seconds: float,
    encoder: str,
    probe_encoder_preset: str,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    progress: ProgressCallback | None = None,
    use_probe_cache: bool = True,
    crop_sample_count: int = DEFAULT_CROP_SAMPLE_COUNT,
    source_width: int | None = None,
    source_height: int | None = None,
    source_bit_depth: int | None = None,
    estimated_bytes_out: list[int] | None = None,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
    input_size: int | None = None,
) -> tuple[int, float, list[SampleProbe], tuple[int, int, int, int] | None]:
    """Shared probing pipeline of plan_quality and encode_with_quality.

    Args:
        input_file (Path): The file to probe.
        target_vmaf (float): The VMAF quality floor to meet.
        min_saving_percent (int): The minimum predicted saving (percent) the
            decision demands (issue #316; 0 = any real shrink).
        crf_range (tuple[int, int]): The (lowest, highest) CRF to search.
        sample_count (int): The number of samples to probe.
        sample_seconds (float): The length of each sample in seconds.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        probe_encoder_preset (str): The PROBE's encoder speed preset (a
            measurement setting, issue #22).
        crop_sample_count (int): cropdetect windows per movie.
        cancel (threading.Event | None): Cooperative cancellation.
        db_file (Path | None): The database file for failure-evidence logs.
        encoder_threads (int | None): Thread limit for the probe encodes
            (None = no limit; must match the final encode's cap).
        progress (callable | None): Callback progress(dict) for live step
            updates of the probing pipeline (flow to the UI, never
            persisted).
        source_width (int | None): The source frame width (the measurement
            recipe's model and scale choice, issue #308).
        source_height (int | None): The source frame height, same purpose.
        source_bit_depth (int | None): The source's bit depth (the recipe's
            analysis pixel format).
        estimated_bytes_out (list[int] | None): When given, the predicted
            output size (input size times the chosen size factor) is appended
            for the pre-encode disk budget of the subtitle-flag remux.
        audio_languages (list[str] | None): The configured audio filter; the
            copied-share prediction counts only the tracks the encode keeps
            (issue #778).
        subtitle_languages (list[str] | None): Same, for subtitle tracks.
        input_size (int | None): The source's total size in bytes (the run
            identity's size); None stats the file once.

    Returns:
        tuple: The chosen CRF, its VMAF, all probes and the crop bars
            (None when no crop is applied).

    Raises:
        RuntimeError: If HandBrakeCLI is not installed or probing failed.
        Cancelled: When the cancel event fires.
    """
    _check_cancel(cancel)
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
        # bar detection is part of every re-encode, never a flag: the encoder
        # is already re-encoding every frame, so the crop is free here and a
        # file with no bars simply proceeds uncropped. The timeline detector
        # is the one bar measurement (issue #181), cached per file version;
        # the sampled detector is the fallback for a pass that learned nothing (issue #525).
        summary = detect_crop_summary_cached(
            input_file, db_file, cancel=cancel, bit_depth=source_bit_depth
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
                bit_depth=source_bit_depth,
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
        if crop is not None:
            log(
                f"Removing stable black bars of '{input_file.name}': "
                f"top {crop[0]}, bottom {crop[1]}, left {crop[2]}, right {crop[3]}"
            )
        # the measurement recipe follows the source's dimensions (for the model
        # and the scale, through the crop) and its bit depth (the analysis
        # pixel format) - issue #308
        recipe = vmaf_recipe(
            crop=crop,
            width=source_width,
            height=source_height,
            bit_depth=source_bit_depth,
        )
        if input_size is None:
            input_size = input_file.stat().st_size
        # gate 8's source split is measured BEFORE the samples and the CRF
        # search (issue #778): an unmeasurable file is reported at once
        # instead of spending probes; a probe failure raises (never a stored
        # skip), so a transient error is reported and retried.
        _check_cancel(cancel)
        split = source_stream_split(
            input_file,
            input_size,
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
            raise SkipEncode(
                "size prediction unmeasured (copied stream bytes could not be measured)",
                chosen_crf=None,
                achieved_vmaf=None,
                probe_count=0,
            )
        _check_cancel(cancel)
        log(f"Probing '{input_file.name}' (target VMAF {target_vmaf})...")
        crf, achieved, probes, skip, chosen_factor = find_optimal_crf_and_skip(
            input_file,
            workdir,
            handbrake,
            target_vmaf=target_vmaf,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            encoder=encoder,
            probe_encoder_preset=probe_encoder_preset,
            recipe=recipe,
            crop=crop,
            cancel=cancel,
            db_file=db_file,
            encoder_threads=encoder_threads,
            progress=progress,
            use_probe_cache=use_probe_cache,
        )
        # gate 7 before gate 8 (issue #591): an unreachable search is skipped
        # for its quality; no size verdict was measured for it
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
            best_probe_crf: int | None = None
            best_probe_vmaf: float | None = None
            best = best_probe((probe.crf, probe.vmaf) for probe in probes)
            if best is not None:
                best_probe_crf, best_probe_vmaf = best
                message = unreachable_skip_text(target_vmaf, best_probe_crf, best_probe_vmaf)
            else:
                message = (
                    f"target VMAF {target_vmaf} unreachable (best {achieved} at CRF {crf_range[0]})"
                )
            raise SkipEncode(
                message,
                chosen_crf=crf,
                achieved_vmaf=achieved,
                probe_count=len(probes),
                best_probe_vmaf=best_probe_vmaf,
                best_probe_crf=best_probe_crf,
                probes=probes,
                crop=crop,
                vmaf_recipe=recipe.fingerprint(),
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
            raise SkipEncode(
                "re-encode would not shrink the file",
                chosen_crf=crf,
                achieved_vmaf=achieved,
                probe_count=len(probes),
            )
        # the minimum-saving threshold (issue #316): the decision to SPEND
        # the encode demands more than "smaller" - the same gate the plan
        # applies, on the same whole-file prediction (issue #778: the
        # video-only factor applies to the video stream's bytes, copied audio
        # and subtitle streams keep their bytes).
        predicted_size = predicted_size_from_split(split, chosen_factor)
        saving_percent = (1.0 - predicted_size / input_size) * 100.0
        if saving_percent < min_saving_percent:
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
            raise SkipEncode(
                f"predicted saving {saving_percent:.1f}% < required {min_saving_percent}%",
                chosen_crf=crf,
                achieved_vmaf=achieved,
                probe_count=len(probes),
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
        if estimated_bytes_out is not None:
            estimated_bytes_out.append(int(input_file.stat().st_size * chosen_factor))
        return crf, achieved, probes, crop
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _check_cancel(cancel: threading.Event | None) -> None:
    """Raises Cancelled when the cancel event is set.

    Args:
        cancel (threading.Event | None): The job's cancel event (None
            disables the check, e.g. for CLI one-shots).

    Raises:
        Cancelled: When the event is set.
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled by user")


def encode_with_quality(
    input_file: Path,
    output_file: Path,
    target_vmaf: float = DEFAULT_TARGET_VMAF,
    min_saving_percent: int = 15,
    crf_range: tuple[int, int] = DEFAULT_CRF_RANGE,
    sample_count: int | None = None,
    sample_seconds: float = DEFAULT_SAMPLE_SECONDS,
    sample_every: float | None = DEFAULT_SAMPLE_EVERY,
    encoder: str = "svt_av1",
    probe_encoder_preset: str = "5",
    encoder_preset: str = DEFAULT_ENCODER_PRESET,
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
    db_file: Path | None = None,
    encoder_threads: int | None = None,
    force_reprobe: bool = False,
    use_probe_cache: bool = True,
    min_source_height: int = DEFAULT_MIN_SOURCE_HEIGHT,
    min_source_width: int = DEFAULT_MIN_SOURCE_WIDTH,
    min_source_size_gb: float = 0.0,
    candidate_codecs: tuple[str, ...] = CANDIDATE_CODECS,
    crop_sample_count: int = DEFAULT_CROP_SAMPLE_COUNT,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> QualityResult:
    """Re-encodes a movie with the largest CRF that meets the VMAF target.

    Short samples of the movie are probed first (bisect search), then the
    whole movie is encoded once with the winning CRF. Stable baked-in black
    bars (letterbox) are detected and cropped away as part of every encode.

    Args:
        input_file (Path): The file to re-encode.
        output_file (Path): The target file (must not exist).
        target_vmaf (float): The VMAF quality floor to meet.
        min_saving_percent (int): The minimum predicted saving (percent)
            the decision demands (issue #316; 0 = any real shrink).
        crf_range (tuple[int, int]): The (lowest, highest) CRF to search.
        sample_count (int): The number of samples to probe.
        sample_seconds (float): The length of each sample in seconds.
        encoder (str): The video encoder, e.g. 'svt_av1'.
        probe_encoder_preset (str): The PROBE's speed preset (a measurement
            setting, issue #22); the probes and the plan fingerprint use it.
        encoder_preset (str): The FINAL encode's speed preset (an output
            setting, issue #22).
        progress (callable | None): Callback progress(dict) for live updates
            of the running encode's percentage.
        cancel (threading.Event | None): Cooperative cancellation (checked
            between probe steps; the final encode aborts by termination).
        db_file (Path | None): The database file, used to check whether the
            operator kept these bytes (issue #776; None checks an existing
            instance database read-only) and to locate the logs directory for
            failure evidence (None => cwd metadata.db).
        encoder_threads (int | None): Thread limit for the probe encodes
            AND the final encode (None = no limit).
        min_source_height (int): Skip sources whose height AND width are both
            below the 1080p-class floors (1080/1920 by default; a caller may
            raise them, never lower them). Either dimension at class size
            qualifies: a 1920x800 scope film is a 1080p-class master
            (issue #233).
        min_source_size_gb (float): Skip sources below this size (0 = gate
            off).
        candidate_codecs (tuple[str, ...]): Source codecs accepted beyond the
            product whitelist (the config's extras); the gate always applies
            the whitelist too (issue #271).
        crop_sample_count (int): cropdetect windows per movie.
        force_reprobe (bool): Bypass the plan lookup entirely and run the
            normal probing pipeline even when a valid plan exists (CLI:
            --replan). It also bypasses the probe-encode cache: everything
            is measured fresh, nothing is reused. Plans are only consulted
            for explicit encode runs; watch mode passes True to stay
            independent of plan staleness (and therefore also re-probes
            fresh).

    Returns:
        QualityResult: The result of the encode.

    Raises:
        FileNotFoundError: If the input file does not exist.
        RuntimeError: If HandBrakeCLI is not installed.
        Cancelled: When the cancel event fires.
    """
    if not input_file.is_file():
        raise FileNotFoundError(f"Input file '{input_file}' does not exist!")

    import time as _time

    run_started = _time.perf_counter()
    # the run's identity, captured ONCE before any gate or sample (issue
    # #436): the encode-start recheck below compares against THIS capture,
    # so a CRF chosen from bytes-A is never encoded against bytes-B
    identity = capture_run_identity(input_file)
    kept = kept_original_skip(input_file, db_file)
    if kept is not None:
        log(f"Encode for '{escaped_text(input_file.name)}': skip ({kept})")
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error=kept_original_error(kept),
            skipped_reason=kept,
            input_size=identity.size,
            input_mtime=identity.mtime,
        )
    snapshot = _source_snapshot(input_file)
    from shrinkray.engine.plan import is_hdr_file as _is_hdr_file

    hdr = _is_hdr_file(input_file)
    # the effective decision inputs. The encoder follows the SOURCE's bit
    # depth (issue #234): a 10-bit SDR master keeps its depth; HDR alone no
    # longer decides it.
    effective_encoder = encoder_for(source_bit_depth(input_file))

    from shrinkray.tools.ffprobe import probe_duration_seconds as _probe_duration

    duration = _probe_duration(input_file)
    sample_count = sample_count_for(duration, sample_every, sample_count)
    if hdr:
        # the maintainer's decision (issue #340, 2026-10-31; issue #518): HDR
        # is not supported yet - the tone-mapped SDR measurement is not valid
        # for HDR. Support returns with libvmaf's HDR models (#519). The
        # detection is the SAME call the scan and the plan use (hdr, above):
        # one probe per file, all three paths always agree.
        log(f"Encode for '{input_file.name}': skip (hdr not supported)")
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error="HDR: not supported yet (no validated quality measurement); tracked in issue #519",
            skipped_reason="hdr not supported",
            input_size=identity.size,
            input_mtime=identity.mtime,
            hdr=hdr,
            encoder=effective_encoder,
        )
    if duration is not None and duration < MIN_ENCODE_SECONDS:
        log(f"Encode for '{input_file.name}': skip (too short)")
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error=f"duration {duration:.0f}s is below the {MIN_ENCODE_SECONDS:.0f}s minimum",
            skipped_reason="too short",
            input_size=identity.size,
            input_mtime=identity.mtime,
            hdr=hdr,
            encoder=effective_encoder,
        )

    # the resolution gate decides from cached metadata, before the size probe
    # and the CRF search spend minutes on a source whose pixels bound the saving
    width = (snapshot or {}).get("width")
    height = (snapshot or {}).get("height")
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
        log(f"Encode for '{input_file.name}': skip (resolution too low)")
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error=(
                f"resolution {shown} is below the {min_source_width}x"
                f"{min_source_height} 1080p class minimum "
                "(a lower-resolution source saves too little to be worth the probe)"
            ),
            skipped_reason="resolution too low",
            input_size=identity.size,
            input_mtime=identity.mtime,
            hdr=hdr,
            encoder=effective_encoder,
        )

    size_gb = input_file.stat().st_size / (1024**3)
    if min_source_size_gb > 0 and size_gb < min_source_size_gb:
        log(f"Encode for '{input_file.name}': skip (below min size)")
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error=(
                f"size {size_gb:.2f} GB is below the {min_source_size_gb:.2f} GB "
                "minimum (too little to save for the probe cost)"
            ),
            skipped_reason="below min size",
            input_size=identity.size,
            input_mtime=identity.mtime,
            hdr=hdr,
            encoder=effective_encoder,
        )

    # every eligible file is probed; size alone decides the encode. The
    # codec whitelist below is the only codec rule left.
    codec = source_codec(input_file)

    allowed = allowed_codecs(candidate_codecs)
    if codec == "av1":
        # the output format is never a source (issue #650): mirrored from
        # decide_quality so the encode path enforces the decision with the
        # same reason, independent of what the whitelist carries
        log(f"Encode for '{input_file.name}': skip (already AV1 - the output format)")
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error=(
                "AV1 is the output format and never a source (issue #650): "
                "re-encoding an AV1 source to AV1 buys no codec generation "
                "gain"
            ),
            skipped_reason="already AV1 (the output format)",
            input_size=identity.size,
            input_mtime=identity.mtime,
            hdr=hdr,
            encoder=effective_encoder,
        )
    if codec is not None and codec not in allowed:
        log(f"Encode for '{input_file.name}': skip (source codec not a candidate)")
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error=(
                f"source codec '{codec}' is not in the candidate codec list "
                f"({', '.join(allowed)}) - a source outside it is "
                "never re-encoded"
            ),
            skipped_reason="source codec not a candidate",
            input_size=identity.size,
            input_mtime=identity.mtime,
            hdr=hdr,
            encoder=effective_encoder,
        )

    # disk-space preflight: the honest worst case for one encode is its
    # input (CRF 0 can grow slightly above it); failing 90 minutes into a
    # 4-hour encode on a full drive is the failure mode this prevents

    needed_bytes = input_file.stat().st_size
    ok, space_message, free_bytes = check_disk_space(output_file.parent, needed_bytes)
    if not ok:
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            error=space_message,
            disk_free_bytes=free_bytes,
            disk_needed_bytes=needed_bytes,
            input_size=identity.size,
            input_mtime=identity.mtime,
            hdr=hdr,
            encoder=effective_encoder,
        )
    if space_message:
        log(f"Warning: {space_message}")

    # plan-result reuse ("quicksave"): plan_quality and the probe pipeline
    # are the same deterministic computation - a valid stored plan replaces
    # probing entirely. ANY fingerprint mismatch (file changed, different
    # settings) fails safe to the normal probing path. The lookup uses the
    # OVERRIDDEN target/range so HDR consistency falls out of the same rule.
    plan = None
    if db_file is not None and not force_reprobe:
        # the plan fingerprint keys on the PROBE preset (issue #22 decision):
        # a stored plan is a probe result, its CRF depends on the probe
        # preset only - changing the final preset reuses the plan
        plan = _lookup_plan(
            db_file,
            input_file,
            encoder=effective_encoder,
            encoder_preset=probe_encoder_preset,
            target_vmaf=target_vmaf,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            crop_sample_count=crop_sample_count,
            vmaf_recipe=vmaf_recipe(
                width=snapshot["width"],
                height=snapshot["height"],
                bit_depth=snapshot["bit_depth"],
            ).fingerprint(),
            min_saving_percent=min_saving_percent,
            audio_languages=audio_languages,
            subtitle_languages=subtitle_languages,
        )
    crf_source: str | None = None
    plan_created_at: str | None = None
    estimated_output_size: int | None = None
    plan_event_probes: list[dict] = []
    if plan is not None:
        plan_probes = _plan_probes(plan)
        plan_measured_at = plan["created_at"]
        plan_event_probes = [
            {
                "index": index,
                "count": len(plan_probes),
                "crf": probe.crf,
                "vmaf": probe.vmaf,
                "predicted_bytes": None,
                "passed": probe.vmaf >= target_vmaf,
                "cached": True,
                "measured_at": probe.measured_at or plan_measured_at,
            }
            for index, probe in enumerate(plan_probes, start=1)
        ]
        if plan["skipped_reason"]:
            # the plan already rejected this movie - trust the verdict,
            # no probing, no encode. The skip decision is as valuable
            # as the CRF.
            reason = str(plan["skipped_reason"])
            if progress is not None:
                progress(
                    progress_event(
                        "crf-search",
                        file=file_state(input_file.name, str(input_file), "crf-search"),
                        target_vmaf=target_vmaf,
                        chosen={
                            "crf": plan["chosen_crf"],
                            "vmaf": plan["achieved_vmaf"],
                            "predicted_bytes": None,
                            "reason": reason,
                            "source": "plan",
                        },
                        probes=plan_event_probes,
                        probe=plan_event_probes[-1] if plan_event_probes else None,
                        source="plan",
                        measured_at=plan["created_at"],
                        detail=f"using plan (probed {plan['created_at']}) · {reason}",
                    )
                )
            log(f"Using plan for '{input_file.name}' (probed {plan['created_at']}): {reason}")
            best_probe_crf: int | None = None
            best_probe_vmaf: float | None = None
            error_text = f"skipped: {reason}"
            if reason == "target unreachable":
                best = best_probe((probe.crf, probe.vmaf) for probe in plan_probes)
                if best is not None:
                    best_probe_crf, best_probe_vmaf = best
                    error_text = (
                        f"skipped: "
                        f"{unreachable_skip_text(target_vmaf, best_probe_crf, best_probe_vmaf)}"
                    )
            return QualityResult(
                input=input_file,
                output=output_file,
                success=False,
                target_vmaf=target_vmaf,
                chosen_crf=plan["chosen_crf"],
                achieved_vmaf=plan["achieved_vmaf"],
                probes=_plan_probes(plan),
                input_size=identity.size,
                output_size=identity.size,
                error=error_text,
                skipped_reason=reason,
                best_probe_crf=best_probe_crf,
                best_probe_vmaf=best_probe_vmaf,
                input_mtime=identity.mtime,
                encoder_preset=encoder_preset,
                probe_encoder_preset=probe_encoder_preset,
                crop=None,
                crf_range=crf_range,
                sample_count=sample_count,
                sample_seconds=sample_seconds,
                crf_source="plan",
                plan_created_at=plan["created_at"],
                hdr=hdr,
                encoder=effective_encoder,
            )
        crf = int(plan["chosen_crf"])
        achieved = float(plan["achieved_vmaf"] or 0.0)
        probes = _plan_probes(plan)
        crop = _plan_crop(plan)
        probe_seconds = 0.0
        crf_source = "plan"
        plan_created_at = plan["created_at"]
        if plan["estimated_size"] is not None:
            estimated_output_size = int(plan["estimated_size"])
        if progress is not None:
            progress(
                progress_event(
                    "crf-search",
                    file=file_state(input_file.name, str(input_file), "crf-search"),
                    target_vmaf=target_vmaf,
                    chosen={
                        "crf": crf,
                        "vmaf": achieved,
                        "predicted_bytes": plan["estimated_size"],
                        "reason": None,
                        "source": "plan",
                    },
                    probes=plan_event_probes,
                    probe=plan_event_probes[-1] if plan_event_probes else None,
                    source="plan",
                    measured_at=plan["created_at"],
                    detail=f"using plan (probed {plan['created_at']}) · CRF {crf}",
                )
            )
        log(f"Using plan for '{input_file.name}' (probed {plan['created_at']}): CRF {crf}")
    else:
        estimated_bytes: list[int] = []
        try:
            crf, achieved, probes, crop = _probe_movie(
                input_file,
                target_vmaf,
                min_saving_percent,
                crf_range,
                sample_count,
                sample_seconds,
                effective_encoder,
                probe_encoder_preset,
                cancel=cancel,
                db_file=db_file,
                encoder_threads=encoder_threads,
                progress=progress,
                # force_reprobe means EVERYTHING is measured fresh: the plan
                # cache above is bypassed, and so is the probe-encode cache
                use_probe_cache=not force_reprobe,
                # the plan measured the crop at this window count and the
                # fingerprint carries it (issue #327): the encode must
                # re-detect with the SAME count, or its fallback detector
                # measures a different crop than the plan predicted
                crop_sample_count=crop_sample_count,
                source_width=(snapshot or {}).get("width"),
                source_height=(snapshot or {}).get("height"),
                source_bit_depth=(snapshot or {}).get("bit_depth"),
                estimated_bytes_out=estimated_bytes,
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
                input_size=identity.size,
            )
        except SkipEncode as e:
            # the record-time recheck (issue #436): the skip verdict rides
            # the plans row and is trusted without re-probing later, so it
            # must not commit for bytes the run no longer sees. Loud abort,
            # the caller reports it (the entry points catch RuntimeError).
            ensure_unchanged(input_file, identity, "encode")
            # the verdict's slug, recorded like the other gate verdicts (issue
            # #316's acceptance 2): the threshold's message is its own skip, not
            # a size verdict - the plan path records the same slug
            if "saving" in str(e):
                skip_reason = "saving below minimum"
            elif "unreachable" in str(e):
                skip_reason = "target unreachable"
            elif "unmeasured" in str(e):
                skip_reason = "size unmeasured"
            else:
                skip_reason = "no size gain"
            # the line only for the cases no existing line covers (issue #471's
            # no-duplicate rule): the would-not-shrink skip is logged in the
            # search layer; the threshold's own numbers come from its message
            if skip_reason == "target unreachable":
                log(f"Encode for '{input_file.name}': skip (target unreachable)")
            elif skip_reason in ("saving below minimum", "size unmeasured"):
                log(f"Encode for '{input_file.name}': skip ({e})")
            return QualityResult(
                input=input_file,
                output=output_file,
                success=False,
                target_vmaf=target_vmaf,
                min_saving_percent=min_saving_percent,
                error=f"skipped: {e}",
                chosen_crf=e.chosen_crf,
                achieved_vmaf=e.achieved_vmaf,
                probes=list(e.probes),
                input_size=identity.size,
                output_size=identity.size,
                skipped_reason=skip_reason,
                best_probe_crf=e.best_probe_crf,
                best_probe_vmaf=e.best_probe_vmaf,
                input_mtime=identity.mtime,
                encoder_preset=encoder_preset,
                probe_encoder_preset=probe_encoder_preset,
                crop=e.crop,
                crf_range=crf_range,
                sample_count=sample_count,
                sample_seconds=sample_seconds,
                crop_sample_count=crop_sample_count,
                vmaf_recipe=e.vmaf_recipe or None,
                crf_source="probe",
                hdr=hdr,
                encoder=effective_encoder,
            )
        crf_source = "probe"
        probe_seconds = _time.perf_counter() - run_started
        if estimated_bytes:
            estimated_output_size = estimated_bytes[0]

    log(f"'{input_file.name}': chosen CRF {crf} (VMAF {achieved})")
    # the encode-start recheck (issue #436): a CRF chosen from bytes-A and
    # applied to bytes-B is an UNMEASURED decision for bytes-B (no fixed
    # preset path to fall into, #202) and costs hours - one stat is the
    # cheapest insurance in the repo. Loud abort: the entry points catch
    # RuntimeError and report it per file.
    ensure_unchanged(input_file, identity, "encode")
    # the subtitle-flag restore needs one more output-sized copy plus the
    # free-space floor (issue #889 review); when HandBrake is expected to
    # change a kept subtitle's flags, a drive that cannot hold the encode and
    # that copy is refused before the hours-long encode instead of after it.
    input_bytes = input_file.stat().st_size
    free = disk_free_bytes(output_file.parent)
    if (
        free is not None
        and free < 2 * input_bytes + DISK_FREE_FLOOR_BYTES
        and _subtitle_flags_restore_planned(input_file, subtitle_languages)
    ):
        predicted = estimated_output_size
        if predicted is None or predicted <= 0:
            predicted = input_bytes
        predicted = min(predicted, input_bytes)
        needed = 2 * predicted + DISK_FREE_FLOOR_BYTES
        if free < needed:
            message = (
                f"not enough disk space on '{output_file.parent}' to restore "
                f"subtitle flags after the encode: {free / (1024**3):.1f} GB free, "
                f"need up to {needed / (1024**3):.1f} GB (the encode plus one "
                f"remux copy of the output, plus the "
                f"{DISK_FREE_FLOOR_BYTES / (1024**3):.1f} GB floor)"
            )
            return QualityResult(
                input=input_file,
                output=output_file,
                success=False,
                target_vmaf=target_vmaf,
                error=message,
                disk_free_bytes=free,
                disk_needed_bytes=needed,
                input_size=identity.size,
                input_mtime=identity.mtime,
                hdr=hdr,
                encoder=effective_encoder,
            )
    handbrake = find_handbrake()
    if handbrake is None:  # already checked in _probe_movie, for mypy
        raise RuntimeError(f"'{HANDBRAKE_BINARY}' not found!")
    # the FINAL encode runs the final preset (an output setting, issue #22):
    # the artifact is what gets kept, so it spends the time; the probes ran
    # at the probe preset (a measurement setting)
    command = build_encode_command(
        handbrake,
        input_file,
        output_file,
        crf,
        effective_encoder,
        encoder_preset,
        crop=crop,
        encoder_threads=encoder_threads,
        # the track filters come from the caller's config (issue #240)
        audio_languages=audio_languages,
        subtitle_languages=subtitle_languages,
    )
    # always stream the final encode: the streamed loop is the disk watchdog
    # (free-space floor => cancel instead of filling the drive). Callers
    # without a progress interest get a no-op callback; the events are
    # identical either way.
    if progress is None:
        progress = lambda data: None  # noqa: E731
    encode_result = _encode_with_command(
        input_file, output_file, command, progress=progress, cancel=cancel, db_file=db_file
    )
    if encode_result.cancelled:
        # _encode_with_command already removed the partial output; only the
        # engine-level skip-vs-fail classification remains
        stopped = DiskFull if encode_result.disk_full else Cancelled
        raise stopped(encode_result.error or "cancelled during final encode")
    if not encode_result.success:
        return QualityResult(
            input=input_file,
            output=output_file,
            success=False,
            target_vmaf=target_vmaf,
            chosen_crf=crf,
            achieved_vmaf=achieved,
            probes=probes,
            error=encode_result.error,
            input_size=identity.size,
            input_mtime=identity.mtime,
        )

    # the size gate that matters: the probe estimate is a prediction from a few
    # samples, this is the ground truth. The product rule is that a re-encode
    # happens only when the file gets smaller, so a grown output is a failure to
    # report - not a success with a negative saved_percent. Reported before the
    # verification pass: measuring a file that is about to be discarded would
    # spend minutes on a number nobody keeps.
    if progress is not None:
        progress(
            progress_event(
                "verify",
                file=file_state(input_file.name, str(input_file), "verify"),
                detail="checking the encoded artifact",
            )
        )
    final_input_size = input_file.stat().st_size
    final_output_size = output_file.stat().st_size
    flag_problem: str | None = None
    if final_output_size < final_input_size:
        # restore the source's subtitle default/forced flags before
        # verification (issue #889): HandBrake 1.11.2 marks a pass-through
        # default subtitle forced and drops a source forced flag; an unrestored
        # mismatch fails the 1:1 check below and declines the swap. Only an
        # output that would be kept is remuxed; the size gate below re-checks
        # the remuxed size.
        flag_problem = restore_subtitle_flags(
            input_file,
            output_file,
            subtitle_languages=subtitle_languages,
            cancel=cancel,
        )
        final_output_size = output_file.stat().st_size
    if final_output_size >= final_input_size:
        output_file.unlink(missing_ok=True)
        log(f"Encode for '{input_file.name}': skip (output not smaller)")
        return QualityResult(
            input=input_file,
            output=input_file,
            success=False,
            target_vmaf=target_vmaf,
            chosen_crf=crf,
            achieved_vmaf=achieved,
            probes=probes,
            error=(
                f"skipped: the encode did not shrink the file "
                f"({final_input_size} -> {final_output_size} bytes)"
            ),
            skipped_reason=OUTPUT_NOT_SMALLER,
            input_size=identity.size,
            input_mtime=identity.mtime,
            encoder_preset=encoder_preset,
            probe_encoder_preset=probe_encoder_preset,
            crop=crop,
            crf_range=crf_range,
            sample_count=sample_count,
            sample_seconds=sample_seconds,
            crf_source=crf_source,
            plan_created_at=plan_created_at,
            hdr=hdr,
            encoder=effective_encoder,
            encode_fingerprint=encode_fingerprint(
                identity,
                crf=crf,
                encoder=effective_encoder,
                encoder_preset=encoder_preset,
                crop=crop,
                audio_languages=audio_languages,
                subtitle_languages=subtitle_languages,
            ),
        )
    # the 1:1 promise's check (issue #240): every audio and subtitle track
    # the encode must keep survives it. A lost track is reported in the
    # result's error (and the record) - the artifact is NOT deleted: the
    # picture is fine, but the operator must see the muxer's silent drop
    # instead of discovering it at playback time. The configured language
    # filters set what the encode may drop (review finding 2). The subtitle
    # default/forced flags are checked too (issue #889).
    tracks_ok, tracks_detail = tracks_survived(
        input_file,
        output_file,
        audio_languages=audio_languages,
        subtitle_languages=subtitle_languages,
    )
    verification_detail = tracks_detail
    if not tracks_ok and flag_problem is not None:
        # the dashboard and result see the real cause (disk space, ffmpeg
        # error) once, not only the changed flags it produced (issue #889 review)
        verification_detail = f"{tracks_detail} (cause: {flag_problem})"
    if not tracks_ok:
        log_error(f"'{input_file.name}': {verification_detail} (issue #240's 1:1 check).")
    elif flag_problem is not None:
        log_error(f"'{input_file.name}': {flag_problem}")

    # the encode's outcome line (issue #471): the transcript is silent from
    # 'chosen CRF' until this line at the end of the encode. The tracks check
    # logs its own error line above and the finding rides result.error (issue
    # #471 round 3, finding 1 — do not re-add a suffix here)
    log(
        f"Encode result for '{input_file.name}': CRF {crf}, output "
        f"{final_output_size / (1024**3):.2f} GB "
        f"({100 * final_output_size / final_input_size:.0f}% of source)"
    )
    return QualityResult(
        input=input_file,
        output=output_file,
        success=True,
        target_vmaf=target_vmaf,
        chosen_crf=crf,
        achieved_vmaf=achieved,
        probes=probes,
        # what the encode cut off, for its record (issue #804)
        crop=crop,
        # the encode succeeded against the bytes the run-start recheck
        # verified (issue #436): the input facts are the capture's, one
        # identity, not a post-encode size beside a run-start mtime
        input_size=identity.size,
        output_size=output_file.stat().st_size,
        input_mtime=identity.mtime,
        encoder_preset=encoder_preset,
        probe_encoder_preset=probe_encoder_preset,
        encode_seconds=_time.perf_counter() - run_started,
        probe_seconds=probe_seconds,
        hdr=hdr,
        encoder=effective_encoder,
        tool_versions=_tool_versions(handbrake),
        input_width=snapshot["width"],
        input_height=snapshot["height"],
        input_codec=snapshot["codec"],
        input_duration=snapshot["duration"],
        input_bit_depth=snapshot["bit_depth"],
        input_bitrate=snapshot["bitrate"],
        output_bitrate=_output_bitrate(output_file, snapshot["duration"]),
        crf_source=crf_source,
        plan_created_at=plan_created_at,
        # the 1:1 check's finding rides on the result (issue #240): success
        # stays true (the picture is fine), but the record and the UI see it
        error=None if tracks_ok else verification_detail,
    )
