---
name: readiness-sweep
description: Full product-readiness sweep of ShrinkRay. Runs the real product end to end (one-shot CLI, resident container, dashboard, terminal UI, docs), checks every claim it makes against ground truth, re-verifies every closed issue on a live instance, and files a verified GitHub issue for each thing that is not aligned with PRODUCT.md and the hard invariants. Use it whenever someone asks to retest everything, re-audit, do a full sweep, check whether ShrinkRay is ready or "feels like a product", confirm that a batch of closed issues is really fixed, or wants a go/no-go before a release - even if they never say "sweep". Not for reviewing one PR or fixing one bug.
---

# Readiness sweep

ShrinkRay is installed by strangers on their own servers, pointed at video they cannot get back, and left alone. The question a sweep answers is the one such a person would ask: **can I install this from the README, trust it with my library, and understand what it is doing without reading the code?** The answer is a verdict, a ledger of what was checked, and an issue for every verified gap.

A sweep is only worth running if its result can be trusted. An agent that reads code, sees green tests and reports "looks good" has produced nothing. Everything below exists to prevent that.

## What makes the result trustworthy

1. **The product's output is a claim, not a fact.** A number on the dashboard, a "healthy" container, exit code 0, a sentence in the README: each is checked against something the product did not produce - bytes on disk, ffprobe, the database, the wall clock, an independent VMAF measurement. For every claim ask "what would I see if this were false?", then go and look.
2. **Run it. Tests are not evidence.** Unit tests, mocks and the dashboard's fixture mode show that the code agrees with itself; the fixture mock is known to differ from the real server. Every check runs against a live instance or a real command. Reading code is second-best evidence and is labelled as such.
3. **Coverage is written down first.** The ledger's rows come from the code at HEAD (`scripts/inventory.sh`), so a page, flag or route added since the last sweep cannot be skipped without anyone noticing. Every row ends as *pass*, *issue #N* or *not covered (why)*. "No findings" from an area nobody walked is the most dangerous thing a sweep can report.
4. **"Closed" is a claim too.** Each closed issue gets its own reproduction re-run and its acceptance criteria checked one by one on a live instance - before reading the pull request that closed it, so the fix's own story does not become yours.
5. **Try to prove each finding wrong before filing it.** Reproduce it twice from a clean state or pin the cause to a file and line. Check it is not intended (PRODUCT.md, `docs/encode-decision.md`, a maintainer's decision in an issue). Check it is not already filed. A subagent's finding is a lead until you have reproduced it yourself. Write a cause as a hypothesis, and run the cheapest experiment that could refute it before you write it down.
6. **Say what you did not do.** No real media, no fresh image, no interruption test, no phone widths: each belongs on the report's first screen. The verdict cannot be "ready" while a safety area is uncovered.

## Ground rules

- **Throwaway instances only.** `scripts/instance.sh` names and labels every container it starts with the sweep's workspace and touches no other - not the operator's, not a second sweep's. Never stop, remove or reconfigure a container, image or volume this sweep did not create: the operator may run their own ShrinkRay on this machine, and another sweep may be running beside yours (`instance.sh ls` shows every sweep's).
- **Large files live under `test_media/_sweep/` and nowhere else.** That folder is gitignored and on the repository's volume. Not the system temp directory, not the home directory, not Docker's own storage: on WSL the root filesystem reports free space the Windows drive behind it may not have (`preflight.sh` shows both). Building or pulling an image writes gigabytes into Docker's storage - do it only when `preflight.sh` shows room and the person running the sweep has agreed.
- **Real media is read from where it is and never risked.** The sweep works on a copy inside its workspace (`scripts/stage_library.sh --real`). A hard link is not a safe substitute: a defect that writes into a source in place would reach the original through it, and finding such defects is what the sweep is for.
- **Nothing private leaves the machine.** Issues and comments describe media by its properties ("a 29 GiB 1080p h264 film with letterbox bars"), never by title or file name; no token, user name or local path. Run `scripts/leakcheck.py --media <repository>/test_media` over every draft before posting; it refuses to run without `--media`.
- **A sweep changes no tracked file, this skill's own scripts included.** It observes and files; fixes are separate work under the issue workflow (`AGENTS.md` Part I, "From issue to `main`"), where a review can see them. When the code has moved under one of these scripts, cover its rows by hand, and name the script and what moved in the report's follow-up work.
- **The ledger is the sweep's memory.** A full sweep takes hours and outlives a context window. Write each result into `ledger.md` when you get it, with a pointer to its evidence file, so a resumed session continues instead of starting over or, worse, remembering results it never had. A resumed session takes its workspace from the ledger's first line, never from `CURRENT` alone: when another sweep runs beside this one, `CURRENT` is that sweep's.

