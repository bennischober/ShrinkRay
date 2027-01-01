"""Encode orchestration (the service layer between CLI and engine).

Contains the logic that drives multiple encode engine calls for a whole
movie set: batch resume, skip recording and result persistence. It has no
presentation logic — the CLI prints, this module decides and records.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shlex
import shutil
import sqlite3
import stat
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from shrinkray import db
from shrinkray.config import DEFAULT_PROBE_ENCODER_PRESET, load_config
from shrinkray.db import MovieRecord
from shrinkray.engine.identity import (
    PROBE_GRAMMAR_PREFIX as _PROBE_GRAMMAR_PREFIX,
)
from shrinkray.engine.identity import (
    PROBE_VERIFY_MARKER as _PROBE_VERIFY_MARKER,
)
from shrinkray.engine.lock import EncodeBusyError, guard_encodes
from shrinkray.engine.pipeline import flags_temp_path
from shrinkray.engine.scan import human_size, movie_record_from_data, process_movie
from shrinkray.logger import log, log_error
from shrinkray.replace import (
    FolderClaim,
    RestoreError,
    SwapError,
    check_restore,
    discard_refused_output,
    resolve_restore_paths,
    restore_aside_path_for,
    restore_interrupted,
    retained_path_for,
    staging_only_reason,
    staging_path_for,
)
from shrinkray.replace import restore_original as restore_in_place
from shrinkray.replace import stage as stage_for_swap
from shrinkray.replace import swap as swap_into_library
from shrinkray.tools.ffprobe import get_video_stream, run_ffprobe
from shrinkray.tools.ffprobe import probe_duration_seconds as probe_duration

if TYPE_CHECKING:
    from collections.abc import Iterator

    from shrinkray.config import Conf
    from shrinkray.engine.plan import QualityResult


@dataclass
class EncodeOutcome:
    """The outcome of processing one movie in an encode run.

    Attributes:
        movie (str): The movie file path as string.
        encoded (bool): True if an encode was performed and succeeded.
        skipped (bool): True if a guardrail or the resume check skipped it.
        error (str | None): The failure message for failed encodes.
        encode_id (int | None): The encode row's id (issue #232) - a swap
            that is declined must clear that row's output_file, because the
            encode is discarded (in place, removed from the working folder at
            once while the source stands); a caller that swaps in place reads
            it from here instead of re-deriving it.
    """

    movie: str
    encoded: bool = False
    skipped: bool = False
    error: str | None = None
    encode_id: int | None = None


@dataclass
class SwapOutcome:
    """The outcome of one swap-in-place attempt.

    Attributes:
        replaced (bool): True when the encoded file took the source's path.
        retained_path (Path | None): Where the original was moved (None when
            the swap was declined and the source was never touched).
        reason (str | None): Why the swap was declined (None on success).
        size_before (int | None): The source's size before the swap (None
            when declined); the caller's reporting needs it AFTER the swap,
            when the staged file no longer exists.
        size_after (int | None): The new file's size (None when declined).
    """

    replaced: bool
    retained_path: Path | None = None
    reason: str | None = None
    size_before: int | None = None
    size_after: int | None = None


def _why_unfit(
    source: Path, error: str | None, input_size: int | None, input_mtime: float | None
) -> str | None:
    """Returns why an encode must not go to its final path, if it must not.

    Args:
        source (Path): The source file.
        error (str | None): The verification finding of the encode.
        input_size (int | None): The source's size in the run identity.
        input_mtime (float | None): The source's mtime in the run identity.

    Returns:
        str | None: The reason, or None when it may.
    """
    if input_size is not None and input_mtime is not None:
        # the swap is the most consequential write of the run (issue #585): a
        # source that changed since the encode was decided (a resumed download,
        # a mover's re-copy) must not be replaced by an encode of its old
        # bytes. #436's identity guards the decisions and the encode's start;
        # this is the same comparison at the swap, the last code before the
        # library - strict, like `ensure_unchanged`, because the identity was
        # captured by a stat of this very file and an unchanged file re-stats
        # identical. A same-size, mtime-preserved change is the remaining
        # boundary (#438's case).
        try:
            current = source.stat()
        except OSError:
            current = None
        if current is None or current.st_size != input_size or current.st_mtime != input_mtime:
            return "the source changed during the encode"
    if error is not None:
        # the artifact is fine (the picture measured at target), but the
        # encode broke a promise the swap would make permanent: a lost track
        # cannot be recovered from the swapped-in file, and the operator
        # never asked for a library file with fewer tracks. Decline, keep
        # the original, and say why (issue #240, review finding 1)
        return f"the encode failed verification: {error}"
    return None


def swap_encode_into_place(
    connection: sqlite3.Connection | None,
    source: Path,
    output: Path,
    encode_id: int | None = None,
    error: str | None = None,
    input_size: int | None = None,
    input_mtime: float | None = None,
    on_placed: Callable[[], None] | None = None,
    in_place: bool = False,
) -> SwapOutcome:
    """Swaps a verified encode into the source's path, retaining the original.

    Shared by the CLI and the job worker (issue #192): the in-place encode
    contract is one code path, not one per caller. Size IS a gate here even
    though the engine already refused a grown encode - this is the last code
    before a file enters the library, and a bug upstream must not be able to
    make the library bigger.

    A swap failure never loses the source: `replace.swap` renames the original
    back when the second rename fails, and recovery handles a crash. A DECLINED
    swap clears the encode row's output_file (issue #232): the encode is
    discarded, so the row must not point at a path that is about to vanish -
    that lie is what made `doctor` report every in-place encode as vanished.
    In place (`in_place=True`), while the source stands the refused encode is
    also removed from the run's working folder at once and a staging file is
    discarded (issue #915), so it does not hold space back from the films
    after it; an encode whose source vanished is left alone, and a staging
    file stays beside the source for `recover`, because it may be the last
    copy. In the two-folder `--replace` form (`in_place=False`) a declined
    swap keeps the output and any staging copy: the caller settles the output
    per file, and a staging copy after a refused swap stays beside the source
    for `recover`. A swap is also declined when the caller reports a
    verification finding (the `error` argument): the source is never touched.

    Args:
        connection: The database connection, or None for a stateless run (the
            swap still happens, but no ledger row is written).
        source: The library file the output replaces.
        output: The verified encoded file.
        encode_id: The encode row the caller just wrote (None: stateless).
        error: A non-fatal verification finding from the encode (e.g. issue
            #240's 1:1 check, where the artifact itself is fine but tracks
            were lost). The swap is declined, the source is never touched,
            and in place the refused artifact is discarded at once while the
            source stands (issue #915).
        input_size: The source's size in the run identity (issue #436), when
            the caller carries one. A source whose size or mtime differs at
            swap time declines the swap (issue #585).
        input_mtime: The source's mtime in the run identity (issue #436).
            Compared strictly, like `engine.identity.ensure_unchanged`; the
            1 s tolerance in `db.py` belongs to the plan cache's fingerprint,
            a different mechanism.
        on_placed: Called once the output stands in the source's path. What
            follows can still raise (the ledger write), which says nothing
            about the encode any more.
        in_place: False by default, the safe mode: `stage` copies the output
            and a declined swap keeps it (the two-folder `--replace` form
            relies on its own per-file cleanup to settle the encode). True
            when `output` lies in the in-place run's own working folder
            inside the library: `stage` may rename it into place, and a
            refused output is removed at once while the source stands (issue
            #915).

    Returns:
        SwapOutcome: What happened (replaced / declined, and why).
    """
    unfit = _why_unfit(source, error, input_size, input_mtime)
    if unfit is not None:
        # the encode row is corrected like any declined swap (issue #232): the
        # artifact is discarded (in place, removed at once while the source
        # stands) and the row must stop pointing at the vanishing path
        log_error(f"Not replacing '{source.name}': {unfit}")
        _encode_discarded(connection, encode_id, unfit)
        if in_place:
            discard_refused_output(source, output)
        return SwapOutcome(replaced=False, reason=unfit)
    size_before = source.stat().st_size
    size_after = output.stat().st_size
    if size_after >= size_before:
        reason = f"the output is not smaller ({size_before} -> {size_after} bytes)"
        log_error(f"Not replacing '{source.name}': {reason}")
        _encode_discarded(connection, encode_id, reason)
        if in_place:
            discard_refused_output(source, output)
        return SwapOutcome(replaced=False, reason=reason)
    staged: Path | None = None
    try:
        staged = stage_for_swap(output, source, move=in_place)
        retained = swap_into_library(source, staged)
    except SwapError as error:
        log_error(f"Not replacing '{source.name}': {error}")
        _encode_discarded(connection, encode_id, str(error))
        if in_place:
            discard_refused_output(source, output, staged)
        return SwapOutcome(replaced=False, reason=str(error))
    if on_placed is not None:
        on_placed()
    if connection is not None:
        db.add_retained(
            connection,
            source,
            retained,
            encode_id if encode_id is not None else _latest_encode_id(connection, source),
            size_before,
            size_after,
        )
        try:
            _record_swapped_in_file(connection, source)
        except (OSError, sqlite3.Error) as e:
            # the swap stands; without the row the file is only queued once more
            log_error(f"Recording '{source.name}' after the swap failed: {e}")
    output.unlink(missing_ok=True)
    return SwapOutcome(
        replaced=True,
        retained_path=retained,
        size_before=size_before,
        size_after=size_after,
    )


def _record_swapped_in_file(connection: sqlite3.Connection, source: Path) -> None:
    """Rewrites the files row for the output a swap has just placed (issue #780).

    Until then the row describes the original, so the watcher would take the
    output for a new arrival. It is probed as a scan would probe it and marked
    `from_swap` so `db.is_swapped_in` can recognise this row as the swap's
    output rather than a later scan of changed bytes (issue #1037). The name
    and the category stay: the swap does not know the scan root.

    Args:
        connection: The database connection.
        source: The library file the output replaced.
    """
    movie = source.resolve()
    data, error = process_movie(movie, movie.parent, load_config(), settled=True)
    if data is None:
        log_error(f"Recording '{movie.name}' after the swap failed: {error}")
        return
    with db.shared_write(connection):
        row = db.get_file_by_path(connection, movie)
        if row is not None:
            data["name"], data["category"] = row["name"], row["category"]
        db.upsert_file(connection, movie_record_from_data(movie, data), from_swap=True)


def _encode_discarded(
    connection: sqlite3.Connection | None,
    encode_id: int | None,
    reason: str | None = None,
) -> None:
    """Records that a written encode's artifact was discarded (issue #232).

    A declined swap discards the encode: in place, while the source stands,
    it is removed from the run's working folder at once (issue #915), so the
    row written a moment earlier must not point at that vanishing path. With
    the source gone, a staged copy stays beside it for recovery, while the
    row still records the discard. Either way, without the correction `doctor`
    reports a vanished output for a swap that was REFUSED - the healthy case.

    The decline's reason rides the row's outcome (issue #625): a discarded
    encode is a measured attempt whose result was thrown away, and the operator
    sees WHY nothing was reclaimed.

    Args:
        connection: The database connection, or None for a stateless run.
        encode_id: The encode row to correct (None: nothing to correct).
        reason: The decline's reason (why the artifact was discarded).
    """
    if connection is None or encode_id is None:
        return
    db.set_encode_output(connection, encode_id, None, reason)


def _latest_encode_id(connection: sqlite3.Connection, source: Path) -> int | None:
    """Returns the encode id that most recently superseded a source.

    The ledger row points at the encode it replaced, so the operator can trace
    a retained original back to the decision that produced its replacement.

    Args:
        connection: The database connection.
        source: The library file.

    Returns:
        int | None: The newest encode's id, or None when the file has no row.
    """
    row = connection.execute("SELECT id FROM files WHERE path = ?", (str(source),)).fetchone()
    if row is None:
        return None
    latest = db.get_latest_encode(connection, int(row["id"]))
    return int(latest["id"]) if latest is not None else None


def ensure_file_row(connection: sqlite3.Connection, movie: Path) -> int:
    """Returns the file id for the movie, storing a minimal row if needed.

    Args:
        connection: The database connection.
        movie (Path): The movie file.

    Returns:
        int: The file id.

    Raises:
        RuntimeError: The file's path is not valid UTF-8, so the database
            cannot hold its row.
    """
    if not db.is_storable_path(movie):
        raise RuntimeError(db.unstorable_message(movie))
    movie = movie.resolve()
    file_row = db.get_file_by_path(connection, movie)
    if file_row is not None:
        return int(file_row["id"])
    record = MovieRecord(
        path=movie,
        mtime=movie.stat().st_mtime,
        size=movie.stat().st_size,
        name=movie.stem,
        category=movie.parent.name,
    )
    return db.upsert_file(connection, record)


def derive_generation(connection: sqlite3.Connection, movie: Path, size: int | None = None) -> int:
    """Determines the generation of a movie by its encode ancestry.

    The encodes table chains generations via output_file: a row's
    output_file is the path of the file it produced. When the movie's path
    appears as a previous row's output_file AND that row's recorded output
    is the size the file carries now (the identity rule, issue #647 - only
    an applied row counts), the movie IS that encode's output - generation
    N+1. A file with no ancestry is generation 1.

    Args:
        connection: The database connection.
        movie (Path): The movie file to classify.
        size (int | None): The file's size as the encode read it (the run
            identity), when the caller has it; None stats the file, and a
            vanished file has no ancestry (generation 1).

    Returns:
        int: The generation number (>= 1).
    """
    path_str = str(movie.resolve())
    if size is None:
        try:
            size = movie.stat().st_size
        except OSError:
            return 1
    # the identity rule (issue #647): a path claim counts as ancestry only
    # when the row's recorded output is the file the path now carries - a
    # restored original is generation 1 again, and its re-encode starts a
    # fresh chain instead of writing a false link
    row = db.latest_ancestry(connection, path_str, size)
    if row is not None:
        return int(row["generation"]) + 1
    return 1


def record_plan(
    connection: sqlite3.Connection, movie: Path, result: QualityResult, config: Conf
) -> int | None:
    """Persists a plan decision for one movie (the encode-path "quicksave").

    Stores the LATEST decision per file (upsert): the chosen CRF with its
    sample-based VMAF, or the skip verdict. A measured decision
    short-circuits a later encode's probing when the fingerprint matches.

    Args:
        connection: The database connection.
        movie (Path): The input movie file.
        result (QualityResult): The plan's engine result.
        config (Conf): The config settings.

    Returns:
        int | None: The plan row id, or None when the movie has no file
        row yet (plans are keyed by the scanned library; an unscanned
        movie's plan is not reusable anyway).
    """
    # the row of a link's target, as every scan stores it
    row = db.get_file_by_path(connection, movie.resolve())
    if row is None:
        db.clear_failure(connection, movie, planned=True)
        return None
    stat = movie.stat()
    run_mtime = getattr(result, "input_mtime", None)
    if (result.input_size and stat.st_size != result.input_size) or (
        run_mtime is not None and stat.st_mtime != run_mtime
    ):
        # the file changed between deciding and recording (replace while
        # planning): storing the plan would pin the NEW fingerprint to the
        # OLD probes - a verdict about bytes that no longer exist. Loud
        # abort (issue #436, criterion 3; the pre-#436 size branch returned
        # None silently - a silent None reads as "nothing to record", and
        # the callers already report a RuntimeError per file). The getattr
        # keeps the duck-typed results the tests build (no field) on that
        # older behavior.
        if run_mtime is not None:
            raise RuntimeError(
                f"Not recording the plan for '{movie.name}': the file changed "
                "while the run was deciding it - the verdict is about bytes "
                "that no longer exist; the file is re-decided on the next run"
            )
        return None
    # the fingerprint stores the EFFECTIVE decision inputs. The result is
    # the single source of truth for all of them (the engine's plan-reuse
    # lookup matches on exactly this fingerprint)
    encoder = result.encoder or config.handbrake_encoder
    # the plan fingerprint keys on the PROBE preset (issue #22 decision): a
    # stored plan is a probe result, its CRF depends on the probe preset
    # only - the plans.encoder_preset column holds the probe preset
    probe_preset = (
        result.probe_encoder_preset or result.encoder_preset or DEFAULT_PROBE_ENCODER_PRESET
    )
    if run_mtime is None:
        # a duck-typed result without the #436 field (the tests' SimpleNamespace
        # fakes): the commit-time stat is the only identity available
        run_mtime = stat.st_mtime
    # the language filters the decision was made under (issue #778): the
    # result carries them when the engine was given them; a duck-typed result
    # or a gate skip falls back to the config in effect
    audio_languages = getattr(result, "audio_languages", None)
    if audio_languages is None:
        audio_languages = getattr(config, "handbrake_audio_languages", [])
    subtitle_languages = getattr(result, "subtitle_languages", None)
    if subtitle_languages is None:
        subtitle_languages = getattr(config, "handbrake_subtitle_languages", [])
    plan_id = db.save_plan(
        connection,
        row["id"],
        result.chosen_crf,
        result.achieved_vmaf,
        result.crop,
        result.probes,
        result.skipped_reason,
        # on a plan result, output_size IS the size estimate (a plan never
        # writes a file); the estimate is the UI's prediction number. A skip
        # has no conversion prediction (issue #946): its tested size lives in
        # tested_size, never the source size it reports as output_size.
        result.output_size if result.success else None,
        # the fingerprint's identity is the RUN-START capture (issue #436):
        # the commit-time stat is only the change-gate comparison above, never
        # what the row claims the probes were taken from
        run_mtime,
        stat.st_size,
        encoder,
        probe_preset,
        result.target_vmaf,
        result.crf_range[0],
        result.crf_range[1],
        result.sample_count,
        result.sample_seconds,
        result.crop_sample_count,
        result.vmaf_statistic,
        result.vmaf_recipe or "",
        result.min_saving_percent,
        tested_size=None if result.success else getattr(result, "tested_size", None),
        audio_languages=audio_languages,
        subtitle_languages=subtitle_languages,
    )
    # the record first: a kill in between leaves the failure listed
    db.clear_failure(connection, movie, planned=True)
    return plan_id


def save_encode(
    connection: sqlite3.Connection,
    movie: Path,
    preset: str,
    encoder: str,
    input_size: int,
    output_size: int,
    chosen_crf: int | None = None,
    achieved_vmaf: float | None = None,
    encoder_preset: str | None = None,
    probe_encoder_preset: str | None = None,
    encode_seconds: float | None = None,
    probe_count: int | None = None,
    probe_seconds: float | None = None,
    hdr: bool | None = None,
    source_width: int | None = None,
    source_height: int | None = None,
    source_codec: str | None = None,
    source_bit_depth: int | None = None,
    source_duration: float | None = None,
    tool_versions: str | None = None,
    input_bitrate: float | None = None,
    output_bitrate: float | None = None,
    source_file: str | None = None,
    output_file: str | None = None,
    generation: int | None = None,
    crf_source: str | None = None,
    plan_created_at: str | None = None,
    outcome: str = "applied",
    outcome_reason: str | None = None,
    crop: tuple[int, int, int, int] | None = None,
    probes: list | None = None,
    target_vmaf: float | None = None,
) -> int:
    """Stores an encode record for the given movie in the database.

    Args:
        connection: The database connection.
        movie (Path): The input movie file.
        preset (str): The preset (or quality target) used.
        encoder (str): The encoder used.
        input_size (int): Input size in bytes.
        output_size (int): Output size in bytes.
        chosen_crf (int | None): The CRF chosen by the quality search, if any.
        achieved_vmaf (float | None): The VMAF measured at the chosen CRF.
        encoder_preset (str | None): The FINAL encode's speed preset (an
            output setting, issue #22).
        probe_encoder_preset (str | None): The PROBE's speed preset (a
            measurement setting, issue #22).
        encode_seconds (float | None): Wall time of the encode (benchmark).
        probe_count (int | None): Number of probes in the search (benchmark).
        probe_seconds (float | None): Wall time of the probing (benchmark).
        hdr (bool | None): Whether the source was HDR (benchmark).
        source_width (int | None): Source resolution snapshot (benchmark).
        source_height (int | None): Source resolution snapshot (benchmark).
        source_codec (str | None): Source codec snapshot (benchmark).
        source_bit_depth (int | None): Source bit depth snapshot (issue #234).
        source_duration (float | None): Source duration snapshot (benchmark).
        tool_versions (str | None): Tool version string (benchmark).
        input_bitrate (float | None): Source bitrate in MBit/s (drift data).
        output_bitrate (float | None): Encode bitrate in MBit/s (drift data).
        source_file (str | None): The input path (provenance).
        output_file (str | None): The output path (generation chain link).
        generation (int | None): Derived when None (ancestry lookup).
        crf_source (str | None): Provenance of the CRF decision: 'plan'
            when reused from a stored plan, 'probe' when measured now.
        plan_created_at (str | None): When the trusted plan was probed
            ('plan' provenance only).
        outcome (str): What the artifact became (see db.add_encode).
        outcome_reason (str | None): Why, unless it was applied.
        crop (tuple | None): The black bars removed (see db.add_encode).
        probes (list | None): The search's sample probes.
        target_vmaf (float | None): The quality target of the search.
    """
    file_id = ensure_file_row(connection, movie)
    saved_percent = round((1 - output_size / input_size) * 100, 2) if input_size else 0.0
    if generation is None:
        # the identity input is the size the encode actually READ (the run
        # identity), not a fresh stat: the row is written before the swap,
        # and a source that vanished or changed during a multi-hour encode
        # must reach the swap's own "source changed" decline, not crash here
        # (issue #647, round 5)
        generation = derive_generation(connection, movie, size=input_size)
    return db.add_encode(
        connection,
        file_id,
        preset,
        encoder,
        input_size,
        output_size,
        saved_percent,
        chosen_crf=chosen_crf,
        achieved_vmaf=achieved_vmaf,
        encoder_preset=encoder_preset,
        probe_encoder_preset=probe_encoder_preset,
        encode_seconds=encode_seconds,
        probe_count=probe_count,
        probe_seconds=probe_seconds,
        hdr=hdr,
        source_width=source_width,
        source_height=source_height,
        source_codec=source_codec,
        source_bit_depth=source_bit_depth,
        source_duration=source_duration,
        tool_versions=tool_versions,
        input_bitrate=input_bitrate,
        output_bitrate=output_bitrate,
        source_file=source_file,
        output_file=output_file,
        generation=generation,
        crf_source=crf_source,
        plan_created_at=plan_created_at,
        outcome=outcome,
        outcome_reason=outcome_reason,
        crop=crop,
        probes=probes,
        target_vmaf=target_vmaf,
    )


def save_skip(
    connection: sqlite3.Connection,
    movie: Path,
    reason: str,
    chosen_crf: int | None = None,
    achieved_vmaf: float | None = None,
    encode_fingerprint: str | None = None,
) -> None:
    """Stores a skip record for the given movie in the database.

    The skip keeps its evidence (the best CRF and the VMAF measured there),
    so a later run can recognize 'already probed at the floor and failed'
    instead of re-deriving the same verdict.

    Args:
        connection: The database connection.
        movie (Path): The input movie file.
        reason (str): Why the movie was skipped.
        chosen_crf (int | None): The best CRF the search reached.
        achieved_vmaf (float | None): The VMAF measured there.
        encode_fingerprint (str | None): What the finished encode was made
            from and with, when its size was the reason.
    """
    file_id = ensure_file_row(connection, movie)
    db.add_skip(connection, file_id, reason, chosen_crf, achieved_vmaf, encode_fingerprint)
    db.clear_failure(connection, movie)


def library_root_of(roots: list[Path]) -> Path:
    """Returns the folder an output folder mirrors for these scanned roots.

    The deepest folder holding every root, so each library file keeps a
    distinct relative path below it (issue #775): the one root in the
    container, the common parent of several roots. A root is a folder by its
    role, even one that does not exist yet (the watcher creates missing
    roots after boot); only an existing FILE (a single-file job) stands for
    its own folder.

    Args:
        roots (list[Path]): The allowed roots, or an encode payload's paths.

    Returns:
        Path: The resolved common folder.

    Raises:
        ValueError: No roots, or roots with no common folder (Windows drives).
    """
    folders = [str(root.parent.resolve() if root.is_file() else root.resolve()) for root in roots]
    return Path(os.path.commonpath(folders))


class TargetUnreadable(ValueError):
    """The system refuses to look at an output path: a failure, not a rule."""


@dataclass(frozen=True)
class MirroredLayout:
    """Where encodes land in an output folder (issues #775, #837).

    The resident jobs and the CLI's two-folder mode use the same layout.

    The output folder mirrors the library (the maintainer's decision):
    `/media/A/x.mkv` encodes to `/output/A/x.mkv`, so two library files with
    the same name never share one output path - a shared path let the second
    encode overwrite the first, and its not-smaller unlink delete it. The
    layout is relative to the roots' common folder; what a target must never
    touch is the scanned roots themselves, so `/mnt/user/out` beside the
    roots `/mnt/user/movies` and `/mnt/user/tv` is a valid output folder.

    Attributes:
        output_dir (Path): The output folder ($SHRINKRAY_WATCH_OUTPUT, or the
            CLI's output directory).
        library_root (Path): The resolved folder the layout is relative to.
        roots (tuple[Path, ...]): The resolved scanned roots: folders, or
            the file a single-file job names.
        linked (dict[Path, Path]): Movies whose file lies outside the library,
            mapped to the path below library_root that leads to them
            (`engine.scan.linked_sources`). Only the CLI has them: a resident
            job refuses such a file.
    """

    output_dir: Path
    library_root: Path
    roots: tuple[Path, ...]
    linked: dict[Path, Path] = field(default_factory=dict)

    @classmethod
    def of(
        cls, output_dir: Path, roots: list[Path], linked: dict[Path, Path] | None = None
    ) -> MirroredLayout:
        """Builds the layout for an output folder and the scanned roots.

        Args:
            output_dir (Path): The output folder.
            roots (list[Path]): The scanned roots (see library_root_of).
            linked (dict[Path, Path] | None): The linked movies' places.

        Returns:
            MirroredLayout: The layout.

        Raises:
            ValueError: The roots share no common folder.
        """
        return cls(
            output_dir,
            library_root_of(roots),
            tuple(root.resolve() for root in roots),
            linked or {},
        )

    def target(self, movie: Path) -> Path:
        """Returns the output path of a movie.

        The movie's FOLDER is resolved (the allowed roots are realpaths, so
        a lexical comparison would refuse a library reached through a
        symlink); its name is kept, so a symlinked file maps to its own
        path, not its target's.

        Args:
            movie (Path): The source file.

        Returns:
            Path: `output_dir / <the movie's path below library_root>`.

        Raises:
            TargetUnreadable: The target cannot be inspected.
            ValueError: The movie's folder is not inside library_root (and the
                movie is not a linked one), the target folder resolves outside
                output_dir (a symlinked subfolder would carry the write
                elsewhere), the target itself is a symbolic link or a
                hard-linked file (the same, one level lower), or the target
                lies inside a scanned root (an output folder overlapping the
                library).
        """
        place = self.linked.get(movie)
        if place is None:
            folder = movie.parent.resolve()
            if not folder.is_relative_to(self.library_root):
                raise ValueError(f"'{movie}' is not inside the library root '{self.library_root}'")
            place = folder.relative_to(self.library_root) / movie.name
        target = self.output_dir / place
        try:
            target_folder = target.parent.resolve()
            contained = target_folder.is_relative_to(self.output_dir.resolve())
        except RuntimeError as error:  # a loop of links, before Python 3.13
            raise TargetUnreadable(
                f"the output path '{target}' cannot be inspected: {error}"
            ) from error
        if not contained:
            raise ValueError(f"the output path '{target}' resolves outside '{self.output_dir}'")
        # the engine writes straight to its output path, so an existing link
        # at the target name would carry the write to whatever it points at -
        # possibly another source (invariants 1 and 3). os.lstat, not
        # Path.is_symlink: before Python 3.14 pathlib raises PermissionError
        # for an unsearchable folder, which must stay a per-file refusal
        try:
            entry = os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            entry = None
        except OSError as error:
            raise TargetUnreadable(
                f"the output path '{target}' cannot be inspected: {error}"
            ) from error
        if entry is not None and stat.S_ISLNK(entry.st_mode):
            raise ValueError(f"the output path '{target}' is a symbolic link")
        if (
            entry is not None
            and stat.S_ISREG(entry.st_mode)
            and entry.st_nlink > 1
            and not _is_half_published(target, entry)
        ):
            # a hard link shares the inode, so the write would truncate the
            # linked file too
            raise ValueError(f"the output path '{target}' is a hard link ({entry.st_nlink} names)")
        if entry is not None:
            # a source that vanished or cannot be read since it was listed is
            # a per-file refusal like the others, never an exception that
            # fails the whole job (round 36)
            try:
                source = os.stat(movie)
            except OSError as error:
                raise ValueError(f"the source '{movie}' cannot be inspected: {error}") from error
        if entry is not None and os.path.samestat(entry, source):
            # the output folder is the library under another mount (a bind
            # mount or a second share of one folder): the path differs, the
            # file is the source itself, which the encode would truncate and
            # a not-smaller result unlink
            raise ValueError(f"the output path '{target}' is the source file itself")
        for root in self.roots:
            # an output path inside a scanned root can be the source itself
            # or ANOTHER source, which the encode would overwrite and a
            # not-smaller result unlink (invariant 1); a single-file root
            # covers only that file
            inside = (
                target_folder / target.name == root
                if root.is_file()
                else (target_folder.is_relative_to(root))
            )
            if inside:
                raise ValueError(f"the output path '{target}' lies inside the library '{root}'")
        return target


# a mirrored encode writes '.shrinkray-partial-<hash><suffix>' beside its output
# and moves it onto the output name only once recorded (issue #775): a name in
# ShrinkRay's own namespace, so an interrupted partial is never confused with
# a file at the output name, which is never removed
PARTIAL_OUTPUT_PREFIX = ".shrinkray-partial-"

# `<output name>.shrinkray-kept`: a finished encode whose source is gone
# (settle_partial)
KEPT_SUFFIX = ".shrinkray-kept"


def partial_output_path(target: Path) -> Path:
    """The name a mirrored encode writes before its output is recorded.

    A fixed-length name derived from the output name: unique per output in
    its folder, and never longer than any filesystem's name limit, however
    long the output name is (a name built on the output's own stem was 18
    characters longer and could exceed the limit the output fits).

    Args:
        target (Path): The mirrored output path.

    Returns:
        Path: `.shrinkray-partial-<16 hex digits><suffix>` beside `target`.
    """
    return target.with_name(f"{PARTIAL_OUTPUT_PREFIX}{_name_digest(target)}{target.suffix}")


def _name_digest(target: Path) -> str:
    """16 hex digits that stand for an output name of any length."""
    return hashlib.sha256(os.fsencode(target.name)).hexdigest()[:16]


def _is_half_published(target: Path, entry: os.stat_result) -> bool:
    """Whether the second name of the file at `target` is its own partial name.

    `publish_output` links the finished output to its name and then drops the
    partial name; a kill in between leaves both. The next encode of this
    output removes the partial name (clear_stale_partial), or the next run that
    comes to the file (clear_interrupted).

    Args:
        target (Path): The mirrored output path.
        entry (os.stat_result): The file's status there.

    Returns:
        bool: True when the file has these two names and no other.
    """
    try:
        partial = os.lstat(partial_output_path(target))
    except OSError:
        return False
    return entry.st_nlink == 2 and os.path.samestat(partial, entry)


# why an encode counts as discarded until it stands at its mirrored output path
ENDED_BEFORE_OUTPUT = "the run ended before the encode was recorded at its output path"


def _complete_killed_run(
    connection: sqlite3.Connection, layout: MirroredLayout, movie: Path
) -> None:
    """Completes the row of a run killed between its move and the record of it.

    That row still says that the run ended first. The move keeps a file's time
    and the row says when its encode was written, so the file at the output path
    is that encode when it has the size and was last written in that time.
    Another run's encode with the same settings has the same size, but not the
    time. The row of an encode that is just being moved looks the same;
    completing it twice changes nothing.

    Args:
        connection (sqlite3.Connection): The database connection.
        layout (MirroredLayout): Where the run's outputs land.
        movie (Path): The source file.
    """
    file_row = db.get_file_by_path(connection, movie)
    row = None if file_row is None else db.get_latest_encode(connection, int(file_row["id"]))
    if row is None or row["outcome_reason"] != ENDED_BEFORE_OUTPUT:
        return
    try:
        target = layout.target(movie)
        found = os.lstat(target)
    except (OSError, ValueError):
        return  # not there, or no run writes there
    recorded_at = datetime.fromisoformat(row["encoded_at"]).replace(tzinfo=timezone.utc)
    written = found.st_mtime - recorded_at.timestamp()
    # up to a minute later, because a file server's clock can be ahead; no other
    # run writes here that soon, it has to wait for the killed run's lock
    in_time = -(row["encode_seconds"] or 0) <= written <= 60
    if in_time and found.st_size == int(row["output_size"]):
        db.complete_encode(connection, int(row["id"]), str(target.resolve()))


def _recorded_encode(
    connection: sqlite3.Connection, movie: Path, target: Path
) -> sqlite3.Row | None:
    """The encode of `movie` that produced the file at `target`, if one did.

    The latest encode counts by its size alone (`has_output_for_latest_encode`),
    because its recorded path differs after the output folder moved. A later
    skip or discarded attempt does not make the file somebody else's, so an
    earlier encode counts too, when it recorded this very path.

    Args:
        connection (sqlite3.Connection): The database connection.
        movie (Path): The source file.
        target (Path): Its mirrored output path.

    Returns:
        sqlite3.Row | None: The encode's row, or None when the file at
            `target` is not an encode of `movie`.
    """
    file_row = db.get_file_by_path(connection, movie)
    if file_row is None:
        return None
    file_id = int(file_row["id"])
    if db.has_output_for_latest_encode(connection, file_id, target):
        return db.get_latest_encode(connection, file_id)
    try:
        encode = db.latest_ancestry(connection, str(target.resolve()), target.stat().st_size)
    except OSError:
        return None
    return encode if encode is not None and int(encode["file_id"]) == file_id else None


class TargetOccupied(Exception):
    """The mirrored output path holds a file this job must not write over."""


class PartialStuck(TargetOccupied):
    """What an interrupted run left in the output's place cannot be removed."""


def _source_change(encode: sqlite3.Row, movie: Path) -> str | None:
    """How the source differs from the one an encode was made from.

    Args:
        encode (sqlite3.Row): The encode's row.
        movie (Path): The source file.

    Returns:
        str | None: "<now> bytes now, <then> when encoded", or None when the
            size is the encoded one or cannot be read.
    """
    try:
        now = movie.stat().st_size
    except OSError:
        return None
    if int(encode["input_size"]) == now:
        return None
    return f"{now} bytes now, {int(encode['input_size'])} when encoded"


def occupied_reason(connection: sqlite3.Connection | None, movie: Path, target: Path) -> str | None:
    """Why an encode must not write `target`, or None (issues #775, #837).

    This movie's own finished output was filtered out before, so a file at
    `target` is either one matching a recorded encode of this movie that
    the finished check did not accept, or one ShrinkRay never wrote (a
    user's copy, another source under a second mount, a two-folder CLI run).
    Both are kept: an encode never writes over or removes a file at its
    output name, and deleting an output the operator may keep is never
    implicit (invariant 3).

    Args:
        connection (sqlite3.Connection | None): The database connection, or
            None for a stateless run, which cannot tell whose file it is.
        movie (Path): The source file.
        target (Path): Its mirrored output path.

    Returns:
        str | None: The skip reason, or None when `target` is free.
    """
    if target.name.startswith(PARTIAL_OUTPUT_PREFIX):
        return (
            f"the output name '{target.name}' is in ShrinkRay's own "
            f"'{PARTIAL_OUTPUT_PREFIX}' namespace; rename the source to encode it"
        )
    if not os.path.lexists(target):
        return None
    if connection is None:
        return (
            f"the output path '{target}' already holds a file; it is kept, never "
            "overwritten - remove it to have the file re-encoded"
        )
    encode = _recorded_encode(connection, movie, target)
    if encode is not None:
        changed = _source_change(encode, movie)
        if changed is not None:
            # the source was replaced since its encode (#775 round 26): the
            # earlier output is still never written over, and the skip says
            # why the file is not re-decided
            return (
                f"the source changed since its encode ({changed}); its earlier output "
                f"at '{target}' is kept, never overwritten - remove it to have the "
                "file re-encoded"
            )
        return (
            f"the output path '{target}' holds a file matching this file's recorded "
            f"encode (recorded at '{encode['output_file'] or target}') that this run "
            "did not accept as finished; it is kept, never overwritten"
        )
    return (
        f"the output path '{target}' already holds a file that is not "
        "this file's recorded output; it is never overwritten"
    )


def output_slots(output_dir: Path, target: Path) -> list[Path]:
    """The folders an encode into an output folder holds (issue #837).

    The output folder keeps two runs into it apart. The folder the file lands
    in is the one every writer of that file shares: `encode lib out` and
    `encode lib/A/x.mkv out/A` name different output folders and write the same
    `out/A/x.mkv`, under the same partial name.

    Args:
        output_dir (Path): The run's output folder.
        target (Path): The output path below it.

    Returns:
        list[Path]: The resolved folders, each once, in one order for all runs.
    """
    return sorted({output_dir.resolve(), target.parent.resolve()})


@contextlib.contextmanager
def removing_empty_folders(output_dir: Path, target: Path) -> Iterator[None]:
    """Removes the folders made for `target` meanwhile, unless they are in use.

    Taking the slot of the folder a file lands in creates it. A file that is
    then skipped, or swapped into the library, leaves nothing there.

    Args:
        output_dir (Path): The run's output folder, which always stays.
        target (Path): The output path below it.

    Yields:
        None: The body takes and releases the slots.
    """
    missing = [
        folder
        for folder in target.parents
        if folder != output_dir
        and folder.is_relative_to(output_dir)
        and not os.path.lexists(folder)
    ]
    try:
        yield
    finally:
        for folder in missing:  # the deepest first
            try:
                folder.rmdir()
            except FileNotFoundError:
                continue  # it was never made, its parent may have been
            except OSError:
                break  # it holds a file


def _is_recorded_output(
    connection: sqlite3.Connection | None, movie: Path, target: Path
) -> bool | None:
    """Asks the database whether the file at `target` is an encode of `movie`.

    Args:
        connection (sqlite3.Connection | None): The database connection, or
            None for a stateless run.
        movie (Path): The source file.
        target (Path): The output path; a file stands there.

    Returns:
        bool | None: True for a recorded encode of `movie`, False for a file
            the database knows as something else, None when it does not know
            the file.

    Raises:
        OSError: The file at `target` cannot be read.
    """
    if connection is None:
        return None
    real = target.resolve()
    encode = db.latest_ancestry(connection, str(real), real.stat().st_size)
    if encode is not None:
        source = db.get_file_by_path(connection, movie)
        return source is not None and encode["file_id"] == source["id"]
    return None if db.get_file_by_path(connection, real) is None else False


def _overwrite_refusal(
    connection: sqlite3.Connection | None,
    movie: Path,
    target: Path,
) -> str | None:
    """Why `--overwrite` must keep the file at `target` where it is, or None.

    `--overwrite` re-encodes this movie's earlier output. An earlier output is
    AV1, since ShrinkRay writes nothing else, and has the source's running
    time. That is a likeness, not a proof: an in-place encode is the library
    file itself, and two episodes can be equally long. So a file that passes
    here without being recorded is set aside, never replaced (publish_output).

    Args:
        connection (sqlite3.Connection | None): The database connection, or
            None for a stateless run.
        movie (Path): The source file.
        target (Path): The output path.

    Returns:
        str | None: The reason, or None when the path is free or holds what
            can be this movie's earlier output.
    """
    from shrinkray.engine.pipeline import durations_match

    if not os.path.lexists(target):
        return None
    try:
        video = get_video_stream(run_ffprobe(target).get("streams", []))
        recorded = _is_recorded_output(connection, movie, target)
    except (RuntimeError, OSError) as e:
        found = f"a file that cannot be read ({e})"
    else:
        codec = video.get("codec_name") if video else None
        if codec != "av1":
            found = f"a file ShrinkRay did not write (video codec: {codec or 'none'})"
        elif recorded:
            return None
        elif recorded is False:
            found = "a file the database knows as another one"
        elif probe_duration(target) is None or probe_duration(movie) is None:
            found = "a file whose running time could not be compared with the source's"
        elif not durations_match(movie, target):
            found = "a file with another running time than the source"
        else:
            aside = retained_path_for(target)
            try:
                aside.lstat()
            except FileNotFoundError:
                return None
            except OSError as e:  # the longer name does not fit, for one
                found = (
                    "a file that is not recorded as this file's encode and cannot be set "
                    f"aside as '{aside.name}' ({e.strerror})"
                )
            else:
                return (
                    f"the output path '{target}' holds a file that is not recorded as this "
                    f"file's encode, and the one an earlier run set aside, '{aside.name}', is "
                    "still there - move or delete that one to have the file encoded again"
                )
    return (
        f"the output path '{target}' holds {found}; it is kept, also with "
        "--overwrite - move it away to have the file encoded there"
    )


def _replace_output(
    connection: sqlite3.Connection | None,
    movie: Path,
    partial: Path,
    target: Path,
) -> None:
    """Puts an encode in the place of the earlier output at `target`.

    A recorded encode of `movie` is replaced. Any other file is renamed aside
    as `<name>.shrinkray-original`, as the in-place swap does with a source.
    The encode takes the swap's staging name first: when a kill or a refused
    rename leaves `target` empty, the next run that takes the folder puts the
    file back (`replace.recover`).

    Args:
        connection (sqlite3.Connection | None): The database connection, or
            None for a stateless run.
        movie (Path): The source file.
        partial (Path): The encode's partial name.
        target (Path): The mirrored output path; a file stands there.

    Raises:
        OSError: A move failed; the file at `target` is where it was.
        SwapError: The same from the move aside, or the file could not be put
            back either; the message then says where it is.
    """
    if _is_recorded_output(connection, movie, target):
        os.replace(partial, target)
        return
    size_before, size_after = target.stat().st_size, partial.stat().st_size
    staged = staging_path_for(target)
    os.replace(partial, staged)
    try:
        retained = swap_into_library(target, staged)
    except SwapError:
        if os.path.lexists(target):
            os.replace(staged, partial)
        else:
            # the recovery needs the staging name to put the file back, and
            # then deletes it; the encode can be the last copy (settle_partial)
            try:
                os.link(staged, partial)
            except OSError as e:
                log_error(
                    f"The encode of '{movie.name}' stays at '{staged}' ({e}): "
                    "move it away, the next run that comes to this folder deletes it"
                )
        raise
    log(
        f"The earlier file at '{target}' is kept as '{retained.name}': nothing proves that "
        f"it was an encode of '{movie.name}'; delete it once you do not need it"
    )
    if connection is not None:
        # the output directory may be relative; the ledger is read from anywhere
        db.add_retained(
            connection, target.resolve(), retained.resolve(), None, size_before, size_after
        )


def claim_target(
    connection: sqlite3.Connection | None,
    movie: Path,
    target: Path,
    *,
    overwrite: bool,
) -> None:
    """Prepares `target`'s partial name for this encode, under the slot (issue #775).

    Runs inside `guard_encodes`, so nothing another encoder writes into the
    output folder is classified as debris (engine/AGENTS.md: the slot before
    the debris filter). The output name is checked again (a file may have
    appeared while the search ran) and a partial an interrupted run left
    under ShrinkRay's own partial name is removed.

    Args:
        connection (sqlite3.Connection | None): The database connection, or None
            for a stateless run.
        movie (Path): The source file.
        target (Path): Its mirrored output path.
        overwrite (bool): The explicit opt-in to replace an earlier output.

    Raises:
        TargetOccupied: `target` holds a file this job must not replace.
        PartialStuck: The stale partial cannot be removed.
    """
    reason = (_overwrite_refusal if overwrite else occupied_reason)(connection, movie, target)
    if reason is not None:
        raise TargetOccupied(reason)
    clear_stale_partial(movie, target)


def clear_stale_partial(movie: Path, target: Path) -> None:
    """Removes the partial an interrupted run left for `target`, under the slot.

    The source can have gone since the run listed its files. Then the partial
    can be a whole encode, and the last copy: it stays. The deterministic
    subtitle-flags temporary file beside it is only a remux copy of that
    encode, never the last copy, so it is removed even when the source is gone
    (and a flags-temp-only leftover never blocks the target).

    Args:
        movie (Path): The source file.
        target (Path): The mirrored output path.

    Raises:
        TargetOccupied: The source is gone, so the partial stays.
        PartialStuck: The stale partial cannot be removed.
    """
    partial = partial_output_path(target)
    flags_temp = flags_temp_path(partial)
    leftovers = (
        (partial, "partial output"),
        (flags_temp, "subtitle-flags temporary file"),
    )
    existing = [(path, label) for path, label in leftovers if os.path.lexists(path)]
    if not existing:
        return
    if os.path.lexists(partial) and not os.path.exists(movie):
        if os.path.lexists(flags_temp):
            try:
                flags_temp.unlink()
                log(f"Removed the interrupted subtitle-flags temporary file '{flags_temp}'")
            except OSError as e:
                log(f"Could not remove the subtitle-flags temporary file '{flags_temp}': {e}")
        raise TargetOccupied(
            f"the source is gone or cannot be read any more, so '{partial}', which an "
            "interrupted run left, can be its last copy"
        )
    for path, label in existing:
        try:
            path.unlink()
        except OSError as e:
            raise PartialStuck(f"the interrupted {label} '{path}' cannot be removed: {e}") from e
        log(f"Removed the interrupted {label} '{path}'")


def clear_interrupted(
    connection: sqlite3.Connection | None, output_dir: Path, layout: MirroredLayout, movie: Path
) -> None:
    """Clears up after a run that was killed at the output of `movie`.

    A kill can leave a whole encode under the partial name, its subtitle-flags
    temporary file beside it, or the staging name of `_replace_output`, or an
    output without its record (_complete_killed_run). A file that is skipped
    before its encode never reaches `claim_target`, so every run asks here
    first, for each file. Taking the folder's slot resolves the staging name
    (`replace.recover`). An encode that another run may be writing stays.

    Args:
        connection (sqlite3.Connection | None): The database connection, or
            None for a stateless run.
        output_dir (Path): The run's output folder.
        layout (MirroredLayout): Where the run's outputs land.
        movie (Path): The source file.
    """
    if connection is not None:
        _complete_killed_run(connection, layout, movie)
    try:
        target = layout.target(movie)
    except ValueError:
        return  # no run writes there; the caller names the reason
    partial = partial_output_path(target)
    if not any(map(os.path.lexists, (partial, flags_temp_path(partial), staging_path_for(target)))):
        return
    try:
        with contextlib.ExitStack() as slots:
            for folder in output_slots(output_dir, target):
                slots.enter_context(guard_encodes(folder, holder="cleanup"))
            clear_stale_partial(movie, target)
    except (EncodeBusyError, TargetOccupied) as e:
        log(f"The unfinished output of '{movie.name}' stays for now: {e}")


def publish_output(
    connection: sqlite3.Connection | None,
    movie: Path,
    partial: Path,
    target: Path,
    *,
    overwrite: bool,
    encode_id: int | None,
    error: str | None,
    input_size: int | None,
    input_mtime: float | None,
    on_placed: Callable[[], None] | None = None,
) -> str | None:
    """Moves a recorded encode from its partial name onto `target` (issue #775).

    Runs under the encode slot, right after the record. An encode of bytes the
    source no longer has does not get the name: the next run would keep it as
    finished. The same goes for one whose source is gone, which another file can
    replace. With `overwrite` the move takes the place of an earlier output
    (_replace_output), if it still may (_overwrite_refusal, asked again because
    the encode took hours) and the encode is fit to: one that lost a track never
    costs a file that is there. At a free name it stands, and the engine has
    reported the finding.
    Without it the move never replaces a file: a hard link fails when `target`
    exists, and where the filesystem has no hard links, the name is checked
    and the file renamed (no other ShrinkRay encoder writes this name
    meanwhile; the slot holds the folder).

    The row counts as discarded until the encode stands at `target`
    (record_quality_results): a killed run must not leave a claim to a path its
    encode never reached, because --overwrite replaces a file that a row claims.

    The encode is flushed to disk first: after a power loss its new name could
    otherwise stand for a cut-off file.

    Args:
        connection (sqlite3.Connection | None): The database connection, or
            None for a stateless run.
        movie (Path): The source file.
        partial (Path): The encode's partial name.
        target (Path): The mirrored output path.
        overwrite (bool): The explicit opt-in to replace an earlier output.
        encode_id (int | None): The encode's own row (None: stateless).
        error (str | None): The verification finding of the encode.
        input_size (int | None): The source's size in the run identity.
        input_mtime (float | None): The source's mtime in the run identity.
        on_placed (Callable[[], None] | None): Called once the output stands at
            `target`. The record that follows can still raise, which says
            nothing about the encode any more.

    Returns:
        str | None: None once the output stands at `target`; otherwise which
            file was kept there instead. The row then says so, and the encode
            keeps its partial name, which the caller ends (settle_partial).

    Raises:
        OSError: The move itself failed; the same goes for the row and the
            partial name (_replace_output says when the encode stays for the
            recovery).
    """

    def complete() -> None:
        if on_placed is not None:
            on_placed()
        if connection is not None and encode_id is not None:
            db.complete_encode(connection, encode_id, str(target.resolve()))

    def give_up(reason: str) -> str:
        if connection is not None and encode_id is not None:
            db.set_encode_output(connection, encode_id, None, reason)
        return reason

    try:
        _flush(partial)
        if not os.path.lexists(target):
            unfit = _why_unfit(movie, None, input_size, input_mtime)
            if unfit is not None:
                return give_up(unfit)
        elif overwrite:
            unfit = _why_unfit(movie, error, input_size, input_mtime)
            if unfit is not None:
                return give_up(f"{unfit}; the file at '{target}' is kept")
            refusal = _overwrite_refusal(connection, movie, target)
            if refusal is not None:
                return give_up(refusal)
            _replace_output(connection, movie, partial, target)
            complete()
            return None
        _take_free_name(partial, target)
    except FileExistsError:
        return give_up(
            f"a file appeared at the output path '{target}' during the encode; "
            "it is kept, never overwritten"
        )
    except (OSError, SwapError) as e:
        raise OSError(give_up(f"the output could not be moved to '{target}': {e}")) from e
    else:
        # the link IS the publish: the output stands at its name, so a
        # failure to drop the partial name never discards the encode
        complete()
        try:
            partial.unlink(missing_ok=True)
        except OSError as e:
            log_error(
                f"The output '{target}' is in place, but its partial name "
                f"'{partial}' could not be removed ({e}); remove it by hand"
            )
        return None


def _flush(encode: Path) -> None:
    """Writes an encode's bytes to disk before it gets its name."""
    # writable, because Windows flushes no other handle
    with encode.open("r+b") as handle:
        os.fsync(handle.fileno())


def _take_free_name(partial: Path, target: Path) -> None:
    """Gives an encode the name `target`, and never replaces a file there.

    The partial name can still stand afterwards, as a second link.

    Args:
        partial (Path): The encode's partial name.
        target (Path): The mirrored output path.

    Raises:
        FileExistsError: A file stands at `target`.
        OSError: The filesystem refused the move.
    """
    try:
        os.link(partial, target)
    except OSError:
        if os.path.lexists(target):
            raise FileExistsError(target) from None
        os.rename(partial, target)


def _take_kept_name(partial: Path, target: Path) -> Path:
    """Gives an encode the first free `<name>.shrinkray-kept` beside `target`.

    An output name can fit the filesystem's limit where the longer one does
    not. The digest of the partial name then stands for it.

    Args:
        partial (Path): The encode's partial name.
        target (Path): The mirrored output path.

    Returns:
        Path: The name; `-2` and so on is added when it is taken.

    Raises:
        OSError: The filesystem refused both names.
    """
    name, short, number = target.name, _name_digest(target), 1
    while True:
        kept = target.with_name(name + KEPT_SUFFIX + (f"-{number}" if number > 1 else ""))
        try:
            _take_free_name(partial, kept)
        except FileExistsError:
            number += 1
        except OSError:
            if name == short:
                raise
            name = short
        else:
            return kept


def settle_partial(movie: Path, partial: Path, target: Path, input_seconds: float | None) -> None:
    """Ends an encode's partial name, whatever became of the encode (issue #837).

    What still stands there was not moved to its place, and goes. But if the
    source is gone by now, the encode can be the last copy, unless it is
    measured as cut off. It is renamed to `<name>.shrinkray-kept`, for the
    operator to use or delete: no run clears that name, as each does with a
    partial one, or takes it for the output of a file that comes back. No other
    place deletes the finished encode of a source that is gone but the engine,
    if it is not smaller than a source it has just seen: the source can vanish
    at any moment of the run, and most of them end it with an error.

    Args:
        movie (Path): The source file.
        partial (Path): The encode's partial name.
        target (Path): The mirrored output path.
        input_seconds (float | None): The source's duration as read before the
            encode.
    """
    from shrinkray.engine.pipeline import is_whole

    if not os.path.exists(movie) and os.path.exists(partial) and os.path.getsize(partial):
        lost = f"'{movie}' is gone or cannot be read any more"
        whole = is_whole(partial, input_seconds)
        if whole is False:
            log_error(f"{lost}; its encode is cut off and is removed")
        else:
            doubt = "" if whole else ", but nothing could tell whether it is whole"
            try:
                _flush(partial)
                kept = _take_kept_name(partial, target)
            except OSError as e:
                log_error(
                    f"{lost}; its encode stays at '{partial}', because it could not be renamed "
                    f"({e}){doubt}: move it away, the next run that comes to '{target}' deletes it"
                )
                return
            log_error(f"{lost}; its encode is kept as '{kept}'{doubt}")
    try:
        partial.unlink(missing_ok=True)
    except OSError as e:
        # reported, not raised: the next encode of the file clears the name
        # again (claim_target)
        log_error(f"Could not remove the partial output '{partial}': {e}")
    flags_temp = flags_temp_path(partial)
    if os.path.lexists(flags_temp):
        try:
            flags_temp.unlink()
        except OSError as e:
            log_error(f"Could not remove the subtitle-flags temporary file '{flags_temp}': {e}")


def finished_movies(
    connection: sqlite3.Connection,
    movies: list[Path],
    output_dir: Path,
    layout: MirroredLayout | None = None,
) -> set[str]:
    """Determines which movies are already encoded (batch resume check).

    A movie counts as finished when the database holds a real encode (not a
    skip marker), the file at the output path IS that output (issue #647's
    identity rule: the file's size matches the row's `output_size` - a
    restored original is a different file), and its duration verifies against
    the source. The duration check's scope: for an OUT-OF-PLACE row it
    compares the artifact at its own path with the source and catches a
    same-size replaced or corrupt artifact (a truncated one is smaller and
    fails the identity check first); for an IN-PLACE row the row's output path
    is the movie itself, so the comparison is vacuous and the size identity
    is the whole check (a same-size foreign file at an in-place path is not
    detectable here - a named limit). A crash mid-write leaves no row at all
    - the row is written only after the encode returns - so a crash cannot
    produce the state this check sees.

    Args:
        connection: The database connection.
        movies (list[Path]): The movie files of the run.
        output_dir (Path): The output directory of the run.
        layout (MirroredLayout | None): Where the encodes land (issue #775):
            the resident jobs' mirrored output, and the CLI's two-folder mode
            since issue #837. None is the flat `output_dir / name` the
            resident jobs' in-place runs fall back to.

    Returns:
        set[str]: The movie paths (as strings) that can be skipped.
    """
    from shrinkray.engine.pipeline import durations_match

    finished: set[str] = set()
    for movie in movies:
        # the row, and the path an in-place encode records, name a link's
        # target; the watcher's job names the link (issue #780)
        source = os.path.realpath(movie)
        file_row = db.get_file_by_path(connection, Path(source))
        if file_row is None:
            continue
        if layout is not None:
            _complete_killed_run(connection, layout, movie)
        # in place the artifact IS the source path once the swap succeeded
        # (issue #232): the row's output_file carries it, and a run that
        # replaced the source finds its own work by comparing the row against
        # the movie's path - not against a per-run staging directory, which
        # never matched anything and made every in-place batch re-encode.
        recorded = db.get_latest_encode_output(connection, int(file_row["id"]))
        if recorded is not None:
            output_file = recorded
        elif layout is None:
            output_file = output_dir / movie.name
        else:
            # a row without a recorded path is looked for where THIS run
            # writes (issue #775): the flat name may hold another file's encode
            try:
                output_file = layout.target(movie)
            except ValueError:
                continue  # outside the layout: the job skips it with the reason
        if not db.has_output_for_latest_encode(connection, int(file_row["id"]), output_file):
            continue
        from shrinkray.logger import log_warning

        # without the layout the output is written over; the mirrored layout
        # never overwrites a file (#775). Whether the file is encoded again
        # then depends on the mirrored path, and the skip says so itself
        consequence = (
            "it will be re-encoded" if layout is None else "it is kept, never written over"
        )
        if layout is not None and os.path.normcase(
            os.path.abspath(output_file)
        ) != os.path.normcase(source):
            # with the mirrored layout the output's own identity says nothing
            # about the source: a source replaced at its path (another
            # release, same running time) must not stay finished (invariant
            # 9), so its size is compared with the one the encode was made
            # from (#775 rounds 25-27); the job then never writes over the
            # earlier output. The CLI's two-folder mode passes the layout
            # since issue #837, so the guard covers it too. An in-place row
            # records the source's own path, where the swapped-in output is
            # by design smaller than its input (round 28): it is not compared
            latest = db.get_latest_encode(connection, int(file_row["id"]))
            try:
                current_size = movie.stat().st_size
            except OSError:
                continue
            if latest is not None and int(latest["input_size"]) != current_size:
                log_warning(
                    f"'{movie.name}' changed since its encode ({current_size} bytes now, "
                    f"{int(latest['input_size'])} when encoded) => {consequence}."
                )
                continue
        # the db says encoded and the file is non-empty: verify it is whole
        if durations_match(movie, output_file):
            finished.add(str(movie))
        else:
            log_warning(
                f"Output of '{movie.name}' exists at the recorded size but its "
                f"duration does not verify (a replaced or corrupt file?) => {consequence}."
            )
    return finished


def record_quality_results(
    connection: sqlite3.Connection,
    movie: Path,
    result: QualityResult,
    config: Conf,
    final_output: Path | None = None,
    unmoved: bool = False,
) -> EncodeOutcome:
    """Persists the result of one quality-mode encode (or skip).

    Args:
        connection: The database connection.
        movie (Path): The input movie file.
        result (QualityResult): The engine result.
        config (Conf): The config settings.
        final_output (Path | None): The path the artifact will occupy when the
            run replaces sources in place (issue #232) - the source's own
            path, which a successful swap gives the encoded file. The row must
            describe the artifact's REAL location: a row pointing at the
            per-run staging path made `doctor` report every in-place encode
            as vanished and broke the generation chain. None when the
            engine's output path IS the artifact's location.
        unmoved (bool): The encode is under a partial name (issues #775,
            #837) and publish_output still has to move it. Its row counts as
            discarded and names no path until then, which is the truth if the
            run is killed first.

    Returns:
        EncodeOutcome: What happened (encoded / skipped / failed).
    """
    if result.success:
        output_file = final_output or result.output
        encode_id = save_encode(
            connection,
            movie,
            # the engine's effective target: the row records the target the
            # encode was actually decided against
            f"VMAF>{result.target_vmaf}",
            # the engine's effective encoder, not the config's: a per-encoder drift or
            # benchmark analysis would mix 8-bit and 10-bit rows otherwise
            result.encoder or config.handbrake_encoder,
            result.input_size,
            result.output_size,
            chosen_crf=result.chosen_crf,
            achieved_vmaf=result.achieved_vmaf,
            encoder_preset=result.encoder_preset,
            probe_encoder_preset=result.probe_encoder_preset,
            encode_seconds=result.encode_seconds,
            probe_count=len(result.probes),
            probe_seconds=result.probe_seconds,
            hdr=result.hdr,
            source_width=result.input_width,
            source_height=result.input_height,
            source_codec=result.input_codec,
            source_bit_depth=result.input_bit_depth,
            source_duration=result.input_duration,
            tool_versions=result.tool_versions,
            input_bitrate=result.input_bitrate,
            output_bitrate=result.output_bitrate,
            source_file=str(movie.resolve()),
            output_file=None if unmoved or output_file is None else str(output_file.resolve()),
            crf_source=result.crf_source or "probe",
            plan_created_at=result.plan_created_at,
            outcome="discarded" if unmoved else "applied",
            outcome_reason=ENDED_BEFORE_OUTPUT if unmoved else None,
            # a success carries the bars it cut: None is "none removed"
            crop=result.crop or (0, 0, 0, 0),
            probes=result.probes,
            target_vmaf=result.target_vmaf,
        )
        return EncodeOutcome(movie=str(movie), encoded=True, encode_id=encode_id)
    if result.skipped_reason is not None:
        # the record-time recheck (issue #436): the skip verdict rides the
        # plans row (skipped_reason beside the fingerprint) and is trusted
        # without re-probing later, so a verdict derived from bytes-A must
        # not commit under bytes-B's identity. Compared against the result's
        # run-start facts (the same pattern as record_plan): a changed size
        # or mtime fails safe - no row, the file is left alone and re-decided
        # on the next run (the watcher's per-file failure path continues).
        stat = movie.stat()
        if (result.input_size and stat.st_size != result.input_size) or (
            getattr(result, "input_mtime", None) is not None and stat.st_mtime != result.input_mtime
        ):
            # loud abort, not log-and-continue (issue #436, invariant 5): a
            # verdict about bytes that no longer exist is not recordable; the
            # entry points catch RuntimeError and report it per file
            raise RuntimeError(
                f"Not recording the skip verdict for '{movie.name}': the file "
                "changed while the run was deciding it - the verdict is about "
                "bytes that no longer exist; the file is re-decided on the next run"
            )
        # issue #820: record the plan of a fresh target-unreachable skip from
        # the encode path (`encode_with_quality` marks its fresh probe skip
        # `crf_source == "probe"`), so the stored probes reach `/api/movie`
        # (the dashboard's best-probe facts) and a later run reuses the
        # verdict. Recorded before the skip row: a crash or database error
        # between the two writes leaves the plan facts visible and never a
        # skip row without its plan. A result from a reused plan already has
        # its plan row (`crf_source == "plan"`), and a search prediction from
        # the resident encode job was recorded by the job before this call -
        # recording either here would rewrite the row with the encode
        # result's defaults.
        if (
            result.skipped_reason == "target unreachable"
            and result.probes
            and result.crf_source == "probe"
        ):
            # record_plan writes only for a movie with a file row; the skip's
            # ensure_file_row creates the minimal row for an uncatalogued movie
            # (the watcher's failed scan-row fallback) a moment later, so
            # create it first or the plan would be silently dropped
            ensure_file_row(connection, movie)
            record_plan(connection, movie, result, config)
        save_skip(
            connection,
            movie,
            result.skipped_reason,
            result.chosen_crf,
            result.achieved_vmaf,
            result.encode_fingerprint,
        )
        return EncodeOutcome(movie=str(movie), skipped=True, error=result.error)
    return EncodeOutcome(movie=str(movie), error=result.error)


@dataclass
class DoctorFinding:
    """One health finding of the doctor check.

    Attributes:
        movie (str): The affected file path (as stored in the db), or the
            scratch workdir's path for the scratch-debris finding.
        issue (str): What is wrong (short, human-readable).
        detail (str | None): Extra context (e.g. the expected vs actual
            state, or the error ffprobe produced).
        command (str | None): The command that resolves it, when there is
            one, quoted for the host's shell; the CLI prints it after the
            table on its own unwrapped line, so it can be pasted (issue #774
            round 15).
    """

    movie: str
    issue: str
    detail: str | None = None
    command: str | None = None


# scratch workdir name grammars doctor recognizes: the current one (with the
# verify marker #440 added when the verification workdir needed its own floor)
# and the two historical ones (the anonymous pre-#435 name and the short-lived
# shrinkray_verify_ prefix that #435 replaced) - existing debris stays
# attributable. The grammar pieces come from the OWNER (identity.py) so the
# producer's names and the doctor's parser cannot drift apart:
SCRATCH_WORKDIR_PREFIXES = (
    _PROBE_GRAMMAR_PREFIX,
    "shrinkray_verify_",
    "metadata_quality_",
)

# the verify kind's name shape: <prefix><stem>-<8hex>-verify-<8 suffix chars>
# with the string ENDING there (mkdtemp's suffix is exactly 8 chars of
# [a-z0-9_]). The digest + marker + suffix must ALL sit at the tail, so a stem
# that itself ends in a verify-shaped segment ("...-1a2b3c4d-verify-cut") sits
# in the STEM slot, before the digest, and cannot match
_VERIFY_NAME_RE = re.compile(
    re.escape(_PROBE_GRAMMAR_PREFIX)
    + r".+"
    + r"[0-9a-f]{8}"
    + re.escape(_PROBE_VERIFY_MARKER)
    + r"[a-z0-9_]{8}$"
)

# a workdir younger than its floor is a LIVE run's workdir, not crash debris:
# reporting it would exit 1 on a healthy host. The floors differ by workdir kind
# because they write differently (the issue's review rounds 2-3):
# - probe dirs (a bisect): minutes of work, new dirs appear as the queue moves,
#   so one hour of silence is the conservative "nobody is coming back" line
#   (lock.py's silence-window shape).
# - verify dirs: the measurement copies the model in up front and writes
#   vmaf.json only at the END - nothing is touched in between (tools/vmaf.py),
#   so a full-file measurement of a large movie is silent for its whole run
#   (tens of minutes; ~20 min on the longest supported content). Its floor
#   is 6 h: ~18x that, while overnight debris (the case this check exists
#   for) still reports.
SCRATCH_STALE_SECONDS = 3600.0
SCRATCH_VERIFY_STALE_SECONDS = 6 * 3600.0


def doctor(connection: sqlite3.Connection, probe_all: bool = False) -> list[DoctorFinding]:
    """Checks the library's health: db reality vs disk reality.

    Composes existing primitives into one report (B6): dead paths,
    soft-missing counters, encode rows whose output vanished, cataloged
    encodes of recorded swaps whose size changed since that scan (the original
    put back, the encode replaced or edited), sources that no longer probe cleanly, orphaned outputs (an encode row's output
    file whose source row is gone), the interrupted-swap states (issue
    #774) - a missing source with its retained original AND staging copy,
    and a staging copy silent past the scratch floor beside a present
    source, name the recover command; a missing source whose retained
    original has NO staging copy names the original's path, and a missing
    source with ONLY a staging copy names the manual step (that copy may be
    the file's only content), neither with a command - and stale probe-scratch workdirs on the configured
    scratch root (crash debris; ``stale_scratch_findings``).
    Read-only: doctor never repairs, delete-flagging stays the scan's job
    (grace period semantics).

    Args:
        connection: The database connection.
        probe_all (bool): When True, ffprobe EVERY file row (slow: ~50ms
            per file) to detect truncated/corrupt files; the default
            checks existence and mtime sanity only.

    Returns:
        list[DoctorFinding]: All findings, empty when the library is healthy.
    """
    findings: list[DoctorFinding] = []
    rows = db.get_cached_records(connection)
    for row in rows.values():
        path = Path(row["path"])
        if not path.exists():
            # the interrupted-swap states the boot recovery exists for
            # (issue #774): a source missing between the swap's two renames
            # has its original retained beside it and its staging copy - that
            # state is repaired by the recover command, which doctor names
            # instead of reporting a generic dead path. A retained original
            # WITHOUT a staging copy is a completed swap whose new file is
            # gone: the recover command discovers swaps via staging files and
            # would restore nothing there, so the finding says what is on disk
            # and leaves the decision to the operator (issue #774 review,
            # finding 2). A staging copy WITHOUT a retained original may be
            # the file's only content (round 7, finding 2): no command, the
            # manual step only
            recover_command = retained_recover_command(path.parent)
            retained = retained_path_for(path)
            if retained.exists():
                inspect_failure: OSError | None = None
                try:
                    mid_restore = restore_interrupted(path)
                except OSError as error:
                    mid_restore = False
                    inspect_failure = error
                restorable = staging_path_for(path).exists() or mid_restore
                if mid_restore:
                    aside = restore_aside_path_for(path)
                    restore_command = retained_restore_command(path)
                    record_note = (
                        " - the kept-original record stands"
                        if db.kept_original_for(connection, path) is not None
                        else ""
                    )
                    detail = (
                        f"a restore stopped between its two renames: the original is retained "
                        f"at '{retained}' and the smaller version at '{aside}'; finish it with: "
                        f"{recover_command} (or {restore_command}){record_note}"
                    )
                elif restorable:
                    detail = (
                        f"the original is retained at '{retained}' (if the command "
                        f"fails, rename it back to '{path}' by hand); restore it "
                        f"with: {recover_command}"
                    )
                elif inspect_failure is not None:
                    why = inspect_failure.strerror or str(inspect_failure)
                    detail = (
                        f"the original is retained at '{retained}'; the restore state beside it "
                        f"could not be checked ({why}) - restore it by hand if wanted"
                    )
                elif restore_aside_path_for(path).exists():
                    detail = (
                        f"the original is retained at '{retained}'; the source path is empty "
                        "- restore it by hand if wanted, or with "
                        f"{retained_restore_command(path)} (which also finishes a restore "
                        "a crash stopped under an earlier version)"
                    )
                else:
                    detail = (
                        f"the original is retained at '{retained}'; the source path is empty "
                        "- restore it by hand if wanted"
                    )
                findings.append(
                    DoctorFinding(
                        movie=row["path"],
                        issue="source missing, original retained",
                        detail=detail,
                        command=recover_command if restorable else None,
                    )
                )
                continue
            if staging_path_for(path).exists():
                findings.append(
                    DoctorFinding(
                        movie=row["path"],
                        issue="source missing, only a staging copy remains",
                        detail=staging_only_reason(path),
                    )
                )
                continue
            findings.append(
                DoctorFinding(
                    movie=row["path"],
                    issue="dead path",
                    detail=f"missing_scans={row['missing_scans']}"
                    if row["missing_scans"]
                    else None,
                )
            )
            continue
        stale_staging = _stale_staging_finding(row["path"], path)
        if stale_staging is not None:
            findings.append(stale_staging)
        if not probe_all:
            continue
        duration = probe_duration(path)
        if duration is None:
            findings.append(
                DoctorFinding(movie=row["path"], issue="unprobeable (corrupt/truncated?)")
            )
    # encode rows: does the recorded output still exist - and when the claim
    # is the file's own path, is the file at the path still the recorded
    # output? The identity rule (issue #647, PR #705): a path claim alone is
    # not the file's state, because in-place encoding (#232) made the output
    # path equal the source path - a restored original still carries the
    # row's own-path claim. db.output_claim_is_current applies #705's
    # predicate (applied, own path, size match); a claim that is not current
    # is either a vanished artifact (reported below, unchanged) or a restored
    # original - history, not a vanished output - which the maintainer
    # decided is silence-only (issue #706, 2026-11-22): no finding, no
    # repair. DISTINCT keeps one finding per path: several encode rows can
    # share an output_file.
    reported: set[str] = set()
    for row in connection.execute(
        """
        SELECT DISTINCT e.output_file, e.output_size, e.outcome, f.path AS file_path
        FROM encodes e JOIN files f ON f.id = e.file_id
        WHERE e.output_file IS NOT NULL
        """
    ).fetchall():
        output = Path(row["output_file"])
        actual_size = output.stat().st_size if output.exists() else None
        if db.output_claim_is_current(
            row["outcome"],
            row["output_file"],
            row["file_path"],
            row["output_size"],
            actual_size,
        ):
            continue  # the claim still describes the bytes at the path
        if actual_size is None:
            if row["output_file"] not in reported:
                reported.add(row["output_file"])
                findings.append(
                    DoctorFinding(
                        movie=row["output_file"],
                        issue="encode output vanished",
                    )
                )
            continue
        # a present path whose claim is stale: a restored original (or an
        # out-of-place claim no file row can verify) is history, not a
        # vanished output - silence-only per the maintainer's decision.
    findings.extend(_stale_catalog_findings(connection, rows))
    findings.extend(stale_scratch_findings())
    return findings


def retained_recover_command(folder: Path, *, windows: bool = os.name == "nt") -> str:
    """Spells the `retained recover` command for one folder, ready to paste.

    A library path carries anything a file name may (`$`, a backtick, quotes,
    spaces), and a command wrapped in plain double quotes expands `$` and
    backticks in a POSIX shell and in PowerShell, so the operator would run
    it against another folder (issue #774 round 10).

    Args:
        folder (Path): The folder to recover.
        windows (bool): Quote for PowerShell (single quotes, every embedded
            single-quote character doubled) instead of a POSIX shell
            (`shlex.quote`); the host's shell by default.

    Returns:
        str: The full command line.
    """
    return f"shrinkray retained recover --dir {_shell_quoted(folder, windows=windows)}"


def retained_restore_command(path: Path, *, windows: bool = os.name == "nt") -> str:
    """Spells the `retained restore` command for one film, ready to paste.

    Like `retained_recover_command`, the path is quoted for the host's shell:
    a film name can carry quotes, spaces, `;`, `#` or a dollar sign, and an
    unquoted suggestion would break or run something else when pasted (issue
    #776 review).

    Args:
        path (Path): The film's path.
        windows (bool): Quote for PowerShell instead of a POSIX shell; the
            host's shell by default.

    Returns:
        str: The full command line.
    """
    return f"shrinkray retained restore {_shell_quoted(path, windows=windows)}"


_POWERSHELL_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def _shell_quoted(path: Path, *, windows: bool) -> str:
    """Quotes one path as a single literal shell argument.

    Args:
        path (Path): The path.
        windows (bool): PowerShell single quotes instead of `shlex.quote`.

    Returns:
        str: The quoted argument.
    """
    text = str(path)
    if not windows:
        return shlex.quote(text)
    # PowerShell ends a single-quoted string at any of these five quote
    # characters, not only `'`, and reads each one doubled as itself; a name
    # with a typographic apostrophe otherwise broke the command (#774 round 17)
    for quote in _POWERSHELL_SINGLE_QUOTES:
        text = text.replace(quote, quote * 2)
    return f"'{text}'"


def _stale_catalog_findings(
    connection: sqlite3.Connection, files: dict[str, sqlite3.Row]
) -> list[DoctorFinding]:
    """Reports restored originals and changed encodes no scan has read yet.

    After a by-hand restore the file at the path is the original again while
    the `files` row keeps the encode's size and codec (issue #790). The next
    scan that reads the file corrects the row, and the finding ends with it:
    from then on the ledger row is history, which doctor leaves alone (the
    maintainer's decision on issue #706). An encode that was replaced or edited
    is reported while the row still holds the swap's encode. Once a scan has
    recorded another version, further changes to it are ordinary ones. Before
    the first scan after the swap nothing is reported: the row still holds the
    original, which is what a restore puts back. A restored original the
    operator kept (`kept_originals`, issue #776) is left out: ShrinkRay leaves
    it alone until its bytes change, so the catalog catching up is no failing
    finding.

    Args:
        connection (sqlite3.Connection): The database connection.
        files (dict[str, sqlite3.Row]): The catalog rows by path.

    Returns:
        list[DoctorFinding]: At most one finding per swapped source.
    """
    findings: list[DoctorFinding] = []
    newest: dict[str, sqlite3.Row] = {}
    for swap in db.list_retained(connection):  # newest first
        newest.setdefault(swap["source_path"], swap)
    for source, swap in newest.items():
        if source not in files:
            continue
        if db.kept_original_active(connection, Path(source)) is not None:
            continue  # operator kept original: the next scan corrects the catalog
        cataloged = int(files[source]["size"])
        try:
            size = os.stat(source).st_size
        except OSError:
            continue  # a missing source is the dead-path finding
        restored = size == int(swap["size_before"])
        # the original's size says "restored" whatever the catalog holds; any
        # other file is only reported while the catalog claims the encode
        if size == cataloged or not (restored or cataloged == int(swap["size_after"])):
            continue
        recorded, found = human_size(cataloged), human_size(size)
        if recorded == found:  # a small edit disappears in the rounding
            recorded, found = f"{cataloged} bytes", f"{size} bytes"
        findings.append(
            DoctorFinding(
                movie=source,
                issue=(
                    "original restored, catalog not updated yet"
                    if restored
                    else "file changed since its encode was cataloged"
                ),
                detail=(
                    f"catalog: {recorded}, on disk: {found}; "
                    "the next scan that can read this file corrects the catalog: a plan run on it with "
                    "--db, or the resident app on one of its next passes (at its next start "
                    "at the latest), which decides the file again if it is still eligible"
                ),
            )
        )
    return findings


@dataclass(frozen=True)
class RetainedState:
    """One retained-ledger row and what the disk says about its original.

    Attributes:
        row (sqlite3.Row): The ledger row.
        status (str): "held" (the original this row describes is on disk),
            "gone" (nothing is at its path), "restored" (the original is back
            at the source path and the smaller version is kept aside as
            `<name>.shrinkray-previous`, issue #776), "superseded" (the
            original there belongs to a newer swap of the same file) or
            "unchecked" (the path cannot be read).
        size (int): The bytes the row's original holds on disk; for "restored"
            the bytes of the smaller version kept aside, or 0 when none is
            kept; 0 otherwise.
        error (str | None): Why the path could not be read, or None.
        kept (bool): For a "restored" row, True when the database holds an
            active kept-original record matching the restored file's bytes
            (issue #776 review); False when no record exists or the record
            no longer matches the restored bytes (an inactive record).
    """

    row: sqlite3.Row
    status: Literal["held", "gone", "restored", "superseded", "unchecked"]
    size: int = 0
    error: str | None = None
    kept: bool = False


def _restored_state(
    row: sqlite3.Row, kept: dict[str, tuple[float, int]] | None = None
) -> RetainedState | None:
    """Recognises a retained original that is back at its source path.

    `shrinkray retained restore` puts the original back at the source path and
    keeps the displaced smaller version as `<name>.shrinkray-previous` (issue
    #776); a restore that found the source's place empty keeps no aside, and
    a hand restore (`mv`) leaves the same disk pattern with no kept record; a
    kept record whose stat no longer matches the source is just as inactive.
    The retained path is then empty while the source has the original's size;
    the row is reported as "restored" with the aside's size (0 when no aside
    is kept) rather than as already removed. `kept` says whether an active
    kept-original record matches the source's current bytes, so only that case
    may promise ShrinkRay leaves the film alone (issue #776 review).

    Args:
        row (sqlite3.Row): The ledger row whose retained path is missing.
        kept (dict[str, tuple[float, int]] | None): Resolved paths mapped to
            the mtime and size of their recorded kept original.

    Returns:
        RetainedState | None: The restored state, or None when the disk does
            not show this pattern (or cannot be read).
    """
    source = Path(row["source_path"])
    try:
        source_stat = os.stat(source)
    except OSError:
        return None
    if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_size != int(row["size_before"]):
        return None
    record = kept.get(str(source.resolve())) if kept else None
    is_kept = record is not None and record == (
        source_stat.st_mtime,
        source_stat.st_size,
    )
    aside = restore_aside_path_for(source)
    try:
        aside_stat = os.stat(aside)
    except (FileNotFoundError, NotADirectoryError):
        return RetainedState(row, "restored", size=0, kept=is_kept)
    except OSError:
        return None
    if not stat.S_ISREG(aside_stat.st_mode):
        return None
    return RetainedState(row, "restored", size=aside_stat.st_size, kept=is_kept)


def retained_states(
    rows: Iterable[sqlite3.Row], *, kept_records: Iterable[sqlite3.Row] = ()
) -> list[RetainedState]:
    """Checks retained-ledger rows against the disk (issue #790).

    The ledger only grows, so it says what was kept, not what is still held.
    The retained name derives from the source's name: a file that was encoded,
    restored and encoded again has several rows for one path, and the file
    there belongs to the newest. A row whose retained file was restored with
    `shrinkray retained restore` is "restored" and names the smaller version
    kept aside; `kept` says whether an active kept-original record matches the
    restored bytes. An unmounted share reads like deleted files (the path does
    not exist); only a path the system refuses to read is "unchecked". One
    stat per path, which a slow share can hold up: a caller that shares its
    database connection reads the rows first and calls this after releasing
    it.

    Args:
        rows (Iterable[sqlite3.Row]): The ledger rows, newest first
            (`db.list_retained`).
        kept_records (Iterable[sqlite3.Row]): The kept-original rows
            (`db.list_kept_originals`), to tell a recorded restore from a hand
            restore whose row the dashboard must not promise to leave alone.

    Returns:
        list[RetainedState]: One entry per row, in the same order.
    """
    kept: dict[str, tuple[float, int]] = {
        str(Path(record["path"]).resolve()): (float(record["mtime"]), int(record["size"]))
        for record in kept_records
    }
    states: list[RetainedState] = []
    newest: dict[str, RetainedState] = {}
    for row in rows:
        path = row["retained_path"]
        current = newest.get(path)
        if current is not None:
            # only a file that is there can belong to the newer swap; with
            # nothing (or nothing readable) at the path, both rows lack it
            status = "superseded" if current.status in ("held", "restored") else current.status
            states.append(RetainedState(row, status, error=current.error))
            continue
        try:
            size = os.stat(path).st_size
        except (FileNotFoundError, NotADirectoryError):
            state = _restored_state(row, kept) or RetainedState(row, "gone")
        except OSError as e:
            state = RetainedState(row, "unchecked", error=e.strerror or str(e))
        else:
            # the size there, not the recorded one: a run without a database
            # leaves an original at this name that no row describes
            state = RetainedState(row, "held", size=size)
        newest[path] = state
        states.append(state)
    return states


@dataclass(frozen=True)
class RestoreOutcome:
    """What `restore_retained` put back and what it kept aside.

    Attributes:
        source_path (Path): The library file that now holds the original.
        smaller_path (Path | None): Where the displaced file was kept, or None
            when the source path was already empty.
    """

    source_path: Path
    smaller_path: Path | None


def _lstat_or_none(path: Path) -> os.stat_result | None:
    """Returns the path's lstat, or None when it cannot be read."""
    try:
        return os.lstat(path)
    except OSError:
        return None


def _source_unchanged(before: os.stat_result | None, path: Path) -> bool:
    """Whether `path` still holds the same file it held before a restore.

    Used after a failed restore to tell a refusal or a rollback that put the
    file that stood there back (nothing changed) from a half-restored state
    (the source path is empty or holds the original).

    Args:
        before (os.stat_result | None): Its lstat before the rename, or None
            when the place was empty.
        path (Path): The source path.

    Returns:
        bool: True when the file state is the one before the restore.
    """
    now = _lstat_or_none(path)
    if before is None or now is None:
        return before is None and now is None
    if before.st_ino != 0 and now.st_ino != 0:
        return os.path.samestat(before, now)
    return (before.st_size, before.st_mtime_ns, before.st_mode) == (
        now.st_size,
        now.st_mtime_ns,
        now.st_mode,
    )


def _restore_kept_row(
    connection: sqlite3.Connection, source: Path, previous: sqlite3.Row | None
) -> None:
    """Puts the kept-original row back as it was before a failed restore.

    Args:
        connection (sqlite3.Connection): The database connection.
        source (Path): The source path the row belongs to.
        previous (sqlite3.Row | None): The row that was there before, or None.
    """
    if previous is None:
        db.drop_kept_original(connection, source)
    else:
        db.record_kept_original(
            connection,
            source,
            float(previous["mtime"]),
            int(previous["size"]),
            created_at=str(previous["created_at"]),
        )


def restore_retained(
    connection: sqlite3.Connection,
    path: Path,
    *,
    claim_folder: FolderClaim,
) -> RestoreOutcome:
    """Restores a retained original and records that the operator kept it.

    The original goes back to the film's path; a file that stood there (the
    smaller version) is renamed aside under `RESTORE_ASIDE_SUFFIX`, never
    deleted (invariant 1). A read-only check runs BEFORE the folder is claimed:
    a missing or invalid retained original is refused without creating the
    folder. Inside the encode slot the files are validated again and the kept
    record is written before the renames (issue #776 review): a refused or
    overlapping restore never writes or drops another call's record.
    `restore_original` validates once more next to the renames, so a file that
    appears at the aside name or replaces the retained original after the
    record write is refused rather than overwritten (issue #776 review; the
    recorded identity is checked for a replaced regular file too, #1038). If
    the restore fails without changing the source path, the previous record is
    restored (or the fresh one dropped); a half-restored state keeps the new
    record so `recover` completes the restore as a kept original.

    Args:
        connection (sqlite3.Connection): The database connection.
        path (Path): The film's path or its `.shrinkray-original` sibling.
        claim_folder (FolderClaim): Holds the folder's encode slot
            (`engine.lock.try_encode_slot`).

    Returns:
        RestoreOutcome: The restored path and the file kept aside, if any.

    Raises:
        RestoreError: The original is missing or not a regular file, the
            retained original changed after its keep record was written, the
            slot is busy, a rename was refused, or the aside name is occupied.
        ValueError: The path is not valid UTF-8 and cannot be recorded.
        sqlite3.Error: The kept-original record could not be written.
    """
    source, _retained = resolve_restore_paths(path)
    # refuse a missing or invalid original before claiming the folder: the
    # claim creates missing parent folders, and a refused restore must not
    # leave a directory behind (issue #776 review)
    check_restore(source)
    with claim_folder(source.parent) as refused:
        if refused is not None:
            raise RestoreError(f"cannot restore '{source}': {refused.reason}")
        original = check_restore(source)
        previous = db.kept_original_for(connection, source)
        before = _lstat_or_none(source)
        # record before the renames (invariant 4): a crash right after the
        # original takes the path must still find it kept. A row whose stat
        # does not match is inactive (not deleted) until a scan of the changed
        # bytes clears it (`upsert_file`: only when the replaced catalog row
        # described the kept bytes and the file on disk has changed).
        db.record_kept_original(connection, source, original.st_mtime, original.st_size)
        try:
            smaller = restore_in_place(source, expected=original)
        except BaseException:
            if _source_unchanged(before, source):
                try:
                    _restore_kept_row(connection, source, previous)
                except (OSError, sqlite3.Error, ValueError) as e:
                    log_error(
                        "Restoring the kept-original record of "
                        f"'{db.escaped_text(source.name)}' failed: {e}"
                    )
            raise
    return RestoreOutcome(source_path=source, smaller_path=smaller)


@dataclass(frozen=True)
class KeptOriginal:
    """One active `operator kept original` record (issue #776).

    Attributes:
        path (str): The library file, as stored.
        size (int): The bytes of the kept version.
    """

    path: str
    size: int


def kept_originals(connection: sqlite3.Connection) -> list[KeptOriginal]:
    """Lists kept originals whose file's stat still matches (issue #776).

    The lookup is read-only: a record whose file changed or moved is inactive
    and left out of the result (the next scan of the changed bytes clears the
    row), and a missing or unreadable file is left out without deleting the
    record either.

    Args:
        connection (sqlite3.Connection): The database connection.

    Returns:
        list[KeptOriginal]: One entry per active record.
    """
    active: list[KeptOriginal] = []
    for row in db.list_kept_originals(connection):
        path = Path(row["path"])
        if db.kept_original_active(connection, path) is not None:
            active.append(KeptOriginal(path=row["path"], size=int(row["size"])))
    return active


FileState = Literal["there", "other", "gone"]


def file_state(path: str, size: int) -> FileState | None:
    """Whether the file recorded at `path` with `size` bytes is still there.

    The size is all that is recorded of it: another file of exactly the same
    size is not noticed. An unmounted share reads like a deleted file.

    Args:
        path (str): Where the file was put.
        size (int): The bytes it had.

    Returns:
        FileState | None: "there", "other" (something else is at the path),
        "gone" (nothing is), or None when the path cannot be read.
    """
    try:
        found = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    except OSError:
        return None
    return "there" if stat.S_ISREG(found.st_mode) and found.st_size == size else "other"


def _stale_staging_finding(movie: str, path: Path) -> DoctorFinding | None:
    """Reports a dead staging copy beside a present source (issue #774).

    A crash during `replace.stage` - which puts the verified output next to
    the source, a rename on one filesystem and a copy across filesystems or
    for the two-folder `--replace` form - or the two-folder `--replace`
    form's swap refused after staging (issue #915) leave a
    `<name>.shrinkray-staging` beside a present source: complete after a
    rename, possibly partial while a copy stopped. A live copy writes
    continuously and the swap follows it at once, so its mtime is a heartbeat:
    past the probe scratch's floor
    (`SCRATCH_STALE_SECONDS`, one hour of silence) nobody is coming back, and
    younger it may be a running encode's, which must not exit doctor 1.

    Args:
        movie (str): The row's path, as the finding names it.
        path (Path): The source, present on disk.

    Returns:
        DoctorFinding | None: The finding, or None when there is no staging
        copy or it may still be live.
    """
    staged = staging_path_for(path)
    try:
        staged_stat = staged.stat()
    except OSError:
        # absent (the healthy case) or vanished mid-check: nothing to report
        return None
    silence = time.time() - staged_stat.st_mtime
    if silence < SCRATCH_STALE_SECONDS:
        return None
    command = retained_recover_command(path.parent)
    return DoctorFinding(
        movie=movie,
        issue="orphaned staging copy",
        detail=(
            f"'{staged}', {staged_stat.st_size} bytes, mtime {silence / 3600.0:.1f} h ago; "
            f"clean it up with: {command}"
        ),
        command=command,
    )


def scratch_root() -> Path | None:
    """Returns the scratch root the probe workdirs live under, when known.

    The probe scratch is wherever ``tempfile.mkdtemp`` puts its workdirs:
    the container's ``$TMPDIR`` (shipped: ``/tmp/shrinkray``). The same
    variables tempfile consults are honored (``TMPDIR``, then ``TEMP``,
    then ``TMP`` - Windows names TEMP); when none is set (a stateless CLI
    run on a developer host) doctor skips the check rather than scanning
    the OS temp root (issue #440's criterion 1).

    Returns:
        Path | None: The configured scratch root, or None when the
        environment does not name one.
    """
    for var in ("TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(var)
        if value and Path(value).is_dir():
            return Path(value)
        # a SET variable naming a missing dir falls through to the next one,
        # like tempfile does toward the OS temp; when nothing usable is
        # named, the caller skips the check (never scans the OS temp)
    return None


def stale_scratch_findings(root: Path | None = None) -> list[DoctorFinding]:
    """Reports crash debris in the probe scratch: report-only, never a sweep.

    A probe run's workdir is removed in a ``finally`` (plan.py, pipeline.py),
    so a hard kill - SIGKILL, power loss, container restart - leaves it on
    the scratch forever. The debris is invisible to every db-backed finding
    class (no row ever pointed there). This check lists each stale workdir
    with its age and recursive byte weight so the operator can decide; it
    does NOT delete anything (invariant 3: destructive on user data stays
    opt-in and recoverable), and it walks only the configured scratch root -
    never the filesystem (issue #440).

    Args:
        root (Path | None): The scratch root to inspect (defaults to
            ``scratch_root()``; None or a missing root reports nothing).

    Returns:
        list[DoctorFinding]: One finding per stale workdir, empty when the
        scratch is clean or unknown.
    """
    if root is None:
        root = scratch_root()
    if root is None or not root.is_dir():
        return []
    findings: list[DoctorFinding] = []
    now = time.time()
    try:
        entries = sorted(root.iterdir())
    except OSError:
        # the scratch volume vanished between the is_dir check and the walk
        return []
    for entry in entries:
        if entry.is_symlink():
            # never read through: a link's stat() follows into its target
            # (its bytes and mtime would enter the report), and this
            # report-only check reads only the configured scratch itself.
            # rglob does not descend link entries on any CPython tested
            # (3.10-3.15, measured), but that is pathlib's behavior, not a
            # contract this check may lean on
            continue
        if not entry.name.startswith(SCRATCH_WORKDIR_PREFIXES) or not entry.is_dir():
            continue
        try:
            items = [entry, *entry.rglob("*")]
        except OSError:
            # the workdir vanished or is unreadable mid-report: skip it
            # (gone or unreadable is healthy for this report-only check)
            continue
        newest: float | None = None
        total = 0
        for item in items:
            if item.is_symlink():
                # never read through: a link's stat() follows into its
                # target's bytes and mtime, which must not enter the report;
                # rglob does not descend link entries on any CPython tested
                # (3.10-3.15, measured), but that is pathlib's behavior, not
                # a contract this check may lean on
                continue
            try:
                item_stat = item.stat()
            except OSError:
                # a member vanishing mid-walk is skipped: the size is
                # decoration for the operator, never a decision input
                continue
            newest = max(newest, item_stat.st_mtime) if newest is not None else item_stat.st_mtime
            if item.is_file():
                total += item_stat.st_size
        if newest is None:
            # every member vanished between iterdir and the walk (the
            # reviewer's phantom-finding repro): gone is healthy - reporting
            # it would exit 1 on a healthy host, with newest=0.0 inflating
            # the age to ~487,000 h
            continue
        age_hours = max((now - newest) / 3600.0, 0.0)
        # the floor follows the workdir kind (see the constants' comment):
        # a verification's silence is the measurement running, not a death.
        # The kind is read from the grammar's verify marker - the CURRENT
        # builds' name (identity.probe_scratch_prefix(kind="verify")) and the
        # short-lived shrinkray_verify_ name both carry it
        # the marker is the workdir KIND, anchored to the grammar: it must
        # be the LAST element before mkdtemp's random suffix (i.e. the name
        # ends "<digest>-verify-<8 chars>") - a movie whose STEM contains
        # "-verify-" is a probe workdir and gets the probe floor
        is_verify = _VERIFY_NAME_RE.match(entry.name) is not None or entry.name.startswith(
            "shrinkray_verify_"
        )
        floor = SCRATCH_VERIFY_STALE_SECONDS if is_verify else SCRATCH_STALE_SECONDS
        if now - newest < floor:
            # a live run's workdir: the verification writes its one direct
            # child up front and nothing during a long measurement, so the
            # DIRECTORY's own mtime would report a still-running run as
            # debris - the age reads the NEWEST mtime under it instead
            continue
        findings.append(
            DoctorFinding(
                movie=str(entry),
                issue="stale probe scratch (crash debris?)",
                detail=f"{total} bytes, mtime {age_hours:.1f} h ago",
            )
        )
    return findings


def toolchain_problems() -> dict[str, list[str]]:
    """Returns the missing toolchain capabilities, empty when all are present.

    The quality mode is the whole product, so a host that cannot measure VMAF or
    cannot encode AV1 cannot do the one thing this tool does. Checking here turns a
    confusing mid-run failure into a clear refusal before any work starts.

    The entries are grouped by prerequisite so a caller can gate on what IT needs:
    `scan` reads media with ffprobe only (HandBrake is not a scan prerequisite),
    `plan`/`encode` need everything. Callers that want the flat list take
    `all_problems()`.

    Returns:
        dict[str, list[str]]: Missing capabilities keyed by prerequisite
            ('ffprobe', 'handbrake', 'vmaf'); a key with an empty list means
            that prerequisite is satisfied.
    """
    from shrinkray.tools import handbrake as handbrake_module
    from shrinkray.tools.vmaf import detect_vmaf_style

    problems: dict[str, list[str]] = {"ffprobe": [], "handbrake": [], "vmaf": []}
    if shutil.which("ffprobe") is None:
        problems["ffprobe"].append(
            "'ffprobe' not found on PATH: install ffmpeg (ffprobe ships with it)"
        )

    binary = handbrake_module.find_handbrake()
    minimum = handbrake_module.MIN_HANDBRAKE_VERSION
    if binary is None:
        problems["handbrake"].append(
            f"'{handbrake_module.HANDBRAKE_BINARY}' not found: install HandBrake "
            f">= {minimum} (AV1 output needs svt_av1)"
        )
    elif not handbrake_module.supports_svt_av1(binary):
        version = handbrake_module.handbrake_version(binary) or "unknown version"
        problems["handbrake"].append(
            f"HandBrakeCLI ({version}) does not know the 'svt_av1' encoder: "
            f"install >= {minimum} (AV1 output needs svt_av1)"
        )

    try:
        detect_vmaf_style()
    except RuntimeError as e:
        problems["vmaf"].append(f"VMAF cannot be measured: {e}")
    return problems


def all_problems() -> list[str]:
    """Flattens `toolchain_problems()` into one message list (doctor's view).

    Returns:
        list[str]: Every missing capability's message, in prerequisite order.
    """
    grouped = toolchain_problems()
    return grouped["ffprobe"] + grouped["handbrake"] + grouped["vmaf"]
