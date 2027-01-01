# this module loads the config.json file and provides the settings to the other modules => provides default values
import json
import os
import re
import shutil
import tempfile
import threading
from datetime import datetime, time
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Any, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.types import StrictBool

from shrinkray.logger import log, log_error, log_warning

# fallback values if the config file is missing or a value is not set
DEFAULT_EXTENSIONS = [".mkv"]
DEFAULT_SEPARATOR = ";"
DEFAULT_BLACK_BAR_MIN_WIDTH = 100
DEFAULT_BLACK_BAR_MIN_HEIGHT = 100
DEFAULT_LANGUAGE = "en"
DEFAULT_MAX_THREADS = 0  # 0 = use all cores
DEFAULT_IDLE_PRIORITY = True
# quality mode's encoder speed presets (SVT-AV1 ladder; see #21).
# TWO presets since #22: the PROBE preset is a measurement setting (the CRF
# search's throwaway encodes), the FINAL preset is an output setting (the kept
# artifact). They stay settable separately. Both ship at 5 (issue #686), so a
# probe measures the curve the kept file is encoded on.
DEFAULT_PROBE_ENCODER_PRESET = "5"
DEFAULT_ENCODER_PRESET = "5"
# AV1 is the only output codec (issue #21): SVT-AV1 on the CPU, 10-bit for
# HDR. A config that still names x265 is rejected at load rather than
# silently producing H.265.
OUTPUT_ENCODERS = ("svt_av1", "svt_av1_10bit")
# the speed-preset vocabulary of the x264/x265 encoders (HandBrake passes the
# value through to --encoder-preset; anything else is rejected at load, never
# misparsed by HandBrake)
ENCODER_PRESETS = (
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
    "placebo",
)
# the speed-preset vocabulary of SVT-AV1, the output encoder: numeric levels
# -1..10. One tuple for both output ids (svt_av1 / svt_av1_10bit) so the two
# can never drift apart (issue #688).
_SVT_AV1_PRESETS = tuple(str(n) for n in range(-1, 11))
# per-encoder preset vocabularies and defaults (issue #22). SVT-AV1 is the
# live encoder and the numeric defaults are its vocabulary; x264/x265 names
# stay in the table and are rejected as output codecs.
ENCODER_PRESET_VOCABULARIES: dict[str, tuple[str, ...]] = {
    "x264": ENCODER_PRESETS,
    "x265": ENCODER_PRESETS,
    "x265_10bit": ENCODER_PRESETS,
    "svt_av1": _SVT_AV1_PRESETS,
    "svt_av1_10bit": _SVT_AV1_PRESETS,
}
ENCODER_PRESET_DEFAULTS: dict[str, tuple[str, str]] = {
    # encoder => (probe preset, final preset)
    "x264": (DEFAULT_PROBE_ENCODER_PRESET, DEFAULT_ENCODER_PRESET),
    "x265": (DEFAULT_PROBE_ENCODER_PRESET, DEFAULT_ENCODER_PRESET),
    "x265_10bit": (DEFAULT_PROBE_ENCODER_PRESET, DEFAULT_ENCODER_PRESET),
    "svt_av1": (DEFAULT_PROBE_ENCODER_PRESET, DEFAULT_ENCODER_PRESET),
}
# stall watchdog: minutes of child silence before termination (0 = off)
DEFAULT_STALL_MINUTES = 10.0
# eligibility: sources below this height are never re-encoded. PRODUCT.md
# makes 1080p the floor: a lower-resolution source has too few pixels to save
# meaningfully, so the probe cost is spent for nothing. The setting may raise
# the floor (e.g. 2160 = 4K only), never lower it (issue #246)
DEFAULT_MIN_SOURCE_HEIGHT = 1080
# eligibility: the width arm of the same 1080p-class rule (issue #233). A
# 2.39:1 scope film is a 1080p-class master at 1920x800, and a height-only
# floor skipped exactly the widescreen sources this product exists for. One
# class floor, two dimensions: either at class size qualifies.
DEFAULT_MIN_SOURCE_WIDTH = 1920
# cropdetect windows per movie: more samples can only shrink the crop once
# the bars are the ones common to every sample, which is the safe direction
# for an irreversible crop (issue #17)
DEFAULT_CROP_SAMPLE_COUNT = 10
# probe density as a duration: one window per N seconds of runtime, so
# coverage is a fixed fraction of the file instead of shrinking with length
DEFAULT_SAMPLE_EVERY = 240.0
DEFAULT_SAMPLE_COUNT = 3
DEFAULT_SAMPLE_SECONDS = 4.0
# the required VMAF (quality.target_vmaf). 96 is the decided product default
# (Netflix's 'visually transparent' zone; 93 is their common top-tier floor).
# VMAF falls monotonically with rising CRF, so a higher target means a larger
# file. It lives here, below the engine, so the config can default to it; the
# engine re-exports it, so there is still one home (issue #252)
DEFAULT_TARGET_VMAF = 96.0
# the decided target bounds (the maintainer's #785 decision, 2026-12-29):
# values below MIN_TARGET_VMAF are refused (a typo or a guess would silently
# degrade a whole library); values below WARN_BELOW_TARGET_VMAF are accepted
# with one warning as an explicit quality trade-off. MAX_TARGET_VMAF is the
# top of VMAF's 0-100 scale. The "target unreachable" skip's lower-target
# suggestion is offered only above MIN_TARGET_VMAF (issue #820); the
# dashboard's `UNREACHABLE_SUGGESTION_FLOOR` in ui/src/status.ts mirrors
# this constant for the same suggestion; change both together.
MIN_TARGET_VMAF = 80.0
WARN_BELOW_TARGET_VMAF = 93.0
MAX_TARGET_VMAF = 100.0
# the plain-language hint the setup field shows (issue #785)
TARGET_VMAF_HINT = (
    "VMAF measures how close the output looks to the source, 0-100: "
    "a higher value looks closer to the source and makes a larger file. "
    f"Default {DEFAULT_TARGET_VMAF:g}. Values below {WARN_BELOW_TARGET_VMAF:g} warn; "
    f"values below {MIN_TARGET_VMAF:g} are refused."
)
# eligibility: sources below this size are never re-encoded (0 = gate off).
# Probe cost is roughly constant per file while the payoff scales with size,
# so the smallest files have the worst cost/benefit ratio
DEFAULT_MIN_SOURCE_SIZE_GB = 0.0
# eligibility: the operator's EXTRA source codecs beyond the product whitelist
# (SOURCE_CODECS in engine/plan.py: h264, hevc, vp9). The whitelist is a
# product rule and cannot be shrunk from config; an entry here makes one more
# codec a candidate (e.g. "mpeg4" for a library the operator accepts
# re-encoding). av1 is rejected below: the output format is never a source
# (issue #650).
DEFAULT_CANDIDATE_CODECS: list[str] = []


