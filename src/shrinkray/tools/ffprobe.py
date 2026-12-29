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


def run_ffprobe(path: Path) -> dict:
    """Runs ffprobe on a media file and returns the parsed json output.

    Args:
        path (Path): Path to the media file.

    Returns:
        dict: The parsed ffprobe output with 'streams' and 'format'.

    Raises:
        RuntimeError: If ffprobe fails or returns invalid json.
    """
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
                str(path),
            ],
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
        copied_bytes (int): Bytes of every copied audio and subtitle stream.
    """

    video_bytes: int
    copied_bytes: int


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


def _stream_bytes(stream: dict, format_duration: float | None) -> int | None:
    """Returns one stream's byte size from stored size or bitrate x duration.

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
    stored = _positive_float(_tag_value(stream, "NUMBER_OF_BYTES"))
    if stored is not None:
        return int(stored)
    raw_size = _positive_float(stream.get("size"))
    if raw_size is not None:
        return int(raw_size)
    bit_rate = _positive_float(stream.get("bit_rate"))
    if bit_rate is None:
        bit_rate = _positive_float(_tag_value(stream, "BPS"))
    if bit_rate is None:
        return None
    duration = _positive_float(stream.get("duration"))
    if duration is None:
        duration = _parse_duration_tag(_tag_value(stream, "DURATION"))
    if duration is None:
        duration = format_duration
    if duration is None:
        return None
    return int(bit_rate * duration / 8)


def stream_size_breakdown(path: Path) -> StreamSizeBreakdown | None:
    """Measures the source's video bytes and copied-stream bytes (issue #778).

    The CRF search's size factor is measured on video-only sample windows, so
    the prediction may apply it only to the video stream's bytes and add every
    copied audio and subtitle stream's bytes unchanged. Each stream's bytes
    come from the probe's per-stream size (``NUMBER_OF_BYTES`` or a stream
    ``size`` field), or bitrate x duration when the container reports no size.
    A copied stream whose bytes cannot be measured makes the split unmeasured
    (None) - never a guessed share. When the video stream carries no size of
    its own, its bytes are the file's total size minus the measured copied
    bytes.

    Args:
        path (Path): The source media file.

    Returns:
        StreamSizeBreakdown | None: The split, or None when it cannot be
            measured (unreadable probe, no video stream, or a copied stream
            with no size and no bitrate/duration).
    """
    try:
        probe = run_ffprobe(path)
        total_size = path.stat().st_size
    except (RuntimeError, OSError) as e:
        log(f"Stream sizes unmeasured for '{path}': {e}")
        return None
    streams = [s for s in (probe.get("streams") or []) if isinstance(s, dict)]
    video = get_video_stream(streams)
    if video is None:
        return None
    fmt = probe.get("format")
    format_duration = _positive_float(fmt.get("duration")) if isinstance(fmt, dict) else None
    copied_bytes = 0
    for stream in streams:
        if stream is video:
            continue
        if stream.get("codec_type") not in ("audio", "subtitle"):
            continue
        measured = _stream_bytes(stream, format_duration)
        if measured is None:
            log(
                f"Stream sizes unmeasured for '{path}': "
                f"{stream.get('codec_type')} stream {stream.get('index', '?')} "
                "reports no size or bitrate"
            )
            return None
        copied_bytes += measured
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
