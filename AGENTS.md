# AGENTS.md — how to work in this repository

For AI coding agents (OpenCode, Codex, Claude Code, ...) and the people who review their work. **Part I** is how to work: the judgment expected of you, and how a change gets from an issue to `main`; it is general and another project can take it over as it stands. **Part II** is this project: what it is, its hard invariants, its conventions, its commands, where to read more, and its traps. Detail lives in the documents this file points to; "Where to read more" says which one wins when two disagree.

# Part I: How to work

## 1. Understand before you act

- **Read the whole issue**: the body, every comment, and the linked issues and PRs. Comments often carry the maintainer's decision that changed the original ask.
- **Read the code you will change and its surroundings**: the area map (see "Where to read more") and the project docs that apply. Learn how things are done here — conventions, error handling, test style — and follow them even where you would prefer something else. A convention you believe is defective is raised (see "Report honestly"), not changed on the side.
- **Read a library's code, not only its docs**, where you rely on its behaviour. APIs change between versions; how something is called you check in the installed version.
- **Restate the problem.** When you claim the issue, comment with the problem in your own words and the approach you intend. If you cannot restate it, you do not understand it yet.
- **Ask or decide.** Ask — comment, add the `needs-decision` label, move on to other work — when the answer changes product behaviour, touches user data or anything destructive or irreversible, or when two reasonable readings of the issue lead to different designs. An issue labelled `needs-decision` is not implemented until the maintainer has decided it. Implementation details you decide yourself with a sensible default, and say in the PR what you chose and why.
- **Check the code before trusting a doc, this one included.** Some product rules describe the target, and the code may not be there yet. A document that contradicts the code is a finding of its own.

## 2. Find the root cause, not the symptom

- **Reproduce a bug before fixing it**, as a failing test wherever possible. Run it and watch it fail for the reason the issue describes; the PR says that you did.
- **Ask why it happened**, not only where. A change that makes the error go away without explaining it is a guess.
- **Look for the same flaw elsewhere** — search for the pattern. Fix the siblings the issue covers; open an issue for each one it does not.
- **Never make a failure disappear.** No broad `except`, no new `# type: ignore`, `noqa`, `skip`/`xfail`, lowered coverage threshold or loosened assertion unless the PR justifies that specific line. Never change a test to agree with broken behaviour.

## 3. Keep scope disciplined

Do what the issue asks, completely, and nothing more. Problems you notice along the way become new issues, not part of this diff. Do not refactor, rename or delete code outside the task. A small, focused PR is easy to review, easy to revert and easy to trust.

- **Uncommitted changes belong to whoever made them.** Check `git status` before `git add -A` or `git stash`; stage only your own files, and do not edit a file you have not read.

## 4. Write code for the next person

- **Every element earns its place.** A function, parameter, config option, comment or abstraction exists because correctness, readability, testability, security or operations require it. Only what is needed, never less than required: no speculative feature, unused abstraction or "just in case" parameter — and no missing error handling, validation or edge case the problem actually has. "Proper" means nothing missing and nothing superfluous; it does not mean fewest lines, and it does not mean maximal.
- **One coherent responsibility** per module, class and function, as Part II (Layout) assigns them; direct control flow; neither monoliths nor a confetti of tiny functions. Logic goes where its job is, not where it is convenient to reach.
- **Names state intent; comments explain why** — a constraint, a trade-off, an incident — never what the next line does.
- **Prefer the boring, proven solution.** The standard library before a dependency; a new dependency needs a stated reason in the PR. When two approaches are both valid, choose the one that better meets these rules, not the shorter one.
- **Public interfaces are hard to misuse.** A CLI flag, config key or API field is a promise to users; changing one is a compatibility decision, not a cleanup.

## 5. "Done" means done

Nothing is done until all of this holds:

