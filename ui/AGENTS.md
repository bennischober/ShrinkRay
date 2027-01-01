# ui/ — ShrinkRay dashboard (Svelte 5 + Vite)

A second toolchain and design system beside the Python core, so it earns its own file. Repo-wide rules (gate, commit, how to work) live in the root `AGENTS.md`, and the issue-to-`main` process is `.claude/workflows/issue.js` (root `AGENTS.md` Part I points there); the specification of the dashboard is the root `DESIGN.md` (there is no `ui/DESIGN.md`).

## OVERVIEW
A read-only status window over the resident app: one `/api/snapshot` poll carries status + jobs + open failures + library, `/api/events` streams progress, `/api/movie` fetches one film's full history, and `/api/config` the settings in effect. It starts nothing — configuration and control live in the terminal (`shrinkray setup`, issue #244), so a settings form or a pause button here is a product-rule violation. `npm run build` writes `ui/dist`, served by `src/shrinkray/server/app.py` (`_ui_dist()`; `/` no-cache, `/assets/*` immutable).

## STRUCTURE
```
ui/
├── src/main.ts                  # mounts App.svelte with tokens.css
├── src/App.svelte               # shell: sidebar / phone bar, access key, state line
├── src/route.ts                 # #/ addresses, filmHref, old-address redirect, parseRoute
├── src/navigation.svelte.ts     # history, place, scroll, Back, Escape
├── src/data.svelte.ts           # the poll loop, config, connection state
├── src/originals.svelte.ts      # the originals list across visits of its page
├── src/state.ts status.ts films.ts film.ts errors.ts library.ts names.ts bidi.ts words.ts
├── src/pages/                   # Overview, Films, Film, Originals, Settings, AccessKey, InvalidLink, Unknown
├── src/parts/                   # Bar, Bidi, Command, CopyPath, ErrorBlock, Errors,
│                                # FilmRow, Original, RunningFilm, SpaceStory
├── src/lib/api.ts               # the ONLY network client + hand-mirrored API types, holds collection ETags
├── src/lib/connection.ts        # poll cadence and deriveConnection
├── src/lib/format.ts            # the shared formatter layer (bitrate, recordStands, isStageRow)
├── src/lib/progress.svelte.ts   # the ONLY EventSource (rune store, flow not state)
├── src/lib/fixtures.ts          # the Fixture type and the FIXTURES list
├── src/lib/fixtureMockClient.ts # test client of the dev fixture mock
├── src/tokens.css               # tokens and Atkinson Hyperlegible Next @font-face, both themes
├── src/fonts/  public/          # woff2 faces, favicon.svg, icons.svg, OFL licence
└── e2e/                         # Playwright specs and warmup.ts globalSetup
```

## WHERE TO LOOK
| Task | Location | Notes |
|------|----------|-------|
| Add/change a server call | `src/lib/api.ts` | `api`; mirror the FastAPI field |
| New page or route | `src/route.ts`, `src/App.svelte`, `src/pages/` | `PAGES`, `parseRoute`, `redirectHash`, `filmHref`; add the page component and its branch in `src/App.svelte` |
| Shared state, poll cadence | `src/data.svelte.ts`, `src/lib/connection.ts` | 1 s busy / 3 s idle / 10 s hidden |
| Navigation, Back, scroll and focus | `src/navigation.svelte.ts` | place in session storage per history entry |
| Live progress | `src/lib/progress.svelte.ts` | `hello` seeds and rebuilds, `data` merges into the per-file model |
| What the state sentence says | `src/state.ts` | specification's order; see `DESIGN.md` "Which state is shown" |
| A film's status line, filter and page | `src/status.ts`, `src/films.ts`, `src/film.ts` | the wording and data table of `DESIGN.md` |
| An error block and its answers | `src/errors.ts` | one entry per failure or film, one vocabulary for Overview and film page |
| Overview sections | `src/library.ts`, `src/pages/Overview.svelte` | space story, progress, three lists |
| Wording, units, times | `src/words.ts` | one voice for the pages; sizes decimal, times local |
| Token prompt and 401 | `src/data.svelte.ts`, `src/pages/AccessKey.svelte` | `refresh` parses the API status and sets `locked`, `unlock` tries a key; `TOKEN_KEY` in `src/lib/api.ts` |
| Colours, type, spacing | `src/tokens.css` | follows `prefers-color-scheme`; no theme switch |
| What the dashboard shows | `DESIGN.md` | the specification; the look and every value's source |

