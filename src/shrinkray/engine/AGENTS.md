# src/shrinkray/engine — the product

Why this file (distinct domain): this subtree IS the question the product
answers — is this file bigger than its quality requires, and does it carry bars?
`shrinkray.engine` is imported by every entry point, so a change here reaches all of them. Root AGENTS.md has the product rules;
`src/shrinkray/AGENTS.md` has the layering and the package conventions.

## MODULE MAP

| Question | Module | Notes |
|---|---|---|
| The CRF search | `search.py` | `bisect_crf`, `probe_crf`, `find_optimal_crf_and_skip`, `SkipEncode`, `DEFAULT_TARGET_VMAF` (re-exported from `config.py`, #252), `DEFAULT_CRF_RANGE = (14, 70), calibrated in #315`; `best_probe` and `unreachable_skip_text` build a `target unreachable` skip's measured facts from the probes list, suggesting a lower target only above `MIN_TARGET_VMAF` (80, #820) |
| The plan: gates, reuse | `plan.py` | `plan_quality`, `kept_original_skip`, `_lookup_plan`, `SOURCE_CODECS` whitelist, `is_1080p_class`, `MIN_ENCODE_SECONDS = 90.0` |
| Encode + batch loop | `pipeline.py` | `encode_with_quality`, `_encode_with_command`, `check_disk_space` |
| Black bars, one detector | `crop.py` | keyframe timeline pass + `sustained_runs` + `intersect_crop_rects`; DB-cached; `detect_crop_rect` is the fallback for a pass that learned nothing (issue #525) |
| Sample windows | `samples.py` | `sample_offsets`, `extract_samples`; the sampling defaults live in `config.py` (`DEFAULT_SAMPLE_EVERY = 240.0`, `DEFAULT_SAMPLE_SECONDS = 4.0`) and `samples.py` imports them |
| Encoder by bit depth | `encoders.py` | `encoder_for` (>8 bit: `HDR_ENCODER`), `DEFAULT_ENCODER` |
| Scan -> DB rows | `scan.py` | `scan_movies`, `process_movie`, `resolve_input_paths`, `discover_movie_files` (the shared walk; records unreadable folders instead of dropping them, #935); glob arguments probe the pattern's own directories and distinguish listing from entering, and a `**` subtree always needs listing (#935, #1039); pool `min(8, cpu)` |
| Inbox watchdog | `watch.py` | `watch`, `_FsWaiter`, `decide`, `next_poll_interval`; `_retry_kept_check_failures` forgets a film's identity once per stored plan when a recorded `kept-original check failed` skip still matches its bytes on a readable database, so it is offered to the queue again (#1047); `check_stability` (the is-it-complete witness: age + not sparse, one stat, no sleep, #479) and `wait_until_settled` (the CLI's bounded wait on it); `COPYING` names the files it waits on to finish copying and `WATCHER_LOOKED_AT` when it last finished a look without being held back (#945); remembers one current identity per path, re-scans a restored original the operator kept within one poll (#776), adopts only a swap-marked output row (`files.from_swap`, #1037) and records a changed catalog row for a tracked path as reconciled only after the disk identity was read (#1037); `UNREADABLE_FOLDERS` is one frozen `UnreadableFolders(folders, at)`: the sorted folders its last walk could not list, also after the first scan, and when that walk published them (UTC, #1040); a continuous watch's stop clears the list and keeps the stamp only if the last walk found every folder readable, so it still settles an older scan's folder message (in memory: a process restart starts with an empty list and no stamp, so a settled message shows again until the first walk); while held back (paused, outside the window, low on disk) a read-only walk every 4 minutes (the idle backoff, not on fs events) refreshes both (#935) |
| One encoder per contended dir | `lock.py` | `guard_encodes`, keyed on the movie's own directory in place; 60 s heartbeat, 5 min silence window; busy raises, never waits (`EncodeSlotUnavailableError`, a subclass, when the slot cannot be taken at all: lock not creatable or not inspectable). On taking the slot `guard_encodes` first resolves the interrupted swaps directly in that directory (`replace.recover_folder`: restores a retained original whose staging copy is beside it, removes the staging copy of an interrupted stage beside a present source, never a staging copy that is all that remains) before the run stages anything (#774). `restore_interrupted_source` takes the slot (`try_encode_slot`) and runs the same recovery as `guard_encodes` (`_recover_held_folder`) for a NAMED file only when its path is empty with both the retained original and the staging copy present (`replace.swap_interrupted`) — or for the file a symbolic link leads to, in its target folder (`replace.swap_source_for`, #896) — before the job or CLI reads it; a busy slot, or a recovery that leaves the path empty (the recovery's error and where the original is kept), returns a reason the caller reports as a skip; a staging-only path returns the manual-step reason (`replace.staging_only_reason`) without taking the slot, and an original-only path is left alone (returns None) (#774). `try_encode_slot` holds the slot for a short non-encode step and yields a `replace.ClaimRefused` (reason, live holder or not) instead of raising (the swap recovery, #774); when the lock file cannot be created or written (`LockNotWritableError`, a subclass carrying the lock path: a full disk) and no lock file exists in the folder, it yields None without holding the slot and logs a warning - every encoder that can be mid-swap holds that folder's lock file, and the recovery's renames need no free space (#774 round 24) |
| Run identity | `identity.py` | `RunIdentity`, `capture_run_identity` (size + mtime once, before gates/sampling), `ensure_unchanged` (raises loudly before encode/commit, #436), `probe_scratch_prefix` (scratch name is decoration, never cache identity) |
| The structured progress event | `progress.py` | `PROGRESS_VERSION`, `STAGES`, `STAGE_STEPS`, `file_state`, `event`, `with_run`, `merge` (issue #631); one constructor for every emission site |
| Pause, manual encodes, cancel requests | `pause.py` | `current_pause` (what holds new files back and since when, #921; `pause_reason` is its words), `manual_encode` (CLI marker), `wait_while_paused` (jobs), `set_operator_paused` (the TUI's switch); `write_cancel_request`/`read_pending_cancel_requests`/`remove_cancel_request` (the TUI and the resident poller, issue #621); markers carry the process start time, so a reused pid never pauses (issue #250) |

## HOW THE DECISION FLOWS

Gate 0 is `kept_original_skip` (issue #776): a restored original the operator kept
is skipped as `operator kept original` until its bytes change, and a kept-original
database that exists as a regular file but cannot be inspected (any stat error other
than absence) or read as `kept-original check failed` (fail-closed); a missing path
(`ENOENT`/`ENOTDIR`) or a non-regular entry at the database name is no record. A
recorded `kept-original check failed` skip is retried by the watcher once the
database can be read again (`_retry_kept_check_failures`, #1047).
`plan_quality` and `encode_with_quality` then run the same gates in the same order —
duration (`plan.py`), resolution class, size, codec whitelist —
then bar detection, then sample extraction, then the CRF search. The only
difference is the tail: `plan` returns a prediction, `encode` runs the full encode
and checks the artifact. Sizing permission is a skip, never an error:
`skipped_reason` is one of `operator kept original`, `kept-original check failed`,
`too short`, `resolution too low`, `below min size`,
`source codec not a candidate`, `already AV1 (the output format)`, `hdr not supported` (issue #518: the maintainer's
#340 decision — HDR is not supported until libvmaf's HDR models, #519; the gate keys
on the TRANSFER characteristic, so a bt2020nc SDR master and 10-bit SDR stay eligible),
`target unreachable`, `saving below minimum`, `size unmeasured`, `no size gain`, `output not smaller` (`pipeline.py`).

HDR is not an override but a skip (issue #518, the maintainer's #340 decision): a
source with an HDR transfer is refused at the gates (`is_hdr_file`, the code-fixed
transfer set in `tools/ffprobe.py`) before any sample is measured. `encoder_for(bit_depth)`
chooses by depth alone; the recipe's `hdr` field stays in the fingerprint (always False)
so stored SDR plans keep matching while historical `hdr=hable` plans never do.

## CONVENTIONS

- Probe preset and final preset are different settings that ship at the same
  value (`config.py`: both 5, issue #686). The plan fingerprint keys on the
  PROBE preset only (`plan.py`, `db.py`): changing the final preset must reuse
  a stored plan, changing the probe preset must not.
- Plan reuse is the default for an explicit encode; `force_reprobe` (`--replan`,
  `pipeline.py`) bypasses the plan AND the probe cache. The watchdog always
  passes `True` so it stays independent of plan staleness.
- One bar measurement per file version: `detect_crop_summary_cached` caches in the
  `crops` table; `scan` only projects the cached flag and never runs the timeline
  pass (`scan.py`); the sampled fallback runs only for a pass that learned nothing (issue #525), stateless or not.
- A hung child is a FAILURE, not a cancel (`pipeline.py`): a stall is
  self-terminated and must not be retried by the watch loop.
- Run identity is captured once (size + mtime) before gates and sampling;
  `ensure_unchanged` raises loudly before encode or commit (#436).
- Decision 0001 rule 5 (no function-level `shrinkray` imports) still has violations
  in `crop.py`, `pipeline.py`, `plan.py`, `scan.py`, `search.py` and `watch.py`;
  the rule asks any remaining one to carry a comment saying why, never "to avoid
  a cycle" - among those six files only one does (`check_stability`
  in `process_movie`, `scan.py`, naming the reverse import).

## ANTI-PATTERNS

- Never hand cropdetect an unscaled limit (`crop.py`): it reads an absolute limit in
  the stream's native range, so the 8-bit 24 finds no black in 10-bit video (#637).
  Every pass takes the source's depth and uses `cropdetect_limit`.
- Never ship the "largest bars" combine (`crop.py`): it measured at keeping 0%
  of the frame. The shipped rule is the intersection of sustained readings.
- Never skip bar detection on a re-encode (`plan.py`): no bars is a normal
  outcome, not a skip. There is no crop-only path and no keep-bars flag.
- Never let a broken database or a failed artifact check stop an encode
  (`crop.py`, `pipeline.py`): compute uncached, and report the failed check
  rather than failing the artifact.
- Never write into an output dir without `guard_encodes` — and take the slot BEFORE
  the pending/debris filter (`pipeline.py`), or a live encode's output is
  classified as debris and deleted.
- Never add a fixed-preset encode path back (#202): the search is the only mode.
- Never let a file change mid-run (`identity.py`): `ensure_unchanged` aborts loudly
  rather than logging and continuing (#436); probe scratch names are decoration,
  never cache identity.
