"""AV1 encoder rate-quality sweep: HandBrake's SVT-AV1 against ffmpeg's (issue #821).

A development measurement, not a decision path: #820's skip verdicts come from
the product's own ``plan``, never from this sweep. One 8-second window of one film
measured HandBrake's SVT-AV1 (4.1.0, tune VQ) about 2 VMAF below ffmpeg's
libsvtav1 (4.2.0-dev, tune PSNR) at a comparable size, with the SVT-AV1 version
and HandBrake's own settings moving at once. This script measures rate-quality
curves on real films for three configurations, scored with the product's VMAF
recipe over the sweep's own windows (not the product's per-film window count):

- ``hb-vq``: ``build_encode_command`` exactly as the product's probe runs it
  (SVT-AV1 preset 5, HandBrake's default tune).
- ``hb-psnr``: the same command with ONE combined ``--encopts`` value - ``tune=1``
  merged with the ``pin=N`` thread cap the builder may already emit (never a
  second ``--encopts`` flag).
- ``ffmpeg``: ffmpeg's own ``libsvtav1``, ``-preset 5 -crf <crf>``, the same
  detected crop as the HandBrake arms and the source's own pixel depth.

The method mirrors the product, not a second scoring path:

- The sample windows are extracted ONCE with ``engine.samples.extract_samples``
  (4 s windows spread 10-90% of the runtime) and reused as BOTH encoders' input
  AND the VMAF reference, so the frames line up by construction.
- The crop is the product's own detector: ``crop_bars_or_fallback`` over
  ``detect_crop_summary_cached`` (the timeline pass) with ``detect_crop_rect`` as
  the sampled fallback, at the source's bit depth. ``--crop`` overrides it.
- Each encoded window is measured with ``measure_vmaf(..., vmaf_recipe(...))``: the
  pooled mean, the model and analysis scale ``vmaf_recipe`` picks from the
  post-crop size and the source's bit depth. A row's VMAF is the mean of the
  windows' pooled means (the product's mean-of-means statistic).
- Video bytes are the sum of the video stream's packet sizes (ffprobe
  ``packet=size``) for the encoded output and for the source windows; the source
  sum is the same quantity the gate's ratio is built from, measured over the
  sweep's own windows.
- A frame-count mismatch between an encoded window and its reference is refused
  before scoring (the ``scripts/vmaf_parity.py`` gate): a misaligned pair's score
  is meaningless however closely the tools agree. The two short ffprobe reads (a
  window's frame count and its video bytes) carry no cancel event: each finishes
  in one probe rather than a pass.
- SVT-AV1's own startup banner (``SVT [version]`` / ``SVT [config]`` lines) is
  captured per configuration from the encoder's stderr, so the run's version and
  tune are pinned from what actually ran, never from memory. When both HandBrake
  configurations report the same tune, the run stops: the tune comparison would
  say nothing.
- BD-rate between each configuration pair is a piecewise variant of the
  Bjontegaard metric: a natural cubic spline of log10(video bytes) against VMAF
  per configuration, the difference integrated over the overlapping VMAF range
  (Bjontegaard's original fits one cubic polynomial per curve, so the two can
  give different magnitudes). It prints "not computable" for tied points,
  non-monotone curves, fewer than four points, or non-overlapping quality ranges.

Results append to ``test_media/scratch/av1_rate_quality.md``: a row per
(source, configuration, CRF) as soon as it is measured, then the configuration
banners and BD-rate pairs for the source. A source that fails (a broken window, a
failed encode, a failed measurement, a frame-count mismatch) is reported and
skipped; the run exits non-zero, and the results file records the skip.

Usage (from the repository root; ffmpeg/ffprobe on PATH, HandBrakeCLI too when a
HandBrake configuration is selected)::

    uv run python scripts/av1_rate_quality.py --source film.mkv
    uv run python scripts/av1_rate_quality.py --source film.mkv --windows 8
    uv run python scripts/av1_rate_quality.py --source film.mkv --crf 10,14,18,22,26,30,34,40
    uv run python scripts/av1_rate_quality.py --source film.mkv --config hb-vq,hb-psnr,ffmpeg
    uv run python scripts/av1_rate_quality.py --source library/ --label "the grainy 2015 film"
    uv run python scripts/av1_rate_quality.py --source film.mkv --crop 140,140,0,0

The inline ``dependencies = []`` does NOT suffice for ``uv run scripts/...``:
uv then builds an isolated script environment without the package's runtime
dependencies (verified 2026-12-11: ``uv run scripts/vmaf_parity.py --help`` died
with ``ModuleNotFoundError: No module named 'loguru'``). The verified command is
``uv run python scripts/av1_rate_quality.py ...``, which uses the project's
environment; in the runtime container it is
``/app/.venv/bin/python /app/scripts/av1_rate_quality.py ...``. The
convention gap this deviates from is tracked in #833.
"""

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

