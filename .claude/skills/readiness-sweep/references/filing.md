# From observation to issue

An issue is a claim on the maintainer's time and a permanent public record. A wrong one costs more than a missed one: it gets investigated, argued over, and makes the next sweep's issues less believed. So an observation has to clear a bar before it is filed.

## 1. The bar

An observation becomes a finding when one of these holds:

- **Reproduced twice** from a clean state, with the steps written down as you did them the second time; or
- **Reproduced once and explained**: the cause located in the code at a file and line you have read; or
- **Read, not run** - only when running it is impractical (a race, a platform you do not have). Then the issue says "found by reading the code, not reproduced" in its first paragraph.

Before writing it up, try to make it go away:

- Was it the subject? (An older image under `--mount-src`, a stale fixture, a setting left over from an earlier probe.) Repeat on a fresh instance.
- Was it a timer you did not wait for?
- Is it intended? Search PRODUCT.md, `docs/encode-decision.md`, `docs/decisions/` and the closed issues for the behaviour.
- Is your explanation the only one? Name the cheapest experiment that would show it false, and run it. Write the cause as "Hypothesis:" - a sweep observes behaviour; it rarely proves causes.

Anything that did not clear the bar goes into the report's *seen, not verified* list with what would settle it. It is not filed.

## 2. Defect, decision or taste

- **Defect**: the product contradicts a hard invariant, PRODUCT.md, a document's own statement, or shows the operator something false. File it.
- **Decision**: reasonable people would build it differently and the yardsticks do not say (a default value, what happens first on a fresh install, whether a control belongs on a surface). File it with the label `needs-decision`: the observation, the options, what each costs, your recommendation. It is not a bug and must not read like one.
- **Taste**: you would have done it differently and nothing is wrong for the operator. One line in the report, no issue.

Severity, by what it does to the stranger:

- **blocker** - data at risk, an invariant broken, cannot be installed as documented, or the operator is told something false about their files. Label `blocker`.
- **major** - the operator is misled, stuck or has to read code to proceed.
- **minor** - rough, but nobody is misled.

## 3. De-duplicate

`<workspace>/known-open.tsv` lists every open issue. For each finding, grep it and search closed issues too (`gh issue list --state all --search "<two or three distinctive words>"`).

- **Open and the same defect**: no new issue. Comment only if you add something it lacks (a second reproduction path, a measurement, a narrower cause).
- **Closed, and it reproduces on a build that contains the fix** (`regressions/INDEX.md` says whether it does): a regression. Reopen it with a comment carrying the new evidence, unless the defect is only related - then a new issue that links it.

Every comment is public text like an issue: write it to `drafts/comment-<N>.md`, let it go through §5's checks with the drafts, and post it with `--body-file` (`gh issue comment <N> --body-file ...`, `gh issue reopen <N> --comment "$(cat ...)"` after the check). Evidence pasted inline - diff output, stream lists with track and chapter titles, log lines - is exactly where names and paths hide.
- **Same root cause as another finding of this sweep**: one issue, both symptoms in it. Different causes behind one symptom: separate issues.

## 4. Write it

One file per issue in `<workspace>/drafts/`, named `NN-short-slug.md`, starting with two header lines the posting step reads:

```
title: The Overview shows a finished run as running after a restart
labels: bug,area: dashboard,impact: misleading
```

