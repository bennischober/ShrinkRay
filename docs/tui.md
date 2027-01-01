# Terminal surface: the TUI is the control surface

Status: **decided 2026-10-25 (issue #244), built**: the pause (#250), the console banner
(#251), `shrinkray setup` on Textual (#252, `src/shrinkray/tui.py`) and the job list with
cancel requests (#621). This replaces the
2026-10-23 note that scoped a TUI down to a live watch display (see *What this
supersedes* below). PRODUCT.md's "The terminal is where the operator configures and
controls" and "Deployment target" sections are the contract; this file records the
reasoning and the open design work.

## The decision

ShrinkRay has two interactive surfaces, split by role:

|               | Web dashboard (have)             | Terminal / TUI (decided)                          |
|---------------|----------------------------------|---------------------------------------------------|
| Job           | observe the resident mode        | configure and control                             |
| Reached by    | any browser on the LAN (token)   | a shell on the host or in the container           |
| Can change    | nothing (read-only, issue #134)  | the operator-facing settings, pause/resume, cancel a job, run one file |
| Unraid button | WebUI                            | Console                                           |

The trigger the old note named for a full TUI has arrived: terminal-first
administration is the primary workflow of the deployment target. An Unraid operator
opens the container's console, reads a printed banner, and types the command it names
— the established pattern of Unraid apps. The old objection (a TUI would be a third
persistent interface duplicating the dashboard) no longer holds, because the two do
not overlap: the dashboard cannot control anything, and the TUI is not a status
window.

## What the terminal surface is

- **`shrinkray setup`** — a TUI that edits the operator-facing settings:
  required VMAF, the minimum saving, the two encoder speed presets, the probe density,
  the track filters,
  thread caps, the stall watchdog, priority, the eligibility gates (resolution floor
  upward only, minimum file size), extra codecs and file extensions, and
  “Work the backlog on start”;
  plus pause/resume of the backlog and a job list that cancels a queued or running
  job where a resident process runs. It edits those keys only — every other value
  in `config.json` stays a hand edit (the field list is `tui.fields_for`, one source
  of truth). It names the cost of a change before saving it (a setting in
  the plan fingerprint invalidates every stored plan: the resident app re-measures a
  film the next time it looks at it, and a film it already left alone is looked at
  again only when the file changes or on a restart with “Work the backlog on start”
  on). A saved change
  applies at the next file; priority, “Work the backlog on start” and the file
  extensions at the next start. The required VMAF field says what the value means
  and carries the hint `Default 96. Values below 93 warn; values below 80 are
  refused.`, and a value below 80 is refused before saving with the same rule the
  config loader enforces; saving a value below 93 appends the trade-off warning to
  the Saved message, and a stored refused value is flagged when the screen opens
  (issue #785). It opens an existing `config.json` only when it is a regular file it can read
  and parse as a JSON object (a missing file opens the empty form and is created on save): a
  file that cannot be read, is not a regular file, is empty, is not valid JSON or is not a
  JSON object is refused with one line naming the file, the problem and the fix instead of a
  traceback (issue #1031). On a native install it edits that install's config.
- **`shrinkray encode <path>`** — the existing Mode A command, unchanged, as the
  single-file path. By path for now; a file picker inside the TUI may come later. It
  warns at start that closing the terminal cancels the encode, and the resident
  watcher pauses while it runs.
- **The console banner** (built, issue #251) — printed once when an interactive shell
  opens in the container (`tools/console_banner.py`, run by the shell hook): what to type
  to encode one file, to list originals, to change settings or pause, and where the
  dashboard is with the token. Computed from the container's state; it names only
  commands that exist, which a test enforces.

## Constraints the build must keep

- **No network route for control.** The TUI reaches the resident process through the
  state they already share on disk in `/data` (the config file, a pause flag, a
  cancel request). The dashboard stays read-only by construction.
- **The CLI never requires the resident process.** The "watcher pauses during a manual
  encode" signal is written by the CLI to shared state and honoured by the watcher;
  the CLI does not call the server. A crashed CLI must not leave the watcher paused
  forever (the encode lock's stale-holder rule is the model: dead pid = released).
- **The pause is its own signal, not the encode lock** (built, issue #250). The lock
  is per output directory, so it could not stop a watcher working elsewhere;
  `engine/pause.py` keeps a `paused` flag (the TUI's switch: `set_operator_paused`) and
  one `manual-encodes/<pid>` marker per running CLI encode in the data folder.
- **A cancel request is a file, not a route** (built, issue #621). The TUI writes
  `cancel-requests/<job id>` atomically; the resident worker's own poller thread reads
  it (the idle loop does not turn during a running encode) and calls the queue's cancel.
  The file stays until the job is terminal, so a crash during the running job's unwind
  cannot lose the operator's intent. The dashboard has no cancel control.
- **Settings, not rules.** The TUI exposes what PRODUCT.md leaves open. It cannot
  lower the 1080p floor, add a second encode mode, keep bars, or pick another output
  codec.
- **Headless-testable.** Whatever library the TUI uses must be testable without a
  terminal in the flat `unittest` suite (Textual's `run_test` pilot is the known
  recipe), and adding it as a dependency needs the justification AGENTS.md asks for ("Write code for the next person").

## Built as

- **Library: Textual** (maintainer's decision on #252): full-screen forms fit
  "configure everything" better than a linear wizard, it comes from the authors of
  `rich`, and `App.run_test` drives screens headless in the flat `unittest` suite.
  Rejected: `rich.prompt` only (a linear wizard) and `questionary` (two dependencies,
  clumsier headless tests).
- **One screen, grouped:** Quality (required VMAF, the minimum saving, final and probe
  presets, probe
  density, probe window length), Resources (thread cap, stall watchdog, idle priority), Eligibility (height,
  width, size floors, extra codecs), Library (extensions, backlog on start), the pause
  switch and the job list at the top when a data folder is known. Keys it does not
  show stay untouched. The job list opens the database `mode=ro` (it never creates or
  migrates it), hides the per-file stage rows and writes only the cancel request file.

## What this supersedes

The 2026-10-23 note (after a friend's Textual client) concluded that a full TUI
would duplicate the dashboard and proposed only a rich `Live` layout inside a
watch subcommand for SSH monitoring. That command no longer exists (the
watch loop runs inside `serve`, issue #202), and the dashboard became read-only
(issue #134), which removed the duplication argument. Two patterns from that note
remain adopted: PEP 723 inline script dependencies (`scripts/verify_fullmovie.py`,
issue #179) and documenting a headless verification recipe per component.

## Related

- PRODUCT.md — "The terminal is where the operator configures and controls",
  "Deployment target: an Unraid Community App"
- docs/docker.md — the image, `/data`, and the reopened `PUID`/`PGID` decision
- Issue #242 — the image's entrypoint split, which lets the console run any command