from __future__ import annotations

import argparse
import bisect
import itertools
import math
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from shrinkray.engine.crop import (
    crop_bars_or_fallback,
    detect_crop_rect,
    detect_crop_summary_cached,
)
from shrinkray.engine.encoders import encoder_for
from shrinkray.engine.samples import extract_samples
from shrinkray.tools.ffprobe import (
    bit_depth,
    get_video_stream,
    is_hdr,
    run_ffprobe,
    try_get_height,
    try_get_width,
)
from shrinkray.tools.handbrake import build_encode_command, find_handbrake
from shrinkray.tools.process import Cancelled, _run
from shrinkray.tools.vmaf import VmafRecipe, measure_vmaf, vmaf_recipe

REPO = Path(__file__).resolve().parent.parent
RESULT_FILE = REPO / "test_media" / "scratch" / "av1_rate_quality.md"

# the product's probe window: 4 s, spread 10-90% of the runtime (engine/samples.py)
WINDOW_SECONDS = 4.0
# the SVT-AV1 speed preset the product probes and encodes at (config.py)
PRESET = "5"
FFMPEG_AV1 = "libsvtav1"
# a 4 s window at preset 5 encodes in seconds; 30 min is the generous ceiling
# so an unattended sweep fails the source instead of hanging forever (#821)
ENCODE_TIMEOUT_SECONDS = 1800

DEFAULT_CRF_LADDER = (10, 14, 18, 22, 26, 30, 34, 40)
DEFAULT_WINDOWS = 8
CONFIG_NAMES = ("hb-vq", "hb-psnr", "ffmpeg")
DEFAULT_CONFIGS = CONFIG_NAMES

# a folder --source expands to these extensions; explicit files are taken as-is
VIDEO_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".m4v",
    ".mov",
    ".avi",
    ".webm",
    ".ts",
    ".m2ts",
    ".mpg",
    ".mpeg",
    ".wmv",
}


class SweepError(Exception):
    """A measurement failed for one source; the source is skipped and reported."""


class TuneCheckError(SweepError):
    """The two HandBrake configurations cannot be distinguished; stop the run."""


@dataclass(frozen=True)
class SweepOptions:
    """The CLI choices one sweep run applies to every source."""

    crop: tuple[int, int, int, int] | None
    crfs: tuple[int, ...]
    windows: int
    configs: tuple[str, ...]


@dataclass(frozen=True)
class VideoInfo:
    """The source facts the recipe and the encoders need."""

    width: int
    height: int
    depth: int | None


@dataclass(frozen=True)
class SvtBanner:
    """SVT-AV1's own startup banner, captured from one encode's stderr."""

    version: str | None
    tune: str | None
    lines: tuple[str, ...]


@dataclass(frozen=True)
class ResultRow:
    """One measured (source, configuration, CRF) point."""

    source: str
    config: str
    crf: int
    vmaf: float
    encoded_bytes: int
    source_bytes: int
    model: str

    @property
    def saving_pct(self) -> float:
        """The encoded size's saving against the source windows, in percent."""
        if self.source_bytes <= 0:
            return 0.0
        return 100.0 * (1.0 - self.encoded_bytes / self.source_bytes)


@dataclass(frozen=True)
class BdRate:
    """One BD-rate result: a percent, or the reason it is not computable."""

    value: float | None
    note: str
    overlap: tuple[float, float] | None = None

    def render(self) -> str:
        """Formats the value for the results table."""
        if self.value is None:
            return "not computable"
        return f"{self.value:+.2f}%"