class HandbrakeSection(BaseModel):
    """The handbrake section of config.json (the re-encoding settings)."""

    model_config = ConfigDict(extra="forbid")

    # accepted and ignored (issue #375): the measured pipeline never reads
    # this key - it is HandBrake's preset NAME from the removed fixed mode,
    # kept in the schema so an old config.json still loads (the reviewer of
    # #370: removing the key is a schema decision beyond that issue)
    preset: str = "Fast 1080p30"
    encoder: str = "svt_av1"
    probe_encoder_preset: str = DEFAULT_PROBE_ENCODER_PRESET
    encoder_preset: str = DEFAULT_ENCODER_PRESET
    max_threads: int = Field(DEFAULT_MAX_THREADS, ge=0)
    stall_minutes: float = Field(DEFAULT_STALL_MINUTES, ge=0)
    # the track filters (issue #240's keys; DEFAULT EMPTY since #297's
    # decision): ISO 639-1/639-2 codes or language names, resolved to
    # HandBrake's codes. EMPTY = no filter = every track in every
    # language — the DEFAULT, because PRODUCT.md promises 1:1 track copy
    # and invariant 3 makes a track-removing default an un-opted
    # destructive action. The reference preset's lists (audio: deu, eng,
    # und, jpn; subtitle: eng, deu, und) are documented in
    # docs/encode-settings.md as the example for operators who want the
    # narrowing; they are a FILTER an operator opts into, not a default.
    # --audio-lang-list without --all-audio would set the selection to
    # first, so the builder passes the pair together.
    audio_languages: list[str] = []
    subtitle_languages: list[str] = []

    @field_validator("encoder")
    @classmethod
    def _encoder_is_av1(cls, value: str) -> str:
        """AV1 is the only output codec (issue #21): a two-value assertion,
        not a free choice. A config that still names x265 is rejected at load
        rather than silently producing H.265 while every doc says AV1."""
        if value not in OUTPUT_ENCODERS:
            raise ValueError(
                f"'{value}' is not an output codec; AV1 is the only one "
                f"(issue #21). valid: {', '.join(OUTPUT_ENCODERS)}"
            )
        return value

    @model_validator(mode="after")
    def _presets_in_vocabulary(self) -> "HandbrakeSection":
        for key, value in (
            ("probe_encoder_preset", self.probe_encoder_preset),
            ("encoder_preset", self.encoder_preset),
        ):
            vocabulary = ENCODER_PRESET_VOCABULARIES.get(self.encoder, ENCODER_PRESETS)
            if value not in vocabulary:
                raise ValueError(
                    f"handbrake.{key}: '{value}' is not a "
                    f"valid speed preset for encoder '{self.encoder}' "
                    f"(valid: {', '.join(vocabulary)})"
                )
        return self


class BlackBarsSection(BaseModel):
    """ffmpeg.black_bars: the minimum bar size cropdetect trusts."""

    model_config = ConfigDict(extra="forbid")

    MIN_WIDTH: int = Field(DEFAULT_BLACK_BAR_MIN_WIDTH, ge=0)
    MIN_HEIGHT: int = Field(DEFAULT_BLACK_BAR_MIN_HEIGHT, ge=0)


class FfmpegSection(BaseModel):
    """The ffmpeg section of config.json."""

    model_config = ConfigDict(extra="forbid")

    black_bars: BlackBarsSection = Field(default_factory=BlackBarsSection)
    crop_sample_count: int = Field(DEFAULT_CROP_SAMPLE_COUNT, ge=1)