- **The checks pass**: every command Part II (Commands) requires for the change — the full check, plus any extra check Part II asks for when certain files or behaviour change; what could not run is said in the PR.
- **A test fails without the change** and passes with it.
- **The edge cases are thought through.** Part II (Edge cases) names the ones this project always considers, as far as they apply, and the change brings its own.
- **Docs and changelog** that describe the behaviour are updated in the same PR.
- **Compatibility is handled**: a schema change is a migration, an old config either loads or fails loudly, and a changed interface is updated everywhere it is mirrored.

## 6. Review your own diff

Before opening the PR, read `git diff origin/main...HEAD` top to bottom as if a stranger wrote it. Ask what it could break, what happens if it is interrupted halfway, and what you assumed without checking. Then it goes to the independent review the workflow runs — your own read is necessary, not sufficient.

## 7. Report honestly

- **"Verified" means you ran it and saw the result.** Otherwise write "believed, not verified" and say why. Name what you could not do (no GPU, no network, no real data, a platform you do not have).
- **Lay out trade-offs** instead of silently picking one.
- **Disagree openly.** If a better solution conflicts with the issue as written, neither ignore it nor silently override the issue: state the option, why it is better, and ask. This is for meaningful trade-offs, not style.
- **Own mistakes.** If you got something wrong, say so plainly in the PR or issue and fix it.
- **When you stop**, state what is done, what is verified, and what remains.

## 8. Write issues someone else can pick up

`gh issue create` bypasses the forms in `.github/ISSUE_TEMPLATE/`, so every issue you open carries them itself: a title that states the defect or need (not the solution); why it matters to a user; exact reproduction steps or the code path; expected versus actual behaviour; the environment where it matters; acceptance criteria that define "fixed"; and your hypothesis about the cause, labelled as a hypothesis. Anything exploitable goes through `SECURITY.md`, never a public issue.

## From issue to `main`

**No work without an issue.** Every change to the repo — code, tests, docs, this file, a typo — goes through an issue, a branch and a pull request. If the user asks for a change directly ("please change X"), that is the order to start this procedure, not permission to shorten it: first create an issue (the title names the need, not the solution; why; "Done when"; label), then work it. Only reading, researching, answering questions and local experiments that are not committed need no issue.

**The workflow `issue` is the process.** `.claude/workflows/issue.js` takes one issue the user names and brings it towards `main`: a worktree and a branch of its own, failing test, code and docs, the checks, the independent review, the pull request, and the merge — or the hand-over where a person merges. The workflow's mechanics — the steps, labels, review rounds, what counts as passed, who merges and the cleanup — are defined there, in its settings and prompts; this file does not repeat the steps, while Part II holds the project-specific policy the workflow reads (Hard invariants, Commands, Edge cases, Merging and human review). Whoever works an issue by hand reads the steps there and follows them.

**The workflow `make-decision` is the process for decisions.** `.claude/workflows/make-decision.js` takes one open `needs-decision` issue and gives the maintainer the evidence to choose from: it frames the question and options, measures what the repository can measure, researches what is researchable, debates the judgement from independent perspectives, and posts one evidence-backed decision brief on the issue — leaving `needs-decision` in place, changing no tracked files and merging nothing. Start it on a `needs-decision` issue before the decision is asked of the maintainer; its phases, brief requirements and limits are defined there, not repeated here.

