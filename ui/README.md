# The ShrinkRay dashboard (ui/)

A Svelte 5 + Vite + TypeScript single-page app served by the resident Python
app (`src/shrinkray/server/app.py` serves `ui/dist` at `/`). It is the
resident mode's status window: what is running, what it decided and why, how
much space the conversion saves, which originals are kept and which settings
are in effect — it observes, it does not steer (see PRODUCT.md's "Ecosystem
position" and issue #134). It has four pages: Overview, Films with a page per
film, Originals and Settings. Configuring and controlling belong to the
terminal (`PRODUCT.md`, issue #244).

The specification — pages, wording, colours and the source of every value — is
[../DESIGN.md](../DESIGN.md); the module map and conventions are
[AGENTS.md](AGENTS.md).

## Commands

```sh
npm ci             # install exact versions from package-lock.json
npm run dev        # Vite dev server (proxies API calls to the Python app)
npm run check      # svelte-check (types + templates)
npm run test       # Vitest + Testing Library
npm run test:e2e   # Playwright browser checks against the fixture mock
npm run build      # production build into ui/dist/
```

Append `?fixture=<name>` to the browser URL (for example `?fixture=busy`) to
render a scenario with no resident app; `AGENTS.md` lists them.

CI's `ui` job (`../.github/workflows/ci.yml`) runs `check`, `test`, `build` and
the browser checks in `e2e/`; a change under `ui/` is unverified until they
pass.

## Structure

- `src/route.ts` — the `#/` addresses and the redirects from saved old links.
- `src/App.svelte` — the shell; `src/pages/` one page per view; `src/parts/`
  the shared pieces.
- `src/data.svelte.ts` — the poll loop and shared state; `src/navigation.svelte.ts`
  the history and place.
- `src/lib/api.ts` — the API contract helpers, duplicated by hand from the
  FastAPI models (AGENTS.md: add both sides in one change).
- `src/lib/progress.svelte.ts` — the SSE progress store.
- `src/tokens.css` — the design tokens (light and dark follow the device); the
  rationale lives in [../DESIGN.md](../DESIGN.md).