def parse_crf_ladder(value: str) -> tuple[int, ...]:
    """Parses a comma-separated CRF ladder.

    Args:
        value (str): e.g. ``"10,14,18"``.

    Returns:
        tuple[int, ...]: The CRFs in strictly increasing order.

    Raises:
        argparse.ArgumentTypeError: When a value is not an integer in SVT-AV1's
            0-70 range, or the ladder is empty, duplicated or unordered.
    """
    try:
        ladder = tuple(int(part) for part in value.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("--crf takes comma-separated integers") from None
    for crf in ladder:
        if not 0 <= crf <= 70:
            raise argparse.ArgumentTypeError("--crf values must be in SVT-AV1's 0-70 range")
    if len(set(ladder)) != len(ladder):
        raise argparse.ArgumentTypeError("--crf values must be unique")
    if any(later <= earlier for earlier, later in itertools.pairwise(ladder)):
        raise argparse.ArgumentTypeError("--crf values must be in increasing order")
    return ladder


def parse_configs(value: str) -> tuple[str, ...]:
    """Parses a comma-separated configuration list.

    Args:
        value (str): e.g. ``"hb-vq,ffmpeg"``.

    Returns:
        tuple[str, ...]: The configurations in the order given.

    Raises:
        argparse.ArgumentTypeError: When a name is unknown, repeated or absent.
    """
    configs = tuple(part.strip() for part in value.split(",") if part.strip())
    if not configs:
        raise argparse.ArgumentTypeError("--config takes at least one configuration")
    for config in configs:
        if config not in CONFIG_NAMES:
            raise argparse.ArgumentTypeError(
                f"unknown configuration '{config}' (choose from {', '.join(CONFIG_NAMES)})"
            )
    if len(set(configs)) != len(configs):
        raise argparse.ArgumentTypeError("--config values must be unique")
    return configs


def parse_crop(value: str | None) -> tuple[int, int, int, int] | None:
    """Parses a ``top,bottom,left,right`` crop tuple.

    Args:
        value (str | None): The raw argument, or None.

    Returns:
        tuple[int, int, int, int] | None: The crop, or None when absent.

    Raises:
        argparse.ArgumentTypeError: If the value is not four non-negative integers.
    """
    if not value:
        return None
    try:
        parts = [int(part) for part in value.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("--crop takes top,bottom,left,right as integers") from None
    if len(parts) != 4 or any(part < 0 for part in parts):
        raise argparse.ArgumentTypeError("--crop takes four non-negative integers")
    return parts[0], parts[1], parts[2], parts[3]


def expand_sources(paths: list[Path]) -> list[Path]:
    """Resolves ``--source`` values to media files, expanding folders.

    Args:
        paths (list[Path]): The ``--source`` values in the order given.

    Returns:
        list[Path]: The files to measure, in a stable order.

    Raises:
        SweepError: When a path is missing or a folder holds no video file.
    """
    sources: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = sorted(
                candidate
                for candidate in path.rglob("*")
                if candidate.is_file() and candidate.suffix.lower() in VIDEO_EXTENSIONS
            )
            if not found:
                raise SweepError(f"no video files under '{path}'")
            sources.extend(found)
        elif path.is_file():
            sources.append(path)
        else:
            raise SweepError(f"source not found: '{path}'")
    return sources


def probe_video(path: Path) -> VideoInfo:
    """Reads the geometry and bit depth the recipe and the encoders need.

    Args:
        path (Path): The source movie.

    Returns:
        VideoInfo: Its first video stream's width, height and bit depth.

    Raises:
        SweepError: When the file has no readable video stream, or its video
            stream is HDR (the product skips HDR sources before any
            measurement; issue #518).
    """
    probe = run_ffprobe(path)
    video = get_video_stream(probe.get("streams") or [])
    if video is None:
        raise SweepError("no video stream")
    width = try_get_width(video)
    height = try_get_height(video)
    if width is None or height is None:
        raise SweepError("video dimensions unreadable")
    if is_hdr(video):
        raise SweepError("hdr not supported")
    return VideoInfo(width=width, height=height, depth=bit_depth(video))


def video_frame_count(path: Path) -> int | None:
    """Counts a file's video frames (the ``vmaf_parity.py`` alignment gate).

    Args:
        path (Path): The media file.

    Returns:
        int | None: The video frame count, or None when ffprobe could not
            report one (missing binary, unreadable file, no video stream).
    """
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-count_frames",
        "-show_entries",
        "stream=nb_read_frames",
        "-of",
        "default=nw=1:nk=1",
        str(path),
    ]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=7200)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def video_bytes(path: Path) -> int:
    """Sums a file's video stream bytes from its packet sizes.

    Args:
        path (Path): The media file.

    Returns:
        int: The summed video packet bytes.

    Raises:
        SweepError: When ffprobe fails or reports no video packet.
    """
    command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "packet=size",
        "-of",
        "default=nw=1:nk=1",
        str(path),
    ]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=7200)
    except (OSError, subprocess.SubprocessError) as error:
        raise SweepError(f"ffprobe could not sum video bytes for '{path.name}': {error}") from error
    if proc.returncode != 0:
        raise SweepError(
            f"ffprobe could not sum video bytes for '{path.name}': {proc.stderr.strip()[-200:]}"
        )
    try:
        sizes = [int(line) for line in proc.stdout.splitlines() if line.strip()]
    except ValueError:
        raise SweepError(f"ffprobe reported a non-integer packet size for '{path.name}'") from None
    if not sizes:
        raise SweepError(f"ffprobe reported no video packet for '{path.name}'")
    return sum(sizes)


