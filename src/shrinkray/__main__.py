"""The command line interface of MetaDataScraper.

All engine logic lives in dedicated modules (scanner, encode, quality,
service, watch, report, db) — this module only defines the commands, their
options and the console presentation.
"""

import contextlib
import os
import signal
import sqlite3
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from shrinkray import db
from shrinkray.config import (
    DEFAULT_ENCODER_PRESET,
    DEFAULT_PROBE_ENCODER_PRESET,
    DEFAULT_TARGET_VMAF,
    MAX_TARGET_VMAF,
    MIN_TARGET_VMAF,
    WARN_BELOW_TARGET_VMAF,
    ConfigError,
    load_config,
    seed_config_from_env,
    target_vmaf_warning,
    validate_target_vmaf,
)
from shrinkray.engine.encoders import HDR_ESTIMATE_NOTE
from shrinkray.engine.lock import (
    EncodeBusyError,
    EncodeSlotUnavailableError,
    guard_encodes,
    holder_reason,
    restore_interrupted_source,
    try_encode_slot,
)
from shrinkray.engine.pipeline import cap_threads
from shrinkray.engine.scan import (
    find_movies,
    get_category,
    get_name,
    human_size,
    interrupted_sources,
    is_glob_argument,
    linked_sources,
    literal_folder,
    resolve_input_paths,
    scan_movies,
    unreadable_folder_message,
)
from shrinkray.engine.search import unreachable_skip_text
from shrinkray.logger import file_scope, log, log_error, log_warning
from shrinkray.replace import (
    RETAINED_SUFFIX,
    STAGING_DIR_PREFIX,
    ClaimRefused,
    RecoveryReport,
    RestoreError,
    preview_folder,
    preview_recovery,
    recover_claimed_folder,
    recover_directory,
    restore_aside_path_for,
    retained_path_for,
    staging_only,
    staging_only_reason,
    swap_interrupted,
    swap_source_for,
    unchecked_link_reason,
)
from shrinkray.tools.process import (
    Cancelled as _EncodeCancelled,
)
from shrinkray.tools.process import apply_config

if TYPE_CHECKING:
    import sqlite3

    from rich.progress import TaskID

    from shrinkray import service
    from shrinkray.config import Conf
    from shrinkray.engine.plan import QualityResult

from shrinkray.service import (
    KeptOriginal,
    MirroredLayout,
    TargetOccupied,
    TargetUnreadable,
    claim_target,
    clear_interrupted,
    clear_stale_partial,
    finished_movies,
    kept_originals,
    occupied_reason,
    output_slots,
    partial_output_path,
    publish_output,
    record_plan,
    record_quality_results,
    removing_empty_folders,
    restore_retained,
    retained_states,
    settle_partial,
)

