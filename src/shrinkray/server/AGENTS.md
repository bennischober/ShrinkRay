# src/shrinkray/server — the network surface

Why this file (distinct domain): nothing else in the package listens on a
socket, and this subtree owns the security boundary (token, path containment) plus the
in-memory job queue and progress bus. Read `src/shrinkray/AGENTS.md` first for the
layering; root AGENTS.md owns the "dashboard is a status window" product rule. Control
(configure, pause/resume) belongs to the terminal and reaches the resident process
through `/data`, never through a route here (issue #244) — a control endpoint is a
product-rule violation, not a feature.

## MODULE MAP

| Question | Module | Notes |
|---|---|---|
| Routes, auth, containment, boot | `app.py` | 16 routes (15 GET + 1 POST `/api/reveal`); `require_token`, `validate_path`, `AppState`, `db_access`, `run_app`, `start_watch`, `auto_backlog` |
| Job queue, worker, live progress | `jobs.py` | `JobState`/`JobKind` (scan, plan, decision, crf-search, encode; `legacy` rows are history only), `ProgressBus`, `JobQueue`, `execute_scan`/`execute_plan`/`execute_encode`, `JobWorker` |
| Prometheus text exposition | `metrics.py` | `render_metrics`; hand-rolled, no `prometheus-client` dependency |

## THE TWO CHANNELS (do not mix them)

- `/api/snapshot` is the only STATE channel: status + jobs + library in one round
  trip, each collection ETag-fingerprinted, an unchanged collection comes back as
  `null` so the client keeps its copy (`app.py`). The open failures (`failures`, #799)
  travel with the jobs and under their ETag; so does the look at each path a failure
  left empty (`_empty_places`, #923), asked on every poll because nothing is written
  when the file is back. The queued and running jobs are listed in `jobs` only:
  neither status repeats them, so a poll that brings no news stays small however
  long the queue is (#870). Each library row carries the title's stored `plan`
  as `/api/library` does (`_library_plan`, #802): `stale` is judged from the
  database alone (`_PLAN_STALE`: the scanned mtime and size, and a conversion in
  place recorded since the last scan), and a prediction for an AV1 file is answered as the
  codec rule's skip, as `/api/movie` does (except for a file ShrinkRay made, for
  which `/api/movie` answers the search that led to it, see below). A plan stays stored after an encode
  in place, so an AV1 row has a plan beside its applied record: a reader lets
  the record win (`recordStands` in `ui/src/lib/format.ts`).
- `/api/events` is the only FLOW channel: `retry: 3000`, an `event: hello` frame
  seeding the latest progress per job on every connect, one `data:` frame per engine
  tick, a `: ping` every 15 s (`app.py`). Mailboxes are bounded
  (`jobs.py`, drop-oldest) and progress is never persisted.

## THE PROGRESS EVENT (versioned, issue #631)

One schema for every stage, built by `engine/progress.py` and mirrored in
`ui/src/lib/api.ts`:

```json
{
  "v": 1,
  "stage": "decision | bars | samples | crf-search | encode | verify | swap | paused | scan",
  "stage_job_id": 12,
  "run": {"done": 3, "total": 12},
  "file": {"movie": "a.mkv", "path": "/media/a.mkv", "stage": "crf-search", "step": 4, "steps": 7},
  "probe": {"index": 2, "count": 6, "crf": 27, "vmaf": 95.9, "predicted_bytes": null, "passed": false, "cached": true, "measured_at": "2026-11-14 08:12:00"},
  "probes": [{"index": 1, "count": 6, "crf": 30, "vmaf": 94.8, "passed": false, "cached": true, "measured_at": "2026-11-14 08:12:00"}],
  "target_vmaf": 96,
  "chosen": {"crf": 26, "vmaf": 96.2, "predicted_bytes": 9400000000, "reason": null, "source": "cache"},
  "source": "cache",
  "measured_at": "2026-11-14 08:12:00",
  "encode": {"percent": 42.31, "fps": 123.45, "avg_fps": 120.0, "eta_seconds": 754},
  "sample": {"index": 2, "count": 7},
  "detail": "CRF 27: VMAF 95.9"
}
```

- The browser model reads `v` (`ui/src/lib/progress.svelte.ts`); an event from
  another schema version is ignored and the poll stays the state channel.
- `run` and `file` MERGE: a percent tick carries only `encode`, so the folder's
  `3/12` and the probes measured so far survive. A new file's identity resets the
  per-file trail; the server's `ProgressBus._last` keeps the merged latest event
  per job, and the `hello` frame seeds it (a reload mid-search rebuilds the probe
  list). `ProgressBus.publish` is the one merge point (`engine/progress.merge`).
- `stage_job_id` is the per-file stage row (#602) when one exists. A stage row's
  own event KEEPS its own `job_id` (#639); the folder job's event carries the
  row's id in `stage_job_id`, so the browser can follow one file.
  A stage row ends `failed` when its stage raised, and the encode row also when
  its outcome is recorded as the file's failure, a declined swap included (#800);
  a routine skip (a busy slot, a taken output name) ends `done`. An error that
  comes after a row has ended (a plan that cannot be recorded, an error after the
  swap) can still be the file's failure and leaves that row as it ended.
- `probe`/`chosen` belong to `crf-search`; `probe.count` is `null` while the
  search can still early-stop (any live total would be invented), and the final
  probe event carries the search's actual step count (`len(probes)`). The final event's
  `probe` is the REAL last probe (`probes[-1]`), never the chosen one: the merge
  replaces probes by index, so reusing the chosen row would delete the last measured
  row and duplicate the decision. The decision rides only in `chosen`; the search's
  final `chosen` has the chosen CRF/VMAF and the stage driver later replaces it with
  the predicted size/reason. The stored-plan reuse path is also a `crf-search` event,
  with the plan's chosen result.
- Cache provenance (maintainer 2026-11-14, issue #631): a probe replayed from
  `probe_cache` carries `cached: true` and its original `measured_at`; a live probe
  carries `cached: false` and `measured_at: null`. The top-level and `chosen.source`
  are `measured | cache | plan` (`plan` for a stored-plan reuse, `cache` only when every
  probe was reused, otherwise `measured`), and the stage result carries the same
  `source`/`measured_at`. `plans.probes` stores the per-probe measured_at/cached so a
  later reuse can say when the measurement was taken.
  `chosen.reason` is `null` for a prediction, else the skip reason (`no size gain`,
  `target unreachable`, `saving below minimum`, `size unmeasured`). The search does not compute a
  predicted size per probe, so `probe.predicted_bytes` is always `null`; the plan's
  `estimated_size` is the whole-file prediction for a plan that encodes and `null`
  on every skip. A search skip carries the tested output size at the chosen
  quality-passing CRF in `plans.tested_size` (issue #946), and the plan payloads
  send the measured crop as `tested_black_bars` (`[top, bottom, left, right]`, null
  when absent) — a tested/would-crop result, not an encode result (that is
  `history[].black_bars`). The plan payloads send `min_saving_percent` (the
  threshold the verdict was decided under); a plan job's skip entry carries
  `estimated_size: null` and the measured size in `tested_size` (null when unknown).
- `encode.percent`/`fps`/`avg_fps`/`eta_seconds` are parsed from HandBrake's
  own line by `tools/handbrake.parse_progress_line`; a field the line does not
  print is `null`, never a guess. `sample` is the sample-extraction position and
  never rides `run.done`/`run.total`.
- `/api/movie` returns `plan.probes` as
  `[{crf, vmaf, measured_at, cached}]` from the persisted `plans.probes` column; the
  film page reads that trail. For a `target unreachable` plan it also sends
  `best_probe_vmaf` and `best_probe_crf`, built from that probes list (issue #820);
  both are null for every other plan and absent from the list routes' plan shape.
- Every per-file entry of a plan job's `plans` and an encode job's `outcomes` names its file twice (#801): `movie` is the file name, for display, and `path` is spelled as the library row's, which is what a page joins on (`jobs._file_of`). A row's `name` is the stem or the folder's name, so it never matches `movie`. Entries stored before this have no `path`. Neither have the entries that decide about no file: the `*` entry of a job that names no file, and those of a job refused for a stale output folder, whose `movie` is the payload's target (a file or a folder) in full.
- The same entries say what they mean for the file's open failure (`db.record_failure` / `clear_failure`), because `state` does not: a failed decision or search is `skipped` in an encode job, like a busy slot. `failure` is `decision`, `encode` (recorded with `encode_failed`) or `not_used` (a lost version); `undecided: true` marks an entry that neither recorded nor settled anything; an entry with neither settled the file (a plan entry: only a failed decision). A new way out of either loop sets the mark that matches what it does to the failure.
- For a file ShrinkRay made (`db.latest_ancestry`), `/api/movie` answers from the
  encode's record, not from what the path holds now (#804): `file.generation`
  counts the encodes of the content (0 for any other file), `plan` is the search
  that led to it (`_plan_of_encode`: no estimate, stale when the file on disk
  is no longer the output's size, `created_at` falls back to the record's
  `encoded_at` where the search kept no time of its own) instead of the
  output's "already AV1" verdict, and every skip row recorded after that encode
  (a gate's verdict on the output, whichever gate) is left out of `history`. History rows carry `source_codec`, `source_resolution`,
  `target_vmaf` and `black_bars` (`[top, bottom, left, right]`, zeros for none);
  they are `null` on a skip record and where an older record does not say. The
  record keeps them because the output's plan replaces the source's.
- `/api/status` and `/api/snapshot` take why nothing is converted from one read
  (`_hold_fields`, #921): `paused` in words with `paused_by` and `paused_since`
  (`engine.pause.current_pause`), `space_wait_free_bytes`
  (`engine.watch.SPACE_WAIT_FREE_BYTES`, set only while the watcher waits for
  space; sent as `null` during a pause or outside the time window, which do not
  wake the watcher) and `in_container` (`true` or `null`, never `false`).
- `/api/status` and `/api/snapshot` carry `copying` (#945): the files the watcher
  is waiting for because they are still being copied, from its in-memory
  `engine.watch.COPYING` as `[{path, first_seen}]` (UTC, resolved paths like the
  library rows); a path leaves the list when the watcher has handled the
  settled file (its row is written, or it skips or stalls it), and the list is
  cleared while the watcher is held back or stops; a stat-only row from a scan
  leaves it listed. They also carry `watcher_looked_at` (#945): when the
  watcher last went through every candidate of a pass without being held back
  (`engine.watch.WATCHER_LOOKED_AT`, UTC), `null` until then. A library row and
  `/api/movie`'s file carry `first_seen` (#945), when the film was first seen
  (when catalogued, or earlier by the watcher while its copy was in progress; a
  later scan-written row takes an earlier watcher sighting; `NULL` for a
  pre-migration row: unknown, never a guess).
- `/api/status` and `/api/snapshot` carry `starting` (#773, #840): true from before
  the boot's swap-recovery thread starts until the worker and the watcher have had
  their first start. Both read `stopped` with a null error meanwhile, so a reader
  takes `stopped` as dead only when `starting` is false.
- `/api/status` and `/api/snapshot` carry `run` (`JobQueue.run_position`, #922):
  `job_id`, `done` and `total` in files of the plan or encode job at work, or `null`
  (nothing runs, a scan, a job still listing its files). The watcher's one-file
  jobs count as one run: those ended since none was waiting, the one at work and
  those queued, each file once (by path: a restart queues files twice), and once more when its modification time or size changed after a job for it began (`Job.version`); cancelling the last waiting one with none at work ends the run. The progress events' `run` says the same (a scan's keeps its own
  counter). `first_scan_done` (`engine.watch.FIRST_SCAN_DONE`) is true once a
  watch pass got through every folder since the start; a folder that cannot be
  read keeps it false. It says nothing about the library: a file the watcher
  skips has no row (#936). `unreadable_folders`
  (`engine.watch.UNREADABLE_FOLDERS.folders`, #935) names the sorted folders the
  watcher could not list or enter in its last walk (in the `db.escaped_text`
  form the scan job's folder message uses), updated on every full pass (also
  after the first scan) and, while paused, outside the encode window or low on
  disk, by a read-only walk every 4 minutes (the idle backoff), not on every
  poll or fs event, while a newly unreadable folder is logged once per change,
  and cleared when a continuous watch stops. `unreadable_folders_at`
  (`engine.watch.UNREADABLE_FOLDERS.at`, #1040) is when the walk that published
  the list ran (UTC), None until a walk has run; the two are one frozen value
  (`engine.watch.UnreadableFolders`) read together, so a status read never
  pairs one walk's list with another walk's stamp. A continuous watch's stop
  clears the list and the stamp together when the last walk named a folder,
  and keeps the stamp when the last walk found every folder readable, so a
  finished scan job's unreadable-folder message is settled once a walk after
  the job's `finished_at` published the list without the folder and stays
  settled while the watcher is stopped (within the same process). The value
  lives in memory: a process restart starts with an empty list and `None`, so
  a clean walk's stamp does not survive the restart and the scan message
  shows again until the restarted watcher's first walk publishes the list.
  `probe.sample` and `probe.samples` on a running probe's events name the test piece at work.
- `/api/status` and `/api/snapshot` say what this server is and where it writes
  from one read (`_setup_fields`, #924): `version`, `data_folder` (the
  database's folder) and `output_folder` (the folder this start validated,
  `JobQueue.output_folder`; `null` when conversions replace the film in place).
  No log path is sent: the running log goes to standard error only, and the
  failure reports are in `logs/` inside `data_folder` (`telemetry.logs_dir`).
- `/api/status` and `/api/snapshot` carry `recent_encodes`: the last five
  applied encodes ordered by `encoded_at DESC`. `/api/library` is
  category/name-ordered and must never be the pace source. No dashboard page
  reads `recent_encodes` today.

- What can change on disk without a row changing is read when asked, outside the
  database lock (#925): `/api/retained` sends one row per retained path (the
  newest), with `present` (`null`: unreadable) and `new_version`
  (`service.file_state` of the film's place against `size_after`: `there`,
  `other`, `gone`, `null`; a ledger row without a `file_id` never says `there`,
  because no version is known to be made from it), and for a restored original
  `restored`, `aside_path`/`aside_size` (the `.shrinkray-previous` file kept
  aside, when one is there) and `kept` (an active kept-original record matches
  the restored bytes; `retained_list` and `service.retained_states`, issue
  #776); `/api/movie`'s history rows
  carry `output_elsewhere` and `output_state`, the same for a version put into
  another folder (an old in-place run's temporary `.shrinkray-` folder is not
  one). Library
  rows carry only `encode.output_elsewhere`, the recorded path: no stat per film
  on a poll.

## SECURITY CONTRACT

- The token comes from `$SHRINKRAY_TOKEN` (`app.py`) — never from `config.json`,
  which is tracked. It is a MIDDLEWARE, not a per-route dependency, so a new route
  cannot be added unauthenticated. Comparison goes through `_tokens_match`
  (ASCII-only `hmac.compare_digest`, issue #943): a non-ASCII presented key gets
  401, and a non-ASCII configured token refuses startup (`run_app`); the
  docstrings explain why.
  `/api/events` additionally accepts `?token=` because `EventSource` cannot set a
  header — only there. The SPA shell (`GET /`, `/assets/*`, the favicon routes) is
  the one path-shape exemption (issue #600): the browser navigation that loads the
  document cannot send the header, the shell is the login surface for the
  paste-token prompt (issue #36) and carries no operator data; it is GET
  only, and every API route stays gated.
- Auth off is loopback-only by construction: `run_app` raises `ValueError` for a
  non-loopback bind with no token, refuses to start at all on an unusable
  toolchain (`service.all_problems()`), and refuses to start when no `--root` is
  given or one is empty, whitespace-only or `.` (an unset shell variable),
  because the watcher re-encodes eligible files under every named root (in
  place, or into `$SHRINKRAY_WATCH_OUTPUT` when that is set). A named root is
  accepted even when it equals the working directory.
- `validate_path` realpaths and then requires an allowlisted root prefix
  (`app.py`); the asset route does its own realpath containment to
  `ui/dist/assets`. Both reject before touching the filesystem.
- `db_access` yields the connection UNLOCKED; handlers take `AppState.with_lock`
  themselves so acquire and release stay on one thread (`app.py`).

## CONVENTIONS

- No route starts, cancels or reconfigures work. `start_watch` is called by `run_app`
  on boot and by the thread supervisor's restart when the watch loop died (issue #773)
  - both are the app itself, never a route (issue #134); `auto_backlog` is a
  scheduler gated on `app.auto_backlog`, and a restart's identical pending job
  (same kind and payload) is kept, not re-enqueued (issue #626). A new mutating
  route is a product decision, not an implementation detail.
- The worker is single-threaded by design (`jobs.py`): heavy encodes do not profit from
  running in parallel, so queueing more jobs would only add latency.
- Job history keeps the newest `JOB_RETENTION = 100` finished runs and, separately,
  the newest 100 watcher one-file jobs (`_newest_finished` partitions on the payload's
  `watcher` key); per-file stage rows count toward neither cap and are kept by age
  (`STAGE_RETENTION_HOURS = 24`) (`jobs.py`, #799).
- A boot resume step (`AppState.resume_interrupted_jobs`) re-queues the rows a
  shutdown or crash left `interrupted`, before the worker starts and independent
  of `app.auto_backlog` (issue #622): the same row keeps its id and order, a
  pending cancel request wins, and a per-file stage row is history, never resumed.
- A plan or encode job row persisted before #159 can still carry
  `payload["target_vmaf"]`; `_payload_target_vmaf` checks it at job start with
  the shared validator and band warning (issue #1022), so a stored target below
  80 fails the job with the shared rule sentence instead of bypassing the floor.
  Current payloads carry no such key and use the refreshed config target per
  file.
- `JobQueue` concurrency shape is fixed, not style: `_lock` is never held while waiting
  for the connection gate (`take_next` marks the job under `_lock`, releases it, then
  takes the gate for the RUNNING commit); a failed commit rolls back and restores the
  row to `QUEUED`; the terminal writes (`finish`/`fail`/`mark_cancelled`/
  `mark_interrupted`) commit before changing the in-memory state and restore it on
  failure (#681); only `QUEUED` jobs are taken, and only a `QUEUED` job is cancelled
  as queued — a running job's cancellation is its cancel event, and a job in the take
  window is not cancellable as queued (returns False) (`jobs.py`, #660 review rounds —
  the shape that has repeatedly broken).
- `JobWorker._run` logs and backs off a failed iteration; only
  `WORKER_MAX_CONSECUTIVE_FAILURES = 5` consecutive failures end it, with the reason
  recorded on `fatal_error` for `/api/status` (`jobs.py`, #649) — a silent dead worker
  is the bug, not a crash.
- Live progress goes through `ProgressBus` only; it is flow, never state, never a row
  (`jobs.py`). Every engine call receives a `ProgressCallback` and the same dict
  shape the console prints.
- `render_metrics` uses a gauge for anything that can fall (job counts, retained
  totals) and a counter only for never-deleted aggregates (`metrics.py`); an
  unreadable filesystem omits the disk gauge instead of reporting a misleading zero,
  and an original that cannot be checked omits the retained gauges. The disk gauge
  measures the output folder when `$SHRINKRAY_WATCH_OUTPUT` is set and the first
  watched folder otherwise (`app.py`, [#940](https://github.com/bennischober/ShrinkRay/issues/940)). The originals are
  checked before the render, outside the database lock (`app.py`, #790).
- `$SHRINKRAY_WATCH_OUTPUT` is validated at boot, before the database opens, and
  exits loudly when unwritable, when it overlaps an allowed root (the output folder
  must lie outside every watched folder) or when the roots share no common folder
  (`app.py` `_watch_output_folder`) — never deferred to the first encode. The encode
  jobs write each file at its path below that common folder and refuse a target
  inside any scanned root (`service.MirroredLayout`, issue #775), never at a flat name.

## ANTI-PATTERNS

- Do not add an auth-exempt route. `/metrics` is registered after `require_token`
  precisely so it is covered (`app.py`); the documented exceptions are the SSE
  query-token allowance and the SPA-shell path shape (issue #600, GET only) —
  anything else exempted is a defect.
- Do not make `db_access` yield a lock — a generator-yielded lock is released by a
  different threadpool thread (`app.py`).
- `JobRequest` (`app.py`) is dead: no route and no production importer (tests pin its
  `target_vmaf` validator, issues #596 and #785). Do not wire it up
  without a product decision; job creation today is the boot backlog
  (`auto_backlog`, when `app.auto_backlog` is on) and the watcher's
  discovered-file enqueue (`submit_watch_candidate`, `app.py`). Both may queue
  the same file; do not predict which job reaches it. The encode job finds a file
  that was decided since (`finished_movies`, `_decided_skip`, issue #780). The boot
  swap recovery creates no job (issue #774 round 23): each requeue it tried
  duplicated another job in some timing window; a file it restores is
  logged by full path and left to whichever job lists it afterwards.