class OutputSection(BaseModel):
    """file.output: the text-report separator.

    'seperator' is a deprecated alias kept for existing files; it logs one
    warning and the canonical key is 'separator'.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    separator: str = DEFAULT_SEPARATOR

    @model_validator(mode="before")
    @classmethod
    def _deprecated_seperator(cls, data: Any) -> Any:
        if isinstance(data, dict) and "seperator" in data:
            log_warning(
                "file.output.seperator is deprecated - rename it to "
                "'separator' (the old key is honoured for now)."
            )
            data = {**data}
            data.setdefault("separator", data.pop("seperator"))
        return data


class FileSection(BaseModel):
    """The file section of config.json."""

    model_config = ConfigDict(extra="forbid")

    extensions: list[str] = Field(DEFAULT_EXTENSIONS, min_length=1)
    output: OutputSection = Field(default_factory=OutputSection)


class ConfigError(ValueError):
    """A config file that cannot be read, parsed or validated, as one
    operator-readable line naming the file, the problem and the remedy
    (issues #596, #785, #1031).

    Raised instead of raw OSError/JSONDecodeError/pydantic ValidationError so a
    fresh start, one-shot CLI run or terminal UI reports the refusal in one
    line rather than a traceback.
    """


def _validation_error_message(error: ValidationError) -> str:
    """Flattens pydantic's validation errors into one rule-naming line."""
    parts: list[str] = []
    for item in error.errors():
        loc = ".".join(str(part) for part in item["loc"])
        message = str(item["msg"]).removeprefix("Value error, ")
        if loc and not message.startswith(loc.rsplit(".", 1)[-1] + " "):
            message = f"{loc}: {message}"
        parts.append(message)
    return "; ".join(parts)


def _config_problem(error: ValidationError) -> str:
    """One sentence naming the broken rule, ending in a full stop."""
    detail = _validation_error_message(error)
    return detail if detail.endswith(".") else f"{detail}."


def _config_advice(error: ValidationError) -> str:
    """The remedy for a validation failure, matching what can fix it.

    Only the target VMAF rule names ``shrinkray setup`` (it edits that field,
    issue #252); an unknown key or another setting is fixed in the file itself.
    """
    items = error.errors()
    if all(item["type"] == "extra_forbidden" for item in items):
        return "Remove the unknown key from the file."
    if all(tuple(item["loc"]) == ("quality", "target_vmaf") for item in items):
        return "Fix the value in the file or run shrinkray setup."
    return "Fix the value in the file."


_DIRECTORY_PROBLEM = (
    "the config path is a directory, not a file. Point the config path at "
    "the config.json file itself."
)
_NOT_REGULAR_PROBLEM = (
    "the config path is not a regular file. Point the config path at the config.json file itself."
)


def _read_problem(error: OSError | UnicodeDecodeError | ValueError) -> str:
    """One actionable sentence for a config file that cannot be read as text."""
    if isinstance(error, UnicodeDecodeError):
        return (
            f"the file is not valid UTF-8 text ({error.reason} at byte position "
            f"{error.start}). Save the file as UTF-8 or rewrite it."
        )
    reason = (error.strerror if isinstance(error, OSError) else None) or str(error)
    if isinstance(error, PermissionError):
        return (
            f"the file could not be read ({reason}). Check the permissions of the "
            "file and its folder."
        )
    return (
        f"the file could not be read ({reason}). Check the config path and the "
        "file, then try again."
    )


def _json_problem(error: json.JSONDecodeError) -> str:
    """One actionable sentence for invalid JSON syntax, with the remedy."""
    return (
        f"its JSON syntax is invalid ({error.msg} at line {error.lineno} column "
        f"{error.colno}). Fix the JSON syntax in the file (shrinkray setup can "
        "rewrite it only when the file it reads is valid)."
    )


def _empty_problem() -> str:
    """One actionable sentence for an empty or whitespace-only config file."""
    return (
        "the file is empty (no JSON content). Fix the file so it holds a config "
        "JSON object (shrinkray setup can rewrite it only when the file it reads "
        "is valid)."
    )


def _parse_problem(error: ValueError | RecursionError) -> str:
    """One actionable sentence for JSON the decoder refuses without a position.

    The decoder's own text is a CPython internal (a hint to call
    ``sys.set_int_max_str_digits`` for an over-long integer, or a stack-overflow
    report for deep nesting) that names nothing the operator can fix in the
    file, so the problem is stated in operator wording.
    """
    problem = (
        "its nesting is too deep"
        if isinstance(error, RecursionError)
        else "a number in it is too long to parse"
    )
    return (
        f"its JSON could not be parsed ({problem}). Fix the JSON in the file "
        "(shrinkray setup can rewrite it only when the file it reads is valid)."
    )


def _shape_problem(value: object) -> str:
    """One actionable sentence for valid JSON whose top level is not an object."""
    if value is None:
        kind = "null"
    elif isinstance(value, bool):
        kind = "a boolean"
    elif isinstance(value, (int, float)):
        kind = "a number"
    elif isinstance(value, str):
        kind = "a string"
    elif isinstance(value, list):
        kind = "a list"
    else:
        kind = "a non-object value"
    return (
        f"its top level must be a JSON object ({{...}} of settings), not {kind}. "
        "Fix the file so it holds a JSON object."
    )


def _read_config_data(path: Path) -> dict[str, Any]:
    """Reads and parses one config file, raising ConfigError with the problem
    and remedy (without the path; callers add it). The path must name a regular
    file (checked from its mode before any read, so directories and special
    files are refused without opening them on every platform), a UTF-8
    byte-order mark is accepted, an empty file is named as empty and a valid
    JSON value whose top level is not an object is refused."""
    try:
        mode = path.stat().st_mode
    except (OSError, ValueError) as error:
        raise ConfigError(_read_problem(error)) from None
    if S_ISDIR(mode):
        raise ConfigError(_DIRECTORY_PROBLEM)
    if not S_ISREG(mode):
        raise ConfigError(_NOT_REGULAR_PROBLEM)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(_read_problem(error)) from None
    if not text.strip():
        raise ConfigError(_empty_problem())
    try:
        parsed: object = json.loads(text)
    except json.JSONDecodeError as error:
        raise ConfigError(_json_problem(error)) from None
    except (ValueError, RecursionError) as error:
        raise ConfigError(_parse_problem(error)) from None
    if not isinstance(parsed, dict):
        raise ConfigError(_shape_problem(parsed))
    return cast(dict[str, Any], parsed)


def read_config_data(path: Path, *, missing_ok: bool = False) -> dict[str, Any]:
    """Reads and parses config.json for a caller that needs the raw object.

    The terminal UI edits the raw JSON instead of loading a ``Conf`` so keys
    it does not show stay untouched; it passes ``missing_ok=True`` to open an
    empty form for a file that does not exist yet.

    Args:
        path (Path): The config file to read.
        missing_ok (bool): Return an empty object when the file does not exist.

    Returns:
        dict[str, Any]: The parsed config object.

    Raises:
        ConfigError: The file cannot be read, is not a regular file, is empty,
            is not valid JSON or is not a JSON object; the one-line message
            names the file, the problem and the remedy.
    """
    if missing_ok:
        try:
            path.stat()
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            pass  # the read below names the failure
    try:
        return _read_config_data(path)
    except ConfigError as error:
        raise ConfigError(f"cannot load config file '{path}': {error}") from None


class TargetVmafError(ValueError):
    """The requested VMAF target breaks one of the quality.target_vmaf rules
    (issues #596, #785).

    A distinct type so the terminal UI's editor can pass the rule-naming
    message through instead of wrapping it as a not-a-float error.
    """


class TargetVmafPrecisionError(TargetVmafError):
    """The requested VMAF target has more than one decimal place (issue #596)."""


def _format_target(value: float) -> str:
    """Formats a target so the printed value never contradicts the rule.

    ``:g`` keeps whole numbers short ("40", not "40.0") but rounds a value
    like 79.99999999 to "80"; fall back to ``repr`` when that happens so the
    message reads "target_vmaf 79.99999999 is below the minimum 80", not
    "target_vmaf 80 is below the minimum 80" (issue #785).
    """
    text = f"{value:g}"
    return text if float(text) == value else repr(value)


def validate_target_vmaf(value: float) -> float:
    """Validates a VMAF target against the bounds and precision rules.

    Values below ``MIN_TARGET_VMAF`` are refused (issue #785): a typo or a
    guess would silently degrade a whole library. Values from
    ``MIN_TARGET_VMAF`` to below ``WARN_BELOW_TARGET_VMAF`` are accepted and
    ``target_vmaf_warning`` explains the trade-off. The score is measured on
    sampled windows and shown with two decimals; its run-to-run spread is
    believed to be tenths. A finer target promises a distinction the
    measurement does not have (issue #596, the maintainer's decision in the
    #595 discussion). The check is decimal-exact on purpose: `round(v, 1)` of
    a one-decimal float is that float, so 95.1 and 99.9 pass and binary
    representation never rejects a valid value.

    Args:
        value (float): The requested target.

    Returns:
        float: The value, unchanged.

    Raises:
        TargetVmafError: A bound is broken; the message names the rule.
        TargetVmafPrecisionError: More than one decimal place.
    """
    if value < MIN_TARGET_VMAF:
        raise TargetVmafError(
            f"target_vmaf {_format_target(value)} is below the minimum {MIN_TARGET_VMAF:g}: "
            "values this low are refused because they visibly degrade the "
            f"library (default {DEFAULT_TARGET_VMAF:g})."
        )
    if value > MAX_TARGET_VMAF:
        raise TargetVmafError(
            f"target_vmaf {_format_target(value)} is above the maximum {MAX_TARGET_VMAF:g}: "
            "VMAF is scored from 0 to 100."
        )
    if round(value, 1) != value:
        raise TargetVmafPrecisionError(
            f"target_vmaf {value} has more than one decimal place: the "
            "measurement's run-to-run spread is tenths, so the target takes "
            "at most one decimal (e.g. 95, 96, 95.5)"
        )
    return value


def target_vmaf_warning(value: float) -> str | None:
    """Returns the warning for a VMAF target in the 80-92.9 band (issue #785).

    Args:
        value (float): The requested or configured target.

    Returns:
        str | None: The one-sentence warning naming the trade-off and the
        default, or None when the target is 93 or above.
    """
    if MIN_TARGET_VMAF <= value < WARN_BELOW_TARGET_VMAF:
        return (
            f"target_vmaf {_format_target(value)} is below {WARN_BELOW_TARGET_VMAF:g}: lower "
            "targets trade visual quality for smaller files "
            f"(default {DEFAULT_TARGET_VMAF:g}; values below "
            f"{MIN_TARGET_VMAF:g} are refused)."
        )
    return None


class QualitySection(BaseModel):
    """quality: the probe density knobs (issue #14)."""

    model_config = ConfigDict(extra="forbid")

    # the required VMAF every entry point uses unless a --target-vmaf flag
    # says otherwise (issue #252); part of the stored plan fingerprint. The
    # bounds and precision rules live in validate_target_vmaf (issues #596,
    # #785), so the loader, CLI, setup and server share one sentence.
    target_vmaf: float = Field(DEFAULT_TARGET_VMAF)

    @field_validator("target_vmaf")
    @classmethod
    def _target_follows_the_rules(cls, v: float) -> float:
        """A finer target or one outside the bounds fails the load loudly
        (issues #596, #785): silent rounding would be a silent fallback, and a
        low target would silently degrade a whole library."""
        return validate_target_vmaf(v)

    # the minimum predicted saving (percent of the source size) the decision
    # to encode demands (issue #316, the maintainer's 2026-10-31 decision,
    # default 15 = the calculated break-even with margin); 0 reproduces the
    # old any-real-shrink rule; part of the stored plan fingerprint
    min_saving_percent: int = Field(15, ge=0, le=99)
    sample_every: float = Field(DEFAULT_SAMPLE_EVERY, ge=0)
    # UNSET by default (issue #526): density (sample_every) is the product's
    # probe-window default, and a count configured here overrides it. A schema
    # default of 3 silently shadowed the density knob everywhere (the CLI filled
    # the flag from the config, so the count always won).
    sample_count: int | None = Field(default=None, ge=1)
    sample_seconds: float = Field(DEFAULT_SAMPLE_SECONDS, gt=0)


class ResourcesSection(BaseModel):
    """resources: how politely the engine behaves on a shared machine."""

    model_config = ConfigDict(extra="forbid")

    idle_priority: StrictBool = DEFAULT_IDLE_PRIORITY


class EligibilitySection(BaseModel):
    """eligibility: which sources are ever worth re-encoding."""

    model_config = ConfigDict(extra="forbid")

    min_source_height: int = DEFAULT_MIN_SOURCE_HEIGHT
    min_source_width: int = DEFAULT_MIN_SOURCE_WIDTH
    min_source_size_gb: float = Field(DEFAULT_MIN_SOURCE_SIZE_GB, ge=0)
    # the operator's EXTRA codecs: empty is the normal case (issue #271)
    candidate_codecs: list[str] = DEFAULT_CANDIDATE_CODECS

    @field_validator("min_source_height")
    @classmethod
    def _floor_is_raise_only(cls, value: int) -> int:
        """The 1080p floor is a product rule, not a preference (issue #246):
        a config may raise it, never lower it or switch it off with 0."""
        if value < DEFAULT_MIN_SOURCE_HEIGHT:
            raise ValueError(
                f"{value} is below the {DEFAULT_MIN_SOURCE_HEIGHT}p floor; sources "
                f"below {DEFAULT_MIN_SOURCE_HEIGHT}p are never re-encoded, so the "
                f"setting may only raise it (e.g. 2160 for 4K only)"
            )
        return value

    @field_validator("min_source_width")
    @classmethod
    def _width_floor_is_raise_only(cls, value: int) -> int:
        """The 1920 width arm is the same 1080p-class rule (issue #233): a
        config may raise it, never lower it below the class floor."""
        if value < DEFAULT_MIN_SOURCE_WIDTH:
            raise ValueError(
                f"{value} is below the {DEFAULT_MIN_SOURCE_WIDTH}px floor; the "
                f"1080p class accepts either dimension at class size, so the "
                f"setting may only raise it"
            )
        return value

    @field_validator("candidate_codecs", mode="before")
    @classmethod
    def _lowercase_codecs(cls, value: Any) -> Any:
        if isinstance(value, list):
            lowered = [str(c).lower() for c in value]
            # AV1 is the output format and never a source (issue #650, the
            # maintainer's decision 2026-11-14): a config line cannot
            # re-enable re-encoding ShrinkRay's own output, so the value
            # fails loudly at load instead of being silently honored
            if "av1" in lowered:
                raise ValueError(
                    "candidate_codecs cannot contain 'av1': AV1 is the output "
                    "format and never a source (issue #650)"
                )
            return lowered
        return value


class AppSection(BaseModel):
    """app: how the resident app behaves on boot."""

    model_config = ConfigDict(extra="forbid")

    auto_backlog: bool = False
    # the daily encode window (issue #434): resident automation holds back
    # new files while outside it. Local HH:MM each; both keys set or neither
    # (an empty pair = no window: automation runs always). The window is
    # fixed and operator-picked (seasonally revisited), never computed from
    # sunrise/sunset - that would need a location ShrinkRay does not collect.
    encode_window_start: str = ""
    encode_window_end: str = ""

    @model_validator(mode="after")
    def _window_pair_is_valid(self) -> "AppSection":
        """Both window keys set or neither, and each a local HH:MM."""
        start, end = self.encode_window_start, self.encode_window_end
        if bool(start) != bool(end):
            raise ValueError(
                "app.encode_window_start and app.encode_window_end must be "
                "set together (an empty pair means no window)"
            )
        if start:
            _parse_hhmm(start, "app.encode_window_start")
            _parse_hhmm(end, "app.encode_window_end")
            if start.strip() == end.strip():
                raise ValueError(
                    "app.encode_window_start and app.encode_window_end must "
                    "differ (a window that starts and ends at the same minute "
                    "holds nothing open)"
                )
        return self


class CodecSection(BaseModel):
    """The codec section of config.json."""

    model_config = ConfigDict(extra="forbid")


def _parse_hhmm(value: str, key: str) -> time:
    """Parses a local HH:MM string into a time, naming the key on error."""
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value.strip())
    if m is None:
        raise ValueError(f"{key}: '{value}' is not a local HH:MM time")
    return time(int(m.group(1)), int(m.group(2)))


