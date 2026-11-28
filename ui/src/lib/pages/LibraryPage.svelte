<script lang="ts">
  import { isFailedOutcome, jobPaths, type Job, type JobOutcome, type Movie } from '../api'
  import { bytes, crf, savedPercent, vmaf } from '../format'
  import {
    LIBRARY_CHIPS,
    LIBRARY_PAGE_SIZE,
    STATUS_CHIP_CLASS,
    STATUS_SORT_RANK,
    STATUS_TONE_CLASS,
    libraryStatus,
    libraryTotals,
    libraryViewHash,
    parseLibraryView,
    savingBytes,
    type LibrarySortKey,
    type LibraryStatus,
    type LibraryStatusKey,
    type LibraryView,
    type StatusFilter,
  } from '../libraryStatus'
  import type { FileProgressView } from '../progress.svelte'
  import EmptyState from '../components/EmptyState.svelte'
  import FileName from '../components/FileName.svelte'
  import PageHeader from '../components/PageHeader.svelte'
  import WorkProgress from '../components/WorkProgress.svelte'

  let {
    movies,
    jobs = [],
    targetVmaf,
    runningProgress = null,
    libraryHash = '#/library',
    onopenmovie,
    onviewstate,
    stale = false,
  }: {
    movies: Movie[]
    /** The job trail, for the failed per-movie outcomes (isFailedOutcome,
     * issue #665) and the queue (a queued job on this path reads "Queued"). */
    jobs?: Job[]
    targetVmaf: number
    runningProgress?: FileProgressView | null
    /** The library's current hash: the seed the view restores from on
     * mount, and — while the page stays mounted — the adoption signal for
     * a hash that arrives from outside this page (a bookmark click, a
     * pasted link, back/forward). */
    libraryHash?: string
    onopenmovie: (movie: Movie) => void
    /** The shell mirrors the view into the URL hash (shareable, restorable
     * on load — issue #634's requirement 3). */
    onviewstate?: (hash: string) => void
    /** The shell's data is no longer current: a live-looking chip would claim
     * a progress nothing is measuring (issue #629). */
    stale?: boolean
  } = $props()

  // ── view state: status chip, search, folder, sort, page — one object,
  // restored from and mirrored into the library's hash ──
  // seeded from the hash on mount; while mounted, a hash that arrives from
  // OUTSIDE this page (a bookmark click, a pasted link, back/forward) is
  // adopted by the effect below — a hash this page emitted itself is the
  // mirror's echo and must not clobber the operator's live view
  // svelte-ignore state_referenced_locally
  let view = $state<LibraryView>(parseLibraryView(libraryHash))
  /** The hash this page last emitted: a prop carrying it is the mirror's
   * echo, never an external navigation. */
  // svelte-ignore state_referenced_locally -- the capture of the initial
  // view's hash is the seed the adoption guard compares against first
  let lastEmitted = libraryViewHash(view)

  $effect(() => {
    const hash = libraryViewHash(view)
    lastEmitted = hash
    onviewstate?.(hash)
  })

  $effect(() => {
    const incoming = libraryHash
    if (incoming === lastEmitted) return
    if (!incoming.startsWith('#/library')) return
    view = parseLibraryView(incoming)
  })

  function setStatus(key: StatusFilter) {
    view.status = key
    view.page = 1
  }
  function setSort(key: LibrarySortKey) {
    if (view.sort === key) view.asc = !view.asc
    else {
      view.sort = key
      view.asc = true
    }
    view.page = 1
  }

  // ── per-title status: one derivation, read by the cells, the chips and
  // the totals, so the three can never disagree ──
  const normPath = (p: string): string => p.replace(/[\\/]+/g, '/').toLowerCase()
  // the queue's line order is creation order (the job id): a queued job's
  // position is 1 + the queued jobs created before it — the trail's
  // newest-first order cannot carry it
  const queuedPositions = $derived.by(() => {
    const map = new Map<string, number>()
    const queued = jobs.filter((j) => j.state === 'queued' && j.id != null)
    ;[...queued]
      .sort((a, b) => (a.id as number) - (b.id as number))
      .forEach((j, i) => {
        for (const p of jobPaths(j)) {
          const key = normPath(p)
          if (!map.has(key)) map.set(key, i + 1)
        }
      })
    return map
  })

  // the newest outcome per title name decides whether a failure still
  // reads: the trail is newest-first, so the first hit per name is the
  // newest (issue #665) — a title that failed once and was later encoded
  // or skipped shows its real state, not the superseded failure
  const failedReasons = $derived.by(() => {
    const newest = new Map<string, { failed: boolean; reason: string }>()
    for (const job of jobs) {
      if (job.kind !== 'encode' && job.kind !== 'plan') continue
      const r = job.result as { outcomes?: JobOutcome[]; plans?: JobOutcome[] } | null
      const list = job.kind === 'encode' ? r?.outcomes : r?.plans
      if (!list) continue
      for (const o of list) {
        if (newest.has(o.movie)) continue
        newest.set(o.movie, {
          failed: isFailedOutcome(o),
          reason: o.error ?? o.reason ?? 'the encode failed',
        })
      }
    }
    const map = new Map<string, string>()
    for (const [name, o] of newest) if (o.failed) map.set(name, o.reason)
    return map
  })

  const statuses = $derived.by(() => {
    const map = new Map<string, LibraryStatus>()
    const running = runningProgress
    for (const m of movies) {
      map.set(
        m.path,
        libraryStatus(m, {
          runningHere: running?.path != null && running.path === m.path,
          runningStage: running?.stage ?? null,
          queuedHere: queuedPositions.has(normPath(m.path)),
          queuedPosition: queuedPositions.get(normPath(m.path)) ?? null,
          failedReason: failedReasons.get(m.name) ?? null,
        }),
      )
    }
    return map
  })

  const statusOf = (m: Movie): LibraryStatus =>
    statuses.get(m.path) ?? libraryStatus(m)

  const categories = $derived([...new Set(movies.map((m) => m.category))].sort())

  // search + folder first, so a chip's count never lies about what it
  // selects alongside the other filters (the search answers "which title is
  // this?" across the identifying fields — name, folder and path)
  const searched = $derived.by(() => {
    const q = view.query.trim().toLowerCase()
    return movies.filter((m) => {
      if (view.folder != null && m.category !== view.folder) return false
      if (
        q &&
        !m.name.toLowerCase().includes(q) &&
        !m.category.toLowerCase().includes(q) &&
        !m.path.toLowerCase().includes(q)
      )
        return false
      return true
    })
  })

  const keyCounts = $derived.by(() => {
    const counts = new Map<LibraryStatusKey, number>()
    for (const m of searched) {
      const k = statusOf(m).key
      counts.set(k, (counts.get(k) ?? 0) + 1)
    }
    return counts
  })
  const chipCount = (chip: (typeof LIBRARY_CHIPS)[number]): number =>
    chip.key === 'all'
      ? searched.length
      : chip.keys.reduce((sum, k) => sum + (keyCounts.get(k) ?? 0), 0)

  const filtered = $derived.by(() => {
    const chip = LIBRARY_CHIPS.find((c) => c.key === view.status) ?? LIBRARY_CHIPS[0]
    const list = searched.filter((m) => chip.keys.includes(statusOf(m).key))
    const dir = view.asc ? 1 : -1
    list.sort((a, b): number => {
      switch (view.sort) {
        case 'file':
          return a.name.localeCompare(b.name) * dir
        case 'status':
          return (
            (STATUS_SORT_RANK[statusOf(a).key] - STATUS_SORT_RANK[statusOf(b).key]) * dir ||
            a.name.localeCompare(b.name)
          )
        case 'size':
          return ((a.size ?? 0) - (b.size ?? 0)) * dir
        case 'saving':
          return (savingBytes(a, statusOf(a)) - savingBytes(b, statusOf(b))) * dir
        case 'quality':
          return ((a.encode?.vmaf ?? -1) - (b.encode?.vmaf ?? -1)) * dir
      }
    })
    return list
  })

  // totals over the WHOLE filtered set, never the page slice (issue #634):
  // skipped, discarded and failed rows hold no saving and are excluded
  const totals = $derived(libraryTotals(filtered, statusOf))

  // ── pagination: 100 rows per page (the recorded scale decision — no new
  // dependency); filters, counts and totals span the whole set ──
  const pageCount = $derived(Math.max(1, Math.ceil(filtered.length / LIBRARY_PAGE_SIZE)))
  const page = $derived(Math.min(view.page, pageCount))
  const pageRows = $derived(filtered.slice((page - 1) * LIBRARY_PAGE_SIZE, page * LIBRARY_PAGE_SIZE))
  const rangeText = $derived(
    filtered.length === 0
      ? ''
      : `${(page - 1) * LIBRARY_PAGE_SIZE + 1}–${Math.min(page * LIBRARY_PAGE_SIZE, filtered.length)} of ${filtered.length}`,
  )
  function gotoPage(next: number) {
    view.page = Math.min(Math.max(1, next), pageCount)
  }
  // prev/next on the keyboard, from the pager itself
  function pagerKeys(e: KeyboardEvent) {
    if (e.key === 'ArrowLeft' && page > 1) {
      e.preventDefault()
      gotoPage(page - 1)
    } else if (e.key === 'ArrowRight' && page < pageCount) {
      e.preventDefault()
      gotoPage(page + 1)
    }
  }

  function sortMark(key: LibrarySortKey): string {
    if (view.sort !== key) return ''
    return view.asc ? ' ▲' : ' ▼'
  }
  function ariaSort(key: LibrarySortKey): 'ascending' | 'descending' | 'none' {
    if (view.sort !== key) return 'none'
    return view.asc ? 'ascending' : 'descending'
  }
