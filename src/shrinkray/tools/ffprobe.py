"""ffprobe: the one place that runs and parses ffprobe (issue #97 phase 2).

Moved verbatim from media.py: the subprocess boundary for the external
ffprobe binary (run_ffprobe with its timeout) plus the pure parse helpers
that turn its output into typed facts (durations, resolution, HDR markers,
codec info).
"""

import json
import math
import re
import subprocess
import threading
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from shrinkray.config import Conf, load_config
from shrinkray.logger import log
from shrinkray.tools.process import (
    CAPTURED_CANCELLED,
    CAPTURED_OVERFLOW,
    CAPTURED_TIMED_OUT,
    Cancelled,
    run_captured,
)

FFPROBE_TIMEOUT = 60  # seconds
# one bounded packet window has its own budget: the split reads up to five
# windows per pass (30 s at the start, then four 15 s windows spread across
# the film for any packet-sampled audio stream and for a copied stream with no
# packet in the first window; a stale-tag retry repeats the pass once, so at
# most ten reads), each in its own ffprobe call, so a slow mount cannot add
# them up into one shared FFPROBE_TIMEOUT failure (issue #778)
FFPROBE_PACKET_TIMEOUT = 120  # seconds per packet window
# hard ceiling on the json one packet read may capture: a crafted file can
# pack a huge number of tiny packets into a window. Multi-track remuxes need
# real headroom: a 4K remux with 70 audio/subtitle streams serializes ~8 MB
# for a 30 s window, and a 40-audio-track tag-less MKV ~9 MB (issue #778
# security and integration review)
FFPROBE_PACKET_MAX_BYTES = 64 * 1024 * 1024
# hard ceiling on the json one metadata read may capture: `-show_chapters`
# makes run_ffprobe's output grow with the file's chapter list, which a
# crafted or damaged file controls (issue #1041). Measured: a 3-chapter MKV
# serializes ~5 KiB and a 2,000-chapter MKV 594 KiB, so 2 MiB still fits
# thousands of chapters; parsing a cap-sized 2 MiB chapter payload adds
# ~12 MiB peak RSS, keeping eight concurrent scans around 100 MiB instead of
# the ~0.7 GiB a 16 MiB ceiling could reach (issue #1041 security review)
FFPROBE_METADATA_MAX_BYTES = 2 * 1024 * 1024
# `-read_intervals start%+length` seeks to the keyframe at or before `start`
# and reads `length` seconds from there, so a window that must cover
# [start, start + length) is over-requested by a GOP margin and the returned
# packets are clipped to the window (issue #778 integration review)
FFPROBE_PACKET_KEYFRAME_MARGIN = 30.0