- **Workflows live in `.claude/workflows/`.** Each `*.js` file defines one repeatable process; the directory can hold more than one (the issue process is `issue.js`, the decision process is `make-decision.js`). A process that belongs in a workflow is not repeated as prose here.
- **Start a workflow by path** (`scriptPath` `.claude/workflows/issue.js` with `args` `{issue: 12}` for an issue, `.claude/workflows/make-decision.js` with the same args for a decision), in a session started in the main checkout after `git pull --ff-only`. Started by name, a session can use an older copy of the script after the file changed; re-read it or start by path.
- **An agent works only on issues its user names.** It never picks issues itself and never makes a release or a tag unless the user asks for exactly that.
- **Several issues are several runs, one per issue.** Issues that do not build on each other may run at the same time. Each issue-workflow run has its own worktree, branch and notes, and none changes the main checkout; an issue that builds on another (its section "Depends on" says which) starts only after that one is merged, since its run branches from the current `main` — where a person merges, after the person has merged it. A decision-workflow run has no branch, and a worktree only as a temporary scratch copy for a measurement: it changes no tracked files, merges nothing, and on its issue only posts one comment and adds a missing `needs-decision` label.
- **Hand off explicitly.** If you stop mid-way, keep the assignment and comment what is done and what is left, so the next agent resumes instead of restarting. Unassign the issue only when abandoning the work entirely.
- **Without the review the workflow asks for, no merge.** Whoever cannot run that review as the workflow does it (by independent subagents) does not merge and does not ask for a merge: they stop at the pull request and tell the user that the review is missing. Where the workflow asks for no review, there is nothing missing.
- **Changes to these rules** — this file, the workflows — go through the process as it is on `main`, not as they would make it.
- **There is no `CLAUDE.md`, on purpose.** Claude Code reads this file by itself only while there is none. Whoever adds one puts `@AGENTS.md` into it.

# Part II: This project

## What ShrinkRay is

ShrinkRay is given to the community. Strangers install it on their own servers, point it at video libraries they cannot re-acquire, and leave it running unattended. A defect here can destroy someone else's data, and nobody is watching when it happens. So the standard is not "it works on my machine" but "a stranger can trust it with their library" — and the person who trusts your change will never meet you. Work so that you would be proud to have your name on it in a year.

A Python CLI and resident server that answer two questions per file: *is this file bigger than its quality requires?* and *does its frame carry black bars its content does not need?* It catalogs a collection into sqlite, predicts savings (`plan`), re-encodes at measured quality (`encode`, a VMAF-driven CRF search) and swaps the verified result into the source's path. The Python code orchestrates; the heavy work is done by `ffprobe`, `ffmpeg` and `HandBrakeCLI`. The CLI is six commands — `encode`, `plan`, `serve`, `setup` (the terminal UI that configures and controls, #244/#252), `retained`, `doctor` — and no other command is added without a product decision. The target deployment is a container on a server (an Unraid Community App), pointed at a media folder, with a watchdog and a LAN dashboard.

## Hard invariants

This is the only non-negotiable list. Breaking one is a defect even when every test passes. A request that conflicts with one is a signal to stop and ask, not to implement. PRODUCT.md and `docs/encode-decision.md` hold the detail.