def encode_window_open(start: str, end: str, now: time | None = None) -> bool:
    """True when resident automation may START encode work (issue #434).

    The window is the operator-picked local HH:MM pair from
    app.encode_window_start/end (the config validator enforces both-or-neither
    and the format). An empty pair means no window: automation runs always.
    A start after end crosses midnight. Deterministic: now is injectable for
    tests.

    Args:
        start (str): The window's local HH:MM start (empty: no window).
        end (str): The window's local HH:MM end.
        now (time | None): The current local time (None: the real clock).

    Returns:
        bool: True when encode work may start now.
    """
    if not start and not end:
        return True
    now = now or datetime.now().time()
    start_t = _parse_hhmm(start, "app.encode_window_start")
    end_t = _parse_hhmm(end, "app.encode_window_end")
    if start_t <= end_t:
        return start_t <= now <= end_t
    return now >= start_t or now <= end_t


class ConfigModel(BaseModel):
    """The config.json schema (issue #61): one pydantic model instead of
    hand-written dict.get() fallbacks.

    Every mistake is an ERROR that names the key path (extra="forbid" at
    every level; strict types), never a silently-applied default. A MISSING
    file still means all defaults, as documented. The 'integrations' key is
    popped before validation with its removal warning (issue #43) rather
    than rejecting long-standing config files.
    """

    model_config = ConfigDict(extra="forbid")

    file: FileSection = Field(default_factory=FileSection)
    ffmpeg: FfmpegSection = Field(default_factory=FfmpegSection)
    handbrake: HandbrakeSection = Field(default_factory=HandbrakeSection)
    quality: QualitySection = Field(default_factory=QualitySection)
    resources: ResourcesSection = Field(default_factory=ResourcesSection)
    codec: CodecSection = Field(default_factory=CodecSection)
    app: AppSection = Field(default_factory=AppSection)
    eligibility: EligibilitySection = Field(default_factory=EligibilitySection)
    language: str = DEFAULT_LANGUAGE


