# ui/ — ShrinkRay Console (Svelte 5 + Vite)

> **This file describes the current dashboard, which is being replaced** ([#624](https://github.com/bennischober/ShrinkRay/issues/624)). The new one is specified in `docs/dashboard-redesign/README.md`; build new pages from that, not from `DESIGN.md`. The current pages are frozen: an issue labelled `old-ui` is not worked on by itself. The shared layer (`api.ts`, `progress.svelte.ts`, the formatters, the fixtures) is not frozen. The rule and its exceptions: root `AGENTS.md`, "Frozen work".

A second toolchain and design system beside the Python core, so it earns its own file. Repo-wide rules (gate,
commit, how to work) live in the root `AGENTS.md`, and the issue-to-`main` process is
`.claude/workflows/issue.js` (root `AGENTS.md` Part I points there); the design record of the current dashboard is the ROOT
`DESIGN.md` (there is no `ui/DESIGN.md`).

## OVERVIEW
A read-only status window over the resident app: one `/api/snapshot` poll carries
status + jobs + open failures + library, `/api/events` streams progress, `/api/movie` fetches one
title's full history, and `/api/jobs/{id}` the per-file results the snapshot leaves out of
an older run. It starts nothing — configuration and control live in the terminal
(`shrinkray setup`, issue #244), so a settings form or a pause button here is a
product-rule violation. `npm run build` writes `ui/dist`, served by
`src/shrinkray/server/app.py` (`_ui_dist()`; `/` no-cache, `/assets/*` immutable).

## STRUCTURE
```
ui/
├── src/next/                   # the new dashboard at #/next (#901), see NOTES; src/main.ts
│                               # loads it or src/dashboard.ts by the address
├── src/App.svelte              # shell: rail + phone tab bar, hash routing, poll loop, all shared state
├── src/lib/api.ts              # the ONLY network client + hand-mirrored API types
├── src/lib/format.ts           # the shared formatter layer (issue #627; #655 lists the rest)
├── src/lib/components/          # the shared vocabulary: PageHeader, StatusBadge,
│                               # FileName, Time, ProgressBar, EmptyState, Panel,
│                               # WorkProgress (the one running-work surface), QueueOutlook
├── src/lib/progress.svelte.ts  # the ONLY EventSource (rune store, flow not state)
├── src/lib/pages/              # Overview, Library, Jobs, Retained, Config, TitlePage
│                               # + HintButton/HintMark (the shared hint glyphs)
├── src/tokens.css              # tokens + self-hosted Plex @font-face, both themes
├── src/fonts/  public/         # woff2 faces, favicon.svg, icons.svg
└── e2e/                        # Playwright specs, warmup.ts globalSetup, probe.mjs, known-failures.json
```

## WHERE TO LOOK
| Task | Location | Notes |
|------|----------|-------|
| Add/change a server call | `src/lib/api.ts` | `api`; mirror the FastAPI field |
| New page or route | `src/App.svelte` | `PAGES`, rail nav, shortcut map |
| Shared state, poll cadence | `src/App.svelte` | 1 s busy / 3 s idle / 10 s hidden |
| Live progress | `src/lib/progress.svelte.ts` | `hello` seeds and rebuilds, `data` merges into the per-file model |
| Running-work rendering | `src/lib/components/WorkProgress.svelte` | the ONE summary/stepper/probe table every page renders |
| Token prompt and 401 | `src/lib/api.ts` | `TOKEN_KEY`, `isAuthFailure` |
| Colors, type, spacing | `src/tokens.css` | `:root[data-theme='dark'\|'light']` |

## CONVENTIONS
- **Svelte 5 runes only**: `$state`, `$derived`, `$props`, `$effect`. No stores, no
  SvelteKit, no router package — pages are a hash (`#/library`, `#/title/<path>`, `#/jobs/<id>`) — the title page's path IS its URL (issue #635).
- **Pages are dumb**: `src/lib/pages/*.svelte` take props and call `on*` handlers up to
  `App.svelte`, which owns all shared state. Pages never import another page; the
  shared vocabulary lives in `src/lib/components/` (issue #627).
- **One formatter, one voice**: a displayed number, state word, kind and reason comes
  from `src/lib/format.ts` and the DESIGN.md Glossary (#655 tracks the sites still to move); a page never formats a value it
  shows with a hand-rolled `toFixed`/`toLocale*`/`1024 **`. Values that feed geometry
  rather than text — SVG coordinates, bar widths, axis positions — stay numbers.
- **Fixtures and the browser check**: `ui/fixtures/*.json` are invented scenarios
  (`empty`, `starting` (the boot window, `status.starting`), `nasty-names`, `failures`, `overlap-probe`, `unreachable` (target-unreachable skips, issue #820); `busy`, `busy-history`,
  `busy-cached` and `huge` come from `fixtures/generated.ts`; `busy-changing` is
  the #661 discrimination scenario: the generated `busy` workload with a library
  payload that moves on every poll, done in `fixtureMock.ts`) served by
  `fixtureMock.ts`, a `serve`-only Vite plugin, so a page renders with no resident
  app: run `npm run dev`, then open
  `http://localhost:5173/?fixture=<name>` — the query belongs on the BROWSER URL, not
  on the npm command. `offline` and `locked` are status scenarios: the mock answers
  503 / 401 on every route and the shell renders its loading state / token prompt
  against them. The mock validates the name against `FIXTURES` in `src/lib/fixtures.ts`
  before it touches the filesystem, so an unknown or traversing name is a 400, never
  a file read. A fixture shows only what the server can send (issue #767):
  `fixtures/server-shape.json` lists the server's fields, `tests/test_ui_fixtures.py`
  compares it with the real routes and job executors, and
  `src/lib/fixtures.test.ts` compares every scenario, as the mock serves it, with
  the same file. After a schema change the first test is red until the shape file
  follows, the second until the fixtures do. Every CRF search a fixture shows is one
  of `fixtures/crf-searches.json`, which the same Python test replays through the
  server's `bisect_crf`. A category is the first folder below one of the
  scenario's `status.roots`, and a name is the file's stem, or the parent
  folder's name where the file name contains `title` or `_t0`, as `engine/scan.py`
  makes them. Times are written in the server's
  format relative to `FIXTURE_NOW` (`fixtures/generated.ts`); the mock moves them
  to the page's clock on each page load. `/api/movie` is built from the library
  row and the fixture's `plans`, `/api/config` from the shape file's defaults and
  the fixture's `config`. `npm run test:e2e` (Playwright, `e2e/`) renders every page at 320,
  390, 1024 and 1440 px in dark and light and fails on a page that scrolls sideways,
  an element outside the viewport, two text boxes drawn over each other, a console
  error, or a serious axe violation. axe sees the shell and the first rows of a
  repeated list — the busy fixture mounts every page, and a scan of all of it does
  not return. `e2e/known-failures.json` lists the cases that fail today, each with
  the failure it allowlists (`expected`) and its reproduction command (`repro`); it
  fails when a listed case starts passing, so it can only shrink (it is currently
  empty `{}`), and `e2e/warmup.ts` (`globalSetup`) pre-compiles every route once with
  the `busy` fixture before the measured run (#628). Adding a scenario
  is adding its JSON plus its name in `FIXTURES` (`src/lib/fixtures.ts`) — a scale
  scenario in `fixtures/generated.ts`, a status scenario in `fixtureMock.ts`'s
  `STATUS_SCENARIOS`. The `overlap-probe` fixture is the synthetic overlap proof
  (issue #628, review round 5 B3): the dev mock draws a clearly-labeled two-box
  overlay over a Jobs row for that fixture name only, and
  `npm run test:e2e:overlap-probe` runs the e2e test that expects the overlap
  check to report it — the real Jobs overlap is not reproducible (#632 fixed its
  cause), so the check's sensitivity is proven on a deliberately defective page
  instead.
- **One network boundary**: every `fetch` lives in `api.ts`; `progress.svelte.ts` owns the
  only `EventSource` (token as `?token=` — it cannot set a header).
- **Flow is not state**: SSE carries progress only; the snapshot poll is the state channel.
  Progress is never persisted and never polled. The one progress model
  (`progress.svelte.ts`) accumulates events per running FILE — stage, stepper
  position, probe trail, chosen CRF, encode percent/fps and the one ETA — and
  every page renders it through `components/WorkProgress.svelte` (Overview's Now
  card, Jobs' running entry, Library's status cell, the title page). The canonical
  summary line is identical everywhere; `hello` rebuilds the model, including the
  probes measured so far.
- **Styling**: consume `var(--token)` from `tokens.css`, scoped `<style>` per component.
  The theme is `document.documentElement.dataset.theme` (`App.svelte`); tokens select on
  `:root[data-theme='dark'|'light']`. Faces are self-hosted in `src/fonts` — no CDN.
  Form controls take their boundary from `--control-border` (SC 1.4.11, issue #636);
  panel/card seams stay `--seam`.
- **Persistence split**: `localStorage` holds only `shrinkray.token` and `ms.theme`;
  `sessionStorage` holds `ms.jobsKind`, `ms.jobsState` (the title page keeps no session state — the path rides the URL, issue #635). The old `ms.paths`/`ms.out`/`ms.vmaf`/`ms.workers` drafts were removed with #331 — scan paths come from the latest scan job's payload and the VMAF target from `/api/config` (`App.svelte`).
  The library's filter, search, folder, sort and page state is URL state, not storage:
  it lives in the page's hash (`#/library?status=skipped&sort=size`, issue #634) and the
  shell keeps the last library hash across the detail round-trip.
- **Gate**: `npm run check` (svelte-check + `tsc`), `npm run test`, `npm run build` — vitest is
  happy-dom with `conditions: ['browser']` over `src/**/*.test.ts` (`api`, progress, JobsPage).

## ANTI-PATTERNS
- **Calling an endpoint that does not exist.** The server has 15 GET routes plus one
  `POST /api/reveal`; `POST /api/jobs` and `POST /api/watch/start|stop` are gone — the
  root `README.md` no longer advertises them either. The dashboard starts no work
  (issue #134).
- `fetch`/`EventSource` in a component, or a locally re-declared API shape: extend
  `api.ts` instead — it mirrors the FastAPI JSON, so new server fields land there first.
- Branching a component on theme, hardcoding a hex, or adding shadows/glow/blur. Depth is
  tone, seams and hatching only.
- Red for anything but failure/irreversible work; amber for anything but progress.
  Informational feedback uses the quiet notice, never `role="alert"`.
- A new page missing from `PAGES`, the rail nav or the keyboard map.
- Refetching what the snapshot already delivered: the detail page filters `allJobs` in memory.

## NOTES
- **The new dashboard** (`src/next/`, spec `docs/dashboard-redesign/README.md`): it
  imports its own files, the fonts and the shared layer (`lib/api`,
  `lib/progress.svelte`, `lib/connection`, `lib/format`) and nothing else of `src/`;
  `next/imports.test.ts` fails otherwise. `navigation.svelte.ts` owns the history
  (place, scroll, Back), so a page links with a plain `<a href="#/next…">` and a
  list row carries `data-key` to get the focus back. `data.svelte.ts` is its poll
  loop and the key; `originals.svelte.ts` holds the list of originals across visits of its page. The Films list's order, filters and search are `films.ts`, what a film's page says is `film.ts` (sizes, history, technical details; the failure boxes are `errors.ts`'s entries). Their tests are `films.test.ts` and `film.test.ts`; search and page switch at 20,000 films are measured by `e2e/next-performance.spec.ts`. The pages' shared wording and units are in `words.ts`. A file's name or path is rendered through `parts/Bidi.svelte` (right-to-left runs isolated in a left-to-right line), not with `dir="auto"`. The Overview's
  facts are pure modules beside it: `state.ts` (the state sentence, in the specification's
  order), `errors.ts`, `library.ts` (space story and lists) and `status.ts` (a film's status
  line). Their tests are `pages.test.ts`, the Originals page's `originals.test.ts`, and for
  the Overview `overview.test.ts`, `state.test.ts` and `errors.test.ts`; its states are the
  `overview-*` scenarios of `fixtures/overview.ts`, each the small `busy` workload with what
  the server would send differently (`lost` cuts the connection). The image holds only `dist`, so the licence of its typeface is in
  `public/` (`next/licence.test.ts`). Styles: `next/tokens.css`, never the old `tokens.css` or `app.css`. Its
  browser checks are `e2e/next.spec.ts`.
- `api` declares `status`, `library`, `libraryChanged`, `jobs` with no caller; the live
  methods are `snapshot`, `retained`, `movie`, `job`, `config`, `reveal`. Adding a caller
  is fine; changing a shape without the server is not.
- `App.svelte` reads the VMAF target from `/api/config` (`quality.target_vmaf`) with a
  96 fallback and has no hardcoded Windows paths; `SHORTCUT_LEGEND` is
  `1–4: pages · /: search` and the map binds exactly those keys (the agreement is
  pinned in `App.test.ts`, issue #636).
- **The phone shell** (issue #636): below 900px the rail renders as a bottom tab
  bar (five icon+label tabs, 44px targets — the floor lives in the shell CSS,
  App.svelte's phone media block; the tab structure and the active marking are
  pinned in `App.test.ts` and `e2e/dashboard.spec.ts`), active = teal inset rule
  + raised ground + label weight; the keyboard legend hides below 900px and on
  `@media (hover: none)`. Tables become stacked cards below 768px (library, jobs,
  last-plan, category bars, retained, title trail). The contrast floors are
  pinned by `src/lib/contrast.test.ts`, which computes every audited pair's
  ratio from the `tokens.css` values.
- `--poster-ground`/`--poster-line` (`tokens.css`) outlived `PosterCard.svelte`, deleted
  in #180; the root `DESIGN.md` still describes the demoted poster grid. `ui/README.md` is
  project documentation (rewritten 2026-10-24), not the Vite template.