def parse_svt_banner(stderr: str) -> SvtBanner:
    """Extracts SVT-AV1's version and tune from one encode's stderr.

    SVT-AV1 prints its banner straight to stderr, so it survives even
    ffmpeg's ``-v error`` (verified in the runtime image 2026-12-11). The tune
    is the middle field of the ``preset / tune / pred struct`` config line.

    Args:
        stderr (str): One encode's captured stderr.

    Returns:
        SvtBanner: The version, the tune (None when unreadable) and the
            banner lines as printed.
    """
    lines = tuple(
        line.strip()
        for line in stderr.splitlines()
        if "SVT [version]" in line or "SVT [config]" in line
    )
    version: str | None = None
    tune: str | None = None
    for line in lines:
        if "SVT [version]:" in line:
            version = line.split("SVT [version]:", 1)[1].strip()
        if "preset / tune / pred struct" in line and ":" in line:
            fields = [field.strip() for field in line.rsplit(":", 1)[1].split("/")]
            if len(fields) >= 2:
                tune = fields[1]
    return SvtBanner(version=version, tune=tune, lines=lines)


def ensure_distinct_tunes(vq: SvtBanner, psnr: SvtBanner) -> None:
    """Stops the run when the two HandBrake configurations report one tune.

    Args:
        vq (SvtBanner): The ``hb-vq`` configuration's banner.
        psnr (SvtBanner): The ``hb-psnr`` configuration's banner.

    Raises:
        TuneCheckError: When either tune is unreadable (the difference cannot
            be established) or both report the same tune (the comparison would
            say nothing).
    """
    if vq.tune is None or psnr.tune is None:
        raise TuneCheckError(
            "could not read the SVT-AV1 tune from both HandBrake banners "
            f"(hb-vq={vq.tune!r}, hb-psnr={psnr.tune!r}); "
            "the configuration comparison cannot be trusted"
        )
    if vq.tune == psnr.tune:
        raise TuneCheckError(
            f"both HandBrake configurations report the same SVT-AV1 tune ({vq.tune!r}); "
            "the tune comparison would say nothing"
        )


def build_hb_encode_command(
    handbrake: str,
    window: Path,
    output: Path,
    crf: int,
    encoder: str,
    crop: tuple[int, int, int, int] | None,
    tune: str | None = None,
    threads: int | None = None,
) -> list[str]:
    """Builds one HandBrake encode, exactly the product's command plus a tune.

    Args:
        handbrake (str): The HandBrakeCLI binary.
        window (Path): The sample window to encode.
        output (Path): The encoded file.
        crf (int): The CRF to encode at.
        encoder (str): The product's encoder for the source's bit depth.
        crop (tuple | None): The product's detected crop.
        tune (str | None): ``"1"`` for HandBrake's PSNR tune; None keeps the
            product's command untouched.
        threads (int | None): The thread cap the product builder may emit as
            ``pin=N``.

    Returns:
        list[str]: The command as argument list.
    """
    command = build_encode_command(
        handbrake,
        window,
        output,
        crf,
        encoder,
        PRESET,
        crop=crop,
        encoder_threads=threads,
    )
    if tune is None:
        return command
    if "--encopts" in command:
        index = command.index("--encopts")
        merged = f"{command[index + 1]}:tune={tune}"
        return [*command[: index + 1], merged, *command[index + 2 :]]
    quality = command.index("--quality")
    return [*command[: quality + 2], "--encopts", f"tune={tune}", *command[quality + 2 :]]


def build_ffmpeg_encode_command(
    window: Path,
    output: Path,
    crf: int,
    crop: tuple[int, int, int, int] | None,
    pix_fmt: str,
    width: int,
    height: int,
) -> list[str]:
    """Builds ffmpeg's own SVT-AV1 encode of one window.

    Args:
        window (Path): The sample window to encode.
        output (Path): The encoded file.
        crf (int): The CRF to encode at.
        crop (tuple | None): The product's detected crop, the same bars the
            HandBrake arms remove.
        pix_fmt (str): The source depth's pixel format.
        width (int): The source width (the crop is relative to it).
        height (int): The source height.

    Returns:
        list[str]: The command as argument list.
    """
    command = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(window),
        "-c:v",
        FFMPEG_AV1,
        "-preset",
        PRESET,
        "-crf",
        str(crf),
        "-pix_fmt",
        pix_fmt,
    ]
    if crop is not None:
        top, bottom, left, right = crop
        command += [
            "-vf",
            f"crop={width - left - right}:{height - top - bottom}:{left}:{top}",
        ]
    command.append(str(output))
    return command