## CONVENTIONS
- **Svelte 5 runes only**: `$state`, `$derived`, `$props`, `$effect`. No stores, no SvelteKit, no router package — the pages are hash addresses: `#/` (Overview), `#/films`, `#/film/<url-encoded path>`, `#/originals`, `#/settings`. A film's path IS its URL (issue #635). Addresses saved from the old dashboard lead to the page that took their place (`redirectHash` in `src/route.ts`); `#/next` is not an address.
- **One data layer**: `DashboardData` (`src/data.svelte.ts`) polls `api.snapshot` at the cadences of `connection.ts` and holds the event stream of `progress.svelte.ts` open; it is the shell's shared state. `originals.svelte.ts` holds the list of originals across visits of its page. Every `fetch` lives in `src/lib/api.ts`; `progress.svelte.ts` owns the only `EventSource` (token as `?token=` — it cannot set a header).
- **One voice**: a displayed size, time, count and state word comes from `src/words.ts` (the specification's "Words" and "On every page"), the shared `format.ts` helpers, or the module that owns that page's table (`status.ts`, `film.ts`, `errors.ts`, `state.ts`, `library.ts`); add a new word or unit there rather than in a page. Fixed sentences that belong to one page (section intros, instructions) live in that page, and a few pages still call `toLocaleString` or `toFixed` directly for counts and VMAF values.
- **Names and paths**: render a file name or path through `parts/Bidi.svelte` (right-to-left runs isolated in a left-to-right line), never `dir="auto"`; cut long names in lists as `DESIGN.md` says.
- **Navigation**: pages link with a plain `<a href="#/...">` and a list row carries `data-key` to get the focus back on return; `navigation.svelte.ts` intercepts plain clicks, pushes the entry and restores the place (scroll, rows shown, focused row) on Back, "All films" and Escape. A page opens at its top with focus on its heading. No keyboard shortcuts beyond Escape on a film's page.
- **Persistence split**: `localStorage` holds only `shrinkray.token`. `sessionStorage` holds `shrinkray.place.<key>`, the place of a history entry, so Back finds the list after a reload. There is no theme key: the theme follows the device (`prefers-color-scheme`).
- **Flow is not state**: SSE carries progress only; the snapshot poll is the state channel. Progress is never persisted and never polled.
- **Styling**: consume `var(--token)` from `src/tokens.css`, scoped `<style>` per component. Both themes select on `prefers-color-scheme`; the access-key page is always dark (`:root:has(main.locked)`). Faces are self-hosted in `src/fonts` — no CDN; the licence is `public/atkinson-next-OFL.txt`. Colour never carries meaning alone; every state has words.
- **Commands on screen exist today** and are rendered through `parts/Command.svelte` (`Copy` says `Copied` when the browser copied; otherwise selects the text). `tests/test_ui_commands.py` checks every `shrinkray` command shown in `*.svelte` against the CLI. The delete buttons on Originals are disabled on purpose (invariants 1, 3 and 10).
- **Fixtures and the browser check**: `ui/fixtures/*.json` are invented scenarios (`empty`, `starting` (the boot window, `status.starting`), `nasty-names`, `failures`, `unreachable` (target-unreachable skips, issue #820)) served by `fixtureMock.ts`, a `serve`-only Vite plugin, so a page renders with no resident app: run `npm run dev`, then open `http://localhost:5173/?fixture=<name>` — the query belongs on the BROWSER URL, not on the npm command. `busy` and `huge` come from `fixtures/generated.ts`; the Overview's states are the entries of `OVERVIEW` in `fixtures/overview.ts` (named `overview` and `overview-*` in `FIXTURES`). `offline` (503 on every route), `locked` (401) and `lost` (connection cut, browser only) are status scenarios. The mock validates the name against `FIXTURES` in `src/lib/fixtures.ts` before it touches the filesystem, so an unknown or traversing name is a 400, never a file read. A fixture shows only what the server can send (issue #767): `fixtures/server-shape.json` lists the server's fields, `tests/test_ui_fixtures.py` compares it with the real routes and job executors, and `src/lib/fixtures.test.ts` compares every scenario, as the mock serves it, with the same file. After a schema change the first test is red until the shape file follows, the second until the fixtures do. Every CRF search a fixture shows is one of `fixtures/crf-searches.json`, which the same Python test replays through the server's `bisect_crf`. A category is the first folder below one of the scenario's `status.roots`, and a name is the file's stem, or the parent folder's name where the file name contains `title` or `_t0`, as `engine/scan.py` makes them. Times are written in the server's format relative to `FIXTURE_NOW` (`fixtures/generated.ts`); the mock moves them to the page's clock on each page load. `/api/movie` is built from the library row and the fixture's `plans`, `/api/config` from the shape file's defaults and the fixture's `config`.
- **The browser checks** (`npm run test:e2e`, Playwright, `e2e/`) render every page at 320, 390, 1024 and 1440 px in dark and light and fail on sideways scroll, an element outside the viewport, overlapping boxes in a row, a console error or a serious axe WCAG 2.2 violation, and check the frame's promises (place, Back, titles, focus, phone bar) and the old addresses. `e2e/performance.spec.ts` measures search and page switch at 20,000 films (issue #819); `e2e/warmup.ts` (`globalSetup`) pre-compiles every route once with `busy` before the measured run (#628). Adding a scenario is adding its JSON (or generator / overview entry / status mapping) plus its name in `FIXTURES`.
- **Gate**: `npm run check` (svelte-check + `tsc`), `npm run test`, `npm run build` — vitest is happy-dom with `conditions: ['browser']` over `src/**/*.test.ts`.

## ANTI-PATTERNS
- **Calling an endpoint that does not exist.** The server has 15 GET routes plus one `POST /api/reveal`; `POST /api/jobs` and `POST /api/watch/start|stop` are gone — the root `README.md` no longer advertises them either. The dashboard starts no work (issue #134) and calls no reveal route.
- `fetch`/`EventSource` in a component, or a locally re-declared API shape: extend `api.ts` instead — it mirrors the FastAPI JSON, so new server fields land there first.
- Branching a component on theme, hardcoding a hex, or adding shadows/glow/blur. Depth is tone, seams and hatching only.
- Red for anything but failure/irreversible work; amber for anything but progress/fill. Informational feedback uses the quiet notice, never `role="alert"`.
- A new page missing from `PAGES`, `src/App.svelte` or `src/pages/`, from the navigation, or an old saved address missing from `redirectHash`.
- Refetching what the snapshot already delivered: the film page filters jobs in memory.
- Showing an engine string, CRF or VMAF outside Technical details; raw reasons go through `status.ts`'s table and stay under Technical details.

## NOTES
- **The specification** is `DESIGN.md`: every page, state, word, colour and the source of every value. A change to what the dashboard shows goes there first or in the same change; `ui/src` implements the tables.
- The Overview's pure modules: `state.ts` (the state sentence, in the specification's order), `errors.ts` (error entries and their answers), `library.ts` (space story and lists) and `status.ts` (a film's status line). The Films list's order, filters and search are `films.ts`; what a film's page says is `film.ts` (sizes, history, technical details). The pages' shared wording and units are in `words.ts`. A file's name or path is rendered through `parts/Bidi.svelte`.
- **Tests**: `frame.test.ts` (addresses, legacy redirects, names, shared parts), `data.test.ts` (poll loop, connection state), global unit tests in `pages.test.ts`, `overview.test.ts`, `film.test.ts`, `films.test.ts`, `originals.test.ts`, `state.test.ts`, `errors.test.ts`, `bidi.test.ts`, `licence.test.ts`; the shared layer's own `src/lib/*.test.ts`.
- `api` declares `status`, `library`, `libraryChanged`, `jobs`, `job` and `reveal` with no caller in the dashboard; the live methods are `snapshot`, `retained`, `movie`, `config`. Adding a caller is fine; changing a shape without the server is not.
- The licence of the typeface is in `public/atkinson-next-OFL.txt`, where `dist` copies it from (`licence.test.ts` pins it). Global styles and tokens live only in `src/tokens.css`; component styles are scoped.
- `ui/README.md` is project documentation, not the Vite template.