## Arguments

`/readiness-sweep [scope] [drafts-only]`

- No argument: the full sweep, issues filed.
- A scope (`cli`, `resident`, `dashboard`, `tui`, `docs`, `probes`, `regressions`): one part of the product. The report then says in its first line that it is partial and gives no readiness verdict. What a scope keeps of the run below:
  - Steps 1, 2 and 10 always. Read only the yardsticks the scope is judged by: PRODUCT.md and the invariants always; the README for `cli`, `resident` and `docs`; `DESIGN.md` for `dashboard`; `docs/tui.md` for `tui`; `docs/encode-decision.md` for `cli`, `resident` and `probes`. Build the ledger with `ledger.py --scope <scope>`, which pre-marks everything outside the scope as not covered.
  - Step 3: `tools/gate.sh` for `cli`, `resident` and `probes`; the `ui/` checks for `dashboard`; nothing for the others.
  - Step 4's install path only for `docs`. Step 5 only the scope's sections of `references/surfaces.md` (`cli` B and G, `resident` C, F and G, `dashboard` D, `tui` E, `docs` A and H).
  - Step 6 only the probe groups the ledger left open for the scope (`dashboard`: invariants 3, 5, 10 and 11). Step 7 only in a full sweep. Step 8 only for the closed issues that touch the scope.
- `drafts-only`: issues are written to `drafts/` and leak-checked but not posted, and no existing issue is commented on or reopened.

A full sweep is a day's work, not an hour's: several hours of wall time, CPU for the encodes, about a gigabyte of disk for the synthetic library and its evidence, and two and a half times the size of each real film used. Say so before starting if the person may not expect it.

## The run

All paths below are relative to this skill's folder; call the scripts by absolute path. Each prints its usage with `--help`. Called without arguments, `preflight.sh`, `inventory.sh` and `stage_library.sh` start working and `ledger.py` writes the ledger; `instance.sh`, `truth.py`, `issues.py`, `leakcheck.py` and `capture.mjs` print their usage. The workspace is `test_media/_sweep/<date>-<sha>/`, created by `preflight.sh --new`. The scripts find it through `test_media/_sweep/CURRENT` - unless another sweep is running, in which case `preflight.sh` leaves the pointer alone and prints a `SWEEP='<path>'` prefix that goes in front of every script call of yours.

### 1. Orient

Read, in this order: `PRODUCT.md` (who it is for, the two modes, what the dashboard and the terminal are for), the hard invariants in `AGENTS.md`, `docs/encode-decision.md`, `DESIGN.md`, then the README as a stranger would. These are the yardsticks; a finding is a gap between one of them and what the product does.

Then run `scripts/preflight.sh --new`. It reports the build under test, the tools, the room on every disk that matters, local images, the media on hand and every sweep workspace on the machine with its state (in progress, finished, abandoned). Decide from it, and record in the ledger's header:

