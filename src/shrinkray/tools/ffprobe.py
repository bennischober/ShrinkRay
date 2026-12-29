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
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from shrinkray.config import Conf, load_config
from shrinkray.logger import log

FFPROBE_TIMEOUT = 60  # seconds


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


def _run_ffprobe_json(arguments: list[str], path: Path) -> dict:
    """Runs one ffprobe command with the shared timeout and error shape.

    Args:
        arguments (list[str]): The full argument list, including 'ffprobe'.
        path (Path): The media file the command reads (for error messages).

    Returns:
        dict: The parsed json output.

    Raises:
        RuntimeError: If ffprobe is missing, fails, times out or returns
            invalid json.
    """
    try:
        proc = subprocess.run(
            arguments,
            capture_output=True,
            timeout=FFPROBE_TIMEOUT,
        )
    except FileNotFoundError:
        # the interpreter's error for an absent binary is errno-13 on WSL
        # (its /init interop turns the failed execve into EACCES) - naming
        # the raw OSError sent the operator to chmod a file that does not
        # exist (issue #195)
        raise RuntimeError(
            f"ffprobe not found! Install ffmpeg (https://ffmpeg.org/download.html) "
            f"so '{path}' can be probed."
        ) from None
    except PermissionError:
        raise RuntimeError(
            "ffprobe could not be executed: check that the binary is executable, or install ffmpeg"
        ) from None
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"ffprobe failed for '{path}': {e}") from e

    if proc.returncode != 0:
        stderr = proc.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"ffprobe error for '{path}': {stderr}")

    try:
        return cast("dict[str, Any]", json.loads(proc.stdout))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"ffprobe returned invalid json for '{path}'") from e