1. **Never delete a source file.** A verified output takes the source's path; the original is renamed aside as `<name>.shrinkray-original` (`replace.py`) and kept until the operator removes it; `shrinkray retained` lists and recovers. No code path deletes a source.
2. **Bytes, never identity.** ShrinkRay changes a file's bytes; its path, its name and the set of files stay as they are. The collection is assumed already organized and free of duplicates: naming, moving, organizing, matching, deduplicating, acquiring, playing or serving media are out of scope, and so is any feature whose usefulness depends on what a file is called or which file it is. Never name, vendor or couple to an acquisition, naming or media-server product in code, comments or commit messages — PRODUCT.md's "Ecosystem position" section is the single prose exception (#166).
3. **Secure by construction.** Every untrusted input reaching a file, a subprocess or a socket is validated at the boundary: argument lists, never shell strings; paths contained to an allowlist after `realpath`. A destructive action — on any file, the database or the data folder — is opt-in, explicit and recoverable. "Only on my LAN" is not a security boundary — the target is a NAS every device on the network can reach. A non-loopback bind without a token is a startup failure.
4. **Correct under interruption.** Every write is atomic or resumable; a crash leaves a recoverable state, never a missing or half-written file. A zero exit code is not success — verify the artifact.
5. **Honest about failure.** No silent fallback, no swallowed exception. A decision that cannot be measured is reported as unmeasured and the file is left alone. An error the user cannot see is a bug.
6. **One encode mode.** A VMAF-driven CRF search against a required VMAF (96 by default), then one full encode, to AV1 on the CPU, from 8- or 10-bit SDR sources (an HDR transfer characteristic is skipped as `hdr not supported` — the maintainer's #340 decision; support returns with libvmaf's HDR models, #518/#519). No fixed-preset or otherwise unmeasured path, no other output codec, no hardware encoder. Only the video stream is re-encoded; audio and subtitles are copied.
7. **Codec age is the only codec gate, the 1080p class the only resolution floor.** The source-codec whitelist (`SOURCE_CODECS`: h264, hevc, vp9) may be extended by config, never shrunk; MPEG-2, VC-1 and older are outside it, and so is AV1 (issue #650, the maintainer's decision 2026-11-14: AV1 is the output format and never a source — ShrinkRay never re-encodes its own output, and the config's `candidate_codecs` rejects `av1` at load). A source below the 1080p class (neither width 1920 nor height 1080 reached) is never re-encoded; the floor may be raised, never lowered. The remaining gates (duration, size floor) are listed in `docs/encode-decision.md`. Codec is never a reason to encode.
8. **Size is the only permission.** The CRF search always runs on an eligible file and may end in "do not encode"; a re-encode happens only when the file gets smaller. Bars are removed on every re-encode — never a flag to keep them, never a reason to skip or to encode, never a crop-only path; with a changing aspect ratio, only the bars every sustained segment agrees on are cropped.
9. **Two modes, one engine.** The one-shot CLI (a file, folder or glob) never requires the resident process or the database. The CLI reaches the resident process only through state they share in the data folder, never through a network route. The resident watcher scans every new or changed file and re-decides it from the fresh scan.
10. **The dashboard reports; it does not control.** No route or button that starts, cancels or reconfigures work without a product decision. The control surface is the terminal (`shrinkray setup`): it edits settings and never loosens a product rule.
11. **No secrets, no personal data** in a tracked file, a log, a test or a commit message. Local keys and tool config live under the gitignored `.opencode/`.
12. **No unsupported claim in a doc.** Every number, "supported" or code reference is checked against the code or the measurement it describes.

## Conventions

### Layout

One coherent responsibility per module (Part I, 4). The import stack is `__main__ > (server | tui) > service > engine > tools > db > config > logger` — the two front ends are siblings that never import each other — and an upward import is a red gate. No new `helpers`/`utils`/`common` module — a function lives with its concern or its only caller. One implementation per external fact: one `tools/` module owns each binary's invocation and parsing, `engine/encoders.py` alone picks the encoder, `engine/crop.py` alone detects bars. Root `tools/` is deliberately not a package (no `__init__.py`); tests import its modules after a `sys.path.insert` (only `tests/test_container.py` marks those imports `# noqa: E402`).

The per-module guides and product documents are mapped under "Where to read more" below.

### Commands

Run in the top folder of a checkout (the main checkout, a worktree or a reviewer's copy). Python per `.python-version`; `uv` is the package manager. A fresh checkout or worktree needs its dependencies:

- **Set up a fresh checkout or worktree:** `uv sync --dev --locked`.
- **Whose code is tested:** `uv run python -c "import shrinkray; print(shrinkray.__file__)"` prints a path in this checkout.
- **Check: everything that must be green:** `tools/gate.sh`.
- **If `ui/` changed, also:** `npm ci && npm run check && npm run test && npm run build` in `ui/`.
- **If dependencies changed:** re-lock with `uv lock` when `pyproject.toml` changed (CI rejects a stale `uv.lock`), and run `uv audit --locked`.
- **If the scan, probe, encode, watch or replace path changed:** `SHRINKRAY_SMOKE=1 uv run pytest tests/test_smoke.py --no-cov` (needs ffmpeg with libvmaf and HandBrakeCLI; a single file never reaches the coverage floor) — or say in the PR that you could not run it and why.

A reviewer's copy is a fresh checkout too: clone it outside the repo or add a detached worktree, run `uv sync --dev --locked` there, verify the import line names the copy, run what the review needs (the one reviewer that owes the full check runs `tools/gate.sh`), and remove the copy afterwards. If the setup fails, report the blocker; do not run checks against another checkout's code.

### Trying a change

How a change to the dashboard, the terminal UI or the resident process is tried in the running app. No container image is built and no real media is encoded.

- **Dashboard:** in `ui/`, `npm ci`, then `npm run dev` (add `-- --port <free port>`) and open the URL it prints with `?fixture=<name>` (`ui/AGENTS.md`, "Fixtures and the browser check").
- **Resident process:** `uv run shrinkray serve --db <new folder>/metadata.db --root <folder> --port <free port>` on synthetic files only (`tools/generate-test-media.sh`; needs ffmpeg).
- **Terminal UI:** `uv run shrinkray setup --db <new folder>/metadata.db --config <new folder>/config.json`. It exits without a terminal: give it one with tmux (`tmux new-session -d -s <unique name> -x 120 -y 40 -c "$PWD" '<command>'`, then `tmux send-keys` and `tmux capture-pane -p` with `-t <name>`, and `tmux kill-session -t <name>` when done).

### Edge cases

Every change is thought through against these, as far as they apply to it:

- an empty folder or no eligible file;
- unicode, spaces and very long paths;
- Windows and POSIX paths;
- a crash or kill mid-write (what is left on disk?);
- a full disk;
- a missing or too-old binary;
- a multi-hour or multi-gigabyte file;
- two encoders, or the watcher and a manual encode, at once;
- 10-bit sources (HDR sources are skipped, #518);
- a file that changes while it is read.

### Code and conventions

- **uv** is the package manager: `uv add` / `uv remove`, never pip, never a hand-edited `uv.lock`, no `requirements.txt`. Python per `.python-version`; the minimum supported version is in `pyproject.toml`. Code in `src/shrinkray/`, entry point `shrinkray` or `python -m shrinkray`. `pyproject.toml` also carries a supply-chain cooldown — `[tool.uv] exclude-newer = "7 days"` (certifi exempt) plus `[tool.uv.audit] malware-check = true`.
- **`scripts/` sits outside the package and the import stack**: PEP 723 inline metadata, `sys.path.insert(0, <repo>/src)`, run as `uv run scripts/<name>.py`. `ab-av1` is a development tool only — nothing under `src/` invokes it; only `scripts/vmaf_parity.py` and `tests/test_vmaf_parity.py` invoke it.
- **The gate is one script**, `tools/gate.sh`, run by CI, the release job (with `--no-cov`) and the dev image; CI adds only `uv audit --locked` and the `ui/` job around it. It runs mypy for both `linux` and `win32`, because a bare `mypy` checks only the host's view and cannot see a Windows-only API breaking a NAS user, or a POSIX-only import breaking a Windows contributor. The mypy step is a segfault-retry ladder (#407): the script captures mypy's `rc` before branching, treats only exit 139 as environmental, and retries under stable interpreters with `--isolated` and `UV_PYTHON_DOWNLOADS=never` so the shared `.venv` is never re-pointed (pinned by `tests/test_gate.py`). `lint-imports` enforces the layering of `docs/decisions/0001-module-layout.md`. If you cannot make the gate pass, do not push around it; report the blocker.
- **Formatting is ruff's job**: `uv run ruff format` on touched files. **Types**: every module under `src/` is fully annotated under mypy's strict flags; new public functions get full hints and a Google-style docstring.
- **Tests** are plain `unittest` classes in a flat `tests/` (one module per concern; `tests/fixtures/` is the only subfolder), run by pytest. They need no ffmpeg, HandBrake or network — mock the subprocess seam. Filesystem tests use real `tempfile` directories, never fictional paths (`D:/Movies` is absolute on Windows, relative on Linux). They never write into the working tree and never depend on the wall clock or timing luck.
- **Real media** goes in `test_media/`, which is ignored and never committed (no `git add -f`, no removing the rule, no test reading it without a skip guard, no filename from it in code or docs). It is for manual end-to-end runs — `plan`, `encode`, `shrinkray retained` — the only way to catch what only real content shows: grain, letterboxing, HDR, an aspect-ratio change.
- **Commits** follow Conventional Commits (`feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `chore`, `ci`, `build`, `style`) with a scope where it helps; the body explains why.
- **Markdown prose is one line per paragraph or list item** in issues, PRs and `CHANGELOG.md` — no hand-wrapped 80-column breaks.
- **Every PR that changes code or docs adds a `CHANGELOG.md` bullet** under `## [Unreleased]` (`Added` / `Changed` / `Fixed` / `Removed`, or `Docs` for a change to nothing an installed ShrinkRay does: docs, CI, development scripts), phrased as the user-visible change, ending in a linked reference: `- **Short statement** ([#N](https://github.com/bennischober/ShrinkRay/issues/N), [#M](https://github.com/bennischober/ShrinkRay/pull/M)): ...` — the issue it closes, plus the PR that carried it (each is omitted when it does not exist). Plain `#N` autolinks in issues, PRs, comments and release bodies, but never in a repository file, so the file's own rendering shows dead text — references are always markdown links; the changelog's older bullets keep their plain-text form, and the links carry verbatim into the GitHub release notes. It becomes the release note, and its section sets the next release's class (`docs/releasing.md`): an `Added`/`Changed`/`Removed` bullet makes it a minor, so a fix that adds or changes a CLI flag, config key, API field or route, metric, default or migration goes under `Changed`, never `Fixed`. A purely internal change gets one only if a release reader would care. **New bullets go at the BOTTOM of their section**, directly above the next section header — two PRs then append to different ends of the file and merge cleanly instead of colliding on the top line (the convention that ended the per-merge CHANGELOG conflicts).
- **`metadata.db` is user data.** Schema changes go through a migration in `db.py` (bump `SCHEMA_VERSION`; the v3 migration is the pattern). Never commit a `.db` file.
- **External binaries**: argument lists, a `timeout`, the expected artifact verified after a zero exit, and graceful degradation when the binary is missing (`find_handbrake()`). `tools/` is that boundary by contract but not yet by fact: short ffprobe reads in `engine/crop.py`, `engine/samples.py` and `engine/pipeline.py`, the unwatched encode when the stall watchdog is off (#62), and the dashboard's folder opener in `server/app.py` still call `subprocess` directly. A new read belongs in the matching `tools/` module, not in another copy.
- **Background work** you start (an encode, a watch loop) never blocks the session and comes with a note on how to stop it.

### Frozen work

The dashboard is being replaced ([#624](https://github.com/bennischober/ShrinkRay/issues/624)); `docs/dashboard-redesign/README.md` specifies the new one. Until the switch the pages of the old one are frozen:

- **An issue labelled `old-ui` is not worked on by itself.** The new pages solve it: its acceptance criteria are their checklist, and it is closed after the switch, checked one by one. The issue workflow stops on such an issue before it claims it.
- **The old pages change only** for an issue in the v0.9.0 milestone, or where they could mislead an operator into losing files. The maintainer decides the second case by removing the label; an agent never removes it.
- **Not frozen:** the shared layer (`ui/src/lib/api.ts`, `ui/src/lib/progress.svelte.ts`, the formatters, the fixtures) and the server.

### Merging and human review

Some changes always wait for a maintainer, whoever wrote them. The issue workflow enforces this gate fail-closed by reading this section; `CONTRIBUTING.md` states the same human-facing rules and must stay in step.

- **The triggers:** anything that changes the behaviour of the replace, retain or rename path; the encode decision (eligibility gates, CRF search, VMAF target, encoder choice, crop); server authentication, path containment or routes; a database migration; a new dependency; CI, `tools/gate.sh`, the release workflow, `AGENTS.md`, `CONTRIBUTING.md`, the pull request template or `.claude/workflows/`; any PR into a `release/X.Y` branch; or the first `Added`/`Changed`/`Removed` bullet since the last release while `## [Unreleased]` holds a `Fixed` bullet or a patch milestone is open (so the maintainer can tag the patch first, see `docs/releasing.md`). When unsure whether one applies, it applies.
- **The label:** such a PR carries `needs-human-review`. A maintainer adds it if an agent cannot, and a human merges it.
- **The brief:** the PR body opens with the template's `For the human reviewer` blockquote: what the change does (one sentence, artifact not effect), why a human is needed (the trigger area, or "n/a" when no label is needed), what to check first (the finding or dispute that outranks everything else, or "none"), one minutes-level spot-check with its expected outcome (a command, a CI run link, a declared reading task — or the honest declaration that no minutes-level check exists for this class), and what was not verified. Every claim is backed by a pointer (a command, a link, a finding number, a file+function) or belongs under Not verified; never unsupported prose. Re-verify the brief against the final diff as the last act before applying the label — re-run the declared spot-check and re-check a "none" declaration against the final diff — so the label means "brief verified against this diff"; an edit after the review gets a one-line PR comment saying so.
- **A human merge that lands with `review-open` on does not revert the merge:** the merge stands, a fresh independent review round runs against `main`, and its findings become follow-up fixes (#412). This is a human exception outside the single-issue workflow; a workflow run that meets it reports the owed review instead of continuing or hiding it.

## Where to read more

| Question | Read |
|---|---|
| Layers, root modules, package conventions | `src/shrinkray/AGENTS.md` |
| CRF search, plan gates, encode, bars, watchdog, lock, run identity, pause, progress | `src/shrinkray/engine/AGENTS.md` |
| Routes, token auth, path containment, jobs, SSE | `src/shrinkray/server/AGENTS.md` |
| The subprocess boundary, one module per binary | `src/shrinkray/tools/AGENTS.md` |
| The test suite, fixtures, patch seams | `tests/AGENTS.md` |
| The ignored real-media folder and its synthetic-fixture script | `test_media/README.md` |
| The Svelte dashboard and its toolchain | `ui/AGENTS.md` |
| The look of the current dashboard | `DESIGN.md` |
| The new dashboard that replaces it: pages, wording, colours, the source of every value | `docs/dashboard-redesign/README.md` |
| Product direction, modes, deployment target | `PRODUCT.md` |
| Every gate of the encode decision | `docs/encode-decision.md` |
| The plan cache | `docs/plan-reuse.md` |
| Measuring VMAF parity with ab-av1 by hand, on real content | `docs/vmaf-parity.md` |
| Crop measurements (its #131 two-measurement decision is superseded by #181's single timeline detector) | `docs/black-bar-spike.md` |
| The container deployment | `docs/docker.md` |
| The terminal control surface (`shrinkray setup`) | `docs/tui.md` |
| Versions, cutting a release, maintenance branches | `docs/releasing.md` |

Root `tools/` has no `AGENTS.md` of its own; its scripts are documented across the docs in the table above and `tests/AGENTS.md`.

**Precedence when documents disagree:** `docs/encode-decision.md` ("where the code disagrees with this document, the code is the defect") > this file > `docs/decisions/0001-module-layout.md` > PRODUCT.md. A disagreement you find is itself an issue to open; `docs/decisions/0001-module-layout.md` is partly stale — `src/shrinkray/AGENTS.md` carries the current module map.

## Traps

Traps that are not obvious from the code:

- **Moving `validate_path` silently disables CodeQL's path sanitiser**: `.github/codeql/custom/ValidatePathSanitizer.qll` recognises it only in `src/shrinkray/server/app.py`.
- **The dashboard's API contract is duplicated by hand**: a FastAPI field not added to `ui/src/lib/api.ts` is invisible to the dashboard. `ui/dist` is build output — never edit it.
- **The container needs `/media` writable**, because the resident mode encodes in place; a read-only mount needs `$SHRINKRAY_WATCH_OUTPUT` on a writable volume. `.devcontainer/` ships an ffmpeg without libvmaf: lint and test there, not the smoke tests.
- **`.tmp/` is ignored** for workflow notes inside a worktree (PR body and comment drafts); it goes away with the worktree. Never commit it.