- **The subject.** In order of fidelity: an image built from HEAD (`docker build --target runtime -t shrinkray:sweep-<sha> .`) - the only subject that tests the Dockerfile, the entrypoint and the pinned ffmpeg and HandBrake; the published release image, when the question is "what do people get today"; or HEAD's source mounted into an older image (`instance.sh up --mount-src`), the fallback when an image cannot be built. `instance.sh` refuses that fallback when the image's installed packages are not the ones HEAD pins and names the differences; `--accept-drift` overrides it and records them. With the fallback, everything the image supplies - binaries, base system, the version string the product reports - is not under test, the report says so, and the verdict is provisional.
- **The media.** Synthetic always (`stage_library.sh`); real media when `test_media/` has some. Without real media the sweep cannot judge grain, real letterboxing, multi-track files or how long a film takes - say so.
- **Whether issues are filed.**

Ask the person before any image build or pull, even with room to spare (ground rules), and where no safe default exists. Everything else you decide, write the decision down and go on. Without agreement to build, the subject is the newest existing image, recorded with how far it is behind HEAD.

### 2. Build the ledger

```
scripts/inventory.sh > <workspace>/inventory.md
scripts/issues.py known
scripts/issues.py regressions --since <date> --tracking <N> [--tracking <N>]...
scripts/ledger.py [--scope <scope>]
```

`--since` is the date of the last finished sweep (preflight lists them), or of the last release when there is none. The tracking issues are the open issues with "tracking" in their title (`gh issue list --search "tracking in:title"`); when this skill was written they were #770 (product readiness) and #624 (dashboard). `ledger.py` writes `ledger.md` with one empty row per inventory line, dashboard state, probe and closed issue; read `references/probes.md` now, because its rows are in the ledger from the start. If a finished earlier sweep exists, read its *not covered* rows first: those are this sweep's priority.

An inventory section that prints nothing, or an `INVENTORY ERROR` line, means the code moved, not that there is nothing to test. Find the new home and add its rows to the ledger by hand; the script's fix is follow-up work for the report (ground rules: a sweep edits no tracked file).

### 3. Baseline

Run `tools/gate.sh` and, in `ui/`, `npm run check && npm run test && npm run build` once. A red gate on HEAD is a finding. A green one proves nothing about the product and is not cited as evidence for any row.

### 4. Stand it up the way the docs say

Follow the README and `docs/docker.md` literally, as someone who has never seen the project: the commands as printed, with only the substitutions the docs name. Every place where that fails, needs knowledge the docs do not give, or behaves differently from what they say is a finding - this is the first thing a stranger meets.

These containers are started by the docs' commands, not by `instance.sh`, so its guards do not cover them. Make exactly these substitutions, and name them in the report as the only ones:

Each install path is its own first install: the `docker run` command uses `install-run` below, the compose file `install-compose`, each with its own library copy, folders, name and port, so the second never starts on the first one's token, config, database or already-encoded library.