def run_encode(command: list[str], output: Path, cancel: threading.Event) -> str:
    """Runs one encode, verifies the artifact and returns its stderr.

    One uniform wall-clock bound applies to all three arms: an encode that
    exceeds ``ENCODE_TIMEOUT_SECONDS`` is killed and the source skipped. The
    stall watchdog is off for this bounded run; the cancel event remains the
    kill path.

    Args:
        command (list[str]): The encode command.
        output (Path): The artifact the command must produce.
        cancel (threading.Event): Cooperative cancellation.

    Returns:
        str: The encode's stderr (the SVT-AV1 banner lives there).

    Raises:
        SweepError: When the binary cannot start, the artifact is missing,
            empty or the child failed, or the encode exceeds
            ``ENCODE_TIMEOUT_SECONDS``.
        Cancelled: When the cancel event fires.
    """
    try:
        code, err = _run(
            command,
            cancel=cancel,
            timeout=ENCODE_TIMEOUT_SECONDS,
            watchdog=False,
        )
    except OSError as error:
        raise SweepError(f"encode cannot run '{command[0]}': {error}") from error
    if code == -1:
        raise Cancelled("cancelled during encode")
    if code == -2:
        raise SweepError(f"encode timed out after {ENCODE_TIMEOUT_SECONDS}s")
    if code != 0 or not output.is_file() or output.stat().st_size == 0:
        raise SweepError(f"encode failed (exit {code}): {err[-400:]}")
    return err


def score_pair(
    encoded: Path,
    reference: Path,
    workdir: Path,
    crop: tuple[int, int, int, int] | None,
    recipe: VmafRecipe,
    cancel: threading.Event,
) -> float:
    """Scores one encoded window against its reference, after alignment.

    Args:
        encoded (Path): The encoded window.
        reference (Path): The source window (the same frames, by construction).
        workdir (Path): The measurement's working directory.
        crop (tuple | None): The product's detected crop.
        recipe (VmafRecipe): The ``vmaf_recipe`` result.
        cancel (threading.Event): Cooperative cancellation.

    Returns:
        float: The window's pooled-mean VMAF.

    Raises:
        SweepError: When either frame count is unreadable or the two differ.
    """
    reference_frames = video_frame_count(reference)
    encoded_frames = video_frame_count(encoded)
    if reference_frames is None or encoded_frames is None:
        raise SweepError(
            "frame counts unreadable "
            f"(reference {reference_frames}, encoded {encoded_frames}); "
            "frame alignment cannot be established"
        )
    if reference_frames != encoded_frames:
        raise SweepError(
            f"frame counts differ: reference {reference_frames} vs encoded {encoded_frames}; "
            "not scoring a misaligned pair"
        )
    return measure_vmaf(encoded, reference, workdir, crop=crop, cancel=cancel, recipe=recipe)


def _natural_cubic_spline(
    points: list[tuple[float, float]],
) -> tuple[list[float], list[float], list[float]]:
    """Fits a natural cubic spline through (VMAF, log10(bytes)) points.

    Args:
        points (list[tuple[float, float]]): (quality, bytes) points, at least
            four, with strictly increasing quality (VMAF) and strictly increasing
            bytes: a rate-quality curve trades size for quality, so bytes that
            fall or tie as quality rises are degenerate.

    Returns:
        tuple: (xs, ys, second_derivatives) with the boundary second
            derivatives pinned to zero.
    """
    ordered = sorted(points)
    xs = [quality for quality, _ in ordered]
    ys = [math.log10(rate) for _, rate in ordered]
    count = len(xs)
    second = [0.0] * count
    if count <= 2:
        return xs, ys, second
    spans = [xs[index + 1] - xs[index] for index in range(count - 1)]
    unknowns = count - 2
    lower = [0.0] * unknowns
    diagonal = [0.0] * unknowns
    upper = [0.0] * unknowns
    rhs = [0.0] * unknowns
    for index in range(1, count - 1):
        row = index - 1
        lower[row] = spans[index - 1] if row > 0 else 0.0
        diagonal[row] = 2.0 * (spans[index - 1] + spans[index])
        upper[row] = spans[index] if row < unknowns - 1 else 0.0
        rhs[row] = 6.0 * (
            (ys[index + 1] - ys[index]) / spans[index]
            - (ys[index] - ys[index - 1]) / spans[index - 1]
        )
    for row in range(1, unknowns):
        factor = lower[row] / diagonal[row - 1]
        diagonal[row] -= factor * upper[row - 1]
        rhs[row] -= factor * rhs[row - 1]
    solution = [0.0] * unknowns
    solution[-1] = rhs[-1] / diagonal[-1]
    for row in range(unknowns - 2, -1, -1):
        solution[row] = (rhs[row] - upper[row] * solution[row + 1]) / diagonal[row]
    for index, value in enumerate(solution, start=1):
        second[index] = value
    return xs, ys, second


