---
name: ShrinkRay Console
description: A home-lab operator console for a measured movie library — dark cinema ground and light working bench on one shared structure
colors:
  # Dark (default) theme values below. Every token has a light-theme twin:
  # the canonical source is ui/src/tokens.css ([data-theme] blocks); the
  # light value for each token is carried in .impeccable/design.json
  # (colorMeta.<key>.light) and named in the Colors section.
  ground: "#101216"
  rail: "#0b0d10"
  panel: "#16191e"
  panel-raised: "#1b1f25"
  panel-active: "#1c2a28"
  seam: "#262c34"
  row-line: "#1f242b"
  ink: "#e6e9ec"
  ink-dim: "#9aa3ad"
  ink-faint: "#838b93"
  teal: "#2dd4bf"
  teal-ink: "#2dd4bf"
  teal-glow: "rgba(45, 212, 191, 0.12)"
  amber: "#e0a45e"
  red: "#f27265"
  ok: "#57c98a"
  poster-ground: "#1a1e24"
  poster-line: "#2a3138"
typography:
  brand:
    fontFamily: "IBM Plex Sans, Segoe UI, system-ui, sans-serif"
    fontSize: "16px"
    fontWeight: 700
    lineHeight: 1.2
    letterSpacing: "3px"
  hero:
    fontFamily: "IBM Plex Sans, Segoe UI, system-ui, sans-serif"
    fontSize: "22px"
    fontWeight: 700
    lineHeight: 1.2
  page-title:
    fontFamily: "IBM Plex Sans, Segoe UI, system-ui, sans-serif"
    fontSize: "19px"
    fontWeight: 700
    lineHeight: 1.2
  poster-title:
    fontFamily: "IBM Plex Sans, Segoe UI, system-ui, sans-serif"
    fontSize: "17px"
    fontWeight: 700
    lineHeight: 1.3
    letterSpacing: "0.3px"
  stat:
    fontFamily: "IBM Plex Mono, Consolas, ui-monospace, monospace"
    fontSize: "22px"
    fontWeight: 600
    lineHeight: 1.2
    fontFeature: "'tnum' 1"
  body:
    fontFamily: "IBM Plex Sans, Segoe UI, system-ui, sans-serif"
    fontSize: "13px"
    fontWeight: 400
    lineHeight: 1.45
  label:
    fontFamily: "IBM Plex Sans, Segoe UI, system-ui, sans-serif"
    fontSize: "10.5px"
    fontWeight: 400
    lineHeight: 1.4
    letterSpacing: "1.4px"
  data:
    fontFamily: "IBM Plex Mono, Consolas, ui-monospace, monospace"
    fontSize: "12px"
    fontWeight: 400
    lineHeight: 1.45
    fontFeature: "'tnum' 1"
  data-strong:
    fontFamily: "IBM Plex Mono, Consolas, ui-monospace, monospace"
    fontSize: "12px"
    fontWeight: 600
    lineHeight: 1.45
    fontFeature: "'tnum' 1"
rounded:
  chip: "2px"
  md: "4px"
  pill: "5px"
spacing:
  xs: "6px"
  sm: "10px"
  md: "14px"
  lg: "18px"
  xl: "26px"
components:
  button-primary:
    backgroundColor: "{colors.teal}"
    textColor: "{colors.ground}"
    rounded: "{rounded.md}"
    padding: "5px 14px"
  button-secondary:
    backgroundColor: "{colors.panel-raised}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "5px 14px"
  button-secondary-hover:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.teal-ink}"
    rounded: "{rounded.md}"
    padding: "5px 14px"
  button-quiet:
    backgroundColor: "{colors.panel-raised}"
    textColor: "{colors.ink-dim}"
    rounded: "{rounded.md}"
    padding: "5px 14px"
  chip-state:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.ink}"
    rounded: "{rounded.chip}"
    padding: "2px 8px"
  input-text:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "6px 12px"
  stat-card:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "9px 12px"
  rail-item-active:
    backgroundColor: "{colors.panel-active}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "7px 12px"
---

# Design System: ShrinkRay Console