class Conf:
    """Provides typed access to the config.json settings.

    Validated against ConfigModel (issue #61): every value falls back to the
    model's default when missing, and every mistake - an unknown key, a
    string where a bool belongs, an out-of-range number - is an error that
    names the key path, never a silently-applied default.
    """

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        data = dict(data or {})
        # the integrations key (opt-in media-server hooks) was REMOVED with the
        # Jellyfin integration (issue #43): an operator who relied on the
        # refresh must see that it is gone, so a leftover key is named - once,
        # honestly, and without failing the load
        if "integrations" in data:
            log_warning(
                "config.json contains 'integrations' - the media-server "
                "integration was removed (issue #43); the key is ignored."
            )
            data.pop("integrations")
        if "codec" in data and isinstance(data["codec"], dict) and "hdr" in data["codec"]:
            # the codec.hdr markers drove the HDR classification until issue
            # #518 (the maintainer's #340 decision): HDR sources are skipped
            # as not supported, on a FIXED transfer set in code - a config
            # key that no longer drives anything is removed, and an old
            # config that sets it still loads with this one-time warning
            # (the integrations-key pattern, issue #43)
            log_warning(
                "config.json contains 'codec.hdr' - the HDR marker lists no "
                "longer drive anything (issue #518: HDR sources are skipped "
                "as not supported yet, on a fixed transfer set in code); "
                "the key is ignored."
            )
            data["codec"] = {k: v for k, v in data["codec"].items() if k != "hdr"}
            if not data["codec"]:
                data.pop("codec")

        model = ConfigModel.model_validate(data)

        # file => extensions and output settings
        self.extensions: list[str] = model.file.extensions
        self.separator: str = model.file.output.separator

        # ffmpeg => black bar detection + crop detection
        self.black_bar_min_width: int = model.ffmpeg.black_bars.MIN_WIDTH
        self.black_bar_min_height: int = model.ffmpeg.black_bars.MIN_HEIGHT
        self.crop_sample_count: int = model.ffmpeg.crop_sample_count

        self.language: str = model.language

        # handbrake => re-encoding settings
        self.handbrake_preset: str = model.handbrake.preset
        self.handbrake_encoder: str = model.handbrake.encoder
        # quality mode's TWO encoder speed presets (issue #22): the probe
        # preset drives the CRF search, the final preset drives the kept
        # artifact. Both ship at 5 (issue #686), so the measurement describes
        # the file that is written. Setting them apart measures a different
        # CRF-to-VMAF curve (README, docs/encode-decision.md).
        self.handbrake_probe_encoder_preset: str = model.handbrake.probe_encoder_preset
        self.handbrake_encoder_preset: str = model.handbrake.encoder_preset
        self.handbrake_max_threads: int = model.handbrake.max_threads
        self.handbrake_audio_languages: list[str] = model.handbrake.audio_languages
        self.handbrake_subtitle_languages: list[str] = model.handbrake.subtitle_languages
        # stall watchdog: minutes without child output before a hung
        # HandBrake/ffmpeg is terminated (0 = disabled; default 10)
        self.handbrake_stall_minutes: float = model.handbrake.stall_minutes

        # quality => probe density
        self.sample_every: float = model.quality.sample_every
        self.sample_count: int | None = model.quality.sample_count
        self.sample_seconds: float = model.quality.sample_seconds
        self.target_vmaf: float = model.quality.target_vmaf
        self.min_saving_percent: int = model.quality.min_saving_percent

        # resources => how politely the engine behaves on a shared machine
        self.idle_priority: bool = model.resources.idle_priority

        # eligibility => sources below this height/width/size are never
        # re-encoded; the codec whitelist is extended, never shrunk
        self.min_source_height: int = model.eligibility.min_source_height
        self.min_source_width: int = model.eligibility.min_source_width
        self.min_source_size_gb: float = model.eligibility.min_source_size_gb
        self.candidate_codecs: list[str] = model.eligibility.candidate_codecs

        # app => whether the resident app starts the backlog on boot
        self.auto_backlog: bool = model.app.auto_backlog
        # the daily encode window (issue #434): resident automation holds
        # back new files while outside it (empty pair = no window)
        self.encode_window_start: str = model.app.encode_window_start
        self.encode_window_end: str = model.app.encode_window_end

    def probe_settings(
        self,
        sample_every: float | None = None,
        sample_count: int | None = None,
        sample_seconds: float | None = None,
    ) -> tuple[float, int | None, float]:
        """Resolves the probe settings every entry point uses (issue #526).

        One precedence for `encode`, `plan` and the resident job: an explicit
        flag wins, then the config's `sample_count` when it is set, then the
        config's `sample_every` (density, the product's default), and
        `sample_seconds` follows the same rule. A configured count therefore
        overrides density, and an unset count leaves density in charge - the
        count no longer silently shadows `sample_every`.

        Args:
            sample_every (float | None): The --sample-every flag, or None.
            sample_count (int | None): The --sample-count flag, or None.
            sample_seconds (float | None): The --sample-seconds flag, or None.

        Returns:
            tuple[float, int | None, float]: (sample_every, sample_count,
            sample_seconds) ready for the engine.
        """
        # an explicit flag of EITHER kind wins over the config's count: naming
        # the density explicitly must not be overridden by a configured count
        if sample_count is not None:
            count: int | None = sample_count
            every = self.sample_every if sample_every is None else sample_every
        elif sample_every is not None and sample_every > 0:
            count = None
            every = sample_every
        else:
            # no count flag, and no (or a zero) density flag: the config's
            # count wins, else its density; a zero --sample-every falls back
            # to --sample-count as its help states
            count = self.sample_count
            every = self.sample_every if sample_every is None else sample_every
        seconds = self.sample_seconds if sample_seconds is None else sample_seconds
        return every, count, seconds