def _spline_integral(
    spline: tuple[list[float], list[float], list[float]], start: float, end: float
) -> float:
    """Integrates one spline segment exactly (Simpson is exact for a cubic)."""
    xs, ys, second = spline
    index = max(0, min(bisect.bisect_right(xs, start) - 1, len(xs) - 2))
    span = xs[index + 1] - xs[index]

    def value(x: float) -> float:
        t = (x - xs[index]) / span
        a = 1.0 - t
        b = t
        return (
            a * ys[index]
            + b * ys[index + 1]
            + ((a**3 - a) * second[index] + (b**3 - b) * second[index + 1]) * span * span / 6.0
        )

    middle = (start + end) / 2.0
    return (end - start) / 6.0 * (value(start) + 4.0 * value(middle) + value(end))


def bd_rate(reference: list[tuple[float, float]], test: list[tuple[float, float]]) -> BdRate:
    """Computes the BD-rate of ``test`` against ``reference``.

    A piecewise variant of the Bjontegaard metric: a natural cubic spline fit
    of log10(video bytes) against VMAF per curve (not Bjontegaard's single
    cubic polynomial), the difference integrated over the overlapping quality
    range. A negative value means ``test`` needs fewer bytes at equal
    quality.

    Args:
        reference (list[tuple[float, float]]): (VMAF, video bytes) points.
        test (list[tuple[float, float]]): (VMAF, video bytes) points.

    Returns:
        BdRate: The percent difference, or the reason it is not computable.
    """
    for name, points in (("reference", reference), ("test", test)):
        if len(points) < 4:
            return BdRate(None, f"fewer than 4 points ({name})")
        qualities = [quality for quality, _ in points]
        rates = [rate for _, rate in points]
        if any(rate <= 0 for rate in rates):
            return BdRate(None, f"non-positive rate ({name})")
        if len(set(qualities)) != len(qualities) or len(set(rates)) != len(rates):
            return BdRate(None, f"tied points ({name})")
        ordered = sorted(points)
        if any(later[1] <= earlier[1] for earlier, later in itertools.pairwise(ordered)):
            return BdRate(None, f"non-monotone curve ({name})")
    low = max(min(quality for quality, _ in reference), min(quality for quality, _ in test))
    high = min(max(quality for quality, _ in reference), max(quality for quality, _ in test))
    if high <= low:
        return BdRate(None, "non-overlapping quality ranges")
    reference_spline = _natural_cubic_spline(reference)
    test_spline = _natural_cubic_spline(test)
    knots = {low, high}
    for points in (reference, test):
        knots.update(quality for quality, _ in points if low < quality < high)
    ordered_knots = sorted(knots)
    difference = sum(
        _spline_integral(test_spline, start, end) - _spline_integral(reference_spline, start, end)
        for start, end in itertools.pairwise(ordered_knots)
    )
    average = difference / (high - low)
    return BdRate((10.0**average - 1.0) * 100.0, "", (low, high))


def _format_crop(crop: tuple[int, int, int, int] | None) -> str:
    """Formats a crop tuple for the results file."""
    return "none" if crop is None else ",".join(str(value) for value in crop)


def _append_result_row(row: ResultRow) -> None:
    """Appends one measured row to the results file."""
    RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with RESULT_FILE.open("a", encoding="utf-8") as handle:
        handle.write(
            f"| {row.source} | {row.config} | {row.crf} | {row.vmaf:.4f} | "
            f"{row.encoded_bytes} | {row.source_bytes} | {row.saving_pct:.2f} | "
            f"`{row.model}` |\n"
        )


def _write_source_header(
    label: str, movie: Path, crop: tuple[int, int, int, int] | None, recipe: VmafRecipe
) -> None:
    """Starts one source's section and table in the results file."""
    RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with RESULT_FILE.open("a", encoding="utf-8") as handle:
        handle.write(f"\n## {label}\n\n")
        handle.write(f"- source: `{movie}`\n")
        handle.write(f"- crop: `{_format_crop(crop)}`\n")
        handle.write(f"- model: `{recipe.model}`\n")
        handle.write(f"- recipe: `{recipe.identifier()}`\n\n")
        handle.write(
            "| source | config | crf | vmaf | encoded_bytes | source_bytes | saving_pct | model |\n"
        )
        handle.write("|---|---|---|---|---|---|---|---|\n")