app = typer.Typer(
    help="Quality-measured video library compressor: re-encodes a collection "
    "at measured quality (VMAF-driven CRF search) and removes baked-in black bars.",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
console = Console()

# the quality run's progress bar: the description column parses no markup and
# no emoji, because the descriptions name the file being worked on and a
# library path is data, not a style tag (issue #838) - the column is a module
# constant so the render is testable without running an encode
_PROGRESS_COLUMNS = (
    SpinnerColumn(),
    TextColumn("{task.description}", style="progress.description", markup=False),
    BarColumn(bar_width=None),
    TimeElapsedColumn(),
)

DB_FILE = Path("metadata.db")


def _unreachable_skip_note(name: str, result: "QualityResult") -> str | None:
    """The CLI line for a target-unreachable skip (issue #820).

    Args:
        name (str): The movie's display name (escaped for output here, so
            control characters and lone surrogates cannot forge the line).
        result (QualityResult): The plan or encode result.

    Returns:
        str | None: The measured-facts line, or None when the result is not a
            target-unreachable skip or recorded no best probe.
    """
    if (
        result.skipped_reason != "target unreachable"
        or result.best_probe_vmaf is None
        or result.best_probe_crf is None
    ):
        return None
    return (
        f"{db.escaped_text(name)}: Skipped: "
        f"{unreachable_skip_text(result.target_vmaf, result.best_probe_crf, result.best_probe_vmaf)}"
    )


def _database_file_status(db_file: Path) -> tuple[bool, str | None]:
    """Tells whether the database file is there, or why it cannot be inspected.

    Path.is_file returns False for every OSError (and raises it up to Python
    3.13 for a path below a folder that may not be entered), so a database in
    an unsearchable folder read as absent. Only ENOENT/ENOTDIR means the
    database is not found (issue #1048); any other stat error is returned so
    the command reports the path as unreadable.

    Args:
        db_file (Path): The database path to inspect.

    Returns:
        tuple[bool, str | None]: Whether a regular file stands at the path, or
            the error text when the path could not be inspected (None then).
    """
    try:
        info = db_file.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except (OSError, ValueError) as error:
        return False, str(error)
    return stat.S_ISREG(info.st_mode), None


def _connect_cli_db(db_file: Path, *, nothing_done: str) -> "sqlite3.Connection":
    """Opens an explicit --db for a one-shot run, or exits on a refused open.

    A database under an unsearchable folder or on a stale mount raises
    sqlite3.OperationalError; the run reports the path and the remedy in one
    line instead of a traceback (issue #1046).

    Args:
        db_file (Path): The explicit --db path to open.
        nothing_done (str): The closing consequence for this command.

    Returns:
        sqlite3.Connection: The open database connection.

    Raises:
        typer.Exit: The database could not be opened (exit code 1).
    """
    try:
        return db.connect(db_file)
    except (OSError, sqlite3.Error) as error:
        log_error(
            f"Database '{db.escaped_text(str(db_file))}' could not be opened: "
            f"{db.escaped_text(str(error))}. Check the path, the folder's permissions and"
            f" its mount; {nothing_done}."
        )
        raise typer.Exit(1) from None


def _resolve_cli_db(db_file: Path | None) -> Path:
    """Resolves the database a CLI command reads.

    An explicit --db wins. Without it, the instance database beside
    $SHRINKRAY_CONFIG is used, so doctor and retained work in the container
    without flags (issue #789) - the same resolution setup already applies
    (state_dir_for_cli). With the variable unset the working directory's
    metadata.db stays the default, as before. The kept-original lookup in
    plan/encode resolves an existing database the same way, read-only.

    Args:
        db_file (Path | None): The command's --db, when given.

    Returns:
        Path: The database file to read.
    """
    if db_file is not None:
        return db_file
    from shrinkray.engine.pause import state_dir_for_cli

    state_dir = state_dir_for_cli(None)
    return state_dir / DB_FILE if state_dir is not None else DB_FILE


# re-exports for backwards compatibility (tests and third parties import
# these from __main__)
__all__ = [
    "app",
    "find_movies",
    "get_category",
    "get_name",
    "scan_movies",
]


@app.callback()
def _before_every_command() -> None:
    """Creates the container's persistent config before any command reads it.

    Every command runs this first, so the image's first start (the server or a
    one-shot run) writes $SHRINKRAY_CONFIG from $SHRINKRAY_CONFIG_SEED (issue
    #247). Without both variables, i.e. outside the container, it does nothing.
    """
    seed_config_from_env()


@app.command("app", hidden=True)
@app.command("serve")
def app_command(
    db_file: Path = typer.Option(
        DB_FILE, "--db", help="Path of the sqlite database file (scan cache/history)."
    ),
    config_file: Path = typer.Option(
        None,
        "--config",
        help="Path of the config.json file (default: next to the db, or $SHRINKRAY_CONFIG).",
        readable=False,  # the loader names an unreadable file and the fix
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind address."),
    port: int = typer.Option(8420, "--port", min=1, max=65535, help="Bind port."),
    root: list[Path] = typer.Option(
        [],
        "--root",
        help="Folder(s) the API may operate on; the watcher re-encodes eligible "
        "files under them in place, or into $SHRINKRAY_WATCH_OUTPUT when that is "
        "set (repeatable; required). Example: --root /media",
    ),
) -> None:
    """Runs the resident app: job queue, watch loop and the local HTTP API.

    The app owns long-running work; terminal and web UI are just consumers
    of the same engine and database. Stop with Ctrl+C.
    """
    from shrinkray.server.app import StartupRefusal, run_app

    # an empty list is refused by run_app: serve must name the folder(s) it
    # may re-encode in place
    roots = [Path(r) for r in root] or None
    try:
        run_app(db_file, host=host, port=port, allowed_roots=roots, config_file=config_file)
    except StartupRefusal as error:
        # a refusal is the deliberate answer, not a crash: the root, token and
        # toolchain refusals all reach the operator as one logged line (issue
        # #771's "one line naming --root"; typer's renderer would show a
        # traceback panel and read as a crash)
        log_error(str(error))
        raise typer.Exit(1) from None


@contextlib.contextmanager
def _cancel_on_terminal_close() -> Iterator[threading.Event]:
    """Turns closing the terminal, ctrl+c and SIGTERM into a cancel.

    Closing the terminal cancels the encode (PRODUCT.md, issue #326). The
    engine's children run in their own session, so they never see the
    terminal's SIGHUP: without a handler the CLI died, its HandBrake child
    kept encoding orphaned, and the staging directory was never cleaned up.
    A signal only sets the yielded event. The engine checks it every poll
    tick, terminates its own child tree and raises Cancelled, so the CLI
    unwinds through its normal cleanup paths. A repeated signal changes
    nothing: closing a terminal under bash delivers SIGHUP twice, and an
    exception raised from the handler would unwind past the child's
    termination, orphaning it. The previous handlers come back on every
    exit path, and a signal already ignored (`nohup`, a shell's `cmd &`)
    stays ignored. After a cancel, SIGHUP and SIGTERM stay ignored instead,
    so a late repeat cannot kill the exiting command; ctrl+c is restored.
    Callers enter the scope only around the engine work, where a child
    runs; a scan before it keeps the default signal behaviour.

    Yields:
        threading.Event: Set when the first signal arrives.
    """
    cancel = threading.Event()

    def _on_signal(signum: int, frame: FrameType | None) -> None:
        cancel.set()

    if sys.platform == "win32":
        signals = [signal.SIGINT, signal.SIGTERM]
    else:
        signals = [signal.SIGHUP, signal.SIGINT, signal.SIGTERM]
    previous: dict[signal.Signals, Any] = {}
    try:
        for sig in signals:
            # an ignored signal stays ignored: `nohup` ignores SIGHUP so the
            # run survives logout, and a shell ignores SIGINT for `cmd &`
            if signal.getsignal(sig) is signal.SIG_IGN:
                continue
            # signal.signal refuses outside the main thread (ValueError): the
            # command then runs without the handler, as before issue #326
            with contextlib.suppress(OSError, ValueError):
                previous[sig] = signal.signal(sig, _on_signal)
        yield cancel
    finally:
        for sig, handler in previous.items():
            if cancel.is_set() and sig is not signal.SIGINT:
                # cancelled: the command is on its way to exit 1, and a closed
                # terminal's second SIGHUP (or a repeated SIGTERM) arriving
                # after the scope must not turn that into a kill by signal
                signal.signal(sig, signal.SIG_IGN)
                continue
            # None: the previous handler was not installed from Python
            signal.signal(sig, signal.SIG_DFL if handler is None else handler)


def _totals(movies_by_category: dict) -> tuple:
    """Calculates the total duration and size of the scanned movies.

    Args:
        movies_by_category (dict): Categories as keys and movie lists as values.

    Returns:
        tuple: Total duration as 'HH:MM:SS' string and total size in GB.
    """
    total_time = None
    total_size = 0
    for movies in movies_by_category.values():
        for value in movies:
            if value["duration"] is not None:
                total_time = calc_time(total_time, value["duration"])
            total_size += value["size"]
    return total_time, total_size


_TARGET_VMAF_HELP = (
    f"The required VMAF ({MIN_TARGET_VMAF:g}-{MAX_TARGET_VMAF:g}, at most one decimal; "
    f"below {WARN_BELOW_TARGET_VMAF:g} warns). "
    f"Default: the quality.target_vmaf config value ({DEFAULT_TARGET_VMAF:g} unless changed)."
)


def _target_vmaf_option(value: float | None) -> float | None:
    """The --target-vmaf flag's callback: the shared target rules (issues
    #596, #785).

    The rules live in the config's shared validator; a refused target rejects
    at parse time with exit code 2 and the message naming the rule. A target
    in the warning band prints the shared warning to stderr.

    Raises:
        typer.BadParameter: More than one decimal place or outside the bounds.
    """
    if value is None:
        return value
    try:
        checked = validate_target_vmaf(value)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    warning = target_vmaf_warning(checked)
    if warning is not None:
        typer.echo(warning, err=True)
    return checked


def _config_for_cli(config_file: Path | None) -> "Conf":
    """Loads the config for a one-shot run, or exits on a refused file.

    The loader's 80-92.9 warning is suppressed here: the command prints one
    warning for its effective target (the flag's value or, without the flag,
    the configured one), so a run never shows the sentence twice (issue #785).

    Raises:
        typer.Exit: The config file cannot be read, is not valid JSON or fails
            validation (exit code 1); the one-line error names the file, the
            problem and the remedy.
    """
    try:
        return load_config(config_file=config_file, warn_target=False)
    except ConfigError as error:
        log_error(str(error))
        raise typer.Exit(1) from None


@app.command()
def encode(
    path: str = typer.Argument(
        ...,
        help="A movie file, a folder, or a glob pattern (e.g. D:\\Movies).",
    ),
    output_dir: Path | None = typer.Argument(
        None,
        help=(
            "Directory for the encoded files. Omit it to encode IN PLACE: each "
            "verified output takes the source's own path and the original is "
            "renamed aside and kept (never deleted)."
        ),
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be encoded without encoding."
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Re-encode files even if the output already exists. Only an output the "
        "database records for the same file is replaced; one that merely looks like an "
        "earlier output is kept beside it as '<name>.shrinkray-original'.",
    ),
    quality: bool = typer.Option(
        True,
        "--quality/--fixed",
        hidden=True,
        help=(
            "Accepted for one release: quality mode IS the only encode mode "
            "(the fixed-preset path was removed with issue #202). --fixed "
            "is also accepted but ignored; both flags change nothing."
        ),
    ),
    target_vmaf: float | None = typer.Option(
        None,
        "--target-vmaf",
        callback=_target_vmaf_option,
        help=_TARGET_VMAF_HELP,
    ),
    crop_samples: int = typer.Option(
        10,
        "--crop-samples",
        min=1,
        help=(
            "cropdetect windows per movie (more samples can only shrink "
            "the crop, the safe direction for an irreversible crop)."
        ),
    ),
    sample_every: float | None = typer.Option(
        None,
        "--sample-every",
        min=0.0,
        help=(
            "Seconds of runtime per probe window (coverage stays a fixed "
            "fraction of the file; an explicit flag wins over a configured "
            "quality.sample_count, 0 falls back to --sample-count). Default: "
            "the quality.sample_every config value."
        ),
    ),
    sample_count: int | None = typer.Option(
        None,
        "--sample-count",
        min=1,
        help="Probe windows, overriding --sample-every when set explicitly. Default: quality.sample_count when configured, otherwise density (quality.sample_every).",
    ),
    replan: bool = typer.Option(
        False,
        "--replan",
        help=(
            "Ignore stored plans and re-probe every movie "
            "(a plan normally lets the encode skip probing)."
        ),
    ),
    replace: bool = typer.Option(
        False,
        "--replace",
        help=(
            "Swap each verified encode into its source's path, renaming the "
            "original aside and keeping it (never deleted). Implied when no "
            "output directory is given, so it only matters alongside one."
        ),
    ),
    probe_encoder_preset: str | None = typer.Option(
        None,
        "--probe-encoder-preset",
        help=(
            "Encoder speed preset for the PROBE encodes "
            "(a measurement setting; SVT-AV1 speed -1 to 10, higher = faster - a lower preset is slower and compresses better). "
            "Default: the handbrake.probe_encoder_preset config value. "
            "Changing it invalidates stored plans "
            "(they are re-probed)."
        ),
    ),
    encoder_preset: str | None = typer.Option(
        None,
        "--encoder-preset",
        help=(
            "Encoder speed preset for the FINAL encode "
            "(an output setting; SVT-AV1 speed -1 to 10, higher = faster; "
            "a lower preset is slower and compresses better). "
            "Default: the handbrake.encoder_preset config value. "
            "The probes "
            "run --probe-encoder-preset."
        ),
    ),
    threads: int = typer.Option(
        0,
        "--threads",
        min=0,
        help=(
            "Per-encode thread cap; 0 or omitted uses handbrake.max_threads "
            "(whose 0 means all cores). Keeps cores free for "
            "a media server or desktop work during long encodes."
        ),
    ),
    db_file: Path | None = typer.Option(
        None,
        "--db",
        help=(
            "Path of the sqlite database file (scan cache/history). Omit it and "
            "the run records nothing (no database is created); an existing instance "
            "database (beside $SHRINKRAY_CONFIG, else ./metadata.db) is still checked "
            "read-only for an operator-kept original."
        ),
    ),
    config_file: Path = typer.Option(
        None,
        "--config",
        help="Path of the config.json file (default: next to the db, or $SHRINKRAY_CONFIG).",
        readable=False,  # the loader names an unreadable file and the fix
    ),
) -> None:
    """Re-encodes the found movies with HandBrake to reduce their file size.

    Exit code 0 when every file was encoded or skipped; exit code 1 when at
    least one file failed or the run was cancelled or aborted.
    """

    config = _config_for_cli(config_file)
    # the flag wins; without it the config's required VMAF applies (issue #252).
    # The loader is silent about the configured target so this run warns once
    # for its effective target (issue #785); the flag's own callback already
    # warned for a flag value.
    if target_vmaf is None:
        target_vmaf = config.target_vmaf
        warning = target_vmaf_warning(target_vmaf)
        if warning is not None:
            typer.echo(warning, err=True)
    # the presets follow the same rule (issue #328): the config keys
    # (handbrake.probe_encoder_preset / handbrake.encoder_preset - what the
    # TUI saves and the resident app honours) are the defaults, an explicit
    # flag wins. They were hardcoded constants here, so the same saved
    # config produced different encodes in Mode A than in Mode B.
    probe_encoder_preset = (
        config.handbrake_probe_encoder_preset
        if probe_encoder_preset is None
        else probe_encoder_preset
    )
    encoder_preset = config.handbrake_encoder_preset if encoder_preset is None else encoder_preset
    apply_config(config)
    # encode probes and re-encodes: it needs the whole toolchain (issue #194)
    from shrinkray.service import all_problems

    encode_problems = all_problems()
    if encode_problems:
        for problem in encode_problems:
            log_error(problem)
        raise typer.Exit(1)
    connection = (
        _connect_cli_db(db_file, nothing_done="nothing was encoded")
        if db_file is not None
        else None
    )
    try:
        # a named file whose swap a crash interrupted is put back first, through
        # the folder's slot, or the resolution below reports it as missing
        # (issue #774 round 6); a glob names no single file. A dry run takes
        # no slot and touches nothing: it says what a real run would do. A
        # bracket-named file reaches this branch too (`[' is legal in a name,
        # #200): its exact path's swap state is recovered by name, even below
        # a dot-directory the folder walk skips (round 5, finding 1).
        if not any(char in path for char in "*?"):
            named = Path(path)
            # a path below a folder that may not be entered (or a link loop)
            # cannot be inspected: up to Python 3.13 the swap helpers raise
            # PermissionError for it, so leave it to the resolution below,
            # which names it and exits 1 (#898)
            try:
                named.stat()
                inspectable = True
            except (FileNotFoundError, NotADirectoryError):
                inspectable = True  # an empty source path may still have swap siblings
            except OSError as error:
                inspectable = False
                log_warning(f"'{db.escaped_text(path)}' {unchecked_link_reason(error)}")
            if inspectable:
                if dry_run:
                    try:
                        source = swap_source_for(named)
                    except (OSError, RuntimeError) as error:
                        log_warning(f"'{path}' {unchecked_link_reason(error)}")
                        source = named
                    if swap_interrupted(source):
                        where = "" if source == named else f" at '{source}'"
                        log_warning(
                            f"'{path}' has an interrupted swap{where} (its original is retained "
                            "beside the empty path); a real run restores it first - this dry run "
                            "leaves it untouched"
                        )
                        raise typer.Exit(0)
                    if staging_only(source):
                        log_error(f"'{path}': {staging_only_reason(source)}")
                        raise typer.Exit(1)
                else:
                    refused = restore_interrupted_source(named, "encode-cli")
                    if refused is not None:
                        log_error(f"'{path}': interrupted swap not recovered: {refused}")
                        raise typer.Exit(1)
        # a folder or glob gets the recovery `retained recover --dir` and the
        # boot walk run (issue #839). It runs BEFORE resolve_input_paths: an
        # interrupted source is not a file discovery finds, so it would be
        # missing from the run, and a glob with no other match would raise
        # "matched no movie file".
        recovery = _recover_covered_swaps(path, config.extensions, output_dir, dry_run)
        # the output directory must never be a scan target (previous outputs
        # would be re-encoded/re-probed)
        unreadable_folders: list[Path] = []
        warned_folders: list[Path] = []

        def report_recovery_unlisted() -> None:
            """Prints the recovery's unreadable folders the listing did not report.

            Both walks see the same folder; its `skipped ... could not be read`
            warning would otherwise repeat the listing's own line (issue #935
            review). A folder whose read error was not a permission refusal is
            suppressed too when the listing already warned about it.
            """
            listed = [
                Path(os.path.realpath(folder)) for folder in (*unreadable_folders, *warned_folders)
            ]
            for folder, reason in recovery.unlisted.items():
                real = Path(os.path.realpath(folder))
                if any(real == one or real.is_relative_to(one) for one in listed):
                    continue
                _warn_skipped_unreadable(folder, reason)

        try:
            root, files, walked = resolve_input_paths(
                path,
                config.extensions,
                exclude=output_dir,
                unreadable=unreadable_folders,
                warned=warned_folders,
            )
        except FileNotFoundError as e:
            report_recovery_unlisted()
            if recovery.would_match:
                # a dry run of a glob whose only matches are the interrupted
                # sources it says it would restore: a real run restores them
                # first and resolves them, so this is not an error
                raise typer.Exit(0) from None
            log_error(str(e))
            raise typer.Exit(1) from e
        except BaseException:
            # an interrupt before the listing returns must not swallow the
            # recovery's unreadable folders (issue #935 review)
            report_recovery_unlisted()
            raise
        report_recovery_unlisted()
        # a folder scan hands on the target of a link even when it is missing;
        # one the recovery just named as still empty has nothing to encode, and
        # waiting for it to settle would only run into the timeout
        unrecovered = set(recovery.left_empty)
        files = [file for file in files if file not in unrecovered or os.path.exists(file)]
        # where the encodes land below the output directory (issue #837), in
        # two-folder mode only. A folder or glob mirrors under the resolved
        # root (a glob's leading literal directory), and a linked file lands
        # where the library shows it; a single FILE argument stands for itself:
        # resolve_input_paths returns its parent as the root, and the parent
        # would make the layout's inside-library guard refuse an output folder
        # beside the source. library_root_of treats an existing file as its
        # own folder, so the single-file target stays `output_dir / name`.
        named_file = not is_glob_argument(path) and os.path.isfile(path)
        layout: MirroredLayout | None = None
        if output_dir is not None:
            layout = MirroredLayout.of(
                output_dir,
                [files[0] if named_file else root],
                linked_sources(path, root, files, config.extensions, exclude=output_dir),
            )
        _, movies, _ = scan_movies(
            root, config, connection=connection, exclude=output_dir, files=files, walked=walked
        )
        if dry_run and connection is not None:
            # the dry run encodes nothing, so a file the database cannot hold
            # would otherwise be skipped without a word; report it by name and
            # fail like the real run does
            unstorable = [movie for movie in movies if not db.is_storable_path(movie)]
            if unstorable:
                for movie in unstorable:
                    log_error(f"Skipping {db.unstorable_message(movie)}.")
                raise typer.Exit(1)
        # in place: the encode needs a real path, so it lands in a working
        # directory INSIDE the library root - the same filesystem, so the swap's
        # two renames stay atomic and cheap. The output directory only says
        # where the bytes are written; the swap target is always the source.
        work: contextlib.AbstractContextManager[str] = (
            contextlib.nullcontext(str(output_dir))
            if output_dir is not None
            else tempfile.TemporaryDirectory(prefix=STAGING_DIR_PREFIX, dir=root)
        )
        # the signal scope is the outer context: a signal that arrives while
        # the staging directory (possibly a multi-GB partial output) is being
        # removed is absorbed, so the cleanup always completes
        with _cancel_on_terminal_close() as cancel, work as staging:
            _record_encodes(
                connection,
                movies,
                Path(staging),
                config,
                dry_run,
                overwrite,
                quality,
                target_vmaf,
                threads,
                db_file,
                replan,
                probe_encoder_preset,
                encoder_preset,
                crop_samples,
                sample_every,
                sample_count,
                output_dir is None or replace,
                in_place=output_dir is None,
                cancel=cancel,
                layout=layout,
                restored=len(recovery.restored),
                left_empty=recovery.left_empty,
                unreadable=unreadable_folders,
            )
    finally:
        if connection is not None:
            connection.close()


def _swap_into_place(
    connection: "sqlite3.Connection | None",
    source: Path,
    output: Path,
    encode_id: int | None = None,
    error: str | None = None,
    input_size: int | None = None,
    input_mtime: float | None = None,
    in_place: bool = False,
) -> "service.SwapOutcome":
    """Swaps a verified encode into the source's path, reporting it to the console.

    Thin CLI wrapper over `service.swap_encode_into_place` (issue #192): the
    in-place contract is one code path for the CLI and the job worker; this
    adds only the console sentence. The swap gates and the ledger write live
    there.

    Args:
        connection: The database connection, or None for a stateless run (the
            swap still happens, but no ledger row is written).
        source: The library file the output replaces.
        output: The verified encoded file.
        encode_id: The encode row the run just wrote (None: stateless).
        error: A verification finding from the encode (a swap on an unverified
            artifact would make the finding permanent; None: nothing to check).
        input_size: The source's size in the run identity (issue #436), passed
            through to the swap gate (issue #585).
        input_mtime: The source's mtime in the run identity (issue #436).
        in_place: False by default, the safe mode, for the two-folder
            `--replace` form which keeps its output until settled; True for
            the in-place form (no output folder), where a refused encode is
            removed at once while the source stands.
    """
    from shrinkray import service

    outcome = service.swap_encode_into_place(
        connection, source, output, encode_id, error, input_size, input_mtime, in_place=in_place
    )
    if not outcome.replaced:
        return outcome
    retained = outcome.retained_path
    if retained is None:  # unreachable when replaced, for mypy
        return outcome
    gb = (outcome.size_before or 0) / (1024**3)
    if connection is not None:
        console.print(
            f"[green]Replaced '{escape(db.escaped_text(source.name))}': the original is retained at "
            f"'{escape(db.escaped_text(retained.name))}' ({gb:.2f} GB); delete it "
            f"when you are satisfied (see `shrinkray retained list`).[/green]",
            emoji=False,
            soft_wrap=True,
        )
    else:
        console.print(
            f"[green]Replaced '{escape(db.escaped_text(source.name))}': the original is retained at "
            f"'{escape(db.escaped_text(retained.name))}' ({gb:.2f} GB); delete it "
            f"when you are satisfied. This run used no database, so the swap is "
            f"not in `retained list`.[/green]",
            emoji=False,
            soft_wrap=True,
        )
    return outcome


def _quality_progress_callback(progress: Progress, task: "TaskID") -> Callable[[dict], None]:
    """Builds a progress callback for the quality engine (CLI variant).

    The engine streams {'stage': 'encode', 'percent': 0-100, 'movie': name}
    during the final encode and {'stage': 'probe', 'detail': ...} step
    events during probing => the bar's description tells the probing stage
    until the first percent arrives.

    Args:
        progress: The rich Progress instance.
        task: The task id created for the quality run.

    Returns:
        Callable[[dict], None]: The callback to hand to encode_with_quality.
    """

    def callback(data: dict) -> None:
        stage = data.get("stage")
        file = data.get("file") or {}
        movie = file.get("movie", "movie")
        encode = data.get("encode") or {}
        if stage == "encode" and encode.get("percent") is not None:
            progress.update(
                task,
                description=f"Encoding '{movie}'",
                completed=float(encode["percent"]),
            )
        elif stage in ("decision", "bars", "samples", "crf-search"):
            # probing streams its steps (bars, samples, size probe, CRF
            # bisect) — the bar's description tracks them; its total is
            # the movie count, so only the description moves here
            progress.update(task, description=f"Probing: {data.get('detail', '...')}")

    return callback


def _record_encodes(
    connection: "sqlite3.Connection | None",
    movies: list[Path],
    output_dir: Path,
    config: "Conf",
    dry_run: bool,
    overwrite: bool,
    quality: bool,
    target_vmaf: float,
    threads: int | None,
    db_file: Path | None,
    replan: bool = False,
    probe_encoder_preset: str = DEFAULT_PROBE_ENCODER_PRESET,
    encoder_preset: str = DEFAULT_ENCODER_PRESET,
    crop_samples: int = 10,
    sample_every: float | None = None,
    sample_count: int | None = None,
    replace: bool = False,
    in_place: bool = False,
    cancel: "threading.Event | None" = None,
    layout: MirroredLayout | None = None,
    restored: int = 0,
    left_empty: Sequence[Path] = (),
    unreadable: Sequence[Path] = (),
) -> None:
    """Runs the encoding and records the results in the database.

    Args:
        connection: The database connection.
        movies (list[Path]): The movie files to encode.
        output_dir (Path): Directory for the encoded files (each file at its
            library-relative path below it in two-folder mode, issue #837).
        config (Conf): The config settings.
        dry_run (bool): Only show what would be encoded.
        overwrite (bool): Whether existing output files may be replaced.
        quality (bool): Accepted as a no-op alias (quality mode IS the only mode).
        target_vmaf (float): VMAF quality floor for quality mode.
        db_file (Path): The database file (failure-evidence logs location).
        replan (bool): Ignore stored plans and re-probe (quality mode).
        probe_encoder_preset (str): The PROBE's speed preset (measurement).
        encoder_preset (str): The FINAL encode's speed preset (output).
        cancel (threading.Event | None): Set by the terminal-close/interrupt
            handler (issue #326): the engine checks it between steps and
            terminates the running child tree, so the CLI unwinds and the
            TemporaryDirectory cleanup runs.
        in_place (bool): True when no output directory was given, so the
            directory the run writes into is its own private staging directory:
            nothing else ever locks it, and only each movie's folder is contended.
        layout (MirroredLayout | None): Where each file lands below the output
            directory (issue #837). None for an in-place run: its staging
            directory sits inside the library, where the layout's guards would
            refuse every file.
        restored (int): How many sources the recovery before the run put back
            (issue #839), for the summary.
        left_empty (Sequence[Path]): The sources that recovery left with an
            empty path; the summary names the ones still empty at the end.
        unreadable (Sequence[Path]): Folders the listing could not read; the
            closing summary counts them apart from the failed files and the
            exit status is non-zero (issue #935).
    """
    # one precedence for every entry point (issue #526): an explicit flag,
    # then quality.sample_count when set, then quality.sample_every (density,
    # the product's default). The count no longer shadows density by always
    # carrying the schema's old default of 3.
    sample_every, sample_count, sample_seconds = config.probe_settings(
        sample_every, sample_count, None
    )
    from shrinkray.engine.pipeline import encode_with_quality
    from shrinkray.tools.ffprobe import probe_duration_seconds

    # already encoded AND output still present? (unless --overwrite)
    # => batch resume: an interrupted run skips everything it finished before
    encoded_paths: set[str] = set()
    if not overwrite and not dry_run and connection is not None:
        encoded_paths = finished_movies(connection, movies, output_dir, layout)

    if not dry_run:
        encoded_count = 0
        skipped_count = 0
        failed_count = 0
        unreadable_folders = sorted(set(unreadable))
        bytes_before = 0
        bytes_after = 0
        # measured-facts lines for target-unreachable skips (issue #820):
        # printed after the progress bar so the bar cannot swallow them, or
        # flushed in the cancellation/failure handlers so completed skips are
        # not lost when a later file stops the run
        unreachable_notes: list[str] = []

        def print_unreachable_notes() -> None:
            for note in unreachable_notes:
                console.print(escape(note), emoji=False, soft_wrap=True)
            unreachable_notes.clear()

        # sources whose path a failed swap left empty: the summary must never
        # call those untouched
        left_missing: set[Path] = set()

        def counted_size(path: Path) -> int:
            """The source's current size for a skip's byte total (0 when unreadable)."""
            try:
                return path.stat().st_size
            except OSError:
                return 0

        def is_lost(path: Path) -> bool:
            """Whether the source is gone or cannot be read at its path."""
            try:
                path.stat()
            except OSError:
                return True
            return False

        try:
            # the slot is taken PER MOVIE, on the movie's own directory (issue
            # #230, #379): that is where the staging copy and the swap's two
            # renames happen, so it is the key the job and the watcher agree on.
            # A library root is not an identity - roots nest.
            from shrinkray.engine.pause import manual_encode, state_dir_for_cli
            from shrinkray.engine.watch import wait_until_settled

            if sys.stdin.isatty() and sys.stdout.isatty():
                # the single-file case runs in a console (issue #250): say
                # what closing it does before hours of work start
                console.print(
                    "[yellow]Keep this terminal open: closing it cancels the encode. "
                    "The source file stays untouched until the finished result is "
                    "swapped in.[/yellow]"
                )
            # a resident watcher on the same data folder yields while this
            # runs (issue #250); the marker goes away when the run ends
            with (
                manual_encode(state_dir_for_cli(db_file)),
                # live progress for the whole quality run: a 4-hour encode
                # must not look like a hang. The engine streams
                # {'stage': 'encode', 'percent': ...} during the final
                # encode; probing has no percent => the bar shows that stage
                # as a spinning description.
                Progress(*_PROGRESS_COLUMNS, console=console, transient=True) as progress,
            ):
                progress_task = progress.add_task("Waiting for the first movie...", total=100)
                quality_progress = _quality_progress_callback(progress, progress_task)
                for i, movie in enumerate(movies, 1):
                    with file_scope(i, len(movies)):
                        if connection is not None and not db.is_storable_path(movie):
                            log_error(f"Skipping {db.unstorable_message(movie)}.")
                            failed_count += 1
                            size = counted_size(movie)
                            bytes_before += size
                            bytes_after += size
                            continue
                        if layout is not None:
                            clear_interrupted(connection, output_dir, layout, movie)
                        if str(movie) in encoded_paths:
                            log(f"Skipping '{movie.name}': already encoded (use --overwrite).")
                            skipped_count += 1
                            size = counted_size(movie)
                            bytes_before += size
                            bytes_after += size
                            continue
                        # the stability witness the watcher uses, before any
                        # gate or sample (issue #437): a one-shot CLI run on a
                        # file a mover is still writing must not decide on it
                        # - torn probes and a cache entry under a torn identity
                        # are the cost. A settled file costs no wait (#479); a
                        # file that never settles, or a stalled sparse
                        # download, is reported and skipped (NOT marked
                        # encoded - a later run re-decides it).
                        unsettled = wait_until_settled(movie, cancel=cancel)
                        if unsettled is not None:
                            log_error(
                                f"'{movie.name}' skipped: {unsettled}; "
                                "run the encode again once the file is complete"
                            )
                            skipped_count += 1
                            size = counted_size(movie)
                            bytes_before += size
                            bytes_after += size
                            continue
                        # the mirrored target (issue #837): formed before any
                        # probing, so a refused path costs no CRF search, and
                        # the occupied rule is decided before a slot is held.
                        # The flat name stays for in-place runs, where the
                        # layout does not apply.
                        target = output_dir / movie.name
                        written = target
                        if layout is not None:
                            try:
                                target = layout.target(movie)
                            except ValueError as e:
                                # a per-file refusal (a target inside the
                                # library, a symlink or hardlink target): the
                                # file is skipped, the run continues. A path
                                # that cannot be read is a failure instead
                                if isinstance(e, TargetUnreadable):
                                    log_error(f"'{movie.name}' not encoded: {e}")
                                    failed_count += 1
                                else:
                                    log_error(f"'{movie.name}' skipped: {e}")
                                    skipped_count += 1
                                size = counted_size(movie)
                                bytes_before += size
                                bytes_after += size
                                continue
                            # the engine writes a partial name that is moved
                            # onto the target once the encode is complete: a
                            # failed or killed encode never stands at a name
                            # the next run keeps as a finished output
                            written = partial_output_path(target)
                            if not overwrite and not replace:
                                # the resident job's rule (issue #775): a file
                                # at the target is kept, never written over.
                                # Asked before any probing, and again under
                                # the slot (claim_target). --replace writes
                                # nothing at the target: it swaps from the
                                # partial name
                                reason = occupied_reason(connection, movie, target)
                                if reason is not None:
                                    log(f"Skipping '{movie.name}': {reason}")
                                    skipped_count += 1
                                    size = counted_size(movie)
                                    bytes_before += size
                                    bytes_after += size
                                    continue
                        progress.update(
                            progress_task, description=f"Probing '{movie.name}'...", completed=0
                        )
                        # the slot is keyed on the MOVIE'S OWN DIRECTORY in place:
                        # the staging copy and the swap's two renames happen there,
                        # so it is the key the job and the watcher can agree on
                        # (#379); two-directory mode keys on the output directory
                        # and the folder the file lands in (output_slots).
                        # `--output-dir X --replace` also swaps into the movie's
                        # folder, so that is contended and taken too (in sorted
                        # path order, never nested per directory).
                        # one lock order, so two CLI runs cannot deadlock; the
                        # paths are RESOLVED before deduping, or two spellings of one
                        # directory (relative, a symlink) would take the same lock
                        # twice and the run would refuse itself
                        if in_place:
                            # the staging directory is this run's own private
                            # temp dir: nothing else ever locks it, so guarding it
                            # excludes no one - only the movie's folder is contended
                            targets = [movie.parent.resolve()]
                        elif replace:
                            targets = sorted(
                                {movie.parent.resolve(), *output_slots(output_dir, target)}
                            )
                        else:
                            targets = output_slots(output_dir, target)
                        with (
                            removing_empty_folders(output_dir, target),
                            contextlib.ExitStack() as slots,
                        ):
                            try:
                                for slot_dir in targets:
                                    slots.enter_context(
                                        guard_encodes(slot_dir, holder="encode-cli")
                                    )
                            except EncodeBusyError as e:
                                landing = target.parent.resolve()
                                if slot_dir != landing or landing == output_dir.resolve():
                                    raise
                                # only the files of this one folder need it: a
                                # name the output filesystem refuses, or another
                                # run in there, must not end the whole run
                                log_error(f"'{movie.name}' not encoded: {e}")
                                if isinstance(e, EncodeSlotUnavailableError):
                                    failed_count += 1
                                else:
                                    skipped_count += 1
                                size = counted_size(movie)
                                bytes_before += size
                                bytes_after += size
                                continue
                            if layout is not None:
                                try:
                                    if replace:
                                        clear_stale_partial(movie, target)
                                    else:
                                        claim_target(connection, movie, target, overwrite=overwrite)
                                except TargetOccupied as e:
                                    log(f"Skipping '{movie.name}': {e}")
                                    skipped_count += 1
                                    size = counted_size(movie)
                                    bytes_before += size
                                    bytes_after += size
                                    continue
                                # before the slot is released, however the
                                # encode ends; a published output is gone from
                                # this name already
                                slots.callback(
                                    settle_partial,
                                    movie,
                                    written,
                                    target,
                                    probe_duration_seconds(movie),
                                )
                            try:
                                result = encode_with_quality(
                                    movie,
                                    written,
                                    target_vmaf=target_vmaf,
                                    min_saving_percent=config.min_saving_percent,
                                    db_file=db_file,
                                    encoder_threads=cap_threads(
                                        threads or config.handbrake_max_threads
                                    ),
                                    progress=quality_progress,
                                    force_reprobe=replan,
                                    probe_encoder_preset=probe_encoder_preset,
                                    encoder_preset=encoder_preset,
                                    min_source_height=config.min_source_height,
                                    min_source_width=config.min_source_width,
                                    min_source_size_gb=config.min_source_size_gb,
                                    candidate_codecs=tuple(config.candidate_codecs),
                                    crop_sample_count=crop_samples,
                                    sample_every=sample_every,
                                    sample_count=sample_count,
                                    sample_seconds=sample_seconds,
                                    cancel=cancel,
                                    audio_languages=config.handbrake_audio_languages,
                                    subtitle_languages=config.handbrake_subtitle_languages,
                                )
                            except (RuntimeError, OSError) as e:
                                if cancel is not None and cancel.is_set():
                                    # a child the signal killed reads as this file's
                                    # failure: the run ends, it does not go on
                                    raise _EncodeCancelled("cancelled by user") from e
                                # one file that cannot be measured or encoded must
                                # not end the run (issue #877). OSError: the engine's
                                # own reads of the source can fail, on a network
                                # mount for one
                                log_error(f"Encoding '{movie.name}' failed: {e}")
                                failed_count += 1
                                size = counted_size(movie)
                                bytes_before += size
                                bytes_after += size
                                continue
                            if cancel is not None and cancel.is_set():
                                # a signal after the engine's last check (the
                                # encode finished, or a short probe it killed in
                                # our process group): honour it before anything
                                # is recorded or swapped - the source stays as is
                                raise _EncodeCancelled("cancelled by user")
                            # NO green Verified print here (issue #471 round 2,
                            # finding 2): the engine's verification line says the
                            # same thing on stderr
                            if result.success:
                                saved = result.saved_percent
                                # a successful encode is always a shrink (the engine
                                # refuses a grown output, issue #130), so this cannot
                                # read as a gain; assert it rather than print a lie
                                assert saved >= 0, f"success with saved={saved}%: {result.error}"
                                # NO per-file green line here (issue #471 round 1,
                                # finding 1): the engine's outcome line says the same
                                # thing on stderr; two lines per event in docker logs
                                # violated the one-line property
                                if connection is not None:
                                    outcome = record_quality_results(
                                        connection,
                                        movie,
                                        result,
                                        config,
                                        # in place the artifact's real location is the
                                        # source's own path once the swap succeeds
                                        # (issue #232); the row records it up front and
                                        # a DECLINED swap clears it, because the encode
                                        # is then discarded
                                        final_output=movie if replace else None,
                                        unmoved=layout is not None and not replace,
                                    )
                                else:
                                    outcome = None
                                swapped = True
                                unmoved = False
                                if layout is not None and not replace:
                                    try:
                                        reason = publish_output(
                                            connection,
                                            movie,
                                            written,
                                            target,
                                            overwrite=overwrite,
                                            encode_id=outcome.encode_id if outcome else None,
                                            error=result.error,
                                            input_size=result.input_size,
                                            input_mtime=getattr(result, "input_mtime", None),
                                        )
                                    except OSError as e:
                                        # hours of work are gone: a failure,
                                        # where a file that is kept at the
                                        # output path is a skip
                                        reason = str(e)
                                        unmoved = True
                                    if reason is not None:
                                        log_error(f"'{movie.name}': {reason}")
                                        swapped = False
                                if replace:
                                    # straight from the partial name: an encode
                                    # whose swap is declined or killed must not
                                    # stand at the output name, where the next
                                    # run would keep it and skip the source
                                    swapped = _swap_into_place(
                                        connection,
                                        movie,
                                        written,
                                        outcome.encode_id if outcome else None,
                                        error=result.error,
                                        input_size=result.input_size,
                                        input_mtime=getattr(result, "input_mtime", None),
                                        in_place=in_place,
                                    ).replaced
                                bytes_before += result.input_size
                                if swapped:
                                    if connection is not None:
                                        db.clear_failure(connection, movie)
                                    encoded_count += 1
                                    bytes_after += result.output_size
                                elif (
                                    replace
                                    and not movie.exists()
                                    and retained_path_for(movie).exists()
                                ):
                                    # a swap whose move into place AND restore
                                    # both failed left the source's path empty
                                    # (the original survives only under its
                                    # retained name; the swap logged where):
                                    # a failure, never an untouched skip. A
                                    # source that vanished during the encode
                                    # declines before any rename and stays a
                                    # skip below, as the job classifies it
                                    failed_count += 1
                                    left_missing.add(movie)
                                    bytes_after += result.input_size
                                elif unmoved:
                                    failed_count += 1
                                    bytes_after += result.input_size
                                else:
                                    # a DECLINED swap keeps the source, exactly
                                    # as the resident job classifies it
                                    # (jobs.py): skipped, never failed
                                    skipped_count += 1
                                    bytes_after += result.input_size
                                # a verification finding is logged by the engine's
                                # tracks check (its own error line) and rides
                                # result.error (issue #471 round 3, finding 1);
                                # with replace, the swap above declined and kept
                                # the original
                            elif result.skipped_reason is not None:
                                # NO per-file yellow line here (issue #471 round 1,
                                # finding 1): the engine's skip line says it; record
                                # so future runs do not re-probe
                                if connection is not None:
                                    record_quality_results(connection, movie, result, config)
                                note = _unreachable_skip_note(movie.name, result)
                                if note is not None:
                                    unreachable_notes.append(note)
                                skipped_count += 1
                                bytes_before += result.input_size
                                bytes_after += result.input_size
                            else:
                                log_error(f"Encoding '{movie.name}' failed: {result.error}")
                                failed_count += 1
                                bytes_before += result.input_size
                                bytes_after += result.input_size
        except _EncodeCancelled as e:
            # the disk watchdog fired (free space hit the floor mid-encode)
            # or the job/user cancel event set in - the partial output is
            # already removed by the engine, so exit honestly
            print_unreachable_notes()
            log_error(str(e))
            raise typer.Exit(1) from e
        except (RuntimeError, FileNotFoundError) as e:
            print_unreachable_notes()
            log_error(str(e))
            raise typer.Exit(1) from e

        # the closing line is printed AFTER the Progress context: its transient
        # bar would swallow a line printed inside it. markup=False keeps an output
        # directory's brackets literal in the console output.
        print_unreachable_notes()
        if bytes_before:
            saved_percent = round((1 - bytes_after / bytes_before) * 100, 1)
            totals = (
                f"{bytes_before / 1024**3:.2f} GB -> {bytes_after / 1024**3:.2f} GB "
                f"({saved_percent:.1f}% saved)"
            )
        else:
            totals = "0.00 GB -> 0.00 GB (no bytes to total)"
        # what the recovery before the run did or could not do is part of the
        # closing line: it never calls a source untouched that was renamed back
        # or whose path is empty (issue #839). Looked at now, because the
        # encoder that held a folder may have finished its swap meanwhile. One
        # that came back in time to join the run is in the run's own counts below
        still_empty = [
            source for source in left_empty if source not in movies and not os.path.exists(source)
        ]
        recovered = ""
        if restored:
            recovered += f"{restored} source(s) restored from an interrupted swap. "
        if still_empty:
            names = ", ".join(f"'{source}'" for source in still_empty)
            recovered += (
                f"{len(still_empty)} source path(s) still empty after an interrupted "
                f"swap (see the errors above): {names}. "
            )
        # asked of every source once the run is over, not where each file was
        # settled: a source can go away before its turn or after it, and the
        # summary must not call it untouched then
        lost_sources = [m for m in movies if m not in left_missing and is_lost(m)]
        for movie in lost_sources:
            log_error(f"The source '{movie}' is missing or cannot be read at the end of the run.")
        missing = []
        if left_missing:
            missing.append(
                f"{len(left_missing)} source path(s) left empty by a failed swap; "
                f"the originals are kept as '<name>{RETAINED_SUFFIX}' (see the errors above)."
            )
        if lost_sources:
            missing.append(
                f"{len(lost_sources)} source(s) missing or unreadable at the end of the run "
                "(see the errors above)."
            )
        if missing:
            clause = " ".join(missing)
        elif encoded_count == 0:
            subject = "every other source" if recovered else "every source"
            clause = f"No file was encoded; {subject} is untouched."
        elif replace:
            clause = f"Originals of encoded files are kept as '<name>{RETAINED_SUFFIX}'."
        else:
            subject = "Other sources" if recovered else "Sources"
            clause = f"{subject} are untouched; outputs are in '{output_dir}'."
        # a folder the listing could not read is counted apart from the failed
        # files: it is no film, and the operator has to look at the error lines
        # above for its name (issue #935 review)
        unlisted = ""
        if unreadable_folders:
            unlisted = (
                f"{len(unreadable_folders)} folder(s) could not be listed (see the errors above). "
            )
        console.print(
            f"Encoded {encoded_count} file(s), skipped {skipped_count}, "
            f"failed {failed_count}: {totals}. {recovered}{unlisted}{clause}",
            markup=False,
            emoji=False,
            soft_wrap=True,
        )
        if failed_count or unreadable_folders:
            # raised outside the try: typer.Exit subclasses RuntimeError, and a
            # raise inside would be caught by the handler above and logged as a
            # bogus error line
            raise typer.Exit(1)


@app.command()
def plan(
    path: str = typer.Argument(
        ...,
        help="A movie file, a folder, or a glob pattern (e.g. D:\\Movies).",
    ),
    quality: bool = typer.Option(
        True,
        "--quality/--fixed",
        hidden=True,
        help="Accepted for one release: planning is always quality mode "
        "(the fixed-preset plan was removed with issue #202); both flags "
        "change nothing.",
    ),
    target_vmaf: float | None = typer.Option(
        None,
        "--target-vmaf",
        callback=_target_vmaf_option,
        help=_TARGET_VMAF_HELP,
    ),
    crop_samples: int = typer.Option(
        10,
        "--crop-samples",
        min=1,
        help="cropdetect windows per movie (more samples can only shrink the crop).",
    ),
    sample_every: float | None = typer.Option(
        None,
        "--sample-every",
        min=0.0,
        help=(
            "Seconds of runtime per probe window (coverage stays a fixed "
            "fraction of the file; an explicit flag wins over a configured "
            "quality.sample_count, 0 falls back to --sample-count). Default: "
            "the quality.sample_every config value."
        ),
    ),
    sample_count: int | None = typer.Option(
        None,
        "--sample-count",
        min=1,
        help="Probe windows, overriding --sample-every when set explicitly. Default: quality.sample_count when configured, otherwise density (quality.sample_every).",
    ),
    threads: int = typer.Option(
        0,
        "--threads",
        min=0,
        help="Per-encode thread cap for the probes; 0 or omitted uses handbrake.max_threads (whose 0 means all cores).",
    ),
    no_table: bool = typer.Option(
        False, "--no-table", help="Do not print the results as table to the console."
    ),
    probe_encoder_preset: str | None = typer.Option(
        None,
        "--probe-encoder-preset",
        help=(
            "Encoder speed preset for the probes (a measurement setting; "
            "SVT-AV1 speed -1 to 10). Default: the handbrake.probe_encoder_preset "
            "config value. The plan's fingerprint keys on it."
        ),
    ),
    encoder_preset: str | None = typer.Option(
        None,
        "--encoder-preset",
        help=(
            "The planned FINAL encode's speed preset (an output setting; "
            "plan never encodes - recorded for provenance only). Default: "
            "the handbrake.encoder_preset config value."
        ),
    ),
    db_file: Path | None = typer.Option(
        None,
        "--db",
        help=(
            "Path of the sqlite database file (scan cache/history). Omit it and "
            "the run records nothing (no database is created); an existing instance "
            "database (beside $SHRINKRAY_CONFIG, else ./metadata.db) is still checked "
            "read-only for an operator-kept original."
        ),
    ),
    config_file: Path = typer.Option(
        None,
        "--config",
        help="Path of the config.json file (default: next to the db, or $SHRINKRAY_CONFIG).",
        readable=False,  # the loader names an unreadable file and the fix
    ),
) -> None:
    """Probes the movies and predicts the encode outcome without encoding.

    Shows which movies would be encoded (with predicted CRF, quality and
    estimated size) and which would be skipped (with the reason). Runs the
    full probing pipeline, so it takes roughly as long as the probing part
    of a real encode run.
    """
    from shrinkray.engine.plan import plan_quality
    from shrinkray.engine.watch import check_stability

    config = _config_for_cli(config_file)
    # the flag wins; without it the config's required VMAF applies (issue #252).
    # The loader is silent about the configured target so this run warns once
    # for its effective target (issue #785); the flag's own callback already
    # warned for a flag value.
    if target_vmaf is None:
        target_vmaf = config.target_vmaf
        warning = target_vmaf_warning(target_vmaf)
        if warning is not None:
            typer.echo(warning, err=True)
    # the presets follow the same rule (issue #328): the config keys are the
    # defaults, an explicit flag wins (the TUI saves them; the resident app
    # and now the CLI honour them alike)
    probe_encoder_preset = (
        config.handbrake_probe_encoder_preset
        if probe_encoder_preset is None
        else probe_encoder_preset
    )
    encoder_preset = config.handbrake_encoder_preset if encoder_preset is None else encoder_preset
    # one precedence for every entry point (issue #526): the flags win, then
    # quality.sample_count when set, then quality.sample_every (density)
    sample_every, sample_count, sample_seconds = config.probe_settings(
        sample_every, sample_count, None
    )
    apply_config(config)
    # plan probes every movie's CRF: it needs the whole toolchain (issue #194)
    from shrinkray.service import all_problems

    plan_problems = all_problems()
    if plan_problems:
        for problem in plan_problems:
            log_error(problem)
        raise typer.Exit(1)
    connection = (
        _connect_cli_db(db_file, nothing_done="nothing was planned")
        if db_file is not None
        else None
    )
    # measured-facts lines for target-unreachable skips (issue #820): printed
    # with the table, or flushed in the cancellation handler so completed
    # skips are not lost when a later file stops the run
    unreachable_notes: list[str] = []

    def print_unreachable_notes() -> None:
        for note in unreachable_notes:
            console.print(escape(note), emoji=False, soft_wrap=True)
        unreachable_notes.clear()

    # the probes are the expensive part: closing the terminal cancels them
    # too (issue #326); entered once the input is resolved
    signals = contextlib.ExitStack()
    unreadable_folders: list[Path] = []
    try:
        try:
            # plan prints each unreadable folder itself (table row or --no-table
            # error line), so the resolver does not log it a second time
            root, files, walked = resolve_input_paths(
                path, config.extensions, unreadable=unreadable_folders, report=False
            )
        except FileNotFoundError as e:
            for folder in sorted(set(unreadable_folders)):
                log_error(unreadable_folder_message(folder))
            log_error(str(e))
            raise typer.Exit(1) from e
        _, movies, _ = scan_movies(root, config, connection=connection, files=files, walked=walked)

        threads_cap = cap_threads(threads or config.handbrake_max_threads)

        table = Table(
            title=f"Encode plan for {len(movies)} movies (target VMAF {target_vmaf})",
            title_justify="left",
        )
        table.add_column("Movie", style="bold", max_width=32, overflow="ellipsis")
        table.add_column("Decision", justify="center", no_wrap=True)
        table.add_column("CRF", justify="right", no_wrap=True)
        table.add_column("VMAF", justify="right", no_wrap=True)
        table.add_column("Est. size", justify="right", no_wrap=True)
        table.add_column("Saved", justify="right", no_wrap=True)
        table.add_column("Note", max_width=40, overflow="fold")

        total_input = total_output = 0
        skipped_n = 0
        plans: list = []
        errors = 0
        waits = 0
        wait_rows: list[tuple[str, str]] = []
        error_rows: list[tuple[str, str]] = []
        folders_unreadable = sorted(set(unreadable_folders))
        for folder in folders_unreadable:
            name = db.escaped_text(str(folder))
            reason = unreadable_folder_message(folder)
            table.add_row(Text(name), "[red]error[/red]", "", "", "", "", Text(reason))
            error_rows.append((name, reason))
        cancel = signals.enter_context(_cancel_on_terminal_close())
        for movie in movies:
            # a signal that landed while no child ran (recording the previous
            # plan) is honoured here: plan_quality's crop pass would not see it
            if cancel.is_set():
                raise _EncodeCancelled("cancelled by user")
            if connection is not None and not db.is_storable_path(movie):
                name = db.escaped_text(movie.name)
                message = db.unstorable_message(movie)
                table.add_row(
                    Text(name),
                    "[red]error[/red]",
                    "",
                    "",
                    "",
                    "",
                    Text(message),
                )
                error_rows.append((db.escaped_text(str(movie)), db.UNSTORABLE_REASON))
                errors += 1
                continue
            # the stability witness, the same one encode asks (issues #437,
            # #479, #587): a prediction made from a torn file is not a
            # prediction, and a stored plan row under a stalled download's
            # identity outlives it. plan reports at once - it is a prediction
            # command, not a waiter: a young file or a stalled sparse download
            # is listed as not decidable yet, with the witness's reason, and
            # neither probed nor recorded.
            try:
                stability = check_stability(movie)
            except OSError as e:
                name = db.escaped_text(movie.name)
                reason = db.escaped_text(str(e))
                table.add_row(Text(name), "[red]error[/red]", "", "", "", "", Text(reason))
                error_rows.append((name, reason))
                errors += 1
                continue
            if not stability.settled:
                # the reason comes from the witness itself (#587's review):
                # the CLI builds no sentence of its own, so the wording
                # lives with the verdict it explains
                name = db.escaped_text(movie.name)
                table.add_row(
                    Text(name),
                    "[yellow]wait[/yellow]",
                    "",
                    "",
                    "",
                    "",
                    Text(stability.not_settled_reason),
                )
                wait_rows.append((name, stability.not_settled_reason))
                waits += 1
                continue
            try:
                result = plan_quality(
                    movie,
                    target_vmaf=target_vmaf,
                    min_saving_percent=config.min_saving_percent,
                    db_file=db_file,
                    encoder_threads=threads_cap,
                    probe_encoder_preset=probe_encoder_preset,
                    encoder_preset=encoder_preset,
                    # the same gates encode applies: a plan that ignores them
                    # predicts encodes that encode then skips (issue #246)
                    min_source_height=config.min_source_height,
                    min_source_width=config.min_source_width,
                    min_source_size_gb=config.min_source_size_gb,
                    candidate_codecs=tuple(config.candidate_codecs),
                    # the sample settings follow the config too (issue #236
                    # part 2): the CLI flags override when given, the keys
                    # were echoed but never read before; one shared resolver
                    # for every entry point (issue #526)
                    sample_every=sample_every,
                    sample_count=sample_count,
                    sample_seconds=sample_seconds,
                    cancel=cancel,
                    audio_languages=config.handbrake_audio_languages,
                    subtitle_languages=config.handbrake_subtitle_languages,
                )
            except (RuntimeError, FileNotFoundError) as e:
                name = db.escaped_text(movie.name)
                reason = db.escaped_text(str(e))
                table.add_row(Text(name), "[red]error[/red]", "", "", "", "", Text(reason))
                error_rows.append((name, reason))
                errors += 1
                continue
            # quicksave: persist the decision (CRF or skip verdict) so a
            # later encode of this movie skips probing when unchanged. The
            # record call sits INSIDE the per-movie error handling (issue
            # #436's round-2 review): its identity gate raises when the file
            # changed while the run was deciding it, and one changed file
            # must end as one error row, never an aborted library plan.
            if connection is not None:
                try:
                    record_plan(connection, movie, result, config)
                except (RuntimeError, FileNotFoundError) as e:
                    name = db.escaped_text(movie.name)
                    reason = db.escaped_text(str(e))
                    table.add_row(Text(name), "[red]error[/red]", "", "", "", "", Text(reason))
                    error_rows.append((name, reason))
                    errors += 1
                    continue
            plans.append(result)

            if result.skipped_reason is not None:
                table.add_row(
                    Text(db.escaped_text(movie.name)),
                    "[yellow]skip[/yellow]",
                    str(result.chosen_crf or ""),
                    str(result.achieved_vmaf or ""),
                    "-",
                    "-",
                    Text(result.skipped_reason),
                )
                note = _unreachable_skip_note(movie.name, result)
                if note is not None:
                    unreachable_notes.append(note)
                # a gate skip carries its real size with no output: counting
                # only the input made every skipped movie read as fully saved
                # (#788)
                total_input += result.input_size
                total_output += result.input_size
                skipped_n += 1
                continue

            est_gb = result.output_size / 1024**3
            saved = result.saved_percent
            total_input += result.input_size
            total_output += result.output_size
            table.add_row(
                Text(db.escaped_text(movie.name)),
                "[green]encode[/green]",
                str(result.chosen_crf),
                f"{result.achieved_vmaf:.2f}" if result.achieved_vmaf else "",
                f"{est_gb:.2f} GB",
                f"{saved}%",
                "bars removed" if result.crop is not None else "",
            )

        if not no_table:
            console.print(table)
        elif error_rows:
            # a scripted run still says WHICH file failed and why: the table
            # carries the error rows, --no-table printed only a count
            for name, reason in error_rows:
                console.print(
                    f"[red]error[/red] {escape(name)}: {escape(reason)}",
                    emoji=False,
                    soft_wrap=True,
                )
        print_unreachable_notes()
        if waits:
            # a wait row is not an error row, but a scripted run (--no-table)
            # during a copy must still say WHAT it did not decide, with the
            # witness's reason (the takeover audit): the table carries the
            # rows, --no-table printed only a count
            if no_table:
                for name, reason in wait_rows:
                    console.print(
                        f"[yellow]wait[/yellow] {escape(name)}: {escape(reason)}",
                        emoji=False,
                        soft_wrap=True,
                    )
            console.print(
                f"[yellow]{waits} file(s) not complete yet; plan them again later.[/yellow]"
            )
        if errors or folders_unreadable:
            where = "the errors above" if no_table else "the error rows above"
            problems: list[str] = []
            if errors:
                problems.append(f"{errors} of {len(movies)} movie(s) could not be planned")
            if folders_unreadable:
                problems.append(
                    f"{len(folders_unreadable)} folder(s) could not be listed "
                    "(films in them may be missing)"
                )
            if plans:
                console.print(f"[yellow]{' and '.join(problems)}; see {where}.[/yellow]")
            else:
                if errors and not folders_unreadable:
                    log_error(
                        f"None of the {errors} movie(s) could be planned; see the errors above."
                    )
                else:
                    log_error(
                        f"Nothing could be planned: {' and '.join(problems)}; see the errors above."
                    )
                raise typer.Exit(1)
        if total_input > 0 and total_output > 0:
            # the percentage comes from the byte totals, not the rounded GB
            # strings (#788)
            saved = round((1 - total_output / total_input) * 100, 1)
            console.print(
                f"[green]Plan: {len(plans)} of {len(movies)} movies "
                f"({len(plans) - skipped_n} to encode, {skipped_n} skipped); "
                f"estimated total {total_input / 1024**3:.2f} GB -> "
                f"{total_output / 1024**3:.2f} GB ({saved}% saved)[/green]",
                soft_wrap=True,
            )
        if any(r.hdr and r.skipped_reason is None for r in plans):
            # the HDR estimate bias (issue #98): say so where the estimate is shown
            console.print(f"[yellow]{HDR_ESTIMATE_NOTE}[/yellow]")
    except _EncodeCancelled as e:
        # the plan is cut short: no table and no totals for a partial run, so
        # the folders the listing could not read are named here instead, and
        # the measured-facts lines of completed skips are not lost
        print_unreachable_notes()
        for folder in sorted(set(unreadable_folders)):
            log_error(unreadable_folder_message(folder))
        log_error(str(e))
        raise typer.Exit(1) from e
    finally:
        signals.close()
        if connection is not None:
            connection.close()


@app.command("setup")
def setup(
    config_file: Path | None = typer.Option(
        None,
        "--config",
        help="The config.json to edit (default: $SHRINKRAY_CONFIG, else ./config.json).",
        readable=False,  # the loader names an unreadable file and the fix
    ),
    db_file: Path | None = typer.Option(
        None,
        "--db",
        help="The resident app's database: its folder holds the pause flag "
        "and the cancel requests (default in the container: /data). Without "
        "--db or $SHRINKRAY_CONFIG a native run has no data folder and no "
        "pause or cancel surface, like a bare CLI run.",
    ),
) -> None:
    """Configures ShrinkRay, pauses or resumes it, and cancels jobs, in a terminal UI.

    Edits config.json through the same schema the app loads it with, names a
    change that re-measures the library before saving it, switches the resident
    app's pause, and lists the queued and running jobs to write a cancel
    request. The dashboard only observes; this is where the operator steers
    (issues #252, #621). Without --db or $SHRINKRAY_CONFIG there is no data
    folder, so the pause and cancel surfaces are absent (a bare CLI run has no
    resident app to control).
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        log_error(
            "setup is interactive: run it in a terminal (e.g. docker exec -it <container> sh)."
        )
        raise typer.Exit(1)
    from shrinkray.config import resolve_config_path
    from shrinkray.engine.pause import state_dir_for_cli
    from shrinkray.tui import SetupApp

    try:
        setup_app = SetupApp(
            resolve_config_path(config_file=config_file),
            state_dir_for_cli(db_file),
            db_file,
        )
    except ConfigError as error:
        log_error(str(error))
        raise typer.Exit(1) from None
    setup_app.run()


@dataclass
class _CoveredRecovery:
    """What the recovery before a folder or glob run means for that run.

    Attributes:
        would_match: True when a dry run reported that a real run would restore
            a source the glob matches, so the glob is not without a match.
        restored: The sources put back at their path.
        left_empty: The sources whose path the recovery left empty (all of the
            interrupted ones in a dry run).
        unlisted: The folders the recovery could not read, by path => why; the
            run prints the ones the listing does not report itself (issue #935).
    """

    would_match: bool = False
    restored: list[Path] = field(default_factory=list)
    left_empty: list[Path] = field(default_factory=list)
    unlisted: dict[str, str] = field(default_factory=dict)


def _recover_covered_swaps(
    path: str, extensions: list[str], exclude: Path | None, dry_run: bool
) -> _CoveredRecovery:
    """Resolves the interrupted swaps in the folders an `encode` argument covers.

    A folder is walked as `retained recover --dir` walks it, a glob from its
    leading literal folder. That walk follows file links to a swap but does not
    follow directory links and enters no dot-directory, but a glob can match a
    file in either, so the folders of the swaps reached that way
    (`interrupted_sources`) are recovered as well, each without its subfolders.
    A named file is not handled here.

    Args:
        path (str): The CLI argument.
        extensions (list[str]): The extensions the run scans for.
        exclude (Path | None): The output directory, never a scan target.
        dry_run (bool): Only list what a real run would do: no slot is taken
            and no file is touched.

    Returns:
        _CoveredRecovery: What the run has to know about the outcome.
    """
    recovery = _CoveredRecovery()
    is_glob = is_glob_argument(path)
    if not is_glob and not os.path.isdir(path):
        return recovery
    # looked up before the recovery, which removes the staging copies
    matched, scan_unchecked = interrupted_sources(path, extensions, exclude)
    # realpath: resolve() raises on a link loop on older Python versions
    root = Path(os.path.realpath(literal_folder(path) if is_glob else path))

    def claim(folder: Path) -> contextlib.AbstractContextManager[ClaimRefused | None]:
        return try_encode_slot(folder, "encode-cli")

    def take_over(report: RecoveryReport) -> None:
        # a folder's unreadable line is printed after the input is resolved,
        # where the listing's own report is known: the same folder is not
        # named twice (issue #935 review). A link the scan's lookup already
        # warned about is not reported again; a link it did not match (a
        # non-movie name, or one below a non-recursive glob) is still printed
        # here
        _print_recovery_report(report, skip_unreadable=True, skip_unchecked=scan_unchecked)
        recovery.restored.extend(report.restored)
        recovery.left_empty.extend(report.left_empty)
        recovery.unlisted.update(report.unreadable)
        recovery.would_match = recovery.would_match or any(
            report.resolved.get(str(source)) == "would restore the original" for source in matched
        )

    walked = (
        preview_recovery(root, folder_held=holder_reason)
        if dry_run
        else recover_directory(root, claim_folder=claim)
    )
    take_over(walked)
    reported = {Path(source).parent for source in (*walked.resolved, *walked.failed)}
    reported.update(Path(folder) for folder in (*walked.held, *walked.unreadable))
    for folder in sorted({source.parent for source in matched} - reported):
        take_over(
            preview_folder(folder, folder_held=holder_reason)
            if dry_run
            else recover_claimed_folder(folder, claim_folder=claim)
        )
    # a folder that can be entered but not listed: the recovery saw no file in
    # it, but a link or the glob led to this source by name
    for source in matched:
        if str(source.parent) in recovery.unlisted and not os.path.exists(source):
            log_error(
                f"'{source}' not recovered: the source path is empty after an "
                "interrupted swap, and its folder could not be listed"
            )
            recovery.left_empty.append(source)
    return recovery


def _print_recovery_report(
    report: RecoveryReport,
    *,
    skip_unreadable: bool = False,
    skip_unchecked: Collection[str] = frozenset(),
) -> None:
    """Prints a recovery walk's outcomes (`retained recover`, `encode`).

    The one wording for both commands (issue #839).

    Args:
        report (RecoveryReport): What the walk resolved, held, failed,
            could not read or could not check.
        skip_unreadable (bool): Leave the unreadable folders to the caller;
            `encode` prints those the listing does not report itself (issue
            #935).
        skip_unchecked (Collection[str]): Link paths already named by another
            layer (the scan's warning in a folder/glob encode); their
            `report.unchecked` entries are not printed again.
    """
    for source, outcome in report.resolved.items():
        # a library path is data, not markup: "[director cut]" in a
        # folder name would otherwise be eaten as a style tag (#774 round 14)
        # soft_wrap: a long path is never broken by an inserted newline
        # (piped output wraps at 80 columns), the terminal wraps it visually
        console.print(f"{source}: {outcome}", markup=False, emoji=False, soft_wrap=True)
    for folder, reason in report.held.items():
        log_error(f"left '{folder}' alone: {reason}")
    for path, reason in report.failed.items():
        log_error(f"'{path}' {reason}")
    if not skip_unreadable:
        for path, reason in report.unreadable.items():
            _warn_skipped_unreadable(path, reason)
    for path, reason in report.unchecked.items():
        if path not in skip_unchecked:
            log_error(f"'{path}' {reason}")


def _warn_skipped_unreadable(path: str, reason: str) -> None:
    """The one warning line for a recovery folder it could not read."""
    log_warning(f"skipped '{path}': {reason}")


@app.command("retained")
def retained(
    action: str = typer.Argument(
        "list",
        help="'list' (default) shows every retained original, 'recover' resolves "
        "an interrupted swap, or 'restore' puts an original back and keeps it.",
    ),
    target: Path | None = typer.Argument(
        None,
        help="restore: the film's path (or its .shrinkray-original path).",
    ),
    directory: Path = typer.Option(
        None,
        "--dir",
        help="recover: the directory to inspect, recursively, skipping dot-folders "
        "below it as the scan does (the boot recovery walks the whole tree; pass a "
        "folder to redo it by hand).",
    ),
    db_file: Path | None = typer.Option(
        None,
        "--db",
        help="Path of the sqlite database file (default in the container: the "
        "instance's own, beside $SHRINKRAY_CONFIG; else ./metadata.db).",
    ),
) -> None:
    """Lists retained originals, restores one, or resolves an interrupted swap.

    ShrinkRay never deletes a source. A replaced original is renamed aside and
    listed here; deleting it is the operator's own action, in their own file
    manager, once they are satisfied with the result. `restore` puts the
    original back, keeps the smaller version aside instead of deleting it, and
    records that the operator kept it: ShrinkRay then leaves the file alone
    until its bytes change.
    """
    if action == "restore":
        if target is None:
            log_error("restore needs a path: the film to restore.")
            raise typer.Exit(1)
        db_file = _resolve_cli_db(db_file)
        db_present, db_error = _database_file_status(db_file)
        if db_error is not None:
            log_error(
                f"Database '{db.escaped_text(str(db_file))}' cannot be inspected or read: "
                f"{db.escaped_text(db_error)}. Check the path, the folder's permissions and"
                " its mount; nothing was restored."
            )
            raise typer.Exit(1)
        if not db_present:
            log_error(
                f"Database '{db.escaped_text(str(db_file))}' not found. It is created by the"
                " resident app (shrinkray serve) or by an encode or plan run given --db;"
                " restoring records the kept original in it. A run without a database records"
                " nothing: put the original back by hand instead - move the smaller"
                " version in the film's place aside and rename the film's"
                " .shrinkray-original file back to the film's name (nothing records a"
                " kept original then)."
            )
            raise typer.Exit(1)
        try:
            connection = db.connect(db_file)
        except (OSError, sqlite3.Error) as error:
            log_error(
                f"Database '{db_file}' could not be opened: {db.escaped_text(str(error))};"
                " nothing was restored."
            )
            raise typer.Exit(1) from error
        try:
            outcome = restore_retained(
                connection,
                target,
                claim_folder=lambda folder: try_encode_slot(folder, "retained-restore"),
            )
        except sqlite3.Error as error:
            log_error(
                f"Restoring '{db.escaped_text(str(target))}' failed: the kept-original"
                f" record could not be written to '{db.escaped_text(str(db_file))}'"
                f" ({db.escaped_text(str(error))}); the file was left untouched."
            )
            raise typer.Exit(1) from error
        except (RestoreError, OSError, ValueError) as error:
            log_error(db.escaped_text(str(error)))
            raise typer.Exit(1) from error
        finally:
            connection.close()
        kept = (
            f"the smaller version is kept as '{db.escaped_text(str(outcome.smaller_path))}'"
            if outcome.smaller_path is not None
            else "the source's place was empty"
        )
        console.print(
            f"Restored '{db.escaped_text(str(outcome.source_path))}': the original is back"
            f" in place; {kept}. ShrinkRay leaves it alone until its bytes change (operator"
            " kept original).",
            markup=False,
            emoji=False,
            soft_wrap=True,
        )
        return
    if action == "recover":
        if directory is None:
            log_error("recover needs --dir: the folder to inspect.")
            raise typer.Exit(1)
        if not directory.is_dir():
            # a mistyped path walks nothing: "No interrupted swap" would read
            # as a clean folder that was never looked at
            log_error(f"'{directory}' is not a folder: nothing to recover.")
            raise typer.Exit(1)
        report = recover_directory(
            directory, claim_folder=lambda folder: try_encode_slot(folder, "swap-recovery")
        )
        _print_recovery_report(report)
        if report.held or report.failed or report.unreadable or report.unchecked:
            # a folder left unrecovered, or not even inspected, is not success
            # for a command asked to inspect exactly this tree
            raise typer.Exit(1)
        if not report.resolved:
            console.print(
                f"[green]No interrupted swap in '{escape(str(directory))}'.[/green]",
                emoji=False,
                soft_wrap=True,
            )
        return
    if action != "list":
        log_error(f"Unknown action '{action}': use 'list', 'recover' or 'restore'.")
        raise typer.Exit(1)
    db_file = _resolve_cli_db(db_file)
    db_present, db_error = _database_file_status(db_file)
    if db_error is not None:
        log_error(
            f"Database '{db.escaped_text(str(db_file))}' cannot be inspected or read: "
            f"{db.escaped_text(db_error)}. Check the path, the folder's permissions and"
            " its mount."
        )
        raise typer.Exit(1)
    if not db_present:
        log_error(
            f"Database '{db_file}' not found. It is created by the resident app"
            " (shrinkray serve) or by an encode or plan run given --db; a run"
            " without a database records nothing, so its originals are the"
            " *.shrinkray-original files beside the sources."
        )
        raise typer.Exit(1)
    connection = db.connect(db_file)
    try:
        states = retained_states(
            db.list_retained(connection), kept_records=db.list_kept_originals(connection)
        )
        if not states:
            console.print("No retained originals: nothing has been swapped in place yet.")
            return
        for state in states:
            row = state.row
            if state.status == "restored":
                aside = restore_aside_path_for(Path(row["source_path"]))
                what = (
                    "the smaller version is kept as "
                    f"'{db.escaped_text(str(aside))}' ({human_size(state.size)})"
                    if state.size
                    else "no smaller version is kept aside"
                )
                record = (
                    "kept original"
                    if state.kept
                    else "no active kept-original record for these bytes; decided again"
                )
                note = f" (restored; {record}; {what})"
            else:
                note = {
                    "held": "",
                    "gone": " (already removed)",
                    "superseded": " (an earlier swap of the same file)",
                    "unchecked": f" (could not be checked: {db.escaped_text(str(state.error))})",
                }[state.status]
            # the whole line is data: a retained path is a library path, and a
            # markup tag or emoji code in it must not be parsed away (#838);
            # soft_wrap: a long path is one unbroken line, the terminal wraps it
            console.print(
                f"{db.escaped_text(str(row['retained_path']))}  "
                f"{human_size(int(row['size_before']))} -> "
                f"{human_size(int(row['size_after']))}  "
                f"{row['created_at']}{note}",
                markup=False,
                emoji=False,
                soft_wrap=True,
            )
        # the ledger keeps every swap; the total covers only what the disk
        # still holds, and what is left out of it is said (issue #790)
        held = [state.size for state in states if state.status == "held"]
        restored = [state for state in states if state.status == "restored"]
        restored_asides = [state.size for state in restored if state.size]
        gone = sum(state.status == "gone" for state in states)
        unchecked = sum(state.status == "unchecked" for state in states)
        if gone:
            console.print(f"{gone} of {len(states)} ledger rows have no file on disk.")
        if unchecked:
            console.print(
                f"{unchecked} of {len(states)} ledger rows could not be checked "
                "and are not in the total."
            )
        if restored_asides:
            console.print(
                f"{len(restored_asides)} restored original(s): the smaller version(s) kept aside "
                f"as .shrinkray-previous take {human_size(sum(restored_asides))} and can be "
                "deleted in your file manager when you are satisfied."
            )
        if len(restored) > len(restored_asides):
            console.print(
                f"{len(restored) - len(restored_asides)} restored original(s) have no smaller "
                "version kept aside."
            )
        unkept = [state for state in restored if not state.kept]
        if unkept:
            console.print(
                f"{len(unkept)} restored original(s) have no active kept-original record and are "
                "decided again by ShrinkRay."
            )
        console.print(
            f"\n[green]{len(held)} retained original(s), "
            f"{human_size(sum(held))} reclaimable.[/green] "
            "ShrinkRay never deletes them: remove them yourself when satisfied."
        )
    finally:
        connection.close()


def _print_kept_originals(kept: list[KeptOriginal]) -> None:
    """Prints the restored originals the operator kept, verbatim.

    Args:
        kept (list[KeptOriginal]): Active kept-original records.
    """
    if not kept:
        return
    console.print(
        "Restored originals the operator kept: ShrinkRay leaves them alone until their bytes change."
    )
    for item in kept:
        console.print(
            f"  {db.escaped_text(item.path)}  operator kept original  {human_size(item.size)}",
            markup=False,
            emoji=False,
            soft_wrap=True,
        )


@app.command()
def doctor(
    db_file: Path | None = typer.Option(
        None,
        "--db",
        help="Path of the sqlite database file (default in the container: the "
        "instance's own, beside $SHRINKRAY_CONFIG; else ./metadata.db).",
    ),
    probe_all: bool = typer.Option(
        False,
        "--probe-all",
        help=(
            "ffprobe EVERY file row to detect truncated/corrupt files "
            "(slow: ~50ms per file). Default checks existence only."
        ),
    ),
) -> None:
    """Checks the library's health: db reality vs disk reality.

    Reports dead paths (files the db knows but the disk lost), encode
    rows whose output vanished, swapped files that changed after a scan
    (an original put back by hand, a replaced encode), stale probe-scratch
    workdirs (crash debris on the scratch volume, report-only), and with
    --probe-all corrupt/truncated files. Read-only: doctor never repairs anything
    (delete-flagging stays the scan's job with its grace period).

    With no database (a fresh install) the library check is skipped and
    the TOOLCHAIN check still runs: "run doctor" is the last install
    step on every route (issue #241) - a host that cannot measure a
    single file is not usable, database or not. The first line then
    states that the library was not checked (issue #789): "toolchain
    healthy" alone read as a verdict on a library no run had ever
    opened. A database path that cannot be inspected is reported as
    unreadable, not as absent: the toolchain check still runs and the
    command exits 1 (issue #1048).
    """
    from shrinkray.service import all_problems
    from shrinkray.service import doctor as run_doctor

    db_file = _resolve_cli_db(db_file)
    db_present, db_error = _database_file_status(db_file)
    no_database = not db_present and db_error is None
    if db_error is not None:
        # the FIRST line, before any toolchain verdict: what this run did
        # not do is the fact the operator needs first (issue #789); an
        # unsearchable path is not "no database" (issue #1048)
        console.print(
            f"[red]Library was not checked: database at '{escape(str(db_file))}' cannot be"
            f" inspected or read: {escape(db_error)}. Check the path, the folder's"
            " permissions and its mount.[/red]",
            emoji=False,
            soft_wrap=True,
        )
    elif no_database:
        # the FIRST line, before any toolchain verdict: what this run did
        # not do is the fact the operator needs first (issue #789); it is
        # not a health claim, so the toolchain check below keeps its
        # first-among-the-verdicts order
        console.print(
            f"Library was not checked: no database found at '{escape(str(db_file))}' - "
            "the library check is skipped until a run creates one.",
            emoji=False,
            soft_wrap=True,
        )

    # the toolchain is checked FIRST: "library is healthy" on a host that
    # cannot measure a single file is the honest-failure rule broken
    problems = all_problems()
    for problem in problems:
        # log_error reaches the log; console.print reaches the operator's
        # terminal AND the test runner's capture (the install check's whole
        # point is the message being seen, issue #241)
        log_error(problem)
        console.print(f"[red]{escape(problem)}[/red]", emoji=False, soft_wrap=True)

    if no_database or db_error is not None:
        # no database, or one that cannot be inspected: the library check
        # cannot run (and must not create a database just to report on it);
        # the toolchain result above is the install check (issue #241). The
        # SCRATCH check still runs: crash debris is a no-database fact (#440)
        # - the stateless one-shot container's probe workdirs live on the
        # same scratch and die the same death, and this is exactly the
        # section of the docs that names that deployment
        from shrinkray.service import stale_scratch_findings as _scratch

        scratch_findings = _scratch()
        if problems:
            # the toolchain's verdict does not swallow the scratch report:
            # a fresh install with a broken toolchain AND overnight debris
            # gets BOTH facts in one run (the db path renders findings
            # regardless of problems too - the two paths must agree)
            console.print(
                "[red]The toolchain cannot do the one thing this tool does "
                "(see the problems above); fix the toolchain before the "
                "first encode.[/red]"
            )
        if scratch_findings:
            table = Table(title="Doctor findings (scratch)", title_justify="left")
            table.add_column("File", overflow="fold")
            table.add_column("Issue", overflow="fold")
            table.add_column("Detail", overflow="fold")
            for finding in scratch_findings:
                # the cells carry paths: plain Text, so a bracketed folder
                # name is not parsed as markup (issue #774 round 14, #838)
                table.add_row(Text(finding.movie), Text(finding.issue), Text(finding.detail or "—"))
            console.print(table)
            raise typer.Exit(1)
        if problems:
            raise typer.Exit(1)
        console.print(
            "[green]Toolchain is healthy.[/green]",
            emoji=False,
            soft_wrap=True,
        )
        if db_error is not None:
            # the toolchain check ran, but the library could not be read
            raise typer.Exit(1)
        return

    connection = db.connect(db_file)
    try:
        findings = run_doctor(connection, probe_all=probe_all)
        kept = kept_originals(connection)
    finally:
        connection.close()

    if not findings and not problems:
        console.print("[green]Library is healthy: no findings.[/green]")
        _print_kept_originals(kept)
        return
    if not findings:
        console.print(
            "[green]The library itself is healthy: no findings.[/green] The "
            "toolchain above cannot do the one thing this tool does, so this is "
            "not a usable host."
        )
        _print_kept_originals(kept)
        raise typer.Exit(1)
    table = Table(title=f"Doctor findings ({len(findings)})", title_justify="left")
    table.add_column("File", overflow="fold")
    table.add_column("Issue", overflow="fold")
    table.add_column("Detail", overflow="fold")
    for finding in findings:
        # the cells carry paths and a command to paste: plain Text, so a
        # bracketed folder name is not parsed as markup (issue #774 round 14)
        table.add_row(Text(finding.movie), Text(finding.issue), Text(finding.detail or "—"))
    console.print(table)
    # the table folds a long cell across bordered lines, so each command is
    # repeated below on a line of its own - unwrapped, unparsed - to paste
    # (issue #774 round 15); one line per distinct command
    commands = list(dict.fromkeys(f.command for f in findings if f.command))
    if commands:
        console.print("Commands that resolve the findings above, one per line:")
        for command in commands:
            console.print(command, markup=False, emoji=False, soft_wrap=True, highlight=False)
    _print_kept_originals(kept)
    raise typer.Exit(1)  # non-zero exit: scripts/cron can detect unhealth


def calc_time(lhs: str | None, rhs: str | None) -> str | None:
    """Adds two 'HH:MM:SS' time strings and returns the sum.

    Args:
        lhs (str | None): The first time as 'HH:MM:SS' string (or None).
        rhs (str | None): The second time as 'HH:MM:SS' string (or None).

    Returns:
        str | None: The sum as 'HH:MM:SS' string.
    """
    if lhs is None:
        return rhs
    if rhs is None:
        return lhs

    lhs_parts = lhs.split(":")
    if len(lhs_parts) < 2:
        return rhs

    rhs_parts = rhs.split(":")
    if len(rhs_parts) < 2:
        return lhs

    try:
        # add seconds first
        seconds = int(float(lhs_parts[2])) + int(float(rhs_parts[2]))
        # check for seconds > 60
        minutes = int(seconds / 60)
        # add rest to seconds
        seconds = seconds % 60

        # add existing minutes
        minutes += int(lhs_parts[1]) + int(rhs_parts[1])
        hours = int(minutes / 60)
        minutes = minutes % 60

        # add existing hours
        hours += int(lhs_parts[0]) + int(rhs_parts[0])
    except ValueError:
        return lhs

    # checks for putting a 0 before the time value
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


if __name__ == "__main__":
    # the module entry point (issue #262): AGENTS.md names `python -m
    # shrinkray` next to the console script, and an import without this
    # guard exited 0 with no output - a script running it believed it had
    # encoded. The console script calls app itself; this guard is the
    # module form of the same call.
    app()
