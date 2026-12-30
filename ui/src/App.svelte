<script lang="ts">
  import { queueLabel, reclaimedTotalBytes, kindWord } from './lib/format'
  import { onMount } from 'svelte'
  import {
    api,
    failedJobFiles,
    failedRuns,
    isAuthFailure,
    jobPaths,
    storeToken,
    storedToken,
    type Movie,
    type RetainedFile,
    type Status,
    type Job,
    type FileFailures,
  } from './lib/api'
  import OverviewPage, { type OpenFailure } from './lib/pages/OverviewPage.svelte'
  import LibraryPage from './lib/pages/LibraryPage.svelte'
  import JobsPage from './lib/pages/JobsPage.svelte'
  import ConfigPage from './lib/pages/ConfigPage.svelte'
  import RetainedPage from './lib/pages/RetainedPage.svelte'
  import TitlePage from './lib/pages/TitlePage.svelte'
  import { connectEvents, eventsConnected, fileProgressFor, resetEvents } from './lib/progress.svelte'
  import { isStageRow } from './lib/format'
  import { deriveConnection, freshnessText, POLL_ACTIVE, POLL_HIDDEN, POLL_IDLE } from './lib/connection'

  type Page = 'overview' | 'library' | 'jobs' | 'retained' | 'config'

  let status = $state<Status | null>(null)
  let movies: Movie[] = $state([])
  let retainedFiles: RetainedFile[] = $state([])
  let history: Job[] = $state([])
  let fileFailures: FileFailures = $state.raw({ ids: [], newest: [] })
  const moreFailures = $derived(fileFailures.ids.length > fileFailures.newest.length)
  // SC 4.1.3 (issue #636): job milestones announce through ONE polite live
  // region — a file finished, a job failed, a job cancelled; per-second
  // progress ticks never reach it (only a state transition writes text)
  let announcement = $state('')
  let seenJobStates = new Map<number, string>()
  let error = $state<string | null>(null)
  /** The server requires a bearer token and none is stored (issue #36):
   * the UI asks for it instead of showing a red error strip. */
  let needsToken = $state(false)
  /** when the last snapshot arrived: the freshness indicator and the stale
   * state both read it (issue #629) */
  let lastOkAt = $state<number | null>(null)
  let tokenWrong = $state(false)
  /** ticks once a second so the freshness text ages without a new snapshot */
  let clock = $state(Date.now())
  $effect(() => {
    const timer = setInterval(() => (clock = Date.now()), 1000)
    return () => clearInterval(timer)
  })
  const connectionState = $derived(
    deriveConnection({
      hasSnapshot: status !== null,
      locked: needsToken,
      lastOkAt,
      eventsUp: eventsConnected(),
      now: clock,
    }),
  )
  // a badge is a count: it is never drawn while the data is unknown or old
  const showCounts = $derived(connectionState === 'live' || connectionState === 'stale')
  // the banner names the failure it actually has: a dropped event stream is not
  // an unreachable server, and blaming the server would send the operator to the
  // wrong place (issue #629 review)
  const staleReason = $derived(
    error !== null
      ? "Can't reach ShrinkRay — retrying every 3 s. Work on the server continues."
      : 'Live progress disconnected — the numbers below are from the last update. Reconnecting…',
  )
  let tokenInput = $state('')
  /** Informational feedback ("already queued") — never red; red is for
   * failure only (the console's own Red Lock Rule). */
  let notice = $state<string | null>(null)

  // theme: dark default, toggle persisted
  let theme = $state<'dark' | 'light'>(
    localStorage.getItem('ms.theme') === 'light' ? 'light' : 'dark'
  )
  $effect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('ms.theme', theme)
  })

  // ── routing: hash-based, so reload/bookmark keeps the position ──
  const PAGES: Page[] = ['overview', 'library', 'jobs', 'retained', 'config']
  /** The tab bar's glyphs (issue #636): static markup we author, rendered
   * with {@html} — never user data. 1.5px strokes on the 16px grid, so the
   * icons read as console chrome, not illustration. */
  const PAGE_ICONS: Record<Page, string> = {
    overview:
      '<rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/><rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/>',
    library:
      '<rect x="2.5" y="2.5" width="11" height="11" rx="1"/><path d="M6 2.5v11M10 2.5v11"/>',
    jobs: '<path d="M1.5 8h3l2-4.5 3 9 2-4.5h3"/>',
    retained:
      '<rect x="2" y="3" width="12" height="4" rx="0.5"/><path d="M3.5 7v6h9V7M6.5 9.5h3"/>',
    config:
      '<path d="M2.5 4.5h11M2.5 11.5h11"/><circle cx="6" cy="4.5" r="1.8"/><circle cx="10" cy="11.5" r="1.8"/>',
  }
  const PAGE_LABELS: Record<Page, string> = {
    overview: 'Overview',
    library: 'Library',
    jobs: 'Jobs',
    retained: 'Retained',
    config: 'Config',
  }
  function pageFromHash(): Page {
    // a page's hash may carry its view state as a query
    // (#/library?status=skipped&sort=size, issue #634): the page is the
    // part before the '?'
    const h = location.hash.replace(/^#\/?/, '').split('?')[0]
    // #/jobs/<id> is the Jobs page with a highlighted run (issue #635):
    // the deep link opens the page, the id arms the row highlight
    if (/^jobs\/\d+$/.test(h)) return 'jobs'
    return (PAGES as string[]).includes(h) ? (h as Page) : 'overview'
  }
  let page = $state<Page>(pageFromHash())
  // the single navigation gate: any page change closes the title page
  // (the title page replaces the page stack, so a rail click that only
  // changed `page` behind it looked like nothing happened)
  let detailMovie = $state<Movie | null>(null)
  // where the title page was opened from — the back button returns there,
  // and the rail keeps highlighting this page while the title is open
  // (issue #635: the rail follows the origin, Library when opened directly)
  let detailFrom = $state<'overview' | 'library' | 'jobs'>('library')
  /** The title path a `#/title/<path>` hash carries, or null for another
   * page. The path IS the page's URL (issue #635): a shared link, a
   * bookmark and a reload all restore the same title with no session
   * storage — the hash fragment never reaches the server. */
  function titlePathFromHash(): string | null {
    const prefix = '#/title/'
    if (!location.hash.startsWith(prefix)) return null
    try {
      return decodeURIComponent(location.hash.slice(prefix.length)) || null
    } catch {
      return null
    }
  }
  /** The job a `#/jobs/<id>` hash names (the title page's related-jobs
   * rows link here): the jobs page opens with that entry highlighted. */
  function jobIdFromHash(): number | null {
    const m = location.hash.match(/^#\/jobs\/(\d+)$/)
    return m ? Number(m[1]) : null
  }
  function goto(next: Page) {
    detailMovie = null
    detailPath = null
    // a rail navigation carries no run-focus target
    focusJobId = null
    page = next
    location.hash = next === 'library' ? libraryHash.slice(1) : `/${next}`
  }
  // the library's view state lives in its hash (#/library?status=…): the
  // shell keeps the last one so the detail round-trip and a rail return
  // restore the view the operator filtered (issue #634)
  let libraryHash = $state(location.hash.startsWith('#/library') ? location.hash : '#/library')
  /** Mirrors the library page's view into its hash — and remembers it for
   * the round-trip. replaceState keeps the filter clicks out of the history. */
  function applyLibraryView(hash: string) {
    libraryHash = hash
    // only canonicalize a hash that IS the library's: a movie hash
    // (#/movie/…) or another page's must never be rewritten from here
    if (
      page === 'library' &&
      location.hash.startsWith('#/library') &&
      location.hash !== hash
    ) {
      // window.history, not the `history` job list above
      window.history.replaceState(null, '', hash)
    }
  }
  let pendingDetailFrom: 'overview' | 'library' | 'jobs' = 'library'
  function openDetail(movie: Movie, from: 'overview' | 'library' | 'jobs') {
    detailMovie = movie
    detailFrom = from
    // the deep-link effect reads pendingDetailFrom, so the click's origin must
    // ride there too or the effect resets it to 'library' and the back link
    // says LIBRARY for a title opened from Overview or Jobs (issue #635 review)
    pendingDetailFrom = from
    detailPath = null
    // the path IS the URL (issue #635): restorable on reload, in a new tab
    // and from a bookmark — no session storage on the round-trip
    location.hash = '/title/' + encodeURIComponent(movie.path)
  }
  function closeDetail() {
    detailMovie = null
    detailPath = null
    page = detailFrom
    location.hash = detailFrom === 'library' ? libraryHash.slice(1) : `/${detailFrom}`
    // Escape must not drop focus to BODY (round-6 P3, measured): the page
    // we return to has a rail item — keyboard users resume there, same
    // contract as the dialogs restoring their trigger. The rail's order is
    // Overview, Library, Jobs, Retained, Config — Jobs is index 2.
    queueMicrotask(() => {
      const items = document.querySelectorAll<HTMLElement>('.rail-item')
      items[detailFrom === 'overview' ? 0 : detailFrom === 'jobs' ? 2 : 1]?.focus()
    })
  }
  // a title hash is the page's URL: on load it parses straight into the
  // pending detail path (the poll may not have delivered the library yet —
  // resolved lazily when it arrives). A deep link has no origin to return
  // to: the rail reads Library, per the issue's rule.
  let detailPath = $state<string | null>(titlePathFromHash())
  let focusJobId = $state<number | null>(jobIdFromHash())
  // svelte-ignore state_referenced_locally -- the capture of the initial
  // hash's path is the seed; the hashchange listener owns every later change
  if (detailPath !== null || location.hash === '#/title' || location.hash === '#/title/') {
    page = 'library'
  }

  // back/forward support: hash is the single source of truth for pages,
  // and leaving #/title/<path> via the BROWSER (not the back button) must
  // unmount the title page — otherwise the hash says library while a title
  // page is still mounted (a zombie the rail clicks can't explain)
  window.addEventListener('hashchange', () => {
    const titlePath = titlePathFromHash()
    if (titlePath !== null) {
      // a title hash is never a page change: the rail keeps highlighting
      // the page the title was opened from; a deep link (no origin) reads
      // as Library — the pending path resolves when the library arrives
      const same =
        (detailMovie != null && normHashPath(detailMovie.path) === normHashPath(titlePath)) ||
        (detailPath != null && normHashPath(detailPath) === normHashPath(titlePath))
      if (!same) {
        if (detailMovie == null && detailPath == null) pendingDetailFrom = 'library'
        detailMovie = null
        detailPath = titlePath
      }
      return
    }
    if (location.hash === '#/title' || location.hash === '#/title/') {
      // a bare #/title names no file: settle on the library, not a
      // zombie overview
      detailMovie = null
      detailPath = null
      page = 'library'
      return
    }
    focusJobId = jobIdFromHash()
    if (location.hash.startsWith('#/library')) libraryHash = location.hash
    if (detailMovie) detailMovie = null
    detailPath = null
    page = pageFromHash()
  })
  /** Path comparison that survives Windows/Unix separators and case. */
  function normHashPath(v: string): string {
    return v.replace(/[\\/]+/g, '/').replace(/\/$/, '').toLowerCase()
  }

  // ── keyboard layer: 1–4 switch pages, / focuses search ──
  // the map binds 1-4 (Retained has no shortcut), so the legend must not
  // promise a fifth (issue #636; ui/AGENTS.md records the mismatch)
  const SHORTCUT_LEGEND = '1–4: pages · /: search'
  function handleShortcuts(e: KeyboardEvent) {
    // never hijack typing in inputs
    const t = e.target as HTMLElement
    if (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT') return
    if (e.metaKey || e.ctrlKey || e.altKey) return
    const map: Record<string, Page> = { '1': 'overview', '2': 'library', '3': 'jobs', '4': 'config' }
    if (map[e.key]) {
      goto(map[e.key])
    } else if (e.key === '/') {
      e.preventDefault()
      goto('library')
      // the library page un-hides with the flush of the state change above;
      // a same-microtask focus targeted the still-hidden page and did nothing
      // (measured in happy-dom) — focus on the next frame, after layout
      requestAnimationFrame(() => document.querySelector<HTMLInputElement>('.search')?.focus())
    }
  }

  // ── job parameters (read-only facts, issue #331) ──
  // These are the RESIDENT APP's settings, not UI preferences: the VMAF
  // floor lives in config.json (quality.target_vmaf), the scan sources in
  // the running scan job's payload. The localStorage drafts (ms.paths,
  // ms.out, ms.vmaf, ms.workers) wrote values the app never used — a
  // control surface that controls nothing (issue #331; fixed mode's
  // workers were deleted with it, #329).
  let configVmaf = $state<number | null>(null)
  let targetVmaf = $derived(configVmaf ?? 96)
  let scanPaths = $state<string[]>([])
  let outputDir = $state('')

  $effect(() => {
    api
      .config()
      .then((c) => (configVmaf = c?.quality?.target_vmaf ?? null))
      .catch(() => {}) // the config strip (config_error on /api/status) reports why it is stale
  })

  // the scan sources: the latest scan/plan/encode job's payload paths (the
  // real roots the app works from), not a localStorage draft
  const latestScanJob = $derived(history.find((j) => j.kind === 'scan' && j.state === 'done'))
  $effect(() => {
    const paths = latestScanJob ? jobPaths(latestScanJob) : []
    if (paths.length > 0) scanPaths = paths
  })

  // movies inside any scan path (case-insensitive prefix) — used for the
  // bars blast-radius when the targets are the whole library
  const barsAffected = $derived(
    movies.filter((m) =>
      scanPaths.some((p) => m.path.toLowerCase().startsWith(p.toLowerCase()))
    ).length
  )


  // issue #633: the Overview's sparkline is gone, and with it the
  // resident-memory window that fed it — no panel shows the trend, so no
  // code accumulates one.

  // Hidden pages stay mounted so their in-memory state survives a tab
  // switch, but a hidden page must not re-render the full collection on
  // every poll (issue #661): with the busy fixture, the four hidden pages
  // were up to 31 192 of the 31 333 live nodes, and their re-render was the
  // 1 s+ busy tick on a page as small as Config. They receive stable empty
  // collections instead; the visible page gets the real ones in the same
  // update, so nothing shown changes.
  const NO_MOVIES: Movie[] = []
  const NO_JOBS: Job[] = []
  const NO_FAILURES: OpenFailure[] = []
  const NO_RETAINED: RetainedFile[] = []
  const NO_PATHS: string[] = []

  // ── refresh loop ──
  async function refresh() {
    try {
      const snap = await api.snapshot()
      status = snap.status
      if (snap.jobs !== null) history = snap.jobs // unchanged: keep the current array
      if (snap.failures !== null) fileFailures = snap.failures
      if (snap.library !== null) movies = snap.library // unchanged: keep the current array
      error = null
      needsToken = false
      lastOkAt = Date.now()
    } catch (e) {
      // a 401 is not an error to report: the server requires a token, so
      // the UI asks for one instead of showing a red strip (issue #36)
      if (isAuthFailure(e)) {
        needsToken = true
        tokenWrong = storedToken() !== null
        return
      }
      error = e instanceof Error ? e.message : String(e)
    }
  }

  /** Stores the pasted token and retries immediately (issue #36). */
  function submitToken() {
    storeToken(tokenInput.trim())
    tokenInput = ''
    needsToken = false
    tokenWrong = false
    // the stream is opened once: without this the first mount's tokenless
    // connection would never carry the new token (issue #629)
    resetEvents()
    connectEvents()
    void refresh()
  }

  /** Loads the retention ledger (issue #35). */
  async function loadRetained() {
    try {
      retainedFiles = await api.retained()
    } catch (e) {
      if (isAuthFailure(e)) needsToken = true
    }
  }

  // deep-link restore: a reload (or a new tab, or a bookmark) on
  // #/title/<path> re-opens the title as soon as the library arrives — the
  // path rides the URL, so no session state is consulted. The origin is
  // not knowable after a reload — library is the honest default, since a
  // fresh session has no page history to return to. openDetailFromJobs
  // presets the origin it wants ('jobs') before the library arrives.
  $effect(() => {
    if (detailPath && movies.length > 0) {
      const m = movies.find((mv) => mv.path === detailPath)
      if (m) {
        detailMovie = m
        detailFrom = pendingDetailFrom
      }
      detailPath = null
      pendingDetailFrom = 'library'
    }
  })

  // SC 4.1.3 (issue #636): the milestone announcements compare each poll's
  // job states against the last seen ones — a transition to a terminal
  // state writes one line; a percent tick (no state change) writes nothing
  $effect(() => {
    const next = new Map<number, string>()
    const lines: string[] = []
    for (const j of history) {
      if (j.id == null) continue
      next.set(j.id, j.state)
      const prev = seenJobStates.get(j.id)
      if (prev !== undefined && prev !== j.state) {
        const kind = kindWord(j.kind)
        if (j.state === 'done') lines.push(`${kind} job ${j.id} finished`)
        else if (j.state === 'failed') lines.push(`${kind} job ${j.id} failed${j.error ? ': ' + j.error : ''}`)
        else if (j.state === 'cancelled') lines.push(`${kind} job ${j.id} cancelled`)
        else if (j.state === 'interrupted') lines.push(`${kind} job ${j.id} was interrupted`)
      }
    }
    seenJobStates = next
    if (lines.length > 0) announcement = lines.join('; ')
  })

  // adaptive polling: one snapshot request per tick, fast while work runs,
  // relaxed when idle, slow while the tab is hidden
  let pollTimer: ReturnType<typeof setTimeout> | null = null
  async function poll() {
    await refresh()
    const busy = history.some((j) => j.state === 'queued' || j.state === 'running')
    const hidden = document.hidden
    schedule(busy ? POLL_ACTIVE : POLL_IDLE, hidden)
  }
  function schedule(interval: number, hidden: boolean) {
    pollTimer = setTimeout(poll, hidden ? POLL_HIDDEN : interval)
  }

  // ── the whole-library confirmation ──
  // This block is reserved shape: the dashboard renders no encode control
  // (issue #134 - it starts nothing; the resident app starts the backlog
  // and the watcher itself, PRODUCT.md's deployment model). The pattern
  // the DESIGN.md Do's and Don'ts section reserves ("Do gate irreversible
  // work behind a per-run confirmation", "Do brief the loudest verb") is
  // what a whole-library gate would wear if the product ever offers one.
  // Bar removal is not a choice any more (issue #128): every encode crops
  // the bars it finds, so there is nothing to arm.


  // retry, like the confirmation above, is reserved shape: the dashboard
  // renders no retry control (issue #134 — it starts nothing; a failed
  // job's row is its trail, and the terminal is the recovery path). The
  // pattern a retry would wear if the product ever offers one: re-enqueue
  // the job with ITS OWN scope and parameters (never the current form — a
  // failed single-movie encode must not become a whole-library run)
  // per-movie actions (encode/plan a single title from its page)
  // jobs → movie: a single-movie job row links to its title's detail page.
  // The movie must be in the snapshot's library (the detail page's props
  // come from it); when the library hasn't arrived yet, the deep-link
  // restore effect resolves it as soon as it does.
  function openDetailFromJobs(path: string) {
    const m = movies.find((mv) => mv.path === path)
    if (m) {
      openDetail(m, 'jobs')
    } else {
      // library not fetched yet (or movie absent from the snapshot): the
      // deep-link restore resolves it as soon as the library arrives —
      // the path rides the URL now, so the hash carries it directly
      pendingDetailFrom = 'jobs'
      detailPath = path
      location.hash = '/title/' + encodeURIComponent(path)
    }
  }

  let dismissed = $state<Set<number>>(new Set())
  // #602 stage rows are per-file detail rows, never the running-work owner:
  // the folder job carries the file model and must be the binding target.
  // During any encode/plan the stage row is newest, so without this filter
  // `runningJob` picks it and every surface renders "starting…" (issue #631).
  const runningJobs = $derived(
    history.filter(
      (j) =>
        (j.state === 'running' || j.state === 'queued') &&
        j.id !== null &&
        !dismissed.has(j.id) &&
        !isStageRow(j),
    ),
  )
  // failed work: the runs that failed as a whole, and every file whose last
  // failure nothing has settled (the server's list: a run that ends DONE does
  // not say that a file in it failed)
  let dismissedFiles = $state<Set<number>>(new Set())
  let dismissedOutcomes = $state<Set<string>>(new Set())
  const jobFailures = $derived(
    failedJobFiles(history, status?.roots ?? [], {
      failures: fileFailures.newest,
      library: movies,
    }),
  )
  const failures = $derived<OpenFailure[]>([
    ...failedRuns(history, status?.roots ?? [])
      .filter((job) => job.id !== null && !dismissed.has(job.id))
      .map((run) => ({ key: `run ${run.id}`, run, error: run.error ?? '' })),
    ...fileFailures.newest
      .filter((file) => !dismissedFiles.has(file.id))
      .map((file) => ({ key: `file ${file.id}`, file, error: file.error })),
    ...jobFailures
      .filter((outcome) => !dismissedOutcomes.has(outcome.key))
      .map((outcome) => ({ key: `job ${outcome.key}`, outcome, error: outcome.error })),
  ])
  /** Also the files the server does not name: only the newest have a row. */
  const failureCount = $derived(
    failures.filter((failure) => failure.run || failure.outcome).length +
      fileFailures.ids.filter((id) => !dismissedFiles.has(id)).length
  )
  /** Hides one failure, or all of them, until it fails again. */
  function dismissFailure(failure: OpenFailure | 'all') {
    const gone = failure === 'all' ? failures : [failure]
    const files = failure === 'all' ? fileFailures.ids : gone.flatMap((f) => f.file?.id ?? [])
    dismissed = new Set([...dismissed, ...gone.flatMap((f) => f.run?.id ?? [])])
    dismissedOutcomes = new Set([
      ...dismissedOutcomes,
      ...gone.flatMap((f) => (f.outcome ? [f.outcome.key] : [])),
    ])
    dismissedFiles = new Set([...dismissedFiles, ...files])
  }
  const runningJob = $derived(runningJobs.find((j) => j.state === 'running') ?? null)
  const runningProgress = $derived(runningJob !== null ? fileProgressFor(runningJob.id) : null)

  const missingMovies = $derived(movies.filter((m) => m.missing))

  onMount(() => {
    poll()
    connectEvents()
    void loadRetained()
    return () => {
      if (pollTimer !== null) clearTimeout(pollTimer)
    }
  })

  const savedTotalGb = $derived(
    // the server's per-title library delta + output-dir savings (#646);
    // reclaimedTotalBytes owns the #625/#647 guard so the stat card and the
    // category bars cannot disagree. The total intentionally differs from
    // /metrics' corroborated row sum on a multi-hop chain.
    reclaimedTotalBytes(movies) / 1024 ** 3
  )
  const measuredCount = $derived(movies.filter((m) => m.encode?.vmaf != null).length)
</script>

<svelte:window onkeydown={handleShortcuts} />

<!-- skip link: the first focusable element — keyboard users reach page
     content in one Tab instead of walking seven rail controls -->
<a class="skip-link" href="#main-content">SKIP TO CONTENT</a>

<!-- SC 4.1.3 (issue #636): one polite live region for the job milestones -->
<div class="sr-only" role="status">{announcement}</div>

<div class="console">
  <!-- ══ sidebar rail ══ -->
  <aside class="rail">
    <div class="brand">
      <h1>SHRINKRAY</h1>
      <p class="legend">LIBRARY CONSOLE</p>
    </div>
    <nav class="rail-nav" aria-label="Sections">
      {#each PAGES as p (p)}
        <button
          class="rail-item"
          class:active={page === p}
          aria-current={page === p ? 'page' : undefined}
          onclick={() => goto(p)}
        >
          <svg class="rail-icon" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">{@html PAGE_ICONS[p]}</svg>
          <span class="rail-label">{PAGE_LABELS[p]}</span>
          {#if p === 'overview' && showCounts && failureCount > 0}<span class="rail-badge bad mono">{failureCount}</span>{/if}
          {#if p === 'library' && showCounts}<span class="rail-badge mono">{movies.length}</span>{/if}
          {#if p === 'jobs' && showCounts && runningJobs.length > 0}<span class="rail-badge warn mono" title={queueLabel(runningJobs.length)} aria-label={queueLabel(runningJobs.length)}>{runningJobs.length}</span>{/if}
          {#if p === 'retained' && showCounts && retainedFiles.filter((f) => f.present).length > 0}<span class="rail-badge warn mono">
            {retainedFiles.filter((f) => f.present).length}
          </span>{/if}
        </button>
      {/each}
    </nav>
    <div class="rail-foot">
      <button class="theme-toggle legend" onclick={() => (theme = theme === 'dark' ? 'light' : 'dark')}
        aria-label={theme === 'dark' ? 'Switch to the light working bench' : 'Switch to the dark cinema ground'}
        title={theme === 'dark' ? 'Switch to the light working bench' : 'Switch to the dark cinema ground'}>
        {theme === 'dark' ? '◐ DARK' : '◑ LIGHT'}
      </button>
      {#if showCounts}
        <span class="legend watcher" class:on={connectionState === 'live' && status?.watcher === 'running'}
          title={connectionState === 'live' ? (status?.watcher === 'running' ? 'The background watcher is running' : (status?.watcher_error ?? 'The background watcher is stopped')) : 'The watcher state is unknown: the data is not current'}>
          {connectionState === 'live' ? (status?.watcher === 'running' ? '● WATCHER' : '○ WATCHER') : '? WATCHER'}
        </span>
        <span class="legend worker" class:on={connectionState === 'live' && status?.worker === 'running'}
          title={connectionState === 'live' ? (status?.worker === 'running' ? 'The job worker is running' : (status?.worker_error ?? 'The job worker is stopped')) : 'The worker state is unknown: the data is not current'}>
          {connectionState === 'live' ? (status?.worker === 'running' ? '● WORKER' : '○ WORKER') : '? WORKER'}
        </span>
      {/if}
      <span class="legend freshness" class:stale={connectionState === 'stale'} class:live={connectionState === 'live'}>
        {freshnessText(connectionState, lastOkAt, clock)}
      </span>
      <span class="legend shortcut-hint mono">{SHORTCUT_LEGEND}</span>
    </div>
  </aside>

  <!-- ══ main column ══ -->
  <main class="main" id="main-content" tabindex="-1">
    {#if connectionState === 'locked'}
      <div class="unlock">
        <form
          class="mono"
          onsubmit={(e) => {
            e.preventDefault()
            submitToken()
          }}>
          <h2>ShrinkRay needs a token</h2>
          <p class="dim">
            The dashboard reads the token the server was started with — <code>/data/token</code> in the container, or
            <code>$SHRINKRAY_TOKEN</code>.
          </p>
          <label for="token-input">Token</label>
          <input
            id="token-input"
            type="password"
            bind:value={tokenInput}
            autocomplete="current-password"
            placeholder="paste the token"
            aria-describedby={tokenWrong ? 'token-wrong' : undefined}
          />
          {#if tokenWrong}
            <p class="unlock-wrong" id="token-wrong" role="status">That token was refused — check /data/token.</p>
          {/if}
          <button type="submit">Unlock</button>
        </form>
      </div>
    {:else if connectionState === 'loading'}
      <div class="loading mono dim">Loading library…</div>
    {:else}
      {#if connectionState === 'stale'}
        <div class="api-notice mono" role="status">
          {staleReason}
          <span class="dim"> {freshnessText(connectionState, lastOkAt, clock)}</span>
          <details>
            <summary>Details</summary>
            <pre class="mono">{error ?? 'no response'}</pre>
          </details>
        </div>
      {/if}
    {#if status?.worker_error}
      <!-- not dismissible: it clears on the worker's next app restart (issue
        #649): a dead worker means nothing runs - the first thing to see -->
      <div class="api-error mono" role="alert">{status.worker_error}</div>
    {/if}
    {#if status?.config_error}
      <!-- not dismissible: it clears once the file is fixed (issue #247) -->
      <div class="api-error mono" role="alert">{status.config_error}</div>
    {/if}
    {#if status?.watcher_error}
      <!-- not dismissible: it clears when the watcher starts (issue #648) -->
      <div class="api-error mono" role="alert">{status.watcher_error}</div>
    {/if}
    {#if status?.encode_window === 'closed'}
      <!-- read-only: the window is set in config.json (issue #434) -->
      <div class="api-notice mono" role="status">Outside the encode window — no new file starts</div>
    {/if}
    {#if status?.paused}
      <!-- read-only: pausing and resuming happen in the terminal (issue #250) -->
      <div class="api-notice mono" role="status">Paused — no new file starts: {status.paused}</div>
    {/if}
    {#if error && connectionState !== 'stale'}
      <div class="api-error mono" role="alert">
        {error}
        <button class="dismiss" onclick={() => (error = null)} aria-label="Dismiss error">✕</button>
      </div>
    {/if}
    {#if notice}
      <div class="api-notice mono">
        {notice}
        <button class="dismiss" onclick={() => (notice = null)} aria-label="Dismiss note">✕</button>
      </div>
    {/if}

    {#if detailMovie}
      <TitlePage
        movie={movies.find((m) => m.path === detailMovie?.path) ?? detailMovie}
        {targetVmaf}
        allJobs={history}
        failures={fileFailures.newest}
        {moreFailures}
        {runningProgress}
        stale={connectionState === 'stale'}
        revealAvailable={status?.reveal_available ?? false}
        retainedFiles={retainedFiles}
        onback={closeDetail}
        backTo={detailFrom}
      />
    {:else}
      <div class="pages" class:hidden={page !== 'overview'}>
        <OverviewPage
          movies={page === 'overview' ? movies : NO_MOVIES}
          history={page === 'overview' ? history : NO_JOBS}
          {status}
          {targetVmaf}
          savedTotalGb={page === 'overview' ? savedTotalGb : 0}
          measuredCount={page === 'overview' ? measuredCount : 0}
          missingMovies={page === 'overview' ? missingMovies : NO_MOVIES}
          runningJobs={page === 'overview' ? runningJobs : NO_JOBS}
          runningProgress={page === 'overview' ? runningProgress : null}
          failures={page === 'overview' ? failures : NO_FAILURES}
          {failureCount}
          scanPaths={page === 'overview' ? scanPaths : NO_PATHS}
          outputDir={page === 'overview' ? outputDir : ''}
          retainedFiles={page === 'overview' ? retainedFiles : NO_RETAINED}
          stale={connectionState === 'stale'}
          ondismiss={dismissFailure}
          ongoto={goto}
          onopenmovie={(m) => openDetail(m, 'overview')}
        />
      </div>
      <div class="pages" class:hidden={page !== 'library'}>
        <LibraryPage
          movies={page === 'library' ? movies : NO_MOVIES}
          jobs={page === 'library' ? history : NO_JOBS}
          failures={fileFailures.newest}
          {moreFailures}
          {targetVmaf}
          runningProgress={page === 'library' ? runningProgress : null}
          {libraryHash}
          onopenmovie={(m) => openDetail(m, 'library')}
          onviewstate={applyLibraryView}
          stale={connectionState === 'stale'}
        />
      </div>
      <div class="pages" class:hidden={page !== 'jobs'}>
        <JobsPage
          history={page === 'jobs' ? history : NO_JOBS}
          movies={page === 'jobs' ? movies : NO_MOVIES}
          recent={page === 'jobs' ? (status?.recent_encodes ?? []) : []}
          {targetVmaf}
          stale={connectionState === 'stale'}
          onopenMovie={(p) => openDetailFromJobs(p)}
          focusJobId={page === 'jobs' ? focusJobId : null}
        />
      </div>
      <div class="pages" class:hidden={page !== 'retained'}>
        <RetainedPage
          files={page === 'retained' ? retainedFiles : NO_RETAINED}
          onrecover={() => void loadRetained()}
        />
      </div>
      <div class="pages" class:hidden={page !== 'config'}>
        <ConfigPage
          scanPaths={page === 'config' ? scanPaths : NO_PATHS}
          outputDir={page === 'config' ? outputDir : ''}
          {targetVmaf}
        />
      </div>
    {/if}
    {/if}
  </main>
</div>

<style>
  /* the screen-reader live region: visible to AT, invisible to the eye
     (SC 4.1.3, issue #636) */
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    margin: -1px;
    padding: 0;
    overflow: hidden;
    clip: rect(0 0 0 0);
    white-space: nowrap;
    border: 0;
  }
  /* skip link: invisible until keyboard-focused, then a console-styled
     jump label over the content */
  .skip-link {
    position: fixed;
    top: -48px;
    left: 190px;
    z-index: 100;
    padding: 8px 14px;
    background: var(--panel-active);
    border: 1px solid var(--teal);
    border-radius: var(--radius);
    color: var(--teal-ink);
    font-size: var(--fs-legend);
    letter-spacing: var(--track-legend);
    text-decoration: none;
    transition: top 0.1s ease;
  }
  @media (prefers-reduced-motion: reduce) {
    .skip-link { transition: none; }
  }
  .skip-link:focus-visible {
    top: 10px;
  }

  .console {
    display: flex;
    min-height: 100vh;
    background: var(--ground);
    color: var(--ink);
    font-size: var(--fs-body);
  }

  /* ══ sidebar rail ══ */
  .rail {
    width: 190px;
    flex-shrink: 0;
    background: var(--rail);
    border-right: 1px solid var(--seam);
    display: flex;
    flex-direction: column;
    padding: 18px 12px;
    gap: 20px;
    position: sticky;
    top: 0;
    height: 100vh;
  }
  .brand h1 {
    font-size: 16px;
    font-weight: 700;
    letter-spacing: 3px;
  }
  .brand .legend { margin-top: 2px; }
  .rail-nav {
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .rail-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    background: transparent;
    border: none;
    border-radius: var(--radius);
    color: var(--ink-dim);
    padding: 7px 12px;
    cursor: pointer;
    font-size: 13px;
    font-weight: 500;
    text-align: left;
  }
  .rail-item:hover { color: var(--ink); background: var(--panel); }
  .rail-item.active {
    color: var(--ink);
    background: var(--panel-active);
  }
  /* the tab bar's glyphs: desktop rail reads text-only, the phone bar pairs
     each label with its icon (issue #636) */
  .rail-icon {
    display: none;
    width: 18px;
    height: 18px;
    flex: none;
  }
  .rail-badge {
    font-size: 10.5px;
    color: var(--ink-dim);
  }
  .rail-badge.warn { color: var(--amber); }
  .rail-badge.bad { color: var(--red); }
  .rail-foot {
    margin-top: auto;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .theme-toggle, .watcher, .worker {
    background: transparent;
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    color: var(--ink-dim);
    padding: 5px 10px;
    cursor: pointer;
    text-align: left;
    /* a11y pass: interactive controls read at data size and carry a
       24px-minimum hit target */
    font-size: var(--fs-data);
    min-height: 24px;
  }
  .theme-toggle:hover { color: var(--ink); border-color: var(--ink-dim); }
  .watcher.on, .worker.on { color: var(--teal-ink); border-color: var(--teal); }
  .watcher:not(.on):hover, .worker:not(.on):hover { color: var(--ink); }
  /* the keyboard legend: shortcuts exist since always — this line makes
     them discoverable without an overlay or a help page */
  .shortcut-hint {
    border: none;
    color: var(--ink-faint);
    padding: 0 2px;
    font-size: 9.5px;
    letter-spacing: 0.3px;
    white-space: nowrap;
  }

  /* ══ main column ══ */
  .main {
    flex: 1;
    min-width: 0;
    padding: 20px 26px 40px;
    display: flex;
    flex-direction: column;
    gap: 14px;
    max-width: 1500px;
  }
  /* skip-link target: focusable via the link, never Tab-stops on it */
  .main:focus {
    outline: none;
  }
  .main:focus-visible {
    outline: 1px solid var(--teal);
    outline-offset: -1px;
  }
  /* pages stay mounted (state survives tab switches); only one visible */
  .pages { display: flex; flex-direction: column; gap: 14px; min-height: 0; }
  .pages.hidden { display: none; }

  .api-error {
    border: 1px solid var(--red);
    color: var(--red);
    background: repeating-linear-gradient(45deg, rgba(242, 114, 101, 0.06) 0 4px, transparent 4px 8px), var(--panel);
    padding: 8px 14px;
    border-radius: var(--radius);
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    word-break: break-word;
  }
  /* the quiet sibling: same geometry, no red — informational feedback
     ("already queued", "select at least one") never wears failure red */
  .api-notice {
    border: 1px solid var(--seam);
    color: var(--ink-dim);
    background: var(--panel);
    padding: 8px 14px;
    border-radius: var(--radius);
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
  }
  .api-notice .dismiss { color: var(--ink-dim); }
  .dismiss {
    background: transparent;
    border: none;
    color: var(--red);
    cursor: pointer;
    font-size: 12px;
    /* SC 2.5.8: a pointer target, however small its glyph */
    min-width: 24px;
    min-height: 24px;
  }

  @media (max-width: 900px) {
    /* the rail becomes a bottom tab bar: thumb reach and one-tap switching fit a
       status app, and every item is reachable at 320 px instead of scrolling
       sideways inside the rail (issue #636) */
    .console { flex-direction: column-reverse; }
    .rail {
      width: 100%;
      height: auto;
      position: sticky;
      bottom: 0;
      z-index: 20;
      /* the tab row sits at the very bottom edge — thumb reach — and the
         status foot above it */
      flex-direction: column-reverse;
      gap: 6px;
      padding: 6px 8px calc(6px + env(safe-area-inset-bottom));
      border-right: none;
      border-top: 1px solid var(--seam);
    }
    .brand { display: none; }
    .rail-nav {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 2px;
      overflow: visible;
    }
    .rail-item {
      justify-content: center;
      /* SC 2.5.8: the tab bar is the phone's primary touch surface */
      min-height: 44px;
      padding: 6px 2px;
      white-space: normal;
      text-align: center;
      font-size: 10px;
      letter-spacing: 0.04em;
      flex-direction: column;
      gap: 2px;
    }
    .rail-icon { display: block; }
    .rail-item.active {
      /* more than colour: the teal inset rule, the raised ground, and the
         label's weight step (10px -> 600) mark the active tab (issue #636) */
      background: var(--panel-active);
      box-shadow: inset 0 2px 0 var(--teal);
      font-weight: 600;
    }
    .rail-badge { position: absolute; top: 3px; right: 4px; }
    .rail-item { position: relative; }
    .rail-foot {
      margin-top: 0;
      flex-direction: row;
      flex-wrap: wrap;
      row-gap: 4px;
      justify-content: space-between;
      padding: 0;
      border-top: none;
      gap: 8px;
    }
    .rail-foot .theme-toggle { min-height: 44px; }
    /* the freshness line is long and grows with the age ("Updated 27 s ago ·
       reconnecting…"): on its own row it cannot push the bar past the viewport
       (issue #636 review) */
    .rail-foot .freshness {
      flex: 0 0 100%;
      margin-left: 0;
      text-align: right;
      white-space: normal;
    }
    .rail-foot .shortcut-hint { display: none; }
    .main { padding: 14px 12px 20px; flex: 1; }
    /* the margin belongs to the element that scrolls into view, not to the
       container: on .main it changed nothing and a tabbed-to button still landed
       fully behind the sticky bar (issue #636 review). The bar is ~130px tall
       with its 44px tabs, so the margin covers it. */
    :global(.main :is(button, a, input, select, textarea, summary)) {
      scroll-margin-bottom: 132px;
    }
  }

  /* a keyboard legend is meaningless without a keyboard (issue #636) */
  @media (hover: none) {
    .shortcut-hint { display: none; }
  }

  /* prose keeps a readable measure on a very wide screen (issue #636) */
  @media (min-width: 1800px) {
    .main { padding: 24px 32px; }
    :global(.page-header .desc) { max-width: 75ch; }
  }
  .unlock {
    max-width: 460px;
    margin: 14vh auto 0;
    padding: 26px;
    border: 1px solid var(--row-line);
    border-radius: 4px;
    background: var(--panel);
  }
  .unlock h2 { margin: 0 0 10px; font-size: 15px; font-weight: 600; }
  .unlock p { margin: 0 0 14px; font-size: 12px; line-height: 1.55; }
  .unlock label {
    display: block;
    margin-bottom: 6px;
    font-size: 10.5px;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--ink-dim);
  }
  .unlock input {
    width: 100%;
    margin-bottom: 12px;
    /* the design system's input voice (seam fill, control boundary — the
       boundary is what identifies the field, SC 1.4.11) */
    background: var(--panel-raised);
    border: 1px solid var(--control-border);
    border-radius: var(--radius);
    padding: 6px 12px;
  }
  .unlock button { padding: 6px 16px; }
  .unlock-wrong { color: var(--red); margin: 0 0 12px; font-size: 11px; }
  .loading { padding: 14vh 0; text-align: center; font-size: 12px; }
  .freshness { margin-left: auto; }
  /* --ok, not a --green that never existed (the live colour silently fell
     back to inherited ink — spotted in the #636 audit) */
  .freshness.live { color: var(--ok); }
  .freshness.stale { color: var(--amber); }
</style>