Then the body, in this order (AGENTS.md, "Write issues someone else can pick up" - `gh issue create` bypasses the repository's forms, so the issue carries them itself). One line per paragraph; no hand-wrapped lines.

- **Why it matters.** What a user of the product loses or is led to believe. One or two sentences, about the operator, not the code.
- **Reproduce.** Numbered steps someone else can follow exactly, from a fresh start, or the code path when found by reading.
- **Expected.** With the yardstick it comes from (which invariant, which PRODUCT.md section, which sentence of which doc).
- **Actual.** What was observed: the text on screen, the log line, the numbers - quoted, with media names replaced.
- **Environment.** Commit, how the product was run (fresh image / release image / source mounted into an older image, and then which image), binary versions, browser and width for the dashboard. Say plainly what kind of evidence this is.
- **Acceptance criteria.** What must be true for this to be closed - checkable by the next sweep, because the next sweep will check exactly these.
- **Hypothesis.** The suspected cause with file and line, labelled as a hypothesis, and what was done to test it.

The title states the defect or the need, not the solution. Labels come from the repository's set (`gh label list --limit 200`; without the limit it shows only 30), separated by commas without a space after them:

- **One type:** `bug` (the product itself), `enhancement`, `docs`, `tooling` (development scripts, CI, workflows), `test`, `spike` or `refactor`.
- **The area, for anything about the product:** `area: dashboard`, `area: setup`, `area: cli`, `area: server` (watcher, job queue, API), `area: swap` (replace, retain, recover), `area: encode` (gates, plan, CRF search, crop), `area: scan`, `area: db` or `area: container`. Two only when the defect really sits in both.
- **One impact, for every `bug`, the worst that applies:** `impact: data` (a library file or stored record is wrong, missing, or rewritten when it should not be), `impact: run-stops` (one problem ends a whole run or command), `impact: misleading` (something false is shown, recorded or reported) or `impact: minor`.
- **Where they apply:** `needs-decision`, `blocker`, `performance`, `security` (hardening only, nothing exploitable - see below).
- **`old-ui`, while that label exists:** a defect of an old-dashboard page that the dashboard replaced ([#624](https://github.com/bennischober/ShrinkRay/issues/624)) gets it as well, because those pages are not fixed on their own; after the switch ([#906](https://github.com/bennischober/ShrinkRay/issues/906)) the old pages are gone and the open `old-ui` issues are checked one by one ([#907](https://github.com/bennischober/ShrinkRay/issues/907)). Leave it off when the cause is the server or the shared layer (`api.ts`, `progress.svelte.ts`, the formatters, the fixtures).

Never include a film title, a file or folder name from the library, a token, a user name, an e-mail address or a local path. Describe media by properties: size, resolution, codec, bit depth, track count, whether it has bars or grain. AGENTS.md's invariant 2 also bars naming certain kinds of third-party products anywhere - read it before describing an operator's setup.

## 5. Check, then post

**Exploitable findings never become a public issue** (AGENTS.md, "Write issues someone else can pick up"; SECURITY.md). Anything an attacker could use - a token that leaks, an authentication or containment bypass, a route that acts without a token, a crafted file that runs code - is drafted as `drafts/SECURITY-<slug>.md` and never goes through step 3. It is reported privately through the repository's security advisories, as SECURITY.md describes. If private reporting is not available, the draft goes to the person who started the sweep, who gets it to the maintainer; the public report and tracking issue say only that a private security report exists, never what it is about.

1. `scripts/leakcheck.py --media <repository>/test_media --secret-file <each instance>/data/token <workspace>/drafts/*.md` (add `--media` for any other folder real films came from) - and read each draft once yourself; the script cannot recognise a name it has never seen.
2. Read all the drafts as one set: merge duplicates, split what mixes two defects, drop what you would not defend to the maintainer.
3. Unless the run is `drafts-only`, post the `comment-*` drafts on their issues, and for every other draft except `SECURITY-*`: `gh issue create --title "<title>" --label "<labels>" --body-file <body without the two header lines>` for each, and write the number into the ledger row and the draft's file name.
4. In this repository `gh issue view <N>` fails without `--json` (a retired Projects field); use `gh issue view <N> --json title,state,body` or `gh api repos/<owner>/<repo>/issues/<N>`.

## 6. Track

Skipped entirely in a `drafts-only` run: no tracking issue is created, edited or commented on.

One open tracking issue holds the sweep's result. Find it (`gh issue list --search "tracking in:title" --state open`); create one only if none exists.

- Add each new issue to its task list, under the group it belongs to.
- Post the report (see `report-template.md`) as a comment on it, leak-checked like any draft.
- Decisions the maintainer has to make are listed together at the top - they block more than bugs do, because nobody may implement around them.