_config: Conf | None = None

# the config file's resolved path (set by the last load; surfaced for logs
# and the dashboard's "which file is in effect" display)
config_file_used: Path | None = None

# what refresh_config() last judged (issue #247): the file's stat identity
# (mtime_ns, size, ctime_ns, mode), or None when it did not exist. A changed
# signature means "read it again"; ctime_ns and mode catch a permission-bit
# or owner change (chmod/chown on POSIX) that leaves mtime and size untouched
# (issue #1052), so fixing read permission that way re-judges a file whose
# reload failed.
_config_signature: tuple[int, int, int, int] | None = None
# the judged-state marker for a path that cannot even be statted (never a
# real signature, and never None - None is a DELETED file's signature, and
# reusing it would keep a stale "Permission denied" reason after the operator
# fixes the permission and then deletes the file)
_UNSTATABLE: tuple[int, int, int, int] = (-1, -1, -1, -1)

# why the file on disk is NOT the config in effect (an edit that failed to
# parse or validate), or None when it is. The dashboard's status shows it.
config_error: str | None = None

# the watcher thread and the job worker both refresh between files
_refresh_lock = threading.Lock()

CONFIG_ENV_VAR = "SHRINKRAY_CONFIG"

# the defaults to create $SHRINKRAY_CONFIG from when it does not exist yet
# (issue #247): the image points it at its baked config, so the first start
# writes the operator's own, persistent /data/config.json
CONFIG_SEED_ENV_VAR = "SHRINKRAY_CONFIG_SEED"