- **The library** is a copy in the workspace per path (`cp -a <workspace>/media <workspace>/media-install-run`, and `media-install-compose`), never `test_media` itself and never the staged library: the product encodes in place.
- **The data, output and scratch folders** go under `<workspace>/instances/install-run/` and `<workspace>/instances/install-compose/`, never into the checkout (compose's defaults `./data`, `./output` and `./scratch` are not gitignored).
- **The container name** is `shrinkray-sweep-<workspace>-install-run` instead of the printed one, so it cannot collide with an operator's own container. For compose, run it from a copy of `docker-compose.yml` in `<workspace>/instances/install-compose/` with `-p shrinkray-sweep-<workspace>`, so the operator's own compose project from this checkout is never recreated. In that copy, `build: context:` points at the checkout's absolute path (the copy's own folder has no Dockerfile) and `image:` becomes `shrinkray:sweep-<workspace>`, so the build never retags an image the sweep did not create (the printed `shrinkray:local` may be the operator's). Building is a ground-rule decision: without consent it is a *not covered* row, never a run on whatever `shrinkray:local` happens to exist.
- **The port** is published as `127.0.0.1:<free port>:8420`: the sweep never exposes an instance to the network. That the printed command binds every interface is something to judge, not to copy.

Step 10 removes these by that name and project (`docker rm -f shrinkray-sweep-<workspace>-install-run`, and `docker compose -p shrinkray-sweep-<workspace> down` from `install-compose`), because `instance.sh down --all` only knows its own.

Where a printed step would pull or build an image, or install something on the machine itself (`install.ps1`), the ground rules come first. If the step cannot be run as printed, that install path is a *not covered* row. Running a different command in its place and calling the path tested is exactly the substitution this sweep exists to catch.

Then use the scripts for everything after:

- `scripts/stage_library.sh` builds the library: one small file per verdict the product can reach (it writes the expected verdicts to `media/EXPECTED.md`), awkward names, broken files, a slow-encoding fixture for mid-encode captures and interruption probes, and on request a large hard-linked shelf (`--many`), hostile names (`--hostile-names`) and copies of real films under neutral names (`--real`, into one instance's own library, never the pristine one: every instance copies that again).
- `scripts/instance.sh up <name> --image <image> --media <copy> ...` starts a resident instance; `instance.sh run <name> ... -- <arguments>` runs the one-shot CLI: the image's entrypoint is `shrinkray`, so the arguments follow it directly (`-- plan /media`, not `-- shrinkray plan /media`; `exec` is the one that takes a whole command). Every instance works on its own copy of the staged library (`cp -a <workspace>/media <workspace>/media-<name>`): the staged library is the pristine reference every probe copies, and the resident mode encodes in place, so `instance.sh` refuses it unless `--ro-media`. Each instance keeps its data, scratch and output folders in the workspace and is published on loopback only. `instance.sh` with no arguments prints every subcommand.
- `scripts/instance.sh truth <name> before --media <library>`, before `up`: the first scan starts within a second of the start, so a snapshot taken after `up` is already an "after".

### 5. Walk every surface

`references/surfaces.md` says, per surface, what to exercise, which states have to be produced and what ground truth each claim is compared with. Read it before walking; it is the difference between a tour and a test. Work through the ledger's inventory rows as you go.

- Dashboard: `scripts/capture.mjs` takes every page at three widths and both colour schemes in under a minute, with the API's answers from the same moment and an accessibility scan. Capture each *state* (first start, scanning, planning, encoding, finished, failed, paused, disconnected, large library), then read the screenshots and the text against `api/*.json` and a truth snapshot. The script's own summary only finds what a machine can find.
- Terminal UI: drive `shrinkray setup` in a tmux session named after the instance's container, which is unique per workspace, so a second sweep's session is never the one you type into: `T="$(scripts/instance.sh name <name>)"`, then `tmux new-session -d -s "$T" -x 100 -y 30 env SWEEP="<workspace>" bash "<skill>/scripts/instance.sh" exec <name> --tty -- shrinkray setup`. Given as separate arguments, tmux runs the command without a shell, so a path with spaces stays one argument; quoting it inside a single command string would not survive tmux's shell. Wait until `tmux capture-pane -t "$T" -p` shows text, then `tmux send-keys -t "$T" Tab` (or `Enter`, `C-s`, literal text) and capture again after each key. Save the captures as evidence. Repeat at `-x 80 -y 24`. Kill only that session (`tmux kill-session -t "$T"`).
- Ground truth: `instance.sh truth <name> <label>` snapshots the library and the live database from inside the container; `truth.py diff` between two snapshots says whether every source's bytes still exist, whether the set of files changed and what was left behind.

Independent reviewers help on the read-only surfaces, because your own framing hides what you have stopped seeing. Three lenses worked well: *is every number and word on screen true*, *does every state and width work, including keyboard and screen reader*, and *what would a first-time operator not understand*. Give each subagent the live instance's address and token, the workspace path, the yardstick documents and one lens - never your findings or suspicions - and ask for evidence with every claim. Tell it that it may read and capture but must not start, stop or reconfigure instances, run `preflight.sh --new` or file anything, and that it returns its findings as text (a subagent may not be allowed to write report files; you write the ledger and the report). Then re-verify what it returns yourself (rule 5). Anything that restarts, kills or reconfigures an instance you do yourself, on an instance of its own, so that nobody's observations are disturbed.

### 6. Probe

`references/probes.md` lists the failure-injection probes by hard invariant: interruption at every stage, full disk, read-only media, missing or broken binaries, hostile file names, attempts to loosen a product rule, routes without a token. Each states what to stage and what "right" looks like. The invariants are promises about the worst day; a sweep that only watches the good day has not tested them.

### 7. Real media

Start this early, on an instance of its own: a film takes tens of minutes to plan and encode, and the rest of the walk can go on meanwhile. With a copy of at least one real film in the workspace library (`stage_library.sh --real <file> --dest <workspace>/media-film`, then `instance.sh up film --media <workspace>/media-film`: the film alone, in that instance's own library, so no fixture queues ahead of it and no probe copies it again): plan it, encode it, and compare - the predicted size and finish time with the actual ones, every stream of the source with the output's (audio, subtitles, chapters, attachments), the duration, the crop with the bars a frame grab shows, and the VMAF the search claims with a plain `libvmaf` measurement of one window. Record how long each stage took; an operator with 2 000 films multiplies that number.

### 8. Finish the regression rows

Every closed issue in `regressions/INDEX.md` needs a result: *still fixed* (its reproduction no longer reproduces and each acceptance criterion holds - name the evidence), *REGRESSED*, or *cannot verify* with the reason. The "fix in HEAD" column comes from the closing commit or, for an issue closed by hand, from the merged pull requests that mention it: "NO" means it cannot be verified on this build - say that, do not guess; "probably yes" and "unknown" mean the reproduction decides. Issues closed as "not planned" are decisions: check that the docs reflect the decision.

### 9. Verify, de-duplicate, file

`references/filing.md` has the bar a finding must clear, how to tell a defect from a decision, the issue format this repository requires, and the order: draft everything, leak-check everything, then post. In short: clearly misaligned with a yardstick -> issue; a real product choice -> issue labelled `needs-decision` with the options laid out; taste -> a line in the report, no issue; seen but not verified -> the report's "seen, not verified" list, no issue.

### 10. Report and clean up

Write `<workspace>/report.md` from `references/report-template.md`: verdict first, then the subject, the coverage table (`scripts/ledger.py --count` prints it from the ledger), findings, regressions, what was not covered, what held up. If the harness does not let you write the file, put the report in your reply and leak-check it through standard input (`leakcheck.py --media <repository>/test_media -`). Unless the run is `drafts-only`, post the same text (leak-checked) as a comment on the readiness tracking issue and update that issue's body with the new children. A `drafts-only` run touches no issue at all: the report stays in the workspace.

Then `scripts/instance.sh down --all <workspace name from the ledger>`, remove step 4's install containers by their name and compose project, and tell the person what remains on disk and how large it is - the workspace stays as evidence until they delete it.

## The verdict

- **Ready**: every safety row (invariants 1-5, the install path, the swap and its recovery) was checked by running it and passed; no regression; nothing of blocker class open; the subject was a fresh image and real media was used.
- **Not ready**: anything of blocker class is open or a closed issue regressed. Name the shortest list that blocks.
- **Provisional**: no blocker found, but a safety row is not covered or the subject was not a fresh image. Say exactly what is missing for a real verdict.

The number of issues says nothing by itself: twenty polish issues can leave the product ready and one silent data-loss path cannot.

## What to tell the person at the end

The verdict and its reason in two sentences; what is new since the last sweep (regressions first); how many issues were filed, with the blockers named; what was not covered and why; where the report and the evidence are; what is left on disk. Keep the detail in the report.