> **This file describes the current dashboard, which is being replaced** ([#624](https://github.com/bennischober/ShrinkRay/issues/624)). The new one is specified in [docs/dashboard-redesign/README.md](docs/dashboard-redesign/README.md); nothing below applies to it.

## Overview

**Creative North Star: "The ShrinkRay Console"**

The console is a home-lab operator surface: a shell discipline borrowed from home-automation dashboards meets a media library's recognition, pointed at one measured movie library. Every domain is one click away in the sidebar rail; the overview answers "what needs me?" in five seconds (failures, missing files, what the last runs reclaimed, where work stands); the library is *recognized* at a glance in the table (the poster-grid experiment was demoted away after round 3) and *operated* in bulk through the table and selection. The world is a deliberate 180° from round 1 (the Drafting Table sheet): the rejected single-page document arrangement is replaced by a console shell, and the previously rejected costume clichés are re-aimed — this is a console by structure and restraint, never by gaming-RGB, glow, or terminal cosplay.

The system is **dual-theme by token, not by layout**: a dark cinema ground (`#101216`, the default) and a light working bench (`#eef0f2`), switched by `[data-theme]` on `<html>` and persisted. Both themes render the *same* structure — components never branch on theme; they only consume tokens. Color stays meaning-first: teal = measured/confirmed/selected, amber = work in progress, red = failure/destruction only. State is still expressed as **density** — solid fill means done, hatching means in progress, an empty swatch means untouched, a dashed outline means missing.

The register is quiet, dense and honest. Numbers carry units and fixed precision, absent values are an em-dash, an encode that made the file *larger* is reported as "+X% larger" in red rather than spun. Irreversible work carries a reserved confirmation ceremony (the alertdialog shape the Do's and Don'ts section describes; it renders nowhere today — the dashboard starts nothing). The surface serves one expert user on localhost; it optimizes for long operating sessions at readable density, not for marketing impressions.

**Key Characteristics:**

- Console shell: 190px sidebar rail (brand, nav with count badges, theme + watcher toggles) beside a capped content column; below 900px the rail is a bottom tab bar (five icon+label tabs, 44px targets, the status foot above them)
- Dual theme via `[data-theme]` — dark cinema ground (default) and light working bench, one shared structure, token-switched only
- Meaning-first accents: teal (measured/confirmed/planned), amber (in progress), red (failure/destruction), green (encoded/done)
- Density-state system: solid / hatched / empty / dashed chips and row fills carry decision state
- Overview stat band of button-cards; running-work band with progress trace; attention panels for failures, missing files and setup
- Dense library table (the catalog's working view — five sortable columns with one header style and `aria-sort`, a live Status column, 100-per-page pagination; the poster-grid experiment was demoted away after round 3: 354 near-identical typographic tiles differentiated state but not identity)
- Status column and totals bar: every title reads where it stands in plain words (in progress with the stage, queued with its position in line, planned with the predicted saving, encoded with the realised one, skipped/discarded/failed with the operator wording, missing, not yet decided — a stale plan reads as undecided); the totals bar sums the filtered set's titles, size and savings, and a skipped, discarded or failed title adds nothing to any sum
- Title page telling one file's story: the decision, the CRF search with its probe chart, every encode with its metrics (VMAF, CRF, sizes, time), and this file's own jobs
- IBM Plex Sans speaks, IBM Plex Mono measures (tabular numerals); 4px console chrome, hairline seams, no shadows

## Colors

A two-ground palette where nearly everything is ink-on-console and four accent hues carry all the meaning; the dark values below are the defaults, with the light-theme twin named beside each.

### Primary
- **Console Teal** (`--teal`, dark `#2dd4bf` / light `#0f766e`): The system's voice of "confirmed". Borders, the primary action fill, the active rail item tint, the overview's running-band hatch and trace fill, the planned chip's swatch hatch, measured VMAF values, focus rings, text carets, and text selection (at 12%/10% alpha via `--teal-glow`). On dark it brightens to `#2dd4bf` so accent survives the low ground; on light it deepens to `#0f766e`.
- **Teal Ink** (`--teal-ink`, dark `#2dd4bf` / light `#0b5952`): Teal as *text*. On dark it equals the fill teal; on light it is the darker, contrast-safe `#0b5952`. Always use this token for teal text — never the fill value directly.
- **Teal Glow** (`--teal-glow`, dark `rgba(45, 212, 191, 0.12)` / light `rgba(15, 118, 110, 0.1)`): The wash layer — text selection, the planned chip's swatch hatch (`--hatch-select`), the running-band hatch.

### Secondary
- **Work Amber** (`--amber`, dark `#e0a45e` / light `#8a4307`): The figure in progress. Running-row hatching, `IN WORK` chips, the trace fill's leading edge, warning count badges on the rail, the HDR tag. (The poster corner tag wore amber too — reserved with the poster spec.) Amber is a status, never a decoration. (Round-6: the light value darkened from `#b45309` — it measured 3.89:1 on the light rail, below the 4.5:1 floor; `#8a4307` clears it on every light ground.)

### Tertiary
- **Alarm Red** (`--red`, dark `#f27265` / light `#b3382c`): Failed and destructive only. Failure badges, error strips and red hatch backgrounds, the confirmation ceremony borders (the reserved ceremony shape — it renders nowhere today), the missing-file chip's dashed swatch. No destructive-outline button style or red-accented toggle is defined in `ui/src` today; if a destructive control returns, it wears the reserved ceremony, not a new red costume.

### Confirmation Green
- **Signal Green** (`--ok`, dark `#57c98a` / light `#14702c`): Encoded/done — the solid `done` swatch on the status chips: `LibraryPage.svelte` renders it for the Status column's encoded state (`STATUS_CHIP_CLASS.encoded = 'done'` → `.chip.done .swatch { background: var(--ok) }`), and `OverviewPage.svelte`'s plan rows use the same chip for a prediction overtaken by a measurement. What is RESERVED is the poster corner tag: no poster/card component exists in `ui/src` (the catalog is a table, `LibraryPage.svelte`'s own comment), and a DONE job state renders teal via `JobsPage.svelte`'s `.ok { color: var(--teal-ink) }`, not green. Green answers "is this title handled?"; teal answers "is it selected/measured?". They are not interchangeable. (Issue #636: the light value darkened from `#15803d` — it measured 3.89:1 on the light rail, below the 4.5:1 floor; `#14702c` clears it on every light ground.)

### Neutral
- **Cinema Ground / Working Bench** (`--ground`, dark `#101216` / light `#eef0f2`): The page itself; also the text color on the primary button (inverted per theme).
- **Rail** (`--rail`, dark `#0b0d10` / light `#dfe3e7`): The sidebar rail's darker ground — one step below the page, so navigation reads as chrome.
- **Panel** (`--panel`, dark `#16191e` / light `#f8f9fa`): Cards, sheets, tables, chips, buttons at rest.
- **Raised Panel** (`--panel-raised`, dark `#1b1f25` / light `#ffffff`): Hover/active cards and the default button fill — one step up from panel.
- **Active Panel** (`--panel-active`, dark `#1c2a28` / light `#e2f0ee`): Teal-tinted ground for "under work" — active rail items and the active status chip. `--hatch-select` belongs to the planned chip's swatch (the Shapes section states it); `--panel-active` renders at the rail's active item (`App.svelte:727`, its folded-top-bar twin at `App.svelte:857`), the keyboard skip link (`App.svelte:660`), the status chips' active state (`LibraryPage.svelte:441`) and the done-strip (`OverviewPage.svelte:682`).
- **Seam** (`--seam`, dark `#262c34` / light `#c9ced3`): The hairline workhorse — container borders, control borders, dividers, scrollbar thumbs.
- **Row Line** (`--row-line`, dark `#1f242b` / light `#dde1e4`): Inner rules between table rows and panel sections (lighter than seam, so structure reads inside a panel).
- **Ink** (`--ink`, dark `#e6e9ec` / light `#1e2328`): Primary text.
- **Dim Ink** (`--ink-dim`, dark `#9aa3ad` / light `#5b6470`): Secondary text, legend labels, quiet states, rail labels at rest.
- **Faint Ink** (`--ink-faint`, dark `#8b8e93` / light `#565d66`): Disabled/ghost text, placeholders, job IDs. Chosen as the contrast floor in both themes. (Round-6: the light value darkened from `#6d757d` — it measured 3.62:1 on the light rail and 4.09:1 on the ground, below the 4.5:1 floor; `#565d66` clears it on every light ground while staying lighter than `--ink-dim` on panels. Issue #636: the dark value lightened from `#838b93` — it measured 4.31:1 on `--panel-active` (the linked Jobs entry's id), below the 4.5:1 floor; `#8b8e93` clears it on every dark ground while staying clearly fainter than `--ink-dim`.)
- **Control Border** (`--control-border`, dark `#696f72` / light `#757b7f`): The boundary a form control is identified by — text inputs, selects, the token prompt's field (issue #636, SC 1.4.11). Holds ≥ 3:1 against every ground a control sits on (dark: ground/panel/panel-raised; light: plus the rail, for the theme toggle). The panel/card seams stay `--seam`: grouping hairlines are decoration, not identification, and do not claim 3:1.
- **Poster Ground / Poster Line** (`--poster-ground` dark `#1a1e24` / light `#ffffff`; `--poster-line` dark `#2a3138` / light `#c9ced3`): RESERVED with the poster spec (the typographic poster area of library cards and its bottom rule) — no component consumes these tokens today (the grid was demoted away; the catalog is a table).
- **Row Alt** (`--row-alt`, dark `#14171b` / light `#f1f3f5`): Defined in `tokens.css` but currently unreferenced — tables separate rows with hairline rules, not zebra fills. Reserved; do not reach for it casually.

### Named Rules
**The Meaning-Only Accent Rule.** Teal, amber, red and green encode state — selection/measurement, progress, failure, completion. They never appear as decoration; if a color isn't telling the user something about their data or work, it isn't there.

**The Red Lock Rule.** Red is reserved for failure and irreversible destruction. Nothing else — not badges, not emphasis, not charts — may use it. The rule extends to *ceremony costumes*: a confirmation strip's border/hatch color must match the reversibility of its verb — the reserved encode-all preflight wears amber with a teal primary confirm (encoding is reversible), while the reserved bars-crop strip wears red (round-6: the preflight borrowed `.bars-confirm` wholesale and diluted red's meaning).

**The Teal-Ink Rule.** Teal as text is always `--teal-ink`, never the raw fill token, so accent text stays contrast-safe in *both* themes.

**The One Structure, Two Grounds Rule.** Themes switch token values and nothing else. A component must never branch on theme, hardcode a theme's hex, or change layout between `[data-theme='dark']` and `[data-theme='light']`.

## Glossary

The one vocabulary every page uses (issue #627). A term below has exactly one user-facing word, one colour role and one shape; the code's internal names never reach the screen.

| Concept | Screen word | Colour | Shape |
|---|---|---|---|
| Job kind: scan | Library scan | dim | dot |
| Job kind: plan | Plan | dim | dot |
| Job kind: decision | Decision | dim | dot |
| Job kind: CRF search | CRF search | amber | hatch |
| Job kind: encode | Encode | amber | hatch |
| State: queued | Queued | dim | empty dot |
| State: running | Running | amber | hatched dot |
| State: done | Done | ok | filled dot |
| State: failed | Failed | red | dot with bar |
| State: partial | Partial | amber | dot with bar |
| Plan verdict: encode | Encode | amber | hatch |
| Plan verdict: skip | Skip | dim | empty dot |
| Plan verdict: failed | Failed | red | dot with bar |
| Progress stage: scan | scanning | dim | — |
| Progress stage: decision | deciding | dim | — |
| Progress stage: bars | measuring black bars | dim | — |
| Progress stage: samples | extracting samples | dim | — |
| Progress stage: crf-search | searching the CRF | dim | — |
| Progress stage: encode | encoding | dim | — |
| Progress stage: verify | checking the artifact | dim | — |
| Progress stage: swap | swapping into place | dim | — |
| Progress stage: paused | paused | amber | — |
| State: cancelled | Cancelled | dim | empty dot |
| State: interrupted | Interrupted | amber | half dot |
| Outcome: encoded | Encoded | ok | filled dot |
| Outcome: skipped | Skipped — {reason} | dim | empty dot |
| Outcome: discarded | Discarded — {reason} | red | bar |
| Outcome: kept original | Kept original (no saving) | dim | empty dot |
| Library: undecided | Not yet decided | dim | empty dot |
| Library: queued | Queued | dim | empty dot |
| Library: in progress | In progress — {stage} | amber | hatched dot |
| Library: planned | Planned — ~{x} saved | teal | filled dot |
| Library: encoded | Encoded | ok | filled dot |
| Library: missing | Missing | red | bar |

Skip and failure reasons are mapped from the engine's strings in one table (`ui/src/lib/format.ts` or its successor): `hdr not supported` -> "HDR — not supported yet", `too short` -> "Too short to be worth it", `resolution too low` -> "Resolution below 1080p class", `below min size` -> "Below the size floor", `source codec not a candidate` -> "Source codec not a candidate", `already AV1 (the output format)` -> "Already AV1 — the output format", `no size gain` -> "No size gain", `target unreachable` -> "Quality target unreachable", `saving below minimum` -> "Predicted saving below the minimum". Never show an engine string to the operator.

## Typography

**Display Font:** IBM Plex Sans (self-hosted woff2, weights 400–700; fallbacks `Segoe UI, system-ui, sans-serif`)
**Body Font:** IBM Plex Sans (same family — there is no separate display face)
**Label/Mono Font:** IBM Plex Mono (self-hosted woff2, 400 and 500–600; fallbacks `Consolas, ui-monospace, monospace`)

**Character:** An operator-console pairing. IBM Plex Sans speaks — page titles, labels, prose — with labels in small tracked caps like equipment annotations; IBM Plex Mono measures — every byte, percent, CRF and VMAF score in tabular numerals so columns align like an instrument readout. Faces are self-hosted because a localhost tool must not depend on a CDN.

### Hierarchy
- **Hero** (700, 22px, ~1.2): The title page's file name and the stat values' scale mate — the largest type in the console, used once per view.
- **Page Title** (700, 19px, `--fs-page`): The `h2` heading of every page (Overview, Library, Jobs, Config), over a legend annotation line.
- **Stat** (600, 22px, mono, tabular): The big number in overview stat cards — counts and GB (`OverviewPage.svelte`'s four cards: TITLES, RECLAIMED, RECLAIMABLE, MISSING). Mean VMAF and hours are NOT stat-card figures (VMAF lives in the Measured Quality panel, hours in the title page).
- **Brand** (700, 16px, 3px letter-spacing, uppercase by content): `SHRINKRAY` in the rail, over the `LIBRARY CONSOLE` legend line.
- **Poster Title** (700, 17px, 0.3px tracking, 1.3 line-height, dim ink): RESERVED with the poster spec — the movie name set large and centered on the card's 2:3 field, clamped to 4 lines (no poster component renders today).
- **Body** (400, 14px, 1.45): General UI text, empty-state sentences, rail labels (13px/500).
- **Label** (400, 12px, 0.6px letter-spacing, uppercase only for a two-word eyebrow — never for column headers or buttons): The annotation voice: figure eyebrows, key/value keys. Always dim or body ink; accent-colored only where meaning applies.
- **Data** (400, 13px, `.mono`, `font-variant-numeric: tabular-nums`): All measurements — sizes in GB, percents, resolutions, CRF/VMAF, job IDs, elapsed times. **Data Strong** at 600 for names, selected counts, and emphasized values.
- **Micro** (10px): the in-table HDR tag (`LibraryPage.svelte:467`'s 10px) and the poster corner tag (9.5px, 1px tracking — reserved). Job action buttons read at the data size (`var(--fs-data)` = 12px, `tokens.css:102`, applied at `JobsPage.svelte:306`) — interactive text sits at data size by the a11y pass, not at micro.(The poster corner tag was 9.5px with 1px tracking — no poster component renders today; the size is reserved with the poster tokens.)

### Named Rules
**The Two Voices Rule.** IBM Plex Sans talks, IBM Plex Mono measures. Anything that is a number, path, or machine value is mono tabular; anything addressed to the human is IBM Plex Sans. Never set measurements in the sans.

**The Every Number Carries Its Unit Rule.** Data is rendered with explicit units and fixed precision ("4.12 GB", "95.25", "2h 14m"), and an absent value is an em-dash (`—`), never blank or zero. Growth is reported honestly: an encode that enlarged the file prints "+X.X% larger" in red, not a masked percentage.

**The One Voice Rule.** Every state, kind, outcome and reason word comes from the Glossary above and from `ui/src/lib/format.ts`; a page never invents its own word or its own number format.

**The One Spelling Rule.** A unit has exactly one spelling across the whole UI — bitrate is `Mbps` (never `Mb/s`), VMAF carries one decimal (never two in one panel and one in another). Two spellings for one quantity read as two quantities.

**The Signed Delta Rule.** Comparisons print signed and colored (`−41.2% size · +3.8 VMAF`), never parenthesized prose — polarity must be readable without parsing: teal when the change is good (smaller, better quality), red when it is not. Matches the battle-proven diff-view convention (size-report bots, codec dashboards).

## Layout

The console is a fixed shell plus a content column: `display: flex` on the root, a **190px sidebar rail** (sticky, full viewport height, `--rail` ground, 1px right seam, padding `18px 12px`, gap 20px) and a **main column** (`flex: 1`, `max-width: 1500px`, padding `20px 26px 40px`, gap 14px). The rail reads top to bottom: brand stamp, section nav, then (pinned to the foot) the theme toggle and watcher toggle.

Pages are flex columns with a 12–14px gap sharing one anatomy: **page head** (19px title + legend annotation) → **toolbar/band** → **work area**. The two workhorse pages:

- **Overview**: stat band (button-cards in a flex row with `gap: 1px` on the seam ground, `fit-content` width - the band's own paragraph below) → running-work band (or a dashed "no active work" quiet strip) → attention panels in a fixed 2×2 grid (ATTENTION — FAILURES · MISSING FILES · SETUP · MEASURED QUALITY; single column below 640px — auto-fit wrapped them 3+1 and orphaned the fourth).
- **Library**: toolbar (search, folder *select*, status chips with live counts — no rescan control; rescans happen in the CLI and the watcher) → totals bar → data table (the single work view; five sortable columns, one header style with `aria-sort`, 100-per-page pagination over the whole set). The totals bar sits *above* the list — the answer to "what does this view hold" is never below the fold of its own list. The Status column renders untouched as a swatch with a legible hairline-dash body and "Not yet decided" (the em-dash vocabulary) — a bare transparent box reads as a broken cell across 350 rows. Titles carry inline markers for state that isn't a column: `HDR` (amber) and `GEN n` (teal, **only when n ≥ 2** — generation means something only when a file is an encode of an encode; a gen-1 chip on every encoded row would be noise). The view — filter, search, folder, sort, page — lives in the URL hash (`#/library?status=skipped&sort=size`), so a link, a bookmark and a reload restore it; the selection checkboxes and the bulk bar are gone (issue #134: the dashboard starts nothing).

The **table view**: wrapped in a seam-bordered scroll area, sticky header (`z-index: 1`, panel fill), header cells `8px 12px` in legend voice, body cells `7px 12px` separated by `--row-line`, numeric columns right-aligned, name column max 340px with ellipsis. The in-work row fills with `--hatch-progress`.

Spacing clusters on the token steps (6/10/14/18/26px) plus in-context values: totals bar `8px 14px`, stat cards `9px 12px`, panel heads `9px 14px`, table cells `7–8px 12px`, chips `2px 8px`. (The poster meta's `9px 10px 10px` is reserved with the poster spec.) Density is compact but airy — hairlines separate, padding never crowds.

Responsive: below **900px** the rail is a **bottom tab bar** (issue #636): five tabs — icon + short label over a 44px touch target — pinned to the viewport's bottom edge, the status foot (theme toggle, watcher/worker lights, freshness) above them; the active tab is marked by more than colour (2px teal inset rule on its top edge, the raised `--panel-active` ground, and the label's weight step to 600). The keyboard legend hides on the phone bar and on every device without a fine pointer (`@media (hover: none)`). Above 900px the desktop rail is unchanged. The tables become **stacked cards below 768px**: the library's rows (name on two lines, Status, Size → Saving; the chips scroll horizontally), Jobs' entries (`#id`, kind, state chip, file, time facts), the Overview's last-plan rows and category bars, the Retained ledger, and the title page's job trail — each card's primary fact readable without expanding it; the column heads stay in the accessibility tree. The title page's two-column fact panels stack below **820px**, and the Config page's field rows wrap below **480px**. At **≥1800px** the prose keeps a ~75ch measure (`.page-header .desc`), while tables may use the width. (The confirmation strip's full-width rule is reserved with the ceremony spec - no confirmation strip renders today.)

### Named Rules
**The One-Click-Away Rule.** Every domain lives in the rail and is reachable in one click from anywhere; the rail's badges surface counts (library size, running jobs, failures) so navigation carries status, not just labels.

**The Five-Second Rule.** The overview must answer "does anything need me?" — failures, missing files, active work — in one viewport glance, without scrolling into the library.

## Elevation & Depth

**No shadows — the system is flat and states it.** Depth is conveyed by four means only:

- **Tonal layering**: rail → ground → panel → panel-raised, plus the teal-tinted `--panel-active` for "under work" — a lightness ladder, not a lighting model.
- **Line weight**: 1px hairline seams for containers and controls; heavier *meaning* borders in accent colors where a surface exists (teal on the active status chip; the amber trace edge at `JobsPage.svelte`'s running rows). Cards and confirmations render no accent border today (no card component; the ceremony is reserved).
- **Density hatching**: the four repeating-linear-gradient hatch patterns (see Shapes) fill regions to signal state.
- **Overlay scrim**: RESERVED with the ceremony spec (the deletion confirmation would sit on `rgba(0, 0, 0, 0.5)` at `z-index: 60`; no confirmation surface renders today). The sticky table header holds `z-index: 1`.

### Shadow Vocabulary
None. Do not introduce box-shadows, glows or blur. The single sanctioned exception is the **inset rule**: below 900px the active tab marks itself with `box-shadow: inset 0 2px 0 var(--teal)` — an underline drawn as a rule on the tab's top edge, not a shadow cast.

### Named Rules
**The Hairline Rule.** Separation is drawn, not lit. Any need for depth is answered with a seam, a tone step, or a heavier rule — never a shadow or glow.

## Shapes

The form language is small, consistent console chrome. Corners are **4px** (`--radius`) on every card, panel, button and input; the **2px** radius belongs to chips and the HDR tag (the poster corner tag wore it; no poster component renders today); the **5px** pill radius belongs to the Overview's progress trace (a 10px-tall track fully rounded; the Jobs trace is 18px tall with a 3px radius) and scrollbar thumbs. Nothing rounds further — no large radii, no circles.

- **Hatch patterns** (45° stripes, 4px on / 4px off unless noted):
  - `--hatch-work` — neutral grey at 18% alpha: the empty progress-trace track.
  - `--hatch-progress` — amber at 22% alpha: running rows, `IN WORK` chips, the jobs-log trace fill (terminated by a 2px amber right edge).
  - `--hatch-skip` — amber at 18% alpha, vertical 90°, 6px/6px: skipped-state chips (deliberately coarser so skip reads differently from progress).
  - `--hatch-select` — teal glow: the planned chip's swatch.
  - Low-alpha accent hatches (6–8%) also tint failure/error strips and the running overview band.
- **Dashed borders mean "not finished / not available"**: the jobs-log's empty strips and the overview's quiet strip, plus the missing chip's dashed swatch. A dashed seam is an absence — never a style accent.
- **Path truncation**: long paths use `direction: rtl` so the *tail* of the path stays visible — the folder and file name are the information.
- **Scrollbars**: thin, `--seam` thumb on transparent track (10px, darkening to faint ink on hover).
- **Toggles as glyphs**: the theme toggle prints `◐ DARK` / `◑ LIGHT`; the watcher prints `● WATCHER` / `○ WATCHER` — state as a typographic mark, not an icon font.

## Components

For each component: character line, then shape, color assignment, states, and distinctive behavior.

### Sidebar Rail
The console's chrome spine. Width 190px, rail ground, right seam, sticky. **Brand**: `SHRINKRAY` (16px/700/3px tracking) over the `LIBRARY CONSOLE` legend. **Nav** (`aria-label="Sections"`): full-width items (13px/500, padding `7px 12px`, 4px radius, dim ink) — Overview, Library, Jobs, Retained, Config (five items; `App.svelte`'s `PAGES`); hover raises to panel fill and ink; the active item sits on `--panel-active`. **Badges** ride right-aligned in mono 10.5px: Library always shows the title count (dim); Jobs shows running jobs in amber; Overview shows failures in red. Badges are conditional — absent when zero, so the rail stays quiet when healthy. **Foot**: theme toggle (`◐ DARK` / `◑ LIGHT`) and watcher toggle (`● WATCHER` when running, teal border + teal-ink text; `○ WATCHER` when stopped).

### Buttons (`.act`)
- **Shape:** 4px radius, 1px border, legend voice (10.5px, 1.4px tracking, uppercase). Two context sizes render: standard `5px 14px` (the library's CLEAR) and roomy `6px 16px` (TitlePage's FOLDER). (The compact `4px 12px` size is reserved - the overview's strips render `.link`/`.nav-link`, not `.act`.)
- **Secondary (default):** raised-panel fill, 1px seam border, ink text (the live `.act` rules at `LibraryPage.svelte`/`TitlePage.svelte`). Hover: teal border, teal-ink text.
- **Primary:** solid teal fill, ground-colored text (inverts per theme — dark ground text on bright teal, light ground text on deep teal). Hover: `brightness(1.08)`. No primary button exists in the current UI (the resident app renders no encode affordance — the library works on its own); the style is reserved for the loudest verb when one returns.
- **Quiet:** seam border, dim ink (CLEAR and FOLDER render as `.act quiet`; the overview's DISMISS is a `.link`).
- **Disabled:** 40% opacity, default cursor.

### Density State Chips (`.chip`)
- **Style:** 2px-radius pill, panel background, 1px seam border, legend voice, padding `2px 8px`; a 10px square `.swatch` with a 1px dim-ink border leads the label.
- **State variants (the density system):** `done` — solid green swatch (encoded); `progress` — amber hatch (in progress); `skip` — coarse vertical amber hatch (skipped); `untouched` — empty swatch; `failed` — solid red; `neutral` — seam fill (group reasons like `SAME HASH`, categories); `planned` — teal hatch with teal border; `missing` — **dashed red border, transparent fill** (absent from disk, schema v6). The running row swaps its decision chip for a live `IN WORK {percent}%` variant.
- **Poster corner tags** carried the same states in micro (9.5px mono tags at the poster's bottom-right) — the poster grid was demoted away (`LibraryPage.svelte`'s own comment: "the catalog is a table; the grid was demoted away"); the spec is reserved with the poster tokens (`--poster-ground`/`--poster-line`, referenced by no component today).

### Overview Stat Band
The overview's first answer. Button-cards (they navigate — TITLES and RECLAIMED go to the library) on panel fill with seam borders, padding `9px 12px` (`OverviewPage.svelte`'s `.stat`); each is a legend label over a 22px mono value over a 10px mono dim sub-line (`OverviewPage.svelte`'s `.stat-sub { font-size: 10px }`; the four real sub-lines are at `:333` "{n} encoded · {n} untouched", `:338` "of {n} GB library", `:344` "{n} planned · … · plan #N" and `:351` "flagged by the last scan"). Two stats are **conditional**: RECLAIMABLE appears only when the last plan has open titles (the open count rides the LAST PLAN panel head, `OverviewPage.svelte`'s `planSummary` at `:229`/`:587`), MISSING only when files are absent (red value via `.bad`). No ENCODE TIME or MEAN VMAF card exists in the band today: MEAN VMAF lives in the Measured Quality attention panel (`OverviewPage.svelte`'s quality panel), and encode time renders on the title page's encode entry (`TitlePage.svelte`) - the overview's `totalEncodeHours` is computed and rendered nowhere. The band **hugs its cards** (`fit-content`, cards capped 220px): an auto-fit grid left unused tracks as dead seam ground (round-6). The third **card**, the first of the two conditionals, **RECLAIMABLE**, appears when the last plan still has open titles: the plan-predicted savings on them (`{GB}` over `{n} planned · plan #{id}`) — a plan figure that names its source, answering "what remains" beside "what was won".

### Running-Work Band & Trace
The figure in progress, pinned between stat band and attention panels: teal-glow hatch over panel, seam border, padding `12px 16px`. Head: `IN WORK · {KIND}` in amber legend voice. Title (14px/600), then the ONE running-work component (`WorkProgress.svelte`, issue #631): a canonical mono summary line (`CRF search · probe 2 of 6 · about 12 min left`), the stepper `Decision ✓ → Black bars ✓ → Samples ✓ → CRF search ● → Encode ○ → Verify ○ → Swap ○` with the current step expanded, the CRF-search copy and probe table (one row per probe: `CRF 30 → VMAF 94.8 ✗ below target`), the chosen line (`Found CRF 26 — VMAF 96.2 · predicted 9.4 GB (−63 %)` or `Will not encode — no setting saves space at this quality`), and the encode's percent bar with fps and ETA. The same component renders the same facts on the Jobs running entry, the Library status cell and the title page. When nothing runs, the band is replaced by a **quiet strip**: dashed seam border, "no active work" in mono dim, and a `LIBRARY →` action — or, when a finished encode run exists, the **LAST RUN band** (solid teal-tinted): `LAST RUN #{id} · {n} encoded · −X GB · min VMAF · wall time`, the run's completion stated, never dissolved. Empty is honest, never decorative.

### Attention Panels
The overview's four-panel 2×2 row (min 320px panels): **ATTENTION — FAILURES** (in red mono a failed file's name, or `#{id} {kind}` for a run that failed as a whole, with the error below it, translated to operator language (`humanizeError`) and ellipsized, a DETAILS link when the file is a library title, DISMISS per row, DISMISS ALL in the head when more than one, "SHOW {n} MORE" within the panel beyond four and "not named here: {n} older" beyond the newest 100 files; a file has one row, for its last failure, until something is decided about it, it is gone or its folder is no longer watched, and a run that failed as a whole one until newer runs of its kind that were not stopped have covered its folders; a file a finished scan, plan or encode run reports failed without a failure row or library row has one row from the newest finished run of its kind over its folder, with the file's name and no DETAILS link, until a newer finished run of its kind or a newer finished scan has covered its folder; empty state "no open failures"), **MISSING FILES** (name in red mono, "absent since {date}", a details link into the title page, "{n} more →" beyond four), **SETUP** (SCAN FROM / WRITE TO / DATABASE / WATCHER / RESIDENT MEMORY fact rows with legend keys and mono values — the app's self-measured RSS renders nothing when unmeasured), and **MEASURED QUALITY** (mean VMAF with min/count sub-line when n > 1 — a single measured title is already on screen, the head never repeats it). Panels share one pattern: seam border, panel fill, a `9px 14px` head with legend title and a teal-ink link (hover underline), rows separated by `--row-line`.

### Category Bars (where the bytes live)
The overview's inventory chart, below the attention 2×2: one row per category — name, a bar track, mono facts (`{n} · {GB} · −{reclaimed} ({pct}%)`). **The chart is never amputated**: the top-8 cap orders by size and an in-panel expander renders the remainder inline ("SHOW {n} MORE" / "SHOW LESS") — a "more →" that jumps to another page left the chart literally cut off (round-6). **Both overlays share one scale** (the global max): bar = category size, teal hatch = reclaimed bytes at the same scale with a 1.5% visibility floor — a hatch must never outrun the bar it belongs to (share-of-category scaling claimed track space the category did not have), and the exact reclaimed figures live in the row's nums and tooltip. The legend names the encodings: `BAR = SIZE · TEAL HATCH = RECLAIMED`.

- **Memory sparkline** (`OverviewPage` SETUP): `rss_mib` is measured live per snapshot; the client keeps the last 40 samples so the SETUP row shows the trend polyline beside the instant figure (`{last} MiB` + min/max/n in the tooltip). Two samples minimum — before that it is the plain figure, never a fabricated line.

### Poster Card (reserved shape)
The library card whose poster *is typography* — reserved with the poster tokens: no poster/card component exists in `ui/src` today (the grid was demoted away; the catalog is a table). The spec below is what the component wore and would wear again if the poster grid returns. **Structure**: an `article` with a 2:3 poster area (gradient from `--poster-ground` to `--ground` at 160°, bottom `--row-line` rule) and a meta block below. On the poster: the title centered in 17px/700 dim ink (4-line clamp, `aria-hidden` — the meta block carries the real name), a 15px teal-accent selection checkbox top-left, and a state **corner tag** bottom-right (density chip states in micro; `IN WORK 34%` live). **Meta** (a button that opens the title page): name 12.5px/600 (2-line clamp), then facts in 10.5px mono dim — `1920×1080 · 4.12 GB · VMAF 95.3` with the VMAF in teal-ink when measured, plus an amber HDR tag. **States**: hover raises the border to dim ink; selected gets a teal border on `--panel-active`; in-work gets an amber border; missing dims to 55% opacity with its dashed corner tag.

### Library Table (the catalog today)
The work area is the table — the poster grid's GRID/TABLE toggle was demoted with it (no segmented control renders; `grep -rn 'GRID' ui/src` → 0). Five columns replace the old eight: **File** (the free width; the whole row is the title's real link), **Status** (the live state sentence from `libraryStatus.ts`'s pure derivation — in progress with the stage, queued with its position in line, planned with the predicted saving and CRF, encoded with the realised saving, skipped/discarded/failed with the operator wording, missing, not yet decided; a stale plan reads as undecided), **Size now**, **Saving** (realised for an encoded title, ≈-prefixed for a planned one), **Quality** (measured VMAF in teal-ink 600 with the glossary tooltip). Headers share one style and carry `aria-sort`; the CRF lives in the Status cell's tooltip. The table paginates at 100 rows over the whole set — chips, counts and totals always span the whole filtered set, never the slice — and renders a `role="alert"`-free honest empty row. A totals bar above the list sums the filtered set's titles, size and savings: only an applied encode counts as realised and only a live plan as predicted — a skipped, discarded or failed title adds nothing to any sum (test-pinned). The view — filter, search, folder, sort, page — lives in the URL hash (`#/library?status=skipped&sort=size`) and is adopted when it arrives while the page is mounted (a bookmark click, a pasted link, back/forward); the selection checkboxes and the bulk bar are gone (issue #134: the dashboard starts nothing). Below 768px each title renders as a card (name on two lines, Status, Size → Saving) after JobsPage's card pattern.

### Title Page (one file's story)
The page IS the URL: `#/title/<url-encoded path>` (issue #635) — restorable on reload, in a new tab and from a bookmark, with no session storage; the hash fragment never reaches the server. Opened from a library row, an overview panel or a jobs link, the back link (`← LIBRARY` / `← OVERVIEW` / `← JOBS`) and the browser's Back both return to the origin with its state intact — the library's filtered hash rides across the round-trip (`libraryHash`, issue #634) — and the rail keeps highlighting the origin page, Library when the page was opened directly. **Header**: the file name at hero scale (the one place the whole name renders — `FileName`'s hero variant, full wrap), the folder path as a copyable dashed-border button (a quiet COPIED note, never an alert), and the current status as a glossary badge with its one-line summary. The badge derives from the SAME `libraryStatus(movie, ctx)` the Library's Status column reads, so the two surfaces cannot disagree; while the file is in work the summary line is the shared `workSummary` (`Encoded — saved 15.9 GiB` / `Skipped — HDR — not supported yet` / `file 3 of 5 · CRF search · probe 3 of 6`). Chips: category, HDR, `GENERATION {n}` when the file is itself an encode of an encode. Actions right — FOLDER (opens the containing folder via `POST /api/reveal`; the dashboard renders no PLAN or ENCODE control — job control is the resident process's, issue #134). **Two fact panels** side by side (stacking below 820px), jargon explained by the shared hint glyphs (hover or focus):
- **SOURCE** — RESOLUTION (`1920×1080`), RANGE (HDR/SDR), CODEC, DURATION, SIZE, BITRATE (derived from size/duration), GENERATION when > 1; legend keys over mono values, em-dash for absent.
- **RESULT** — the applied encode's facts: CODEC (`AV1` — the output format is never a source), SIZE, BITRATE (the measured ffprobe bitrate on v7 rows, else derived from size/duration), QUALITY (measured VMAF in teal-ink, "of target {n}"). No applied encode: the honest state — "not encoded yet — plan predicts, encode measures", or the latest attempt's discard/skip reason beside it.
- **WHAT HAPPENED — NEWEST FIRST** (full-width): the timeline, one entry per meaningful event, each headed by a glossary word (legend voice, state-colored), the generation label, and the date (`Time`, relative with the absolute on focus):
  - *Now* (while the file is in work): the shared `WorkProgress` component, stepper and ETA included — the same surface the Overview, Jobs and Library render.
  - *Encoded* / *Discarded — {reason}, original untouched* / *Skipped — {reason}* (one per encodes-table record; for a file ShrinkRay made, a skip recorded after the conversion is left out): duration, CRF, VMAF achieved vs target, size before → after with the realised saving. A discarded attempt shows no saving — its artifact was thrown away (issue #625) — and an applied encode names the retained original (`{name}.shrinkray-original`) and whether it is still present, from the retention ledger (`/api/retained`). The row that produced the file being viewed carries the teal `this file` marker — the identity rule (path AND size, issue #647). Older generations stay in the timeline, labelled `GEN {n}`; chain rows from the parent encode's file name it.
  - *Failed — {reason}* (from the job trail's per-movie outcome, humanized): the job id and kind beside it. A declined swap is NOT here — the discarded encode record already tells that story; the one event never reads twice.
  - *CRF search* (from the stored plan; for a file ShrinkRay made, from the search the encode's record keeps): "Found CRF 22 — VMAF 96.1 (target 96) · predicted 9.4 GB", or "No CRF saves space at this quality" when the search found nothing worth encoding. With the probe trail (`plans.probes` via `/api/movie`) it renders the **VMAF-vs-CRF chart**: a hand-rolled SVG (token-colored, no chart library) on the fixed 85–100 VMAF domain — measured dots joined by the trail line, under-target dots wearing an amber ring, the dashed amber target line labelled `TARGET {n}`, CRF labels under the dots. The probe table (CRF → VMAF → verdict) sits beside it and IS the chart's text alternative. A stale plan says "the file changed since this measurement".
  - *Decision* (from the stored plan; for a file ShrinkRay made, from the encode's record, not the output's "already AV1" verdict): "Eligible", or "Skipped — {gate}" with the gate explained in one plain sentence (`gateExplanation`, format.ts — "Below the 1080p class: ShrinkRay only re-encodes 1080p and up").
  - *Scanned*: rendered whenever the file carries a scan or a missing date — LAST SCANNED (`scanned_at`, `/api/movie`'s file payload) beside MISSING SINCE when the file is absent; a present file shows its last scan alone. The "first seen" date has no schema column and is not invented (the entry's TODO names it).
- **RELATED JOBS** (full-width): only the rows that targeted this exact file (normalized-path match), newest first, each linked to `#/jobs/<id>` — the run log opens with that entry highlighted on the teal-tinted `--panel-active`. The folder-level library runs that merely swept the containing folder are collapsed behind "part of {n} library runs".

### Jobs Log
The run log: one panel, entries separated by `--row-line`, each `0 14px` with the vertical padding on the row (`7px 0`). Head row: `#{id}` in faint ink, the kind in 600 (`{job.kind}`, the `scan|plan|encode|legacy` values `JobsPage.svelte:161` renders), the state in mono (done teal-ink, failed red, running amber, queued dim) with live elapsed time ("1h05m", ticked per second). **Running entries** tint amber-hatch and grow an 18px trace (`JobsPage.svelte`'s `.trace { height: 18px }`): `--hatch-work` track, `--hatch-progress` fill with a 2px amber leading edge, and the reading ("{movie} · {stage} · {percent}") overlaid right in mono — `role="progressbar"` with live values. Queued entries print their parameters as a dim note ("quality · VMAF>95 · bars removed"); failed entries print the error in break-word red.

### Config Page
Setup is configuration, not a footer strip — a 760px-capped, horizontally centered column of **read-only panels** (issue #331: the dashboard is a status window; the editable panels that survived #236 wrote localStorage and changed nothing the app does, so the page became a mirror of `config.json`): **SCAN SOURCES — WHERE THE LIBRARY LIVES** (mono path chips, no remove affordance, with the standing note "the resident mode encodes IN PLACE: a verified output takes the source's path and the original is kept beside it (renamed .shrinkray-original) — nothing is deleted"), **OUTPUT — WHERE ENCODES ARE WRITTEN** (mono value; "the library itself (in place)" when unset), **QUALITY TARGET — THE ENCODER'S FLOOR** (the live `quality.target_vmaf` with its HintMark pointing at `config.json` and `shrinkray setup`), **RESOURCES — BEHAVIOR ON A SHARED MACHINE** (idle-priority on/off and the max-threads cap, shown values, with the "leaves half the machine for a media server" hint), **TOOL SETTINGS — FROM CONFIG.JSON** (MOVIE EXTENSIONS as plain chips, HANDBRAKE encoder/encoder preset, ELIGIBILITY min resolution + candidate codecs, QUALITY sample settings) — every panel head stamps `read-only`, a config that exists but cannot be parsed renders its error as a dim strip inside the TOOL SETTINGS panel (its data comes from the config read; a MISSING config.json is not an error — the route returns the effective defaults), while an edit that fails to validate surfaces on the status's `config_error` field, not this page. Editing happens in `config.json` on disk or the terminal (`shrinkray setup`), never through this page — the page reflects what the engine will actually use at the next job.

### Inputs / Fields
Seam border, panel or raised-panel fill, 4px radius, mono text (paths, numbers, extensions), teal caret, faint-ink placeholder (opacity forced to 1). Search inputs focus to a teal border. Add/delete-style entries (where a page still offers them) use **dashed** borders — the unfinished-entry affordance; the config page has none (read-only, issue #331). Number fields (VMAF target 70–100, bar-detection pixels) stay mono for alignment.

### Browser Surfaces
The chrome itself is themed per `[data-theme]`: `color-scheme: dark|light` (native controls follow), `::selection` in `--teal-glow`, input carets teal, placeholders faint ink, thin scrollbars with seam thumbs (hover: faint ink), and a global `:focus-visible` — a 2px solid teal outline at 1px offset. Keyboard operators are first-class.

## Data Retrieval Architecture

Two tiers, one discipline (the snapshot's own docstring is the contract):

- **Tier 1 — the poll.** `/api/snapshot` is the only endpoint the UI polls (adaptive 1s/3s/10s): status + jobs + open failures + library in **one round-trip under one lock pass**, library and job history both ETag-cached (`null` when unchanged), the open failures with the job history. The jobs fingerprint is the `(id, state)` of the listed rows, with the number and the newest id of the open failures — sound because **live progress is not state**: it never touches the database (a running row keeps `result = NULL`), so a running row never mutates and a terminated row is written exactly once by its state transition. Nothing else ever polls.
- **Tier 1.5 — the stream.** `/api/events` (SSE) is the one FLOW channel: engine ticks fan out through an in-memory `ProgressBus` (bounded drop-oldest mailboxes, seed cache = latest event per job) into `data:` frames; a `hello` frame on every connect/reconnect seeds the client authoritatively, a ping comment every 15 s keeps intermediaries from closing idle connections. Progress is published, never persisted — the web app's progress lives exactly where the console's does (a callback), just over a wire. State is polled and cached; flow is streamed and dropped.
- **Tier 2 — on-demand detail.** Data only one view needs, fetched once when that view opens, never polled, no ETag: `/api/movie` (title page — file facts + COMPLETE encode history), `/api/jobs/{id}` (the Jobs page's DETAIL — the per-file results the snapshot leaves out of an older run, `result_omitted`), `/api/config`. `POST` verbs (`encode`, `plan`, `reveal`) are commands, not retrieval.
- **Discipline every retrieval endpoint follows:** one request = one lock pass (a write between two separate reads would return data that never coexisted), argument lists and allowlist validation for anything path-shaped, and **no refetching what the snapshot already delivered** — the title page filters the app's in-memory job list locally instead of re-hitting `/api/jobs`.

## Data States

One state machine (`ui/src/lib/connection.ts`, `deriveConnection`) answers the whole shell's one question: **is what is on screen true now?** It returns exactly one of four states, and a *claim* — a count, an "all clear", a running state, a progress bar, an elapsed time, an ETA — is only ever drawn in `live`.

| state | when | what a page may show |
|---|---|---|
| `loading` | no snapshot yet | a neutral `Loading library…`; **never a `0`**, because zero is a measurement and "not yet" is not one |
| `locked` | a 401: no token, or a refused one | the unlock panel only — no page content, no counts, no "clean"/"accounted for" text |
| `live` | snapshot younger than two poll intervals **and** the event stream connected | everything, unchanged |
| `stale` | anything else: a failed poll, an old snapshot, a dropped stream | the last known data, visibly marked old |

The shell derives the state once (`App.svelte`) and passes it down; a page never re-derives it. In `stale` the freshness indicator names the age of the data (`Updated 2 min ago · reconnecting…`), motion stops — progress bars dim, elapsed times and ETAs freeze instead of counting down — and the watcher and worker lights read `?` rather than green, because their state is unknown rather than running.

`locked` is an onboarding step, not an error: it says what the token is and where to find it (`/data/token` in the container, `$SHRINKRAY_TOKEN`), keeps a labelled password field and an `Unlock` button, and reports a refused token inline on the 401 after a submit. Red stays reserved for failure.

## Do's and Don'ts

### Do:
- **Do** set every measurement in mono tabular figures with its unit and an em-dash for absent values (`4.12 GB`, `95.25`, `2h 14m`, `—`).
- **Do** use the legend voice for all labels: 10.5px, 1.4px tracking, uppercase, dim ink.
- **Do** express state as density — solid green = done, amber hatch = in progress, coarse amber hatch = skipped, teal hatch = selected/planned, dash-bodied swatch = untouched, dashed red = missing. A state marker must have a visible body; transparency reads as absence, not as a state.
- **Do** keep every domain one click away in the rail, with badges that carry counts and turn amber/red only when attention is needed. Counts live on exactly one surface each — the rail badges and the stat band; the sysline carries only what neither shows.
- **Do** separate failure from feedback: errors wear the red `role="alert"` strip; informational notes ("already queued", "select at least one") get the quiet seam-bordered notice. Red is for failure only.
- **Do** make the keyboard layer discoverable: the rail foot carries the shortcut legend (`1–4 pages · / search`) — invisible shortcuts are no shortcuts.
- **Do** let the library answer state questions: the status chips (all/in progress/queued/planned/encoded/skipped/untouched/missing) sit beside the folder filter; the view — filter, search, folder, sort, page — lives in the URL hash and survives reload.
- **Do** sum savings honestly: the totals bar and the Saving column count only realised encodes and live plans — a skipped, discarded or failed title adds nothing to any sum, and per-movie verbs live on the title page (the dashboard offers no bulk work at all).
- **Do** make the overview answer failures, missing files and active work in one glance — with honest empty states ("no open failures", "no active work", "the library is clean").
- **Do** theme through tokens only: both grounds must render the same structure, and `color-scheme` must follow `[data-theme]`.
- **Do** gate irreversible work behind a per-run confirmation (`role="alertdialog"` ceremony — the reserved shape the Dialogs & ceremonies bullet below describes; it renders nowhere today because the dashboard starts nothing); the armed state must never persist, and bar removal must never be a per-run choice again (issue #128: every re-encode crops the bars it finds).
- **Do** brief the loudest verb: a whole-library encode must get a one-line preflight strip (scope, source size, measured-throughput estimate that names its sample basis) before it can fire; Escape and NOT NOW are its safe exits. RESERVED — nothing renders it today, because the dashboard starts no work (the same reason the ceremony shape above is reserved); the rule binds whichever control returns. An extrapolation from a single sample must also *say so in its voice* ("rough extrapolation from a single 0.19 GB title — real runs will differ"), not borrow the confident "measured throughput" phrasing — naming the basis is necessary, not sufficient. The reserved preflight wears the **amber** ceremony with a teal primary confirm — red borders are for irreversible work only (bars crop, delete); a reversible verb in the destruction costume trains the eye to ignore red. When no time figure can be projected, say so: "basis too thin to project wall time" beats silence next to a multi-TB scope.
- **Do** let reality overtake predictions: plan rows whose movies have since encoded read ENCODED and dim out, and the panel head stamps the plan's age — a stale plan must never present itself as the current queue.
- **Do** mark persistence models in the UI: a command the page cannot run (config edits, issue #331) is not offered at all — the config page's panels are read-only mirrors of `config.json`, and editing happens on disk or via `shrinkray setup`; a page that shows values it cannot change must SAY read-only at the panel head rather than silently accepting clicks that change nothing. Identical silence with opposite truths is a trust bug.
- **Do** let estimates fall silent when their basis is zero: a selection of already-encoded titles gets "no estimate (selection already encoded)", never a floor constant dressed up as a saving.

### Don't:
- **Don't** use shadows, glows, or blur — depth is tone, line weight, and hatch only (the 900px inset underline is the single documented exception).
- **Don't** apply red to anything but failure/irreversible destruction, amber to anything but progress/warning, green to anything but done/keep.
- **Don't** branch a component on theme or hardcode a theme's hex — one structure, two grounds.
- **Don't** reintroduce the round-1 failures: no decorative empty figures (empty states are honest text in dashed panels), no exploding category-chip rows (filter with the select), no work area below its list, no settings buried off-page (config is a first-class page with a rail slot).
- **Don't** dress the console in media-server or terminal costume — no poster artwork, no gaming-RGB, no CRT/scanline effects; recognition comes from the typographic table (the poster-grid experiment was demoted away; the reserved spec keeps the typographic principle).
- **Don't** round corners beyond the 4px chrome / 2px chip radii, or introduce gradients beyond the hatch patterns (the poster field's gradient is reserved with the poster spec).
- **Don't** round numbers into vagueness or spin a bad result — growth prints "+X% larger" in red, and a real 43 MB win never prints as "−0.0 GB (0%)"; sub-1 GB reclaimed reads in MB, a sub-1% share prints "<1%", and an extrapolated estimate names its sample basis.

## Accessibility

Baseline commitments observed in the built components (WCAG 2.2 AA is the product's stated floor — issue #636 is the audit that measured it):

- **Reflow & zoom** (1.4.10 / 1.4.4 / 1.4.12): every page works from 320 to 2560 CSS px without two-dimensional scrolling; at 200% browser zoom and with the SC 1.4.12 text-spacing metrics nothing clips or overlaps (the e2e matrix runs 320/390/1024/1440 in both themes; the #636 probe measured 320–2560 plus zoom and text-spacing runs).
- **Targets** (2.5.8): every pointer target is ≥ 24×24; the phone tab bar, its theme toggle and the Jobs DETAIL toggle are 44px (the primary mobile touch surface). The keyboard-reveal hosts (`Time`, `FileName`) are deliberately focusable text, not pointer targets; remaining exceptions are listed in #636's PR.
- **Focus** (2.4.7 / 2.4.11): global `:focus-visible` — 2px solid teal outline, 1px offset, in both themes; focusable elements carry `scroll-margin-bottom` so the sticky tab bar never covers a focused control. The title page takes focus on open (`tabindex="-1"`) and closes on Escape.
- **Dialogs & ceremonies**: the UI's dialog-adjacent surface today is the title page: it receives focus on open (`tabindex="-1"`), closes on Escape, and restores focus to the triggering rail item when it closes — the rail's nav order maps `overview -> 0`, `library -> 1`, `jobs -> 2` (`App.svelte`'s closeDetail, one index per origin page). The bar-crop confirmation ceremony (a `role="alertdialog"` strip, trap Tab, Escape → the safe verb, focus restored to the trigger, the destructive control stating the pixels it removes in `aria-label`/`title`) is the reserved shape a destructive action must wear if the product ever offers one — it renders nowhere today.
- **Live status**: API errors use `role="alert"` with a labeled dismiss; both traces are `role="progressbar"` with `aria-valuenow/min/max` and labels ("encode progress", "{kind} progress").
- **Navigation & data**: the rail nav is `aria-label="Sections"`; the search box and the folder select carry `aria-label`s; icon-only ✕ buttons are labeled (the dismiss ✕ names what it dismisses); table sort headers carry `aria-sort`; page navigation is hash-routed (`#/library` etc.) with keyboard shortcuts `1`–`4` (pages) and `/` (search focus).
- **Contrast** (1.4.3 / 1.4.11): text ≥ 4.5:1 and identifying boundaries ≥ 3:1, in both themes — audited and pinned by `ui/src/lib/contrast.test.ts`, which computes every pair's ratio from the `tokens.css` hex values. Accent text always goes through `--teal-ink` (dark `#2dd4bf`, light `#0b5952`); secondary text is `--ink-dim`; `--ink-faint` is the contrast floor chosen per theme (round-6: light `#565d66` after the rail sweep caught `#6d757d` at 3.62:1; issue #636: dark `#8b8e93` after `#838b93` measured 4.31:1 on `--panel-active`); accent hues are deepened on light (`#8a4307`, `#b3382c`, `#14702c`) so they survive the bench. Form controls identify themselves by a `--control-border` boundary (≥ 3:1 on every ground they sit on); panel and card seams are grouping decoration and stay `--seam`.
- **Motion**: both authored animations — `leader-draw` (240ms, the leader note) and `page-fade` (200ms, page entry) — are wrapped in `prefers-reduced-motion: no-preference` and degrade to plain appearance; the hint glyphs' opacity transitions run 120ms ease (`HintButton.svelte`/`HintMark.svelte`). No card border transition exists (no card component renders).