def _append_skip(label: str, reason: str) -> None:
    """Records a skipped source in the results file."""
    RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with RESULT_FILE.open("a", encoding="utf-8") as handle:
        handle.write(f"\n## {label}\n\n**SKIPPED:** {reason}\n")


def _write_banners(label: str, banners: dict[str, SvtBanner]) -> None:
    """Appends the per-configuration SVT-AV1 banners to the results file."""
    with RESULT_FILE.open("a", encoding="utf-8") as handle:
        handle.write(f"\n### SVT-AV1 banners: {label}\n\n")
        handle.write("| config | version | tune | banner |\n")
        handle.write("|---|---|---|---|\n")
        for config, banner in banners.items():
            raw = "<br>".join(banner.lines) if banner.lines else "—"
            handle.write(f"| {config} | {banner.version or '—'} | {banner.tune or '—'} | {raw} |\n")


def _write_bd_rates(label: str, rows: list[ResultRow], configs: tuple[str, ...]) -> None:
    """Appends the BD-rate of each configuration pair to the results file."""
    with RESULT_FILE.open("a", encoding="utf-8") as handle:
        handle.write(f"\n### BD-rate: {label}\n\n")
        handle.write("| pair | BD-rate | overlap | note |\n")
        handle.write("|---|---|---|---|\n")
        for index, reference in enumerate(configs):
            for test in configs[index + 1 :]:
                result = bd_rate(
                    [(row.vmaf, row.encoded_bytes) for row in rows if row.config == reference],
                    [(row.vmaf, row.encoded_bytes) for row in rows if row.config == test],
                )
                overlap = (
                    "none"
                    if result.overlap is None
                    else f"{result.overlap[0]:.4f}-{result.overlap[1]:.4f}"
                )
                handle.write(
                    f"| {test} vs {reference} | {result.render()} | {overlap} | {result.note} |\n"
                )


def sweep_source(
    movie: Path,
    label: str,
    options: SweepOptions,
    handbrake: str | None,
    cancel: threading.Event,
) -> None:
    """Measures one source's rate-quality curves and appends its results.

    Args:
        movie (Path): The source movie.
        label (str): The role label the results file names it by.
        options (SweepOptions): The run's choices.
        handbrake (str | None): The HandBrakeCLI binary, required for a
            HandBrake configuration.
        cancel (threading.Event): Cooperative cancellation.

    Raises:
        SweepError: When the source cannot be measured.
        TuneCheckError: When the two HandBrake configurations report one tune.
        Cancelled: When the cancel event fires.
    """
    info = probe_video(movie)
    encoder = encoder_for(info.depth)
    print(
        f"{info.width}x{info.height}, {info.depth or 'unknown'}-bit source; "
        f"HandBrake encoder {encoder}"
    )
    with tempfile.TemporaryDirectory(prefix="av1_rate_quality_") as tmp:
        workdir = Path(tmp)
        crop = options.crop
        if crop is None:
            print("detecting bars with the product's detector ...")
            crop = crop_bars_or_fallback(
                detect_crop_summary_cached(movie, None, cancel, bit_depth=info.depth),
                lambda: detect_crop_rect(movie, workdir, cancel=cancel, bit_depth=info.depth),
            )
        recipe = vmaf_recipe(crop=crop, width=info.width, height=info.height, bit_depth=info.depth)
        print(f"crop {_format_crop(crop)}; model {recipe.model}; recipe {recipe.identifier()}")
        windows = extract_samples(movie, workdir, options.windows, WINDOW_SECONDS, cancel=cancel)
        print(f"{len(windows)} window(s) extracted once for both encoders and VMAF")
        source_bytes = sum(video_bytes(window) for window, _offset in windows)
        _write_source_header(label, movie, crop, recipe)
        banners: dict[str, SvtBanner] = {}
        rows: list[ResultRow] = []
        for config in options.configs:
            for crf in options.crfs:
                scores: list[float] = []
                encoded_bytes = 0
                for index, (window, _offset) in enumerate(windows):
                    output = workdir / f"{config}_crf{crf}_w{index}.mkv"
                    if config == "ffmpeg":
                        command = build_ffmpeg_encode_command(
                            window, output, crf, crop, recipe.pix_fmt, info.width, info.height
                        )
                    else:
                        if handbrake is None:
                            raise SweepError(f"HandBrakeCLI is required for {config}")
                        command = build_hb_encode_command(
                            handbrake,
                            window,
                            output,
                            crf,
                            encoder,
                            crop,
                            tune="1" if config == "hb-psnr" else None,
                        )
                    print("RUN: " + " ".join(command))
                    stderr = run_encode(command, output, cancel)
                    if config not in banners:
                        banner = parse_svt_banner(stderr)
                        if banner.version is None:
                            raise SweepError(
                                f"no SVT-AV1 version banner in the {config} encode output"
                            )
                        banners[config] = banner
                        if (
                            config in ("hb-vq", "hb-psnr")
                            and "hb-vq" in banners
                            and "hb-psnr" in banners
                        ):
                            ensure_distinct_tunes(banners["hb-vq"], banners["hb-psnr"])
                    scores.append(score_pair(output, window, workdir, crop, recipe, cancel))
                    encoded_bytes += video_bytes(output)
                    output.unlink()
                mean = sum(scores) / len(scores)
                row = ResultRow(
                    source=label,
                    config=config,
                    crf=crf,
                    vmaf=mean,
                    encoded_bytes=encoded_bytes,
                    source_bytes=source_bytes,
                    model=recipe.model,
                )
                rows.append(row)
                _append_result_row(row)
                print(
                    f"{config} CRF {crf}: VMAF {row.vmaf:.4f}, "
                    f"{row.encoded_bytes} video bytes "
                    f"(source {row.source_bytes}, saving {row.saving_pct:.2f}%)"
                )
        _write_banners(label, banners)
        _write_bd_rates(label, rows, options.configs)