</script>

<div class="page page-in">
  <PageHeader title="Library" description={`${filtered.length} of ${movies.length} titles · target VMAF ${targetVmaf}`} />

  <!-- ══ status chips with live counts (issue #634): the one filter the
       Status column reads back; the Skipped chip groups the three states
       that hold no saving ══ -->
  <div class="chips" role="group" aria-label="Filter by status">
    {#each LIBRARY_CHIPS as chip (chip.key)}
      <button
        class="chip-btn"
        class:active={view.status === chip.key}
        aria-pressed={view.status === chip.key}
        onclick={() => setStatus(chip.key)}
      >
        {chip.label}
        <span class="count mono">{chipCount(chip)}</span>
      </button>
    {/each}
  </div>

  <!-- ══ toolbar: search + the labelled folder filter ('Category' left the
       vocabulary — the recorded decision on #634; the column with it) ══ -->
  <div class="toolbar">
    <input
      class="search mono"
      type="search"
      placeholder="search files · folders · paths…"
      bind:value={view.query}
      oninput={() => (view.page = 1)}
      aria-label="Search files, folders and paths"
    />
    <label class="legend" for="folder-filter">Folder</label>
    <select
      id="folder-filter"
      class="folder mono"
      bind:value={view.folder}
      onchange={() => (view.page = 1)}
      aria-label="Filter by folder"
    >
      <option value={null}>All folders ({movies.length})</option>
      {#each categories as cat (cat)}
        <option value={cat}>{cat} ({movies.filter((m) => m.category === cat).length})</option>
      {/each}
    </select>
  </div>

  <!-- ══ totals for the current filter (issue #634): realised and predicted
       savings over the WHOLE set. Skipped, discarded and failed rows hold
       no saving and are excluded from every sum (test-pinned). ══ -->
  <div class="totals mono">
    <span class="t-item"><span class="legend">titles</span> {filtered.length}</span>
    <span class="t-item"><span class="legend">size now</span> {bytes(totals.size)}</span>
    <span class="t-item"><span class="legend">saved</span> {bytes(totals.realised)}</span>
    {#if totals.predicted > 0}
      <span class="t-item predict"><span class="legend">predicted</span> ≈ {bytes(totals.predicted)} more if the plan holds</span>
    {/if}
  </div>

  <!-- ══ the catalog: File (free width), Status, Size now, Saving, Quality ══ -->
  <div class="table-wrap">
    <div
      class="lib-table"
      role="table"
      aria-label="The library catalog: one row per file with its status, size and savings."
    >
      <div class="lib-head" role="rowgroup">
        <div class="lib-row" role="row">
          <div class="lib-cell" role="columnheader" aria-label="File" aria-sort={ariaSort('file')}>
            <button class="sort legend" onclick={() => setSort('file')} aria-pressed={view.sort === 'file'}>File{sortMark('file')}</button>
          </div>
          <div class="lib-cell" role="columnheader" aria-label="Status" aria-sort={ariaSort('status')}>
            <button class="sort legend" onclick={() => setSort('status')} aria-pressed={view.sort === 'status'}>Status{sortMark('status')}</button>
          </div>
          <div class="lib-cell num" role="columnheader" aria-label="Size now" aria-sort={ariaSort('size')}>
            <button class="sort legend" onclick={() => setSort('size')} aria-pressed={view.sort === 'size'}>Size now{sortMark('size')}</button>
          </div>
          <div class="lib-cell num" role="columnheader" aria-label="Saving" aria-sort={ariaSort('saving')}>
            <button class="sort legend" onclick={() => setSort('saving')} aria-pressed={view.sort === 'saving'}>Saving{sortMark('saving')}</button>
          </div>
          <div class="lib-cell num" role="columnheader" aria-sort={ariaSort('quality')}>
            <button
              class="sort legend"
              onclick={() => setSort('quality')}
              aria-pressed={view.sort === 'quality'}
              title="Measured visual quality, 0–100; target {targetVmaf}"
            >Quality{sortMark('quality')}</button>
          </div>
        </div>
      </div>
      <div class="lib-body" role="rowgroup">
        {#each pageRows as movie (movie.path)}
          {@const status = statusOf(movie)}
          {@const runningHere = runningProgress?.path === movie.path}
          <!-- the row is the mouse convenience; the file link below is the
               accessible path (focusable, Enter, middle-click, copy-link),
               so the row itself takes no tab stop -->
          <!-- svelte-ignore a11y_click_events_have_key_events, a11y_interactive_supports_focus -->
          <div class="lib-row" role="row" class:in-work={runningHere} onclick={() => onopenmovie(movie)}>
            <div class="lib-cell c-file" role="cell" data-label="File">
              <!-- the row is the click target; the link is the accessible
                   path (middle-click, copy-link, Enter) -->
              <a
                class="file-link"
                href={`#/movie/${encodeURIComponent(movie.path)}`}
                onclick={(e) => e.stopPropagation()}
                title="Open the title's page"
              >
                <FileName path={movie.path} />
              </a>
              {#if movie.hdr}<span class="mono hdr" title="High dynamic range source">HDR</span>{/if}
              {#if (movie.encode?.generation ?? 1) >= 2 && movie.encode?.generation != null}<span class="mono gen-badge" title="Generation {movie.encode.generation}: this file is itself the output of a previous encode">GEN {movie.encode.generation}</span>{/if}
            </div>
            <div class="lib-cell c-status" role="cell" data-label="Status">
              {#if runningHere}
                <WorkProgress progress={runningProgress} {stale} />
              {:else if status.key === 'untouched'}
                <!-- bare swatch: the default state must not out-shout the
                     states that need action (354 identical chips would) -->
                <span class="chip untouched bare-swatch" role="img" aria-label="Status: not yet decided" title="Not yet decided"></span>
              {:else}
                <span class="chip {STATUS_CHIP_CLASS[status.key]}" title={status.detail}>
                  <span class="swatch" aria-hidden="true"></span>
                  <span class="status-text {STATUS_TONE_CLASS[status.key]}">{status.text}</span>
                </span>
              {/if}
            </div>
            <div class="lib-cell mono num c-size" role="cell" data-label="Size now">{bytes(movie.size)}</div>
            <div class="lib-cell mono num c-saving" role="cell" data-label="Saving">
              {#if status.key === 'encoded' && movie.encode}
                {@const saved = savedPercent(movie.encode.saved_percent)}
                <span class={saved.grew ? 'bad' : 'ok'}>{saved.text}</span>
              {:else if status.key === 'planned' && movie.plan && movie.size != null && movie.plan.estimated_size != null}
                {@const pct = savedPercent(((movie.size - movie.plan.estimated_size) / movie.size) * 100)}
                <span class="ok" title="the plan's prediction — the encode measures it">≈ {pct.text}</span>
              {:else}
                —
              {/if}
            </div>
            <div class="lib-cell mono num c-quality" role="cell" data-label="Quality" class:measured={movie.encode?.vmaf != null}>
              {vmaf(movie.encode?.vmaf, targetVmaf)}
            </div>
          </div>
        {:else}
          {#if movies.length === 0}
            <div class="lib-row" role="row">
              <div class="lib-cell empty-cell" role="cell"><EmptyState title="Nothing scanned yet" hint="the resident app's scan fills this library on its own" /></div>
            </div>
          {:else}
            <div class="lib-row" role="row">
              <div class="lib-cell empty-cell" role="cell"><EmptyState title="No titles match" hint="adjust the search or clear a filter" /></div>
            </div>
          {/if}
        {/each}
      </div>
    </div>
  </div>

  <!-- ══ pager: 100 per page, the visible count, prev/next (+ arrow keys) ══ -->
  {#if filtered.length > 0}
    <!-- the arrow keys are a convenience beside the two buttons (the
         accessible path); the nav itself is not a tab stop -->
    <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
    <nav class="pager mono" aria-label="Library pages" onkeydown={pagerKeys}>
      <button class="act" onclick={() => gotoPage(page - 1)} disabled={page <= 1} aria-label="Previous page">◀ PREV</button>
      <span class="range">{rangeText}</span>
      <button class="act" onclick={() => gotoPage(page + 1)} disabled={page >= pageCount} aria-label="Next page">NEXT ▶</button>
    </nav>
  {/if}
</div>

<style>
  .page { display: flex; flex-direction: column; gap: 12px; min-height: 0; }
  .dim { color: var(--ink-dim); }
  .bad { color: var(--red); }
  .ok { color: var(--teal-ink); }
  .measured { color: var(--teal-ink); font-weight: 600; }

  /* ── status chips ── */
  .chips {
    display: flex;
    gap: 6px;
    align-items: center;
    flex-wrap: wrap;
  }
  .chip-btn {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    background: var(--panel);
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    color: var(--ink-dim);
    padding: 4px 10px;
    cursor: pointer;
    font-size: var(--fs-data);
    min-height: 24px;
  }
  .chip-btn:hover { color: var(--ink); border-color: var(--ink-dim); }
  .chip-btn.active {
    color: var(--ink);
    background: var(--panel-active);
    border-color: var(--teal);
  }
  .chip-btn .count { color: var(--ink-faint); font-size: 10.5px; }
  .chip-btn.active .count { color: var(--teal-ink); }

  /* ── toolbar ── */
  .toolbar {
    display: flex;
    gap: 8px;
    align-items: center;
    flex-wrap: wrap;
  }
  .search {
    flex: 0 1 260px;
    background: var(--panel);
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    color: var(--ink);
    padding: 6px 12px;
  }
  .search:focus { border-color: var(--teal); outline: none; }
  .folder {
    background: var(--panel);
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    color: var(--ink);
    padding: 6px 10px;
    max-width: 260px;
  }

  /* ── totals bar ── */
  .totals {
    display: flex;
    gap: 18px;
    align-items: baseline;
    flex-wrap: wrap;
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    background: var(--panel);
    padding: 8px 14px;
  }
  .t-item .legend { margin-right: 6px; }
  .t-item.predict { color: var(--teal-ink); }

  /* ── pager ── */
  .pager {
    display: flex;
    gap: 12px;
    align-items: center;
    justify-content: flex-end;
  }
  .range { color: var(--ink-dim); }
  .act {
    background: var(--panel-raised);
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    color: var(--ink);
    padding: 5px 14px;
    cursor: pointer;
    font-size: var(--fs-legend);
    letter-spacing: var(--track-legend);
    text-transform: uppercase;
    font-family: var(--font-ui);
  }
  .act:hover:not(:disabled) { border-color: var(--teal); color: var(--teal-ink); }
  .act:disabled { opacity: 0.4; cursor: default; }

  /* ── table ── */
  .table-wrap {
    flex: 1;
    min-height: 0;
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    background: var(--panel);
    overflow: auto;
  }
  /* One role-based structure at every width (issue #698): the roles live on
     divs, so the accessibility tree does not depend on the display mode that
     turns rows into phone cards. The desktop grid's minimum tracks are the
     table's min-width; narrower widths scroll inside the wrap. File takes
     the free width — never a fixed track (issue #634). */
  .lib-table {
    display: flex;
    flex-direction: column;
    width: 100%;
    min-width: 880px;
  }
  .lib-head {
    position: sticky;
    top: 0;
    z-index: 1;
    background: var(--panel);
    border-bottom: 1px solid var(--seam);
  }
  .lib-row {
    display: grid;
    grid-template-columns: minmax(220px, 1fr) minmax(320px, 40%) 110px 110px 92px;
    align-items: center;
  }
  .lib-cell {
    min-width: 0;
    padding: 7px 12px;
    white-space: nowrap;
  }
  .lib-head .lib-cell {
    padding: 8px 12px;
    text-align: left;
    background: var(--panel);
  }
  .lib-cell.num { text-align: right; }
  .lib-body .lib-row { border-bottom: 1px solid var(--row-line); }
  .lib-body .lib-row.in-work { background: var(--hatch-progress); }
  .lib-cell.c-file, .lib-cell.c-status { overflow: hidden; text-overflow: ellipsis; }
  /* the status is a sentence, not a word: it wraps inside its track */
  .lib-cell.c-status { white-space: normal; }
  .lib-cell.empty-cell { grid-column: 1 / -1; white-space: normal; }
  .sort {
    background: transparent;
    border: none;
    color: inherit;
    font: inherit;
    letter-spacing: inherit;
    text-transform: inherit;
    cursor: pointer;
    /* the button is the hit target: 24px minimum and readable interactive
       type even though the column label is legend-sized */
    font-size: var(--fs-data);
    min-height: 24px;
    padding: 2px 0;
    width: 100%;
    text-align: inherit;
  }
  .sort:hover { color: var(--ink); }
  .file-link {
    color: inherit;
    text-decoration: none;
    min-width: 0;
  }
  .file-link:hover :global(.file-name) { color: var(--teal-ink); text-decoration: underline; }
  /* the status sentence reads in the data voice, not the chip's tracked caps */
  .lib-cell .chip {
    border: none;
    background: transparent;
    padding: 0;
    text-transform: none;
    letter-spacing: 0;
    font-size: var(--fs-data);
    white-space: normal;
    display: inline-flex;
    align-items: baseline;
    gap: 8px;
  }
  .lib-cell .chip .swatch { flex: none; align-self: center; }
  .status-text { overflow-wrap: anywhere; }
  .tone-ok { color: var(--ok); }
  .tone-work { color: var(--amber); }
  .tone-planned { color: var(--teal-ink); }
  .tone-fail { color: var(--red); }
  .tone-dim { color: var(--ink-dim); }
  .hdr {
    margin-left: 8px;
    color: var(--amber);
    font-size: 10px;
    border: 1px solid var(--seam);
    padding: 0 4px;
    border-radius: 2px;
  }
  /* generation badge: only on gen >= 2 files (a "GEN 1" on every encoded
     row would be noise - generation only means something when the file is
     an encode of an encode, same rule as the detail hero chip) */
  .gen-badge {
    margin-left: 8px;
    color: var(--teal-ink);
    font-size: 10px;
    border: 1px solid var(--teal);
    padding: 0 4px;
    border-radius: 2px;
  }
  /* below 768px a row becomes a card (issue #634, after JobsPage's cards):
     the name wraps to two lines, then Status, then Size → Saving; the chips
     scroll horizontally. The column heads stay in the accessibility tree,
     clipped to a 1px box, so every card cell keeps its table header. */
  @media (max-width: 768px) {
    .lib-table { min-width: 0; }
    .lib-head {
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
    .lib-head .sort { display: none; }
    .lib-body .lib-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      grid-template-areas:
        'file file'
        'status status'
        'size saving'
        'quality quality';
      gap: 4px 12px;
      border: 1px solid var(--row-line);
      border-radius: var(--radius);
      background: var(--panel);
      padding: 10px 12px;
      margin-bottom: 8px;
    }
    .lib-body .lib-row.in-work { background: var(--hatch-progress); }
    .lib-body .lib-cell {
      border: none;
      padding: 2px 0;
      white-space: normal;
      word-break: break-word;
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 12px;
    }
    .lib-body .lib-cell::before {
      content: attr(data-label);
      flex: 0 0 auto;
      font-size: 10px;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--ink-dim);
    }
    .lib-body .c-file { grid-area: file; display: block; }
    .lib-body .c-file::before { display: none; }
    .lib-body .c-status { grid-area: status; }
    .lib-body .c-size { grid-area: size; }
    .lib-body .c-saving { grid-area: saving; }
    .lib-body .c-quality { grid-area: quality; }
    .lib-body .lib-cell.empty-cell {
      display: block;
      padding: 0;
      grid-column: 1 / -1;
    }
    .lib-body .lib-cell.empty-cell::before { display: none; }
    .chips {
      flex-wrap: nowrap;
      overflow-x: auto;
      padding-bottom: 4px;
    }
    .chips .chip-btn { flex: none; }
  }
</style>