DEFAULT_CONFIG_FILENAME = "config.json"


def resolve_config_path(
    config_file: str | Path | None = None,
    root: str | Path | None = None,
    db_dir: str | Path | None = None,
) -> Path:
    """Resolves which config.json is in effect (issue #58).

    The location is decided per load, in this order:

    1. an explicit config FILE path (the CLI's --config option),
    2. an explicit root DIRECTORY (tests, the app's db-dir convention),
    3. the SHRINKRAY_CONFIG environment variable (the container/NAS
       mount point),
    4. db_dir/config.json - the directory the operator already chose for
       user data,
    5. ./config.json (the working directory; the default --db lives there
       too, so a repo-root run reads the repo's config.json).

    Package-relative lookup is gone deliberately: in an installed wheel the
    directory above site-packages is not a user-writable location, and the
    dashboard and the engine must agree on one file.

    Args:
        config_file (str | Path | None): Explicit config FILE path.
        root (str | Path | None): Explicit directory holding config.json.
        db_dir (str | Path | None): The database file's directory (the
            operator's chosen user-data location).

    Returns:
        Path: The config file path in effect.
    """
    if config_file is not None:
        return Path(config_file)
    if root is not None:
        return Path(root) / DEFAULT_CONFIG_FILENAME
    env = os.environ.get(CONFIG_ENV_VAR)
    if env:
        return Path(env)
    if db_dir is not None:
        return Path(db_dir) / DEFAULT_CONFIG_FILENAME
    return Path(DEFAULT_CONFIG_FILENAME)


def reset_config() -> None:
    """Drops the cached config so the next load_config() reads the file.

    The public way for the dashboard's PUT /api/config to swap the
    in-memory singleton (assigning config._config from outside the module
    reached into private state; issue #58).
    """
    global _config, _config_signature, config_error
    _config = None
    _config_signature = None
    config_error = None