def main(argv: list[str] | None = None) -> int:
    """Runs the sweep and returns the process exit code."""
    cancel = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: cancel.set())
    signal.signal(signal.SIGTERM, lambda *_: cancel.set())

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--source",
        action="append",
        required=True,
        type=Path,
        metavar="PATH",
        help="a movie file or a folder of movies (repeatable)",
    )
    parser.add_argument(
        "--crop",
        type=parse_crop,
        default=None,
        help="top,bottom,left,right to apply instead of the product's detector",
    )
    parser.add_argument(
        "--crf",
        type=parse_crf_ladder,
        default=DEFAULT_CRF_LADDER,
        help=f"comma-separated CRF ladder (default {','.join(map(str, DEFAULT_CRF_LADDER))})",
    )
    parser.add_argument(
        "--windows",
        type=int,
        default=DEFAULT_WINDOWS,
        help=f"sample windows per source (default {DEFAULT_WINDOWS})",
    )
    parser.add_argument(
        "--config",
        type=parse_configs,
        default=DEFAULT_CONFIGS,
        help=f"comma-separated configurations (default {','.join(DEFAULT_CONFIGS)})",
    )
    parser.add_argument(
        "--label",
        action="append",
        default=[],
        metavar="LABEL",
        help="role label per source, in order (default: the file stem)",
    )
    args = parser.parse_args(argv)
    if args.windows < 1:
        parser.error("--windows must be at least 1")

    try:
        sources = expand_sources(args.source)
    except SweepError as error:
        parser.error(str(error))
    labels = list(args.label)
    if len(labels) > len(sources):
        parser.error(f"{len(labels)} labels for {len(sources)} source(s)")
    labels += [source.stem for source in sources[len(labels) :]]

    handbrake = None
    if any(config != "ffmpeg" for config in args.config):
        handbrake = find_handbrake()
        if handbrake is None:
            print("HandBrakeCLI not found on PATH; a HandBrake configuration cannot run")
            return 2
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("ffmpeg and ffprobe must be on PATH")
        return 2

    options = SweepOptions(
        crop=args.crop,
        crfs=args.crf,
        windows=args.windows,
        configs=args.config,
    )
    failures = 0
    measured = 0
    try:
        for label, movie in zip(labels, sources, strict=True):
            print(f"\n=== {label}: {movie} ===")
            try:
                sweep_source(movie, label, options, handbrake, cancel)
                measured += 1
            except TuneCheckError as error:
                # the run stops here: record why, so the results file never
                # ends on a source's rows with no banners, BD-rates or marker
                _append_skip(label, f"run stopped: {error}")
                raise
            except Cancelled:
                print("cancelled; measured rows are in the results file")
                return 130
            except (SweepError, RuntimeError, OSError, subprocess.SubprocessError) as error:
                print(f"SKIPPED '{label}': {error}")
                _append_skip(label, str(error))
                failures += 1
    except TuneCheckError as error:
        print(f"\nERROR: {error}")
        return 2

    print(f"\nresults appended to {RESULT_FILE}")
    if failures:
        print(f"{failures} source(s) skipped; {measured} measured")
        return 1
    print(f"{measured} source(s) measured")
    return 0


if __name__ == "__main__":
    sys.exit(main())