def run_ffprobe(path: Path) -> dict:
    """Runs ffprobe on a media file and returns the parsed json output.

    Args:
        path (Path): Path to the media file.

    Returns:
        dict: The parsed ffprobe output with 'streams' and 'format'.

    Raises:
        RuntimeError: If ffprobe fails or returns invalid json.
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
            str(path),
        ],
        path,
    )


def run_ffprobe_packets(path: Path, intervals: list[tuple[float, float]]) -> list[dict]:
    """Reads packet sizes for bounded media intervals (issue #778).

    The fallback measurement for containers whose streams carry neither a
    stored byte size nor a bitrate (ffmpeg- and HandBrake-muxed Matroska among
    them): ffprobe reports the encoded packet sizes of the requested intervals
    without decoding, so a copied stream's average bitrate can be measured
    from a bounded part of the file.

    Args:
        path (Path): The source media file.
        intervals (list[tuple[float, float]]): (start_seconds, length_seconds)
            pairs to read; each must be non-negative.

    Returns:
        list[dict]: The packet objects ffprobe reported (stream_index, size,
            duration_time, pts_time as strings).

    Raises:
        RuntimeError: If ffprobe fails, times out or returns invalid json.
    """
    spec = ",".join(f"{start:.3f}%+{length:.3f}" for start, length in intervals)
    data = _run_ffprobe_json(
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
        float | None: The duration in seconds when positive and readable.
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
    except ValueError:
        return None
    return seconds if seconds > 0 else None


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


def _stream_duration(stream: dict, format_duration: float | None) -> float | None:
    """Returns a stream's full duration in seconds from its own or container data.

    Args:
        stream (dict): The ffprobe stream object.
        format_duration (float | None): The container duration, the last
            duration fallback when the stream carries none of its own.

    Returns:
        float | None: The positive duration in seconds, or None when unknown.
    """
    duration = _positive_float(stream.get("duration"))
    if duration is None:
        duration = _parse_duration_tag(_tag_value(stream, "DURATION"))
    if duration is None:
        duration = format_duration
    return duration


def _stream_bytes(stream: dict, format_duration: float | None) -> int | None:
    """Returns one stream's byte size from stored size or bitrate x duration.

    A stored size of zero and a zero bitrate over a known duration are a
    measured zero, not an unknown (an empty track must not make the whole
    split unmeasured); missing, non-finite and negative values are unknown.

    Args:
        stream (dict): The ffprobe stream object.
        format_duration (float | None): The container duration, the last
            duration fallback when the stream carries none of its own.

    Returns:
        int | None: The stream's bytes, or None when neither a stored size nor
            a bitrate with a duration is reported.
    """
    # NUMBER_OF_BYTES is what mkvmerge writes (Matroska's stream statistics);
    # containers that write it need no bitrate estimate.
    stored = _non_negative_float(_tag_value(stream, "NUMBER_OF_BYTES"))
    if stored is not None:
        return int(stored)
    raw_size = _non_negative_float(stream.get("size"))
    if raw_size is not None:
        return int(raw_size)
    bit_rate = _non_negative_float(stream.get("bit_rate"))
    if bit_rate is None:
        bit_rate = _non_negative_float(_tag_value(stream, "BPS"))
    if bit_rate is None:
        return None
    duration = _stream_duration(stream, format_duration)
    if duration is None:
        return None
    return int(bit_rate * duration / 8)


@dataclass
class _PacketSample:
    """Accumulated packet sizes and timing of one stream in a sampled read."""

    size_bytes: int = 0
    duration_seconds: float = 0.0
    first_pts: float | None = None
    last_pts: float | None = None
    packets: int = 0


def _accumulate_packets(
    packets: list[dict],
    wanted: dict[int, tuple[str, float]],
    samples: dict[int, _PacketSample],
) -> None:
    """Adds ffprobe's packet objects to the samples of the wanted streams.

    Args:
        packets (list[dict]): Packet objects from `run_ffprobe_packets`.
        wanted (dict[int, tuple[str, float]]): Stream index -> (kind, duration).
        samples (dict[int, _PacketSample]): Accumulator, updated in place.
    """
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
        sample = samples.setdefault(index, _PacketSample())
        size = _non_negative_float(packet.get("size"))
        if size is not None:
            sample.size_bytes += int(size)
        duration = _positive_float(packet.get("duration_time"))
        if duration is not None:
            sample.duration_seconds += duration
        pts = _non_negative_float(packet.get("pts_time"))
        if pts is not None:
            sample.first_pts = pts if sample.first_pts is None else min(sample.first_pts, pts)
            sample.last_pts = pts if sample.last_pts is None else max(sample.last_pts, pts)
        sample.packets += 1


def _sampled_stream_bytes(
    sample: _PacketSample,
    kind: str,
    stream_duration: float,
    sampled_seconds: float,
) -> int | None:
    """Extrapolates one stream's bytes from its bounded packet sample.

    Audio is practically constant bitrate, so its measured bitrate (packet
    bytes over the packet durations, or the observed pts span when packet
    durations are absent) times its full duration is an estimate of the same
    kind as the container's bit_rate x duration. A subtitle stream is bursty
    and its packet durations are display times, not bandwidth, so its bytes
    per sampled media second times the duration are used instead; a subtitle
    stream with no packet in any sampled window contributes zero bytes.

    Args:
        sample (_PacketSample): The accumulated sample of the stream.
        kind (str): The stream's codec_type ('audio' or 'subtitle').
        stream_duration (float): The stream's full duration in seconds.
        sampled_seconds (float): Total media seconds read by the packet probes.

    Returns:
        int | None: The estimated bytes, or None when an audio stream carried
            no packet in the sampled windows or its bitrate could not be
            measured.
    """
    if sample.packets == 0:
        return 0 if kind == "subtitle" else None
    if kind == "audio":
        observed = sample.duration_seconds
        if (
            observed <= 0
            and sample.first_pts is not None
            and sample.last_pts is not None
            and sample.last_pts > sample.first_pts
        ):
            observed = sample.last_pts - sample.first_pts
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
) -> dict[int, int] | None:
    """Measures copied streams whose metadata reported no size (issue #778).

    One bounded packet read starts at the beginning of the file (30 s, or the
    film when shorter). A copied stream with no packet there (for example a
    subtitle track that starts later) gets up to four further bounded windows
    spread across the film. An audio stream still without a packet remains
    unmeasured; a subtitle stream still without one counts as zero bytes, so
    one sparse or empty subtitle track does not block a film whose audio is
    measurable. A failed ffprobe read raises, never reads as unmeasured.

    Args:
        path (Path): The source media file.
        missing (list[tuple[dict, str, float]]): (stream, kind, duration) for
            each copied stream lacking stored bytes or bitrate.
        format_duration (float | None): The container's duration when reported.

    Returns:
        dict[int, int] | None: Stream index -> measured bytes, or None when a
            copied stream still cannot be measured.

    Raises:
        RuntimeError: If an ffprobe packet read fails.
    """
    wanted: dict[int, tuple[str, float]] = {}
    for stream, kind, duration in missing:
        raw_index = stream.get("index")
        try:
            index = int(raw_index) if raw_index is not None else None
        except (TypeError, ValueError):
            index = None
        if index is None:
            log(
                f"Stream sizes unmeasured for '{path}': "
                f"{kind} stream {stream.get('index', '?')} has no stream index"
            )
            return None
        wanted[index] = (kind, duration)
    movie_duration = format_duration
    if movie_duration is None:
        movie_duration = max(duration for _kind, duration in wanted.values())
    first_length = min(30.0, movie_duration)
    samples: dict[int, _PacketSample] = {}
    sampled_seconds = 0.0
    if first_length > 0:
        packets = run_ffprobe_packets(path, [(0.0, first_length)])
        _accumulate_packets(packets, wanted, samples)
        sampled_seconds += first_length
    still_missing = [
        index
        for index, (kind, _duration) in wanted.items()
        if samples.get(index, _PacketSample()).packets == 0
    ]
    if still_missing and movie_duration > 0:
        # windows spread over the film for streams that had no packet at the
        # start; their length keeps them from overlapping on short files
        window_length = min(15.0, 0.2 * movie_duration)
        later: list[tuple[float, float]] = []
        if window_length > 0:
            for fraction in (0.2, 0.4, 0.6, 0.8):
                start = fraction * movie_duration
                length = min(window_length, movie_duration - start)
                if start >= 0 and length > 0:
                    later.append((start, length))
        if later:
            packets = run_ffprobe_packets(path, later)
            _accumulate_packets(packets, wanted, samples)
            sampled_seconds += sum(length for _start, length in later)
    measured: dict[int, int] = {}
    for index, (kind, duration) in wanted.items():
        sample = samples.get(index, _PacketSample())
        value = _sampled_stream_bytes(sample, kind, duration, sampled_seconds)
        if value is None:
            log(
                f"Stream sizes unmeasured for '{path}': "
                f"{kind} stream {index} carried no packet in the sampled windows"
            )
            return None
        if kind == "subtitle" and sample.packets == 0:
            log(
                f"Subtitle stream {index} of '{path}' carried no packet in the "
                "sampled windows; counted as 0 bytes"
            )
        measured[index] = value
    return measured


def stream_size_breakdown(
    path: Path,
    *,
    total_size: int | None = None,
    audio_languages: list[str] | None = None,
    subtitle_languages: list[str] | None = None,
) -> StreamSizeBreakdown | None:
    """Measures the source's video bytes and copied-stream bytes (issue #778).

    The CRF search's size factor is measured on video-only sample windows, so
    the prediction may apply it only to the video stream's bytes and add every
    copied audio and subtitle stream's bytes unchanged. Each kept stream's
    bytes come from the probe's per-stream size (``NUMBER_OF_BYTES`` or a
    stream ``size`` field), or bitrate x duration when the container reports
    no size; a stream with neither is measured from a bounded packet read's
    average bitrate times its duration (see `_measure_missing_streams`). The
    configured language filters decide which audio and subtitle streams the
    encode copies, mirroring HandBrake's selection. When the video stream
    carries no size of its own, its bytes are the file's total size minus the
    measured copied bytes.

    A probe error (ffprobe missing, timing out, failing or returning invalid
    json, or an unreadable file) raises rather than returning None, so a
    failed measurement is reported as a failure and retried, never stored as
    an unmeasured verdict.

    Args:
        path (Path): The source media file.
        total_size (int | None): The source file's total size in bytes, when
            the caller already captured it (the run identity); None stats the
            path once here.
        audio_languages (list[str] | None): The configured audio filter; None
            or empty keeps every audio stream.
        subtitle_languages (list[str] | None): Same, for subtitle streams.

    Returns:
        StreamSizeBreakdown | None: The split, or None when it cannot be
            measured (no video stream, a copied stream with no duration, no
            packet size and no bitrate, or copied streams exceeding the file).

    Raises:
        RuntimeError: If an ffprobe read fails.
        OSError: If the file cannot be stat'ed.
    """
    probe = run_ffprobe(path)
    if total_size is None:
        total_size = path.stat().st_size
    streams = [s for s in (probe.get("streams") or []) if isinstance(s, dict)]
    video = get_video_stream(streams)
    if video is None:
        return None
    fmt = probe.get("format")
    format_duration = _positive_float(fmt.get("duration")) if isinstance(fmt, dict) else None
    copied_bytes = 0
    missing: list[tuple[dict, str, float]] = []
    for stream in streams:
        if stream is video:
            continue
        kind = stream.get("codec_type")
        if kind not in ("audio", "subtitle"):
            continue
        if kind == "audio":
            kept = kept_by_language_filter(stream, audio_languages)
        else:
            kept = kept_by_language_filter(stream, subtitle_languages)
        if not kept:
            continue
        measured = _stream_bytes(stream, format_duration)
        if measured is not None:
            copied_bytes += measured
            continue
        duration = _stream_duration(stream, format_duration)
        if duration is None:
            log(
                f"Stream sizes unmeasured for '{path}': "
                f"{kind} stream {stream.get('index', '?')} reports no size, "
                "bitrate or duration"
            )
            return None
        missing.append((stream, kind, duration))
    if missing:
        sampled = _measure_missing_streams(path, missing, format_duration)
        if sampled is None:
            return None
        for stream, _kind, _duration in missing:
            value = sampled.get(int(stream["index"]))
            if value is None:
                return None
            copied_bytes += value
    if copied_bytes > total_size:
        log(f"Stream sizes unmeasured for '{path}': copied streams exceed the file size")
        return None
    video_bytes = _stream_bytes(video, format_duration)
    if video_bytes is None:
        video_bytes = total_size - copied_bytes
    if video_bytes <= 0 and copied_bytes <= 0:
        return None
    return StreamSizeBreakdown(video_bytes=video_bytes, copied_bytes=copied_bytes)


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