def _file_signature(path: Path) -> tuple[int, int, int, int] | None:
    """Returns a file's (mtime_ns, size, ctime_ns, mode), or None when it does
    not exist. A change to the file's own permission bits or ownership (for
    example chmod or chown on POSIX) changes ctime_ns or mode without touching
    mtime or size, so such a permission fix re-judges a reload that failed to
    read (issue #1052)."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns, stat.st_mode)


def refresh_config() -> Conf:
    """Returns the config, re-read first when its file changed on disk.

    A long-running process applies a saved change at its next file (issue
    #247): the watcher and the job worker call this between files, so a
    running encode finishes with the settings it started with. Re-reading
    costs one stat when nothing changed.

    An edit that does not parse or validate never replaces a working config:
    the previous settings stay in effect, the reason is logged once and kept
    in `config_error` for the dashboard, and the next change is judged again.
    A deleted file is the same kind of error, never a silent fall-back to the
    code defaults.

    Returns:
        Conf: The config in effect.
    """
    global _config, _config_signature, config_error
    with _refresh_lock:
        if _config is None or config_file_used is None:
            return load_config()
        path = config_file_used
        try:
            signature = _file_signature(path)
        except (OSError, ValueError) as e:
            # the path cannot even be statted (a directory without execute
            # permission): judged like a file that does not parse - last-good
            # stays in effect and the reason is reported (issue #541, review
            # finding 1; the old route answered an opaque 500 here, and the
            # answer differed per interpreter). Recording the _UNSTATABLE
            # sentinel keeps the report once-per-state: the next poll's stat
            # fails the same way and returns the cached config silently, a
            # restored permission re-judges the file normally, and - unlike
            # None - a deletion after the permission fix re-judges too, so the
            # reason can never stay a stale "Permission denied" once the file
            # is gone.
            if _config_signature == _UNSTATABLE:
                return _config
            _config_signature = _UNSTATABLE
            config_error = (
                f"'{path}' was not applied, the previous settings stay in effect: "
                f"{_read_problem(e)}"
            )
            log_error(config_error)
            return _config
        if signature == _config_signature:
            return _config
        # this version of the file is judged now, good or bad: a bad one is
        # reported once, not on every file boundary
        _config_signature = signature
        try:
            if signature is None:
                raise ConfigError("the file no longer exists")
            data = _read_config_data(path)
            try:
                fresh = Conf(data)
            except ValidationError as e:
                raise ConfigError(_config_problem(e)) from None
        except ConfigError as e:
            # covers invalid JSON, a non-object JSON value, an unreadable file
            # and a validation rule flattened to one line
            config_error = f"'{path}' was not applied, the previous settings stay in effect: {e}"
            log_error(config_error)
            return _config
        _config = fresh
        config_error = None
        warning = target_vmaf_warning(fresh.target_vmaf)
        if warning is not None:
            log_warning(warning)
        log(f"Config reloaded from {path}")
        return _config


def seed_config_file(target: Path, seed: Path) -> bool:
    """Creates `target` as a copy of `seed` unless it already exists.

    Never overwrites: an existing file is the operator's. The copy is
    written to a temp file beside the target and hard-linked into place,
    which fails if the target appeared meanwhile, so a crash or a second
    process can never leave a half-written or replaced config. The copy
    takes the seed's permission bits, not the temp file's private 0600, so
    the operator can edit it from wherever they reach the folder.

    Args:
        target (Path): The config file to create.
        seed (Path): The defaults to copy.

    Returns:
        bool: True when the file was created, False when it already existed.

    Raises:
        OSError: When the seed cannot be read or the target not written.
    """
    if target.exists():
        return False
    content = seed.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".config-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as temp:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        shutil.copymode(seed, temp_name)
        try:
            os.link(temp_name, target)
        except FileExistsError:
            return False
    finally:
        os.unlink(temp_name)
    return True


def seed_config_from_env() -> None:
    """Creates $SHRINKRAY_CONFIG from $SHRINKRAY_CONFIG_SEED when it is missing.

    The container sets both (issue #247), so the first command it runs
    writes the operator's persistent `/data/config.json` from the image's
    defaults. Natively neither is set and this does nothing. A failure is
    reported, not raised: the command still runs, on the code defaults.
    """
    target = os.environ.get(CONFIG_ENV_VAR)
    seed = os.environ.get(CONFIG_SEED_ENV_VAR)
    if not target or not seed:
        return
    try:
        created = seed_config_file(Path(target), Path(seed))
    except OSError as e:
        log_error(
            f"Could not create '{target}' from '{seed}': {e}. Settings fall back to the "
            "code defaults and will not persist until the folder is writable."
        )
        return
    if created:
        log(f"Created '{target}' from the defaults in '{seed}'; edit it to change settings.")


def load_config(
    root: str | Path | None = None,
    config_file: str | Path | None = None,
    *,
    warn_target: bool = True,
) -> Conf:
    """Loads the config.json file and returns the settings.

    The result is cached for the process (one file in effect at a time), with one
    exception: an explicit `config_file` always wins, so a caller that names a
    file gets that file's settings even when a config is already cached (issue
    #328: --config was silently ignored).

    If the config file does not exist, default values are used. The file's
    location follows resolve_config_path; the resolved path is logged once
    at load so a user can see which file is in effect.

    Args:
        root (str | Path | None): Explicit directory holding config.json
            (the app passes its db directory; tests pass temp dirs).
        config_file (str | Path | None): Explicit config FILE path (the
            CLI's --config option; wins over everything else).
        warn_target (bool): Whether to log the 80-92.9 warning for the
            configured target. The one-shot CLI passes False so its own
            single stderr warning is the only one (issue #785).

    Returns:
        Conf: The config settings.

    Raises:
        ConfigError: The file cannot be read, is empty, is not valid JSON, is
            not a JSON object, fails validation, or the path exists but is not
            a regular file (a directory or special file); the one-line message
            names the file, the problem and the remedy (issues #596, #785,
            #1031, #1053). Only a genuinely absent file uses the defaults.
    """
    global _config, config_file_used, _config_signature
    # an EXPLICIT config_file is a command-line instruction, not a cache hint:
    # --config must win over a config another caller loaded first (issue #328's
    # fallback test caught this; the CLI silently used the repo's ./config.json)
    explicit = config_file is not None
    if _config is not None and not explicit:
        return _config

    path = resolve_config_path(config_file=config_file, root=root)
    if _config is not None and path == config_file_used:
        return _config

    data: dict[str, Any] = {}
    try:
        signature = _file_signature(path)
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot load config file '{path}': {_read_problem(error)}") from None
    # the signature's own stat decides whether anything stands at the path: a
    # second Path.is_file() call swallowed a stat error on Python 3.14+
    # (silently using the code defaults) and raised on 3.13 and older (#1046).
    # An existing path that is not a regular file (a directory, a special
    # file) is a broken config path, never a missing one: read_config_data
    # refuses it by its stat mode before opening it, with the same one-line
    # message setup uses, and only a genuinely absent path uses the defaults
    # (issue #1053).
    if signature is not None:
        data = read_config_data(path)
        log(f"Using config {path}")
    else:
        log_warning(f"Config file not found at '{path}', using default values!")

    # validate BEFORE recording which file is in effect: Conf(data) raises on a bad
    # file, and assigning config_file_used first would leave the cache pointing at
    # a file whose settings are not in effect (refresh_config would then watch the
    # rejected file, and a retry would silently return the stale settings).
    try:
        fresh = Conf(data)
    except ValidationError as e:
        raise ConfigError(
            f"cannot load config file '{path}': {_config_problem(e)} {_config_advice(e)}"
        ) from None
    config_file_used = path
    _config = fresh
    _config_signature = signature
    if warn_target:
        warning = target_vmaf_warning(fresh.target_vmaf)
        if warning is not None:
            log_warning(warning)
    return _config