def probe_duration_seconds(path: Path) -> float | None:
    """Reads the duration of a media file via ffprobe.

    Args:
        path (Path): The media file.

    Returns:
        float | None: The duration in seconds, or None if it could not be
            determined (e.g. missing ffprobe, truncated/unfinalized file).
    """
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                str(path),
            ],
            capture_output=True,
            timeout=FFPROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as e:
        # OSError: ffprobe not installed (e.g. CI). TimeoutExpired: the file
        # sits behind a mount that went stale (NFS/SMB that went away) and
        # ffprobe blocks in the kernel — without a timeout the calling
        # thread would hang forever and the watch loop/job worker would
        # stall silently (issue #62). Duration unknown => caller skips.
        log(f"ffprobe could not read '{path}' within {FFPROBE_TIMEOUT}s: {e}")
        return None
    if proc.returncode != 0:
        return None
    try:
        duration = float(json.loads(proc.stdout.decode())["format"]["duration"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if duration <= 0:
        return None
    return duration


def _ffprobe_exec_error(path: Path, error: BaseException) -> RuntimeError:
    """Maps an ffprobe spawn/exec failure to its operator-facing error.

    One error shape for every ffprobe runner: an absent binary is named as
    such (the interpreter's error for an absent binary is errno-13 on WSL:
    its /init interop turns the failed execve into EACCES, and naming the
    raw OSError sent the operator to chmod a file that does not exist, issue
    #195), a permission error says the binary is not executable, and any
    other failure carries ffprobe's own message.

    Args:
        path (Path): The media file the command reads.
        error (BaseException): The failure raised while spawning the child.

    Returns:
        RuntimeError: The error to raise.
    """
    if isinstance(error, FileNotFoundError):
        return RuntimeError(
            f"ffprobe not found! Install ffmpeg (https://ffmpeg.org/download.html) "
            f"so '{path}' can be probed."
        )
    if isinstance(error, PermissionError):
        return RuntimeError(
            "ffprobe could not be executed: check that the binary is executable, or install ffmpeg"
        )
    return RuntimeError(f"ffprobe failed for '{path}': {error}")


def _format_byte_limit(limit: int) -> str:
    """Renders an output ceiling for an operator: MiB plus exact bytes when whole.

    A NAS operator can read '2 MiB (2097152 bytes)' more easily than a raw
    eight-digit byte count, while the exact ceiling stays stated (issue #1041
    review).

    Args:
        limit (int): The byte ceiling.

    Returns:
        str: For example '2 MiB (2097152 bytes)', or '<N> bytes' when the
            ceiling is not a whole number of MiB.
    """
    if limit >= 1024 * 1024 and limit % (1024 * 1024) == 0:
        return f"{limit // (1024 * 1024)} MiB ({limit} bytes)"
    return f"{limit} bytes"


def _run_ffprobe_json(arguments: list[str], path: Path) -> dict:
    """Runs one bounded ffprobe metadata read with the shared timeout and error shape.

    `-show_chapters` grows the json with the file's chapter list, which a
    crafted or damaged file controls, so the capture goes through
    `tools.process.run_captured` with `FFPROBE_METADATA_MAX_BYTES`. The child
    stays in the caller's process group (`own_session=False`) so a terminal
    Ctrl-C reaches ffprobe directly, as it did under `subprocess.run`.

    Args:
        arguments (list[str]): The full argument list, including 'ffprobe'.
        path (Path): The media file the command reads (for error messages).

    Returns:
        dict: The parsed json output.

    Raises:
        RuntimeError: If ffprobe is missing, fails, times out, exceeds the
            metadata output ceiling or returns invalid json.
    """
    try:
        code, stdout, stderr_bytes = run_captured(
            arguments,
            timeout=FFPROBE_TIMEOUT,
            max_stdout_bytes=FFPROBE_METADATA_MAX_BYTES,
            own_session=False,
        )
    except OSError as e:
        raise _ffprobe_exec_error(path, e) from (
            None if isinstance(e, (FileNotFoundError, PermissionError)) else e
        )

    if code == CAPTURED_TIMED_OUT:
        raise RuntimeError(f"ffprobe failed for '{path}': timed out after {FFPROBE_TIMEOUT:.0f}s")
    if code == CAPTURED_OVERFLOW:
        raise RuntimeError(
            f"ffprobe could not read '{path}': its metadata (for example its chapter list) "
            f"is larger than {_format_byte_limit(FFPROBE_METADATA_MAX_BYTES)}; "
            f"check that the film is intact"
        )
    if code != 0:
        stderr = stderr_bytes.decode(errors="replace").strip()
        raise RuntimeError(f"ffprobe error for '{path}': {stderr}")

    try:
        return cast("dict[str, Any]", json.loads(stdout))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ffprobe returned invalid json for '{path}'") from e


def run_ffprobe(path: Path) -> dict:
    """Runs ffprobe on a media file and returns the parsed json output.

    Args:
        path (Path): Path to the media file.

    Returns:
        dict: The parsed ffprobe output with 'streams', 'format' and
            'chapters' (when the container has chapters).

    Raises:
        RuntimeError: If ffprobe fails, times out, exceeds the metadata
            output ceiling or returns invalid json.
    """
    return _run_ffprobe_json(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            "-show_chapters",
            str(path),
        ],
        path,
    )


def _run_ffprobe_packets_json(
    arguments: list[str],
    path: Path,
    *,
    timeout: float,
    max_stdout_bytes: int,
    cancel: threading.Event | None,
) -> dict:
    """Runs one bounded ffprobe packet read with a hard output ceiling.

    Unlike `_run_ffprobe_json` (one metadata object with the shared timeout
    and metadata ceiling), a packet read's output grows with the packet count
    across a window, which a crafted file controls and which sets its own
    budget. The child runs through `tools.process.run_captured`, whose stdout
    drainer enforces the hard byte ceiling and whose wait loop honours the
    timeout and the caller's cancel event, killing the child tree on either.

    Args:
        arguments (list[str]): The full argument list, including 'ffprobe'.
        path (Path): The media file the command reads (for error messages).
        timeout (float): Wall-clock ceiling in seconds for this read.
        max_stdout_bytes (int): Hard ceiling on captured stdout bytes.
        cancel (threading.Event | None): Cooperative cancellation.

    Returns:
        dict: The parsed json output.

    Raises:
        Cancelled: When the cancel event fires before or during the read.
        RuntimeError: If ffprobe is missing, fails, times out, exceeds the
            byte ceiling or returns invalid json.
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled by user")
    try:
        code, stdout, stderr_bytes = run_captured(
            arguments,
            cancel=cancel,
            timeout=timeout,
            max_stdout_bytes=max_stdout_bytes,
        )
    except OSError as e:
        raise _ffprobe_exec_error(path, e) from (
            None if isinstance(e, (FileNotFoundError, PermissionError)) else e
        )
    if code == CAPTURED_CANCELLED:
        raise Cancelled("cancelled by user")
    if code == CAPTURED_TIMED_OUT:
        raise RuntimeError(f"ffprobe failed for '{path}': timed out after {timeout:.0f}s")
    if code == CAPTURED_OVERFLOW:
        raise RuntimeError(
            f"ffprobe packet read for '{path}' exceeded {_format_byte_limit(max_stdout_bytes)}"
        )
    if code != 0:
        stderr = stderr_bytes.decode(errors="replace").strip()
        raise RuntimeError(f"ffprobe error for '{path}': {stderr}")
    try:
        return cast("dict[str, Any]", json.loads(stdout))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ffprobe returned invalid json for '{path}'") from e


def run_ffprobe_packets(
    path: Path,
    intervals: list[tuple[float, float]],
    *,
    time_offset: float = 0.0,
    cancel: threading.Event | None = None,
    timeout: float = FFPROBE_PACKET_TIMEOUT,
) -> list[dict]:
    """Reads packet sizes for bounded media intervals (issue #778).

    The fallback measurement for containers whose streams carry neither a
    stored byte size nor a bitrate (ffmpeg- and HandBrake-muxed Matroska among
    them): ffprobe reports the encoded packet sizes of the requested intervals
    without decoding, so a copied stream's average bitrate can be measured
    from a bounded part of the file. `-read_intervals` takes absolute
    timestamps, so the playback-relative intervals are shifted by the
    container's `start_time`. It also seeks to the keyframe at or before a
    start and reads its length from that keyframe, so a caller that needs a
    window covered over-requests it and clips the returned packets to the
    window (see `_measure_missing_streams`).

    Args:
        path (Path): The source media file.
        intervals (list[tuple[float, float]]): (start_seconds, read_seconds)
            pairs, relative to the start of playback; each must be
            non-negative.
        time_offset (float): The container's start timestamp (format
            `start_time`), added to every interval start.
        cancel (threading.Event | None): Cooperative cancellation.
        timeout (float): Wall-clock ceiling for this read.

    Returns:
        list[dict]: The packet objects ffprobe reported (stream_index, size,
            duration_time, pts_time as strings).

    Raises:
        Cancelled: When the cancel event fires.
        RuntimeError: If ffprobe fails, times out, exceeds the captured
            output ceiling or returns invalid json.
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled by user")
    spec = ",".join(f"{time_offset + start:.3f}%+{length:.3f}" for start, length in intervals)
    data = _run_ffprobe_packets_json(
        [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-read_intervals",
            spec,
            "-show_entries",
            "packet=stream_index,size,duration_time,pts_time",
            "-of",
            "json",
            str(path),
        ],
        path,
        timeout=timeout,
        max_stdout_bytes=FFPROBE_PACKET_MAX_BYTES,
        cancel=cancel,
    )
    packets = data.get("packets")
    if not isinstance(packets, list):
        return []
    return [packet for packet in packets if isinstance(packet, dict)]


def get_aspect_ratio(width: int, height: int) -> str:
    gcd = math.gcd(width, height)
    lhs = int(width / gcd)
    rhs = int(height / gcd)
    return f"{lhs}x{rhs}"


def parse_frame_rate(rate: str | None) -> float | None:
    """Parses a ffmpeg frame rate string like '25/1' or '29.97' into a float.

    Args:
        rate (str | None): Frame rate string, e.g. '25/1'.

    Returns:
        float | None: The frame rate as float, or None if it cannot be parsed.
    """
    if not rate or rate == "0/0":
        return None
    try:
        if "/" in rate:
            numerator_str, denominator_str = rate.split("/", 1)
            numerator = float(numerator_str)
            denominator = float(denominator_str)
            if denominator == 0:
                return None
            return numerator / denominator
        return float(rate)
        # division by zero / invalid strings are caught below
    except (ValueError, ZeroDivisionError):
        return None


def get_raw_duration(video: dict) -> float | None:
    """Calculates the raw duration from the frame count and frame rate.

    Args:
        video (dict): The video stream data from ffprobe.

    Returns:
        float | None: The duration in seconds, or None if it cannot be calculated.
    """
    duration_raw = None
    tags = video.get("tags") or {}
    frame_rate = parse_frame_rate(video.get("avg_frame_rate"))

    # frame count can be stored in different tags depending on the file/muxer
    frame_count = None
    for key in ("NUMBER_OF_FRAMES-eng", "NUMBER_OF_FRAMES", "nb_frames"):
        if key in tags:
            frame_count = tags[key]
            break

    if frame_count is None and "nb_frames" in video:
        frame_count = video["nb_frames"]

    if frame_count is not None and frame_rate:
        try:
            duration_raw = float(frame_count) / frame_rate
        except (TypeError, ValueError):
            return None
    return duration_raw


def get_duration(video: dict, language: str = "en") -> str | None:
    """Gets the duration from the stream tags, preferring the configured language.

    Args:
        video (dict): The video stream data from ffprobe.
        language (str): Preferred language for the DURATION tags, e.g. 'en'.

    Returns:
        str | None: The duration as 'HH:MM:SS' string, or None if not present.
    """
    duration = None
    tags = video.get("tags") or {}
    try:
        # search for the configured language first, then fallbacks
        keys = [f"DURATION-{language}", "DURATION-eng", "DURATION-de", "DURATION"]
        for key in keys:
            if key in tags:
                duration = str(tags[key].split(".")[0])
                break
        else:
            # no duration tag => fallback to the format duration
            return None
    except (AttributeError, KeyError, TypeError):
        return duration
    return duration


def seconds_to_timestr(seconds: float) -> str:
    """Converts seconds into a 'HH:MM:SS' string.

    Args:
        seconds (float): The duration in seconds.

    Returns:
        str: The duration as 'HH:MM:SS' string.
    """
    seconds = round(seconds)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def try_get_width(video: dict) -> int | None:
    width = None
    if "width" in video:
        width = video["width"]
    elif "coded_width" in video:
        width = video["coded_width"]
    return width


def try_get_height(video: dict) -> int | None:
    height = None
    if "height" in video:
        height = video["height"]
    elif "coded_height" in video:
        height = video["coded_height"]
    return height


def get_video_stream(streams: list) -> dict | None:
    """Finds the first video stream in the probe data.

    Args:
        streams (list): The streams list from ffprobe.

    Returns:
        dict | None: The video stream, or None if there is none.
    """
    for stream in streams:
        if stream.get("codec_type") == "video":
            return cast("dict[str, Any]", stream)
    return None


def get_codec_info(stream: dict) -> dict:
    """Extracts codec name, type, language and title from a stream.

    Args:
        stream (dict): A stream from ffprobe.

    Returns:
        dict: Dictionary with 'name', 'type', 'language' and 'title'.
    """
    tags = stream.get("tags") or {}
    return {
        "name": str(stream.get("codec_name", "")),
        "type": stream.get("codec_type", ""),
        "language": tags.get("language", ""),
        "title": tags.get("title", ""),
    }


def get_audio_languages(streams: list) -> str:
    """Collects the languages of all audio streams as comma separated string.

    Args:
        streams (list): The streams list from ffprobe.

    Returns:
        str: Comma separated languages, e.g. 'de, en'. Empty if there are none.
    """
    languages: list[str] = []
    for stream in streams:
        if stream.get("codec_type") != "audio":
            continue
        language = (stream.get("tags") or {}).get("language", "")
        if language and language not in languages:
            languages.append(language)
    return ", ".join(languages)


def bit_depth(video: dict) -> int | None:
    """Returns the video stream's bit depth (8, 10, 12...), None when unknown.

    Reads the ffprobe output the run already fetched: ``bits_per_raw_sample``
    when the stream carries it, else the ``pix_fmt`` name's trailing depth
    (``yuv420p10le`` -> 10). The source's bit depth decides the output
    encoder (issue #234): 10-bit is not an HDR property, and dropping the
    two extra bits of a 10-bit SDR master is a quality loss the product's
    own rules forbid.

    Args:
        video (dict): The video stream data from ffprobe.

    Returns:
        int | None: The bit depth, or None when neither field is usable.
    """
    raw = video.get("bits_per_raw_sample")
    try:
        if raw is not None and int(raw) > 0:
            return int(raw)
    except (TypeError, ValueError):
        pass
    pix_fmt = str(video.get("pix_fmt") or "")
    match = re.search(r"(\d+)le$|(?<!\d)(\d+)be$", pix_fmt)
    if match:
        return int(match.group(1) or match.group(2))
    return None


# the HDR transfer characteristics the skip gate and the classification key
# on - FIXED IN CODE (issue #518, the maintainer's #340 decision): the
# config's codec.hdr lists are gone (an old config that sets them loads with
# a one-time warning), because a product rule (HDR: not supported yet) is
# never loosened by settings (hard invariant 10)
HDR_TRANSFERS = ("smpte2084", "arib-std-b67")


def is_hdr(video: dict) -> bool:
    """Checks if the video stream is HDR by its transfer characteristic.

    PQ (smpte2084) and HLG (arib-std-b67) transfers are HDR; a bt2020nc SDR
    master carries an SDR transfer (bt709) and is not - the colour space
    alone does not make a source HDR (issue #518).

    Args:
        video (dict): The video stream data from ffprobe.

    Returns:
        bool: True if the video's transfer characteristic is HDR.
    """
    color_transfer = str(video.get("color_transfer") or "")
    return any(transfer and transfer in color_transfer for transfer in HDR_TRANSFERS)


def get_bitrate(probe: dict) -> float:
    """Gets the bitrate of the file in MBit/s.

    Args:
        probe (dict): The ffprobe output.

    Returns:
        float: The bitrate in MBit/s, 0 if not present.
    """
    bit_rate = probe.get("format", {}).get("bit_rate")
    if not bit_rate:
        return 0.00
    try:
        return float(round(Decimal(bit_rate) / (1024 * 1024), 2))
    except (InvalidOperation, ValueError):
        return 0.00


@dataclass(frozen=True)
class StreamSizeBreakdown:
    """The source's bytes split into re-encoded video and copied streams (issue #778).

    Attributes:
        video_bytes (int): Bytes of the first video stream (the one re-encoded).
        copied_bytes (int): Bytes of every copied audio and subtitle stream
            the configured language filters keep.
    """

    video_bytes: int
    copied_bytes: int


# every ISO 639-2 language with distinct bibliographic (B) and terminology (T)
# codes (the full table, shared with the 1:1 track check): HandBrake accepts
# both spellings and tags either one
_639_2_B_TO_T = {
    "alb": "sqi",
    "arm": "hye",
    "baq": "eus",
    "bur": "mya",
    "chi": "zho",
    "cze": "ces",
    "dut": "nld",
    "fre": "fra",
    "geo": "kat",
    "ger": "deu",
    "gre": "ell",
    "ice": "isl",
    "mac": "mkd",
    "mao": "mri",
    "may": "msa",
    "per": "fas",
    "rum": "ron",
    "slo": "slk",
    "tib": "bod",
    "wel": "cym",
}


def language_variants(codes: set[str]) -> set[str]:
    """Adds both ISO 639-2 spellings of each given language code.

    HandBrake's --audio-lang-list/--subtitle-lang-list accept B and T codes,
    and the muxer tags streams with whichever spelling the container carried
    (mkv tags are B codes: ger/deu, fre/fra). Matching compares the same
    spelling on both sides by normalizing both to the set of all variants.

    Args:
        codes (set[str]): Lower-case ISO 639-2 codes.

    Returns:
        set[str]: The codes plus their B/T counterparts.
    """
    variants: set[str] = set()
    for code in codes:
        variants.add(code)
        if code in _639_2_B_TO_T:
            variants.add(_639_2_B_TO_T[code])
        elif code in _639_2_B_TO_T.values():
            variants.add(next(k for k, v in _639_2_B_TO_T.items() if v == code))
    return variants


def stream_language(stream: dict) -> str:
    """Returns a stream's normalized language tag, 'und' when it has none.

    Args:
        stream (dict): The ffprobe stream object.

    Returns:
        str: The lower-case ISO 639-2 code, or 'und' for an untagged stream.
    """
    tags = stream.get("tags")
    raw = str(tags.get("language", "und") or "und") if isinstance(tags, dict) else "und"
    return raw.strip().lower() or "und"


def kept_by_language_filter(stream: dict, kept_languages: list[str] | None) -> bool:
    """Whether a language filter keeps this stream (issue #240, #778).

    Mirrors HandBrake's --audio-lang-list/--subtitle-lang-list matching that
    `tracks_survived` verifies: an empty filter keeps every track; a set
    filter keeps the tracks whose language matches it (B/T spellings both),
    an untagged track counting as 'und' and dropped unless the filter names
    it.

    Args:
        stream (dict): The ffprobe stream object.
        kept_languages (list[str] | None): The configured filter; None or
            empty keeps every track.

    Returns:
        bool: True when the encode copies this stream.
    """
    if not kept_languages:
        return True
    wanted = {lang.strip().lower() for lang in kept_languages if lang.strip()}
    wanted |= language_variants(wanted)
    return stream_language(stream) in wanted


def _tag_value(stream: dict, name: str) -> str | None:
    """Reads a stream tag by name, accepting ffprobe's language-suffixed keys.

    Args:
        stream (dict): The ffprobe stream object.
        name (str): The tag name (case-insensitive).

    Returns:
        str | None: The tag value, or None when the stream carries no such tag.
    """
    tags = stream.get("tags")
    if not isinstance(tags, dict):
        return None
    wanted = name.upper()
    for key, value in tags.items():
        key_text = str(key).upper()
        if key_text == wanted or key_text.startswith(wanted + "-"):
            return str(value)
    return None


def _positive_float(value: object) -> float | None:
    """Parses a positive float from ffprobe's string/number fields.

    Args:
        value (object): The raw field.

    Returns:
        float | None: The value when it is a positive number, else None.
    """
    if value is None:
        return None
    try:
        parsed = float(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _parse_duration_tag(value: str | None) -> float | None:
    """Parses a stream's DURATION tag ('HH:MM:SS.frac' or plain seconds).

    Args:
        value (str | None): The tag value.

    Returns:
        float | None: The duration in seconds when positive and finite,
            else None.
    """
    if not value:
        return None
    plain = _positive_float(value)
    if plain is not None:
        return plain
    parts = value.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        seconds = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def _non_negative_float(value: object) -> float | None:
    """Parses a finite, non-negative float from ffprobe's string/number fields.

    Args:
        value (object): The raw field.

    Returns:
        float | None: The value when it is a finite number >= 0, else None
            (missing, unreadable, non-finite or negative).
    """
    if value is None:
        return None
    try:
        parsed = float(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _finite_float(value: object) -> float | None:
    """Parses a finite float (negative or positive) from an ffprobe field.

    Args:
        value (object): The raw field.

    Returns:
        float | None: The value when it is a finite number, else None.
    """
    if value is None:
        return None
    try:
        parsed = float(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _is_matroska_format(fmt: dict) -> bool:
    """Whether an ffprobe format object names the Matroska/WebM family.

    Matroska stores the segment's end timestamp as its duration and stream
    DURATION tags, so a file with offset timestamps (start_time 7200,
    duration 7260 for a 60 s film) reports the end, not the length. Other
    containers (MPEG-TS starts at ~1.4 s, MP4 with an edit list) report the
    playback length directly.

    Args:
        fmt (dict): The ffprobe format object.

    Returns:
        bool: True for Matroska and WebM.
    """
    names = str(fmt.get("format_name") or "").lower().split(",")
    return any(name.strip() in ("matroska", "webm") for name in names)


def _container_start_time(fmt: dict) -> float:
    """Returns the container's start timestamp in seconds (0 when absent).

    Args:
        fmt (dict): The ffprobe format object.

    Returns:
        float: The finite start time, or 0.0 when missing or unreadable.
    """
    start = _finite_float(fmt.get("start_time"))
    return start if start is not None else 0.0


def _playback_duration(fmt: dict) -> float | None:
    """Returns the container's playable duration in seconds.

    For Matroska a non-zero start offset is subtracted from the stored end
    timestamp (see `_is_matroska_format`); other containers report the
    duration itself.

    Args:
        fmt (dict): The ffprobe format object.

    Returns:
        float | None: The positive playback duration, or None when unknown.
    """
    duration = _positive_float(fmt.get("duration"))
    if duration is None:
        return None
    if _is_matroska_format(fmt):
        start = _container_start_time(fmt)
        if start > 0 and duration > start:
            duration -= start
    return duration if duration > 0 else None


def _stream_duration(
    stream: dict,
    format_duration: float | None,
    *,
    matroska: bool = False,
    start_time: float = 0.0,
) -> float | None:
    """Returns a stream's full playback duration in seconds.

    For Matroska the stream's own `DURATION` tag is the track's span and is
    preferred over ffprobe's `duration` field, which on a subtitle stream is
    the container's length even when the track ends earlier (mkvmerge writes
    both). Both values are end timestamps relative to a possibly non-zero
    start, so `start_time` is subtracted from either; other containers report
    the stream's length directly.

    Args:
        stream (dict): The ffprobe stream object.
        format_duration (float | None): The container's playback duration,
            the last fallback when the stream carries none of its own.
        matroska (bool): Whether the container is Matroska (its DURATION tag
            and stream duration are end timestamps relative to a possibly
            non-zero start).
        start_time (float): The container's start timestamp.

    Returns:
        float | None: The positive playback duration in seconds, or None
            when unknown.
    """
    tag_duration = _parse_duration_tag(_tag_value(stream, "DURATION"))
    if tag_duration is not None and matroska and start_time > 0 and tag_duration > start_time:
        tag_duration -= start_time
        if tag_duration <= 0:
            tag_duration = None
    duration = _positive_float(stream.get("duration"))
    if duration is not None and matroska and start_time > 0 and duration > start_time:
        duration -= start_time
        if duration <= 0:
            duration = None
    if matroska:
        duration = tag_duration if tag_duration is not None else duration
    elif duration is None:
        duration = tag_duration
    if duration is None:
        duration = format_duration
    return duration


def _stored_size(stream: dict) -> float | None:
    """Returns a stream's stored byte count tag, or None when absent/invalid.

    `NUMBER_OF_BYTES` is what mkvmerge writes (Matroska's stream statistics);
    the `size` field is the fallback some containers report.

    Args:
        stream (dict): The ffprobe stream object.

    Returns:
        float | None: The stored non-negative byte count, or None.
    """
    stored = _non_negative_float(_tag_value(stream, "NUMBER_OF_BYTES"))
    if stored is None:
        stored = _non_negative_float(stream.get("size"))
    return stored


def _stream_bytes(
    stream: dict,
    format_duration: float | None,
    *,
    kind: str,
    matroska: bool = False,
    start_time: float = 0.0,
    total_size: int | None = None,
    use_stored: bool = True,
) -> int | None:
    """Returns one stream's byte size from stored size or bitrate x duration.

    A stored statistics tag is accepted only when the stream's own positive
    `bit_rate` field or `BPS` tag times its duration cross-checks it (within a
    factor of two), or when no cross-check is possible: the stream reports no
    duration and the container reports none (neither a cross-check nor a
    packet sample can run, so the stored tag is the only size information) or
    the stream's own bitrate estimate exceeds the whole file (an unusable
    estimate, not a missing tag). On a subtitle stream an estimate built from a `BPS` tag
    never rejects the stored byte count beside it (sparse subtitle tracks carry inflated `BPS`
    tags). A stored tag with no own `bit_rate`/`BPS`, or a
    positive stored tag beside a zero bitrate estimate, cannot be told apart
    from a stale-small tag copied from a shorter earlier version of the file:
    it returns None so the caller measures the stream from its bounded packet
    sample (issue #1033). A stored tag far from the stream's own positive
    estimate (or larger than the whole file) is stale metadata and is ignored
    in favour of that estimate. A stored size of zero is returned as 0 when
    no duration is known or the stream reports a zero bitrate over a known
    duration; with no estimate it returns None and the caller's packet sample
    verifies it (a stored zero whose sample finds no packet counts as 0
    bytes). `use_stored` False ignores stored and `BPS` tags entirely on the
    one retry a file-level inconsistency triggers. Missing, non-finite and
    negative values are unknown.

    Args:
        stream (dict): The ffprobe stream object.
        format_duration (float | None): The container's playback duration,
            the last fallback when the stream carries none of its own.
        kind (str): The stream's codec type ('video', 'audio' or 'subtitle').
        matroska (bool): Whether the container is Matroska.
        start_time (float): The container's start timestamp.
        total_size (int | None): The file's total size in bytes, when known.
        use_stored (bool): Whether stored size tags may be trusted.

    Returns:
        int | None: The stream's bytes, or None when neither a trusted stored
            size nor a bitrate with a duration is reported.
    """
    stored: float | None = _stored_size(stream) if use_stored else None
    if stored is not None and total_size is not None and stored > total_size:
        # a stream cannot be larger than its own file: stale tag
        stored = None
    bit_rate = _non_negative_float(stream.get("bit_rate"))
    bit_rate_from_tag = False
    if bit_rate is None and use_stored:
        bit_rate = _non_negative_float(_tag_value(stream, "BPS"))
        bit_rate_from_tag = bit_rate is not None
    duration = _stream_duration(stream, format_duration, matroska=matroska, start_time=start_time)
    if stored is not None and duration is None:
        # the stream and the container report no duration: neither a
        # cross-check nor a packet sample can run, so the stored tag is the
        # only size information the stream carries
        return int(stored)
    estimate: float | None = None
    estimate_over_file = False
    if bit_rate is not None and duration is not None:
        product = bit_rate * duration / 8
        if math.isfinite(product) and product >= 0:
            if total_size is not None and product > total_size:
                # a stream's bitrate estimate cannot exceed the whole file:
                # unusable estimate; a stored tag beside it is kept below
                estimate_over_file = True
            else:
                estimate = product
    # a stored statistics tag far off the stream's own bitrate x duration is
    # stale metadata (a remux can carry tags from an earlier file); only on a
    # subtitle stream is a BPS tag not trusted to reject the exact byte count
    # beside it (sparse subtitle tracks carry inflated BPS tags)
    if stored is not None and not (bit_rate_from_tag and kind == "subtitle"):
        if bit_rate is None:
            # no own bit_rate/BPS to cross-check it: cannot be told apart from
            # a stale-small tag copied from a shorter earlier version of the
            # file, so measure it from its packets (issue #1033)
            stored = None
        elif estimate_over_file:
            # the stream carries its own bitrate, but the product is larger
            # than the file: an inflated estimate does not reject the tag
            pass
        elif estimate is None:
            stored = None
        elif estimate == 0:
            if stored > 0:
                # a zero bitrate estimate cannot cross-check a positive tag
                stored = None
                estimate = None
        elif stored > 2 * estimate or stored * 2 < estimate:
            stored = None
    if stored is not None:
        return int(stored)
    if estimate is not None:
        return int(estimate)
    return None


@dataclass
class _PacketSample:
    """Accumulated packet sizes and timing of one stream in a sampled read."""

    size_bytes: int = 0
    duration_seconds: float = 0.0
    span_seconds: float = 0.0
    packets: int = 0


def _stream_index(stream: dict) -> int | None:
    """Returns a stream's integer index, or None when it has none.

    Args:
        stream (dict): The ffprobe stream object.

    Returns:
        int | None: The stream index, or None when missing/unreadable.
    """
    raw = stream.get("index")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _accumulate_packets(
    packets: list[dict],
    wanted: dict[int, tuple[str, float]],
    samples: dict[int, _PacketSample],
    *,
    window: tuple[float, float] | None = None,
    time_offset: float = 0.0,
) -> None:
    """Adds ffprobe's packet objects to the samples of the wanted streams.

    When a window (playback-relative start and end) is given, packets whose
    timestamp falls outside it are ignored: ffprobe seeks to keyframes and
    may return packets before the requested start (and an overlapping seek
    could report the same packet twice). A packet without a readable
    timestamp is kept — its stream is known to be in the read.

    Args:
        packets (list[dict]): Packet objects from `run_ffprobe_packets`.
        wanted (dict[int, tuple[str, float]]): Stream index -> (kind, duration).
        samples (dict[int, _PacketSample]): Accumulator, updated in place.
        window (tuple[float, float] | None): (start, end) in playback
            seconds, or None for no filtering.
        time_offset (float): The container's start timestamp, added to the
            window for comparison with absolute packet timestamps.
    """
    window_start = time_offset + window[0] if window is not None else None
    window_end = time_offset + window[1] if window is not None else None
    window_pts: dict[int, list[float]] = {}
    for packet in packets:
        raw_index = packet.get("stream_index")
        if raw_index is None:
            continue
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            continue
        if index not in wanted:
            continue
        pts = _finite_float(packet.get("pts_time"))
        if (
            pts is not None
            and window_start is not None
            and window_end is not None
            and not (window_start <= pts < window_end)
        ):
            continue
        sample = samples.setdefault(index, _PacketSample())
        size = _non_negative_float(packet.get("size"))
        if size is not None:
            sample.size_bytes += int(size)
        duration = _positive_float(packet.get("duration_time"))
        if duration is not None:
            sample.duration_seconds += duration
        if pts is not None:
            window_pts.setdefault(index, []).append(pts)
        sample.packets += 1
    # Without duration_time, estimate each window's covered time from its own
    # packets, not a first-to-last span across the unsampled gaps between
    # windows. The last packet's pts is its start, so add one observed gap.
    for index, pts_values in window_pts.items():
        if len(pts_values) < 2:
            continue
        span = max(pts_values) - min(pts_values)
        if span > 0:
            samples[index].span_seconds += span * len(pts_values) / (len(pts_values) - 1)


def _sampled_stream_bytes(
    sample: _PacketSample,
    kind: str,
    stream_duration: float,
    sampled_seconds: float,
) -> int | None:
    """Extrapolates one stream's bytes from its bounded packet sample.

    Audio is measured as an average bitrate (packet bytes over the packet
    durations, or the sum of the per-window pts spans when packet durations
    are absent, so unsampled gaps between windows are not counted as time)
    times its full duration. The sample spans all windows read across the
    film, not only the opening: Matroska audio carries no bitrate tag for
    codecs such as FLAC, TrueHD, AAC and Opus, and a quiet or silent opening
    must not extrapolate its low rate over the whole film (issue #778
    review). A subtitle stream is bursty and its packet durations are display
    times, not bandwidth, so its bytes per covered media second times the
    duration are used instead. A stream with no packet in any sampled window
    is unmeasured (None); the caller decides whether that is unmeasured
    (audio) or an optimistic zero (subtitle, issue #778).

    Args:
        sample (_PacketSample): The accumulated sample of the stream.
        kind (str): The stream's codec_type ('audio' or 'subtitle').
        stream_duration (float): The stream's full duration in seconds.
        sampled_seconds (float): Unique media seconds actually covered by the
            packet probes.

    Returns:
        int | None: The estimated bytes, or None when the stream carried no
            packet in the sampled windows or its bitrate could not be
            measured.
    """
    if sample.packets == 0:
        return None
    if kind == "audio":
        observed = sample.duration_seconds
        if observed <= 0:
            observed = sample.span_seconds
        if observed <= 0:
            return None
        rate = sample.size_bytes / observed
    else:
        if sampled_seconds <= 0:
            return None
        rate = sample.size_bytes / sampled_seconds
    bytes_estimate = rate * stream_duration
    if not math.isfinite(bytes_estimate) or bytes_estimate < 0:
        return None
    return int(bytes_estimate)


def _measure_missing_streams(
    path: Path,
    missing: list[tuple[dict, str, float]],
    format_duration: float | None,
    *,
    start_time: float = 0.0,
    cancel: threading.Event | None = None,
) -> dict[int, int]:
    """Measures copied streams whose metadata reported no size (issue #778).

    One bounded packet read starts at the beginning of the file (30 s, or the
    film when shorter). Up to four further bounded windows are spread across
    the film, each its own ffprobe read with its own timeout and cancellation:
    they are read for a packet-sampled audio stream too (so a quiet opening
    is not extrapolated over the whole film) and for a copied stream with no
    packet in the first window (for example a subtitle track that starts
    later). The windows never overlap, so a media second is sampled
    once, and every interval is shifted by the container's `start_time` to the
    absolute timestamps ffprobe's `-read_intervals` seeks to. Because ffprobe
    seeks to the keyframe at or before a window start and reads its length
    from there, each later window over-requests a GOP margin beyond its end
    and the returned packets are clipped to the window; the subtitle
    denominator counts only the media seconds a read actually covered (a
    packet's pts shows where the read ended). A stream with no packet in any
    window stays unmeasured (absent from the returned map); the caller
    decides whether that is a `size unmeasured` skip (audio) or an optimistic
    zero (subtitle). A failed or cancelled read raises.

    Args:
        path (Path): The source media file.
        missing (list[tuple[dict, str, float]]): (stream, kind, duration) for
            each copied stream lacking stored bytes or bitrate.
        format_duration (float | None): The container's playback duration.
        start_time (float): The container's start timestamp.
        cancel (threading.Event | None): Cooperative cancellation.

    Returns:
        dict[int, int]: Stream index -> measured bytes; a stream with no
            packet in any sampled window is absent.

    Raises:
        RuntimeError: If an ffprobe packet read fails.
        Cancelled: When the cancel event fires.
    """
    wanted: dict[int, tuple[str, float]] = {}
    for stream, kind, duration in missing:
        index = _stream_index(stream)
        if index is None:
            log(
                f"Stream sizes unmeasured for '{path}': "
                f"{kind} stream {stream.get('index', '?')} has no stream index"
            )
            continue
        wanted[index] = (kind, duration)
    if not wanted:
        return {}
    movie_duration = format_duration
    if movie_duration is None:
        movie_duration = max(duration for _kind, duration in wanted.values())
    samples: dict[int, _PacketSample] = {}

    def read_window(start: float, length: float) -> float:
        """Reads one window and returns the media seconds it actually covered."""
        margin = FFPROBE_PACKET_KEYFRAME_MARGIN if start > 0 else 0.0
        # the over-request is not clipped to movie_duration: ffprobe stops at
        # EOF, while clipping would let a keyframe-early seek end before the
        # last window of a short film does (issue #778 review)
        request_length = length + margin
        packets = run_ffprobe_packets(
            path,
            [(start, request_length)],
            time_offset=start_time,
            cancel=cancel,
        )
        _accumulate_packets(
            packets,
            wanted,
            samples,
            window=(start, start + length),
            time_offset=start_time,
        )
        # a keyframe seek starts before the window; the last packet's pts
        # shows where the read ended (the over-request covers the window when
        # the GOP fits the margin, otherwise only the read part was sampled)
        pts_values = [
            pts
            for pts in (_finite_float(packet.get("pts_time")) for packet in packets)
            if pts is not None
        ]
        if not pts_values:
            return 0.0
        window_start_abs = start_time + start
        window_end_abs = window_start_abs + length
        covered_end = min(window_end_abs, max(pts_values))
        return max(0.0, covered_end - window_start_abs)

    sampled_seconds = 0.0
    first_length = min(30.0, movie_duration)
    if first_length > 0:
        sampled_seconds += read_window(0.0, first_length)
    still_missing = [
        index
        for index, (_kind, _duration) in wanted.items()
        if samples.get(index, _PacketSample()).packets == 0
    ]
    sampled_audio = any(kind == "audio" for kind, _duration in wanted.values())
    if (still_missing or sampled_audio) and movie_duration > 0:
        # windows spread over the film for packet-sampled audio (a quiet or
        # silent opening must not set the rate for the whole film) and for
        # streams that had no packet at the start, beginning after the first
        # read so no media second is sampled twice (a short film's first
        # fraction would overlap the 30 s window)
        window_length = min(15.0, 0.2 * movie_duration)
        cursor = first_length
        if window_length > 0:
            for fraction in (0.2, 0.4, 0.6, 0.8):
                start = max(fraction * movie_duration, cursor)
                length = min(window_length, movie_duration - start)
                if length <= 0:
                    continue
                sampled_seconds += read_window(start, length)
                cursor = start + length
    measured: dict[int, int] = {}
    for index, (kind, duration) in wanted.items():
        sample = samples.get(index, _PacketSample())
        value = _sampled_stream_bytes(sample, kind, duration, sampled_seconds)
        if value is not None:
            measured[index] = value
    return measured


def stream_size_breakdown(
    path: Path,
    *,
    total_size: int | None = None,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
    cancel: threading.Event | None = None,
) -> StreamSizeBreakdown | None:
    """Measures the source's video bytes and copied-stream bytes (issue #778).

    The CRF search's size factor is measured on video-only sample windows, so
    the prediction may apply it only to the video stream's bytes and add every
    copied audio and subtitle stream's bytes unchanged. Each kept stream's
    bytes come from a trusted stored per-stream size (``NUMBER_OF_BYTES`` or a
    stream ``size`` field), its bitrate x duration, or when neither is usable a
    bounded packet read's average bitrate times its duration (see
    `_measure_missing_streams`). A stored tag is trusted only when the
    stream's own positive `bit_rate`/`BPS` times its duration cross-checks it
    (except that on a subtitle stream a `BPS` tag never rejects the stored byte
    count beside it), when the stream's own bitrate estimate exceeds the file,
    or when the stream reports no duration and the container reports none so
    neither a cross-check nor a sample can run; a positive stored tag with no
    own bitrate or beside a zero estimate is ignored in favour of the bitrate
    estimate where there is one and otherwise the packet sample (issue #1033).
    The configured language filters decide which audio and subtitle streams the
    encode copies, mirroring HandBrake's selection. When the video stream
    carries no trusted size of its own, its bytes are the file's total size
    minus every measured audio and subtitle stream — the tracks the filters
    drop leave the output too and are not charged to the shrinking video
    (#778); a video stream has no packet sample path, so an untrusted stored
    video tag falls back to its bitrate x duration estimate where it has a
    usable one and leaves the video bytes as that remainder only without one. A
    kept audio stream that still has no measured bytes after the packet sample
    leaves the split unmeasured (None, `size unmeasured`):
    guessing a large audio track as zero would make the prediction optimistic.
    A kept subtitle stream with no packet in any sampled window uses its stored
    size tag when it has one not larger than the file, otherwise counts as 0
    bytes — an explicit optimistic bound (subtitles are a small share and the
    film is re-encoded only when the video-sized saving clears the threshold),
    so a sparse or empty subtitle track no longer blocks an eligible film. A
    file-level sum of video plus copied streams exceeding the total triggers
    one retry without stored tags (including stored zeros). A stored size tag
    of zero with no estimate to cross-check it is verified by the same packet
    sample: a kept audio stream with no packet in any sampled window counts as
    0 bytes (an empty track) rather than making the split unmeasured (issue
    #1033).

    A probe error (ffprobe missing, timing out, failing, exceeding the packet
    output ceiling or returning invalid json, or an unreadable file) raises
    rather than returning None, so a failed measurement is reported as a
    failure and retried, never stored as an unmeasured verdict.

    Args:
        path (Path): The source media file.
        total_size (int | None): The source file's total size in bytes, when
            the caller already captured it (the run identity); None stats the
            path once here.
        audio_languages (list[str] | None): The configured audio filter; None
            or empty keeps every audio stream.
        subtitle_languages (list[str] | None): Same, for subtitle streams.
        cancel (threading.Event | None): Cooperative cancellation; checked
            before the metadata probe, before the packet reads and inside them.

    Returns:
        StreamSizeBreakdown | None: The split, or None when it cannot be
            measured (no video stream, a kept audio stream with no duration,
            no packet size, no bitrate or no sampled packet, or streams
            exceeding the file).

    Raises:
        Cancelled: When the cancel event fires.
        RuntimeError: If an ffprobe read fails.
        OSError: If the file cannot be stat'ed.
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled by user")
    probe = run_ffprobe(path)
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled by user")
    if total_size is None:
        total_size = path.stat().st_size
    streams = [s for s in (probe.get("streams") or []) if isinstance(s, dict)]
    video = get_video_stream(streams)
    if video is None:
        return None
    fmt = probe.get("format")
    fmt = fmt if isinstance(fmt, dict) else {}
    start_time = _container_start_time(fmt)
    matroska = _is_matroska_format(fmt)
    format_duration = _playback_duration(fmt)
    kept_streams: list[tuple[dict, str]] = []
    dropped_streams: list[tuple[dict, str]] = []
    for stream in streams:
        if stream is video:
            continue
        kind = stream.get("codec_type")
        if kind not in ("audio", "subtitle"):
            continue
        kind_text = "audio" if kind == "audio" else "subtitle"
        kept = kept_by_language_filter(
            stream, audio_languages if kind_text == "audio" else subtitle_languages
        )
        (kept_streams if kept else dropped_streams).append((stream, kind_text))
    kept_ids = {id(stream) for stream, _kind in kept_streams}
    retryable = [False]

    def measure(use_stored: bool) -> tuple[int, int] | None:
        retryable[0] = False
        copied_bytes = 0
        missing: list[tuple[dict, str, float]] = []
        for stream, kind in kept_streams:
            measured = _stream_bytes(
                stream,
                format_duration,
                kind=kind,
                matroska=matroska,
                start_time=start_time,
                total_size=total_size,
                use_stored=use_stored,
            )
            if measured is not None:
                copied_bytes += measured
                continue
            duration = _stream_duration(
                stream, format_duration, matroska=matroska, start_time=start_time
            )
            if duration is None:
                if kind == "subtitle":
                    # a subtitle track is a small share of the film: count it
                    # as 0 (an optimistic bound) instead of blocking the split
                    log(
                        f"Stream sizes for '{path}': subtitle stream "
                        f"{stream.get('index', '?')} reports no size, bitrate or "
                        "duration; counted as 0 (optimistic bound)"
                    )
                    continue
                log(
                    f"Stream sizes unmeasured for '{path}': "
                    f"{kind} stream {stream.get('index', '?')} reports no size, "
                    "bitrate or duration"
                )
                return None
            missing.append((stream, kind, duration))
        video_bytes = _stream_bytes(
            video,
            format_duration,
            kind="video",
            matroska=matroska,
            start_time=start_time,
            total_size=total_size,
            use_stored=use_stored,
        )
        dropped_bytes = 0
        if video_bytes is None:
            for stream, kind in dropped_streams:
                measured = _stream_bytes(
                    stream,
                    format_duration,
                    kind=kind,
                    matroska=matroska,
                    start_time=start_time,
                    total_size=total_size,
                    use_stored=use_stored,
                )
                if measured is not None:
                    dropped_bytes += measured
                    continue
                duration = _stream_duration(
                    stream, format_duration, matroska=matroska, start_time=start_time
                )
                if duration is None:
                    # an unmeasurable dropped track stays in the fallback
                    continue
                missing.append((stream, kind, duration))
        sampled: dict[int, int] = {}
        if missing:
            sampled = _measure_missing_streams(
                path, missing, format_duration, start_time=start_time, cancel=cancel
            )
        for stream, kind, _duration in missing:
            index = _stream_index(stream)
            value = sampled.get(index) if index is not None else None
            if id(stream) in kept_ids:
                if value is None:
                    stored = _stored_size(stream) if use_stored else None
                    if kind == "subtitle":
                        if stored is not None and (total_size is None or stored <= total_size):
                            # a stored tag rejected only for lack of a
                            # cross-check is at least as good as the
                            # optimistic zero below (issue #1033 review)
                            copied_bytes += int(stored)
                            log(
                                f"Stream sizes for '{path}': subtitle stream "
                                f"{stream.get('index', '?')} carried no packet in the "
                                f"sampled windows; counted its stored {int(stored)} bytes"
                            )
                            continue
                        # an unsampled subtitle track is small: count it as 0
                        # (an explicit optimistic bound, documented in
                        # docs/encode-decision.md) instead of leaving the whole
                        # film alone (issue #778 review)
                        log(
                            f"Stream sizes for '{path}': subtitle stream "
                            f"{stream.get('index', '?')} carried no packet in the "
                            "sampled windows; counted as 0 (optimistic bound)"
                        )
                        continue
                    if stored == 0:
                        # an empty track's stored zero, rejected as an
                        # uncrosschecked tag, with no packet either: a
                        # measured zero, not an unmeasured split (issue #1033)
                        continue
                    log(
                        f"Stream sizes unmeasured for '{path}': "
                        f"{kind} stream {stream.get('index', '?')} carried no "
                        "packet in the sampled windows"
                    )
                    return None
                copied_bytes += value
            elif value is not None:
                dropped_bytes += value
        if copied_bytes > total_size:
            retryable[0] = True
            return None
        if video_bytes is None:
            all_copied = copied_bytes + dropped_bytes
            if all_copied > total_size:
                retryable[0] = True
                return None
            video_bytes = total_size - all_copied
        elif video_bytes + copied_bytes > total_size:
            retryable[0] = True
            return None
        if video_bytes <= 0 and copied_bytes <= 0:
            return None
        return video_bytes, copied_bytes

    result = measure(use_stored=True)
    if result is None and retryable[0]:
        # stale statistics tags can make the streams add up to more than the
        # file (individually or together): measure once more without trusting
        # the stored tags, from bitrate x duration or the packet sample
        result = measure(use_stored=False)
    if result is None:
        if retryable[0]:
            log(f"Stream sizes unmeasured for '{path}': copied streams exceed the file size")
        return None
    return StreamSizeBreakdown(video_bytes=result[0], copied_bytes=result[1])


def get_data(path: Path, config: Conf | None = None) -> dict:
    """Reads the metadata of a media file.

    Args:
        path (Path): Path to the media file.
        config (Conf | None): The config settings. Loaded if not given.

    Returns:
        dict: Dictionary with the metadata of the file.
    """
    if config is None:
        config = load_config()

    # read the audio/video file => uses ffprobe command to extract all possible metadata
    probe = run_ffprobe(path)

    bitrate = get_bitrate(probe)
    streams = probe.get("streams") or []
    video = get_video_stream(streams)
    if video is None:
        raise TypeError(f"No video stream found in '{path}'!")

    codec = video.get("codec_name", "unknown")

    # for other codecs => needs to be included in the output file!
    other_codecs = [get_codec_info(stream) for stream in streams if stream is not video]

    # FPS (rounded to 2 decimals), '25' instead of '25.0'
    fps = parse_frame_rate(video.get("avg_frame_rate"))
    if fps:
        fps = round(fps, 2)
        fps = int(fps) if fps.is_integer() else fps

    duration = get_duration(video, config.language)
    duration_raw = get_raw_duration(video)

    # fallback: no duration tag => calculate 'HH:MM:SS' from the raw duration
    if duration is None and duration_raw is not None:
        duration = seconds_to_timestr(duration_raw)

    height = try_get_height(video)
    width = try_get_width(video)

    # might look for a better option => 16:9 - excel will convert this to datetime
    aspect_ratio = "0x0"
    if width is not None and height is not None:
        aspect_ratio = get_aspect_ratio(width, height)

    audio_languages = get_audio_languages(streams)
    hdr = is_hdr(video)
    depth = bit_depth(video)

    return {
        "codec": codec,
        "other_codecs": other_codecs,
        "bitrate": bitrate,
        "duration": duration,
        "duration_raw": duration_raw,
        "fps": fps,
        "aspect_ratio": aspect_ratio,
        "dimensions": {"width": width, "height": height},
        "audio_languages": audio_languages,
        "hdr": hdr,
        "bit_depth": depth,
    }
