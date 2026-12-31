# Surfaces: what to exercise and what to compare it with

One section per surface. Each lists what to do, the states that have to be produced, and the ground truth a claim is checked against. The lists are the minimum; the inventory (`scripts/inventory.sh`) is the authority on what exists, and anything it lists that is not mentioned here still gets walked.

Contents: [Before you judge](#before-you-judge) · [A. First contact](#a-first-contact) · [B. One-shot CLI](#b-one-shot-cli) · [C. Resident mode](#c-resident-mode) · [D. Dashboard](#d-dashboard) · [E. Terminal UI](#e-terminal-ui) · [F. Container and operations](#f-container-and-operations) · [G. The encode decision on content](#g-the-encode-decision-on-content) · [H. Documents](#h-documents)

## Before you judge

These habits keep a walk from producing false findings, which cost the maintainer more than missed ones.

- **Find the timer before calling something slow or dead.** The watcher polls and backs off when idle, a file written in the last minute counts as still arriving (a one-shot `plan` answers "wait" for it), the dashboard polls at different rates when idle. Read the constants at the top of `engine/watch.py` and in `ui/src/lib/connection.ts`, then wait at least the longest documented delay plus a margin before writing "did not react". When the sweep started this was up to four minutes of polling plus a minute of quiet - check, do not assume.
- **Know what your fixtures can show.** Synthetic noise and fine test patterns cannot reach the VMAF target at any CRF, so they are skipped as "target unreachable"; an independent measurement agrees, so that is the content, not a defect. `media/EXPECTED.md` says what each staged file should end as. Conclusions about real films need real films.
- **Find the decision before calling something wrong.** A behaviour that looks odd may be a recorded choice: search PRODUCT.md, `docs/encode-decision.md` and the closed issues (`gh issue list --state closed --search "<words>"`) first. If the choice is recorded, the finding is at most "the product does not explain this to the operator".
- **Know which facts your subject cannot give you.** On a `--mount-src` instance the version string, the binaries and the entrypoint's behaviour belong to the older image. Do not file what only the image explains.

Every observation goes into the ledger with its evidence file. Evidence is a saved command output, a capture folder, a truth snapshot or a log excerpt under `<workspace>/evidence/` - not a memory of having seen it.

## A. First contact

The stranger's first ten minutes. Do this before anything else, while you still do not know how it "really" works.

- Read the README top to bottom. After it, can you say what the tool does to a file, whether the original is kept and where, how to undo an encode, and how to stop it? Note every term used before it is explained and every promise without a how.
- Install exactly as printed: the `docker run` command, then the compose file, each as its own first install with only the documented substitutions and the sweep's own (SKILL.md step 4: a library copy and folders per path, a sweep name and project, loopback). Is the image the README names the one this sweep tests? (`git describe`, the release list, commits since the last tag.) A README that tells people to pull an image far behind `main` is itself a finding about what "ready" means.
- First start on an empty data folder, for each install path: read `docker logs` as the only source of truth an operator has. Is the token findable from what is printed? Does anything start touching the library without being asked, and does PRODUCT.md say it should? What does the dashboard show in the first minute, before anything is planned?
- Does the version agree everywhere it is shown (`--version`, the dashboard, the log, the image label)?
- The first failure a newcomer hits: wrong path, a folder the container user cannot write, port taken, no token. Is each message one a person can act on?

## B. One-shot CLI

Mode A: a file, a folder or a glob, no resident process, no database (hard invariant 9). Use `instance.sh run <name> --media <copy> -- <arguments to shrinkray>` (the image's entrypoint; `-- plan /media`), which runs the command in an empty working directory (`instances/<name>/cwd`, so anything it writes there unasked is visible), mounts the instance's `data` folder only when given `--data`, and leaves no container behind. Without `--data` it mounts a new empty `data-unasked.*` folder per run at `/data` instead (the image gives every command a writable `/data` and points `SHRINKRAY_CONFIG` there) and prints what the command left in it: a seeded `config.json` and an empty `manual-encodes/` folder are expected (the second is the designed signal by which a resident watcher yields to a manual encode, #250: shared state in the data folder, which invariant 9 permits); a `metadata.db` (or its `-wal`/`-shm`) means the one-shot CLI used a database and breaks invariant 9; anything else is judged against invariant 9, with the reason written down. Use native `uv run shrinkray` where the binaries exist.

- Work on a copy of the staged library (`cp -a media media-<name>`; see `media/EXPECTED.md` for why `-a`): an `encode` changes the folder it is given.
- `instance.sh truth <name> <label>` works for a one-shot name too: it snapshots the library that run was given, from the host (before the name's first run, add `--media <copy>`). Take one before and after every command that should change nothing, and every command that should change something.

For every command and every flag in the inventory, at least one run that would notice if the flag did nothing.

- Every default: run each command with nothing but its required arguments, in an empty working directory. What does it read, write and start that the operator did not name? A default that reaches further than the operator pointed is the most dangerous kind of surprise.

- `plan` and `encode` on: one file, a folder, a glob, an empty folder, a folder with nothing eligible, a path that does not exist, a path with spaces and non-ASCII characters, a very long path.
- `--dry-run` shows what would happen and changes nothing: prove it with a truth snapshot before and after.
- Totals and tables: add the rows up yourself. Predicted sizes are compared with the size the encode then produces.
- Exit codes: zero only when the work succeeded. Compare the code with what is on disk after a failure, a skip of every file and a partial failure.
- `doctor`: make it wrong on purpose (a missing binary, a library with a restored original, a stale database) and see whether it notices.
- `retained`: its list and totals against the sidecar files a truth snapshot finds, in nested folders too; recover one and check the bytes are the original's.
- `--help` for each command: does every sentence match what the flag did when you ran it?
- Errors a person will cause: malformed config, unknown key, value out of range, unreadable file. Each should end in a message and a non-zero exit, never a traceback.
- Anything in the inventory that the docs do not mention (a hidden command, an undocumented flag) is a question: intended, or left over?

## C. Resident mode

Mode B, on a copy of the staged library (`cp -a`; never the staged library itself, which every probe copies). One instance for the calm walk; separate instances, each with its own copy, for anything disruptive.

Lifecycle, each step with a truth snapshot and a dashboard capture:

1. First start: scan, plan, encode, swap, idle. Does every file end with the verdict its properties call for (see G)?
2. A new file arrives while idle - copy it in slowly, so the product sees it growing. A file is replaced by a different one under the same name. A file is removed. A retained original is moved back over its encode.
3. Restart while idle, while planning, while encoding. What is resumed, what is redone, what does the operator see about it?
4. Pause, resume, the encode window, a cancel - through the terminal UI, since that is the control surface - and whether the dashboard and the log tell the same story.
5. A second actor: a one-shot `encode` on the folder the resident instance is working on.
6. A long idle period: leave it an hour. Does anything grow (memory in the log, scratch folder, database, log volume)?

Things to check against ground truth throughout:

- Every count and status the API reports against the database rows and the files (`instance.sh truth`).
- Job history: after more jobs than the API's recent window keeps, is the story still right? Produce a run longer than the API's window (the hard-link trick under D makes a large library for free).
- The log as an operator reads it: time zone, noise per hour when nothing happens, whether a failure is one findable line with a file and a reason.
- The operator who is not looking: the product runs unattended for weeks. When something fails or needs a decision, what reaches a person who has no browser tab open - and does PRODUCT.md say anything should?
- Health: `docker inspect --format '{{.State.Health.Status}}'` against reality. Make the instance unhealthy in ways an operator would care about (media mount gone, database unreadable, worker stuck) and see whether the health check, the dashboard and the log each notice.
- Authentication and containment (hard invariant 3): every route in the inventory with no token, a wrong token and the token in the wrong place; every route that takes a path with `..`, an absolute path outside the root, and a symlink inside the root that points outside. A non-loopback bind without a token must refuse to start. Anything exploitable goes through `SECURITY.md`, never a public issue.
- Control (hard invariant 10): every route that is not a GET, and every button on the dashboard. Each needs a product decision behind it.

## D. Dashboard

The dashboard is the operator's only window. It is judged on two things: is what it says true, and can a person who did not build it answer their questions from it. DESIGN.md and PRODUCT.md state those questions; read both before looking.

**States.** A page that is right when idle can be wrong in every other state. Produce each on a live instance and capture it (`capture.mjs --out <workspace>/evidence/dashboard/<nn-state>`):

- first start on an empty library; first start before the first scan ends
- scanning, planning (mid CRF search), encoding (early and late), swapping
- just finished: one encoded, some skipped
- a failure present; a failure after it leaves the open list once the server settles it
- paused; outside the encode window
- server stopped while the page is open; server back; token missing; token wrong
- a large library and a long history. Hard links make one for free: link one small fixture under a few thousand names (a file allows about a thousand links on NTFS, so spread them over several fixtures) - each link is a title to the scanner and costs no space.
- names that stress the layout: very long, non-ASCII, right-to-left, no spaces to wrap on

How to reach the states that do not happen by themselves:

- *Before the first scan ends, scanning*: stage a large shelf (`stage_library.sh --many 3000`); its scan takes long enough to capture.
- *Mid CRF search, encoding, swapping*: the slow fixture (`--long-minutes`). Poll `/api/status` once a second and start `capture.mjs` when the stage appears. The swap lasts a moment: try, and say in the ledger if it was not caught.
- *Paused*: through the terminal UI, which is the control surface. In a dashboard-only sweep, the pause is a `paused` file in the data folder (`engine/pause.py`): `instance.sh exec <name> -- touch /data/paused`, and say so.
- *A failure*: a working copy containing `broken/`, or a probe from `probes.md`.
- *Token missing*: `capture.mjs` without `--token-file` and without `TOKEN` stores nothing, which is an operator's first visit. *Token wrong*: a file with another token.
- *Server stopped*: `instance.sh kill`, capture, `instance.sh start`, capture again after the reconnect.

**Truth.** For each capture, read the page's `.txt` next to `api/*.json` and the truth snapshot from the same moment:

- every number: recompute it from the files. Sizes (and whether GiB or GB is meant), percentages (of what?), counts, sums, the space story's figures (smaller versions, originals, on disk), durations.
- every time: time zone, relative times that go stale on an open tab, and each prediction ("finishes at") written down when it is made and compared when the work ends.
- every status word against the row in the database and the file on disk. Follow one file through every page: do Overview, Films and the film's page tell one story about it?
- every filter, sort and search: count the rows yourself; check the empty result.
- every link and button: does it go where it says, and survive reload and the back button?
- every empty state, error text and tooltip: written for the operator, or for the developer?
- what the page does not say: a failure during a run, a paused instance, a stale connection. Silence is a claim that all is well.

**Layout and input.** At 1440, 1024 and 390 wide, in both colour schemes (the capture does all six; add 768 and a 200 % zoom by hand): sideways overflow, truncation that hides the part of a name that distinguishes it, sticky bars that cover content, rows that become unreadable, touch targets a thumb cannot hit.

**Accessibility.** The capture's axe scan finds only what a rule can find. Also: do the whole walk with the keyboard alone (order, visible focus, no trap, Escape), check that every status conveyed by colour or shape has a text name, that the Films search count is announced when it changes, and that reduced-motion is respected. PRODUCT.md's accessibility section is the yardstick.

**Liveness.** With a page open: restart the server, stop it for two minutes, change the token. Does the page say that what it shows is stale, and recover by itself?

**Responsiveness.** On the large library, time a page switch, a filter change and typing in the search box, once at full speed and once with the CPU throttled to a phone's (Playwright: a CDP session with `Emulation.setCPUThrottlingRate`). Report the numbers and the library size; "feels slow" is not a finding.

## E. Terminal UI

`shrinkray setup` is where the operator configures and controls. Drive it in tmux inside the container, as the docs say to open it, at 100x30 and at 80x24.

- Every screen and key binding in the inventory, including the ones shown only in the footer.
- Every field: its meaning is clear from the screen alone; a valid value, each boundary, and an invalid one. Is the refusal visible where the operator is looking, and does it say what is allowed?
- Save, quit without saving, reopen: what was written to the config file (read the file), and when does the resident instance pick it up - immediately, on the next job, on restart? Does the screen say which?
- **No setting may loosen a product rule** (hard invariants 6-8): try each one through this surface - see `probes.md`.
- Control actions (pause, resume, cancel, anything else offered): what happened according to the log, the API and the disk, not according to the confirmation message.
- Every config key in the inventory that the terminal UI does not offer: is it documented where an operator would look?

## F. Container and operations

What an operator does in month two.

- Ownership and permissions of everything the container writes into the library (outputs, retained originals, anything else) under a non-default PUID, PGID and UMASK - on a Linux filesystem if one is available, since Windows-backed mounts do not show real ownership.
- A read-only library with an output folder; a changed port; a time zone; the CPU limit in the compose file; memory over a large scan.
- `docker stop` during an encode: does it stop within the grace period, and what is on disk afterwards?
- Upgrade: start the previous release's image on a data folder, let it work, then start the subject on the same folder. Then the reverse - an older version on a newer data folder must refuse loudly rather than run.
- Backup and restore of the data folder as the docs describe; what the docs say about losing it.
- Scratch space: how much the scratch folder holds at its peak and whether it is empty when idle.
- The Unraid template or any other deployment file the repository ships: does each variable and path in it exist in the product?
- The native paths: `uv run shrinkray` on Linux, and Windows through `install.ps1`. Path handling differs there (drive letters, backslashes, reserved names, case-insensitive matches). A platform the sweep cannot reach is a *not covered* row naming the platform; nothing is installed on the operator's own system without their say-so.

## G. The encode decision on content

`docs/encode-decision.md` lists the gates. `stage_library.sh` builds one fixture per gate and prints the verdict each should get; the walk checks that each gets it, in the one-shot CLI and in resident mode, and that the reason shown to the operator is one they can understand without the docs.

For the file that is encoded, compare with ffprobe. `truth.py diff` does most of it: for every swapped file it prints a `CHANGED` line for any difference in the audio and subtitle tracks (codec, channels, language, title, default and forced flags), attachments, chapters, duration and bit depth. Each `CHANGED` line is a question to answer, not yet a finding:

- the output is AV1, smaller by at least the configured minimum, and the bars a frame grab shows are gone
- every audio stream, subtitle stream, chapter and attachment of the source is in the output, with language tags
- the duration matches within a frame or two
- the original sits beside it as `<name>.shrinkray-original`, the same bytes and the same inode as before (renamed, not copied)
- the VMAF the search reports, against an independent measurement of one window: a lossless cut of the source, the same crop, plain `libvmaf` with the model the docs name. Report the gap and the window; one window is a spot check, not a verdict on the search.
- the predicted size against the actual size

Also: a 10-bit SDR source is encoded as 10-bit; an HDR-tagged source is skipped with the documented reason; an AV1 source is never touched; ShrinkRay's own output is never queued again.

Every verdict string in the inventory should have been seen once. One that cannot be produced is either dead code or a missing fixture - say which.

## H. Documents

Hard invariant 12: no unsupported claim. For each document in the inventory, extract the checkable statements - numbers, defaults, commands, flags, paths, "supported", "never", "always", file and function references - and check each against the code or by running it. This parallelises well: one reviewer per document, each returning claim, location, verdict, evidence.

Look especially for: commands that no longer run as printed; defaults that differ from `config.py`; features described that the inventory does not contain; behaviour the walk showed that no document mentions; statements two documents make differently (AGENTS.md gives the precedence). The issue templates and the compose file are documents too.
