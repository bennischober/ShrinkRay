<script module lang="ts">
  /** A row of the failures panel: a run that failed as a whole, or a file. */
  export interface OpenFailure {
    key: string
    run?: Job
    file?: FileFailure
    outcome?: JobFileFailure
    error: string
  }
</script>

<script lang="ts">
  import { humanizeError, isFailedOutcome, jobPaths, pathKey, type FileFailure, type JobFileFailure, type Movie, type Status, type Job, type RetainedFile } from '../api'
  import { bytes, kindWord, percent, reasonText, reclaimedBytes, relative, savedPercent, span, statusAnswer, titleBuckets, vmaf, verdictWord } from '../format'
  import PageHeader from '../components/PageHeader.svelte'
  import QueueOutlook from '../components/QueueOutlook.svelte'
  import WorkProgress from '../components/WorkProgress.svelte'
  import { progressEta, type FileProgressView } from '../progress.svelte'

  let {
    movies,
    history,
    status,
    targetVmaf,
    savedTotalGb,
    measuredCount,
    missingMovies,
    runningJobs,
    runningProgress = null,
    failures,
    failureCount,
    scanPaths,
    outputDir,
    retainedFiles = [],
    stale = false,
    ondismiss,
    ongoto,
    onopenmovie,
  }: {
    movies: Movie[]
    history: Job[]
    status: Status | null
    targetVmaf: number
    savedTotalGb: number
    measuredCount: number
    missingMovies: Movie[]
    runningJobs: Job[]
    /** the ONE accumulated model for the running file (issue #631) */
    runningProgress?: FileProgressView | null
    failures: OpenFailure[]
    /** how many there are: the server names the newest files only */
    failureCount: number
    scanPaths: string[]
    outputDir: string
    /** the retention ledger's rows (App.svelte) — the panel totals the
     * present ones; the rows themselves are the Retained page's job */
    retainedFiles?: RetainedFile[]
    /** The shell's data is no longer current, so no time is derived from the
     * clock and nothing that moves keeps moving (issue #629). */
    stale?: boolean
    ondismiss: (failure: OpenFailure | 'all') => void
    ongoto: (page: 'overview' | 'library' | 'jobs' | 'config' | 'retained') => void
    onopenmovie: (movie: Movie) => void
  } = $props()

  const buckets = $derived(titleBuckets(movies))
  const totalSizeGb = $derived(movies.reduce((sum, m) => sum + (m.size ?? 0), 0) / 1024 ** 3)

  // mean measured VMAF
  const measured = $derived(movies.filter((m) => m.encode?.vmaf != null))
  const meanVmaf = $derived(
    measured.length
      ? measured.reduce((sum, m) => sum + (m.encode?.vmaf ?? 0), 0) / measured.length
      : null
  )
  const minVmaf = $derived(measured.length ? Math.min(...measured.map((m) => m.encode?.vmaf ?? 100)) : null)
  const worstMeasured = $derived.by(() => {
    if (!measured.length) return null
    return measured.reduce((worst, m) =>
      (m.encode?.vmaf ?? 100) < (worst.encode?.vmaf ?? 100) ? m : worst
    )
  })

  // encode cost statistics (schema v5)
  const withDuration = $derived(movies.filter((m) => m.encode?.encode_seconds != null))
  const totalEncodeHours = $derived(
    withDuration.reduce((sum, m) => sum + (m.encode?.encode_seconds ?? 0), 0) / 3600
  )

  const runningJob = $derived(runningJobs.find((j) => j.state === 'running') ?? null)
  const runningSource = $derived(
    runningProgress?.path != null
      ? movies.find((m) => m.path === runningProgress.path) ?? null
      : null
  )


  // completion moment: the last finished encode run, stated (peak-end)
  interface OutcomeEntry {
    movie: string
    state: string
    input_size?: number
    output_size?: number
    saved_percent?: number
    vmaf?: number | null
  }
  const lastEncodeRun = $derived(
    history.find((j) => j.kind === 'encode' && (j.state === 'done' || j.state === 'cancelled') && j.result)
  )
  const encodeOutcomes = $derived(
    (lastEncodeRun?.result as { outcomes?: OutcomeEntry[] } | null)?.outcomes ?? []
  )
  const runSummary = $derived.by(() => {
    if (!lastEncodeRun || encodeOutcomes.length === 0) return null
    const encoded = encodeOutcomes.filter((o) => o.state === 'encoded')
    const savedBytes = encoded.reduce(
      (sum, o) => sum + Math.max(0, (o.input_size ?? 0) - (o.output_size ?? 0)),
      0
    )
    // adaptive units: a 40 MB win must not read as "−0.0 GB"
    const savedLabel =
      `−${bytes(savedBytes)}`
    const vmafs = encoded.map((o) => o.vmaf).filter((v) => v != null) as number[]
    const wallSpan = span(lastEncodeRun.started_at, lastEncodeRun.finished_at)
    const wall = wallSpan === '—' ? '' : wallSpan
    return {
      id: lastEncodeRun.id,
      state: lastEncodeRun.state,
      count: encoded.length,
      failed: encodeOutcomes.filter(isFailedOutcome).length,
      savedLabel,
      minVmaf: vmafs.length ? Math.min(...vmafs) : null,
      wall,
    }
  })

  // per-category bars: size + reclaimed per category (pure CSS, honest data)
  interface CatBar {
    name: string
    titles: number
    sizeGb: number
    reclaimedGb: number
  }
  /** Honest reclaimed label: adaptive like the LAST RUN band — a real
   * 43 MB win must not print as "−0.0 GB (0%)". Sub-1 GB reads in MB,
   * and a percentage below 1 prints as "<1%" instead of a false zero. */
  function fmtReclaimed(reclaimedGb: number, sizeGb: number): string {
    const size = `−${bytes(reclaimedGb * 1024 ** 3)}`
    const pct = (reclaimedGb / sizeGb) * 100
    return `${size} (${pct >= 1 ? percent(pct) : '<1%'})`
  }
  const catBars = $derived.by(() => {
    const map = new Map<string, CatBar>()
    for (const m of movies) {
      const bar = map.get(m.category) ?? { name: m.category, titles: 0, sizeGb: 0, reclaimedGb: 0 }
      bar.titles += 1
      bar.sizeGb += (m.size ?? 0) / 1024 ** 3
      // the server's per-title library delta + output-dir savings (#646);
      // reclaimedBytes owns the #625/#647 guard, so this bar and the
      // RECLAIMED stat read one field through one rule and never disagree
      bar.reclaimedGb += reclaimedBytes(m) / 1024 ** 3
      map.set(m.category, bar)
    }
    return [...map.values()].sort((a, b) => b.sizeGb - a.sizeGb)
  })
  const maxCatSize = $derived(Math.max(...catBars.map((b) => b.sizeGb), 0.001))

  // the chart is never amputated: the top-8 cap orders, the expander
  // reveals the rest inline — a "more →" that jumps to the library left
  // the chart literally cut off (round-6, user report)
  let showAllCats = $state(false)
  let showAllFailures = $state(false)
  // issue #633: a category that holds one title is that title's own file
  // size, not a category — the panel only earns its place where a category
  // actually groups several titles
  const groupedCats = $derived(catBars.filter((b) => b.titles > 1))
  const visibleCats = $derived(showAllCats ? groupedCats : groupedCats.slice(0, 8))

  // plan results of the latest finished plan job
  interface PlanEntry {
    movie: string
    path?: string
    state: string
    crf?: number | null
    vmaf?: number | null
    estimated_size?: number
    saved_percent?: number
    reason?: string
    error?: string
  }
  const lastPlan = $derived(
    history.find((j) => j.kind === 'plan' && j.state === 'done' && j.result)
  )
  const planEntries = $derived(
    (lastPlan?.result as { plans?: PlanEntry[] } | null)?.plans ?? []
  )
  /** The target the last plan was decided against (its job payload), so
   * a prediction's printed score is read against the target that judged it. */
  const planTargetVmaf = $derived(
    typeof lastPlan?.payload?.target_vmaf === 'number' ? lastPlan.payload.target_vmaf : targetVmaf
  )
  /** A discarded attempt is not an encode (issue #625): the title is still
   * open, the prediction was never realised; neither is a skip record, whose
   * preset says skipped (…) because nothing was written (issue #630, case 6). */
  const isEncoded = (m: Movie) =>
    m.encode != null &&
    m.encode.outcome !== 'discarded' &&
    !(m.encode.preset ?? '').startsWith('skipped')
  const fileKey = (path: string): string => path.split(/[\\/]/).at(-1)!.toLowerCase()
  /** One pass over the library, not one for every failure. */
  const byPath = $derived(new Map(movies.map((m) => [pathKey(m.path), m])))
  /** The library by file name, all a plan entry stored before it carried its
   * path (issue #801): titles that share one count as one here. Built once per
   * library, because a search per entry blocks the tab for seconds on
   * thousands of titles (issue #799). */
  const byFile = $derived.by(() => {
    const files = new Map<string, { first: Movie; encoded?: Movie }>()
    for (const m of movies) {
      const key = fileKey(m.path)
      const known = files.get(key) ?? { first: m }
      // the newest encode, when titles share the name
      if (isEncoded(m) && (m.encode?.encoded_at ?? '') >= (known.encoded?.encode?.encoded_at ?? '')) {
        known.encoded = m
      }
      files.set(key, known)
    }
    return files
  })
  /** The library title of a plan entry. */
  const titleOf = (entry: PlanEntry) =>
    entry.path != null ? byPath.get(pathKey(entry.path)) : byFile.get(fileKey(entry.movie))?.first
  /** The encoded title of a plan entry. The entry is history then, not a
   * queue: the prediction was overtaken by a measurement (the console must not
   * present "1 to encode" for titles that already encoded). A planned skip is
   * overtaken only by an encode that came after the plan: an earlier one in
   * place is the reason for the skip. */
  const encodedFor = (entry: PlanEntry) => {
    const own = entry.path != null ? titleOf(entry) : byFile.get(fileKey(entry.movie))?.encoded
    const title = own && isEncoded(own) ? own : undefined
    const planned = lastPlan?.finished_at ?? ''
    if (entry.state === 'skip' && (title?.encode?.encoded_at ?? planned) < planned) return undefined
    return title
  }
  /** Plan age in honest units — a stale plan must say so. */
  const planAge = $derived.by(() => {
    if (!lastPlan?.finished_at) return ''
    return `finished ${relative(lastPlan.finished_at)}`
  })
  /** Head summary in real terms: what has become of the plan. */
  const planSummary = $derived.by(() => {
    const encoded = planEntries.filter((p) => encodedFor(p)).length
    const open = planEntries.filter((p) => p.state === 'encode' && !encodedFor(p)).length
    const skipped = planEntries.filter((p) => p.state === 'skip' && !encodedFor(p)).length
    const parts: string[] = []
    if (encoded > 0) parts.push(`${encoded} encoded`)
    if (open > 0) parts.push(`${open} to encode`)
    if (skipped > 0) parts.push(`${skipped} skipped`)
    return parts.join(' · ')
  })

  // ── the "what's left" figure: plan-predicted savings not yet realized ──
  // The RECLAIMED stat answers "what did we win"; the operator's next
  // question is "what remains" — the last plan predicted an outcome for
  // every open (not-yet-encoded) title, and that predicted total is a
  // plan figure, not a guess (it names its own age + basis in the panel).
  // Measured, not guessed (Product Principle 1, issue #324): an entry
  // without a measured prediction is EXCLUDED from the total, never
  // defaulted to 45% — a fabricated number on the trust surface is
  // worse than an understatement.
  const reclaimable = $derived.by(() => {
    if (planEntries.length === 0) return null
    // open titles = plan said "encode" and reality has not overtaken it
    const open = planEntries.filter((p) => p.state === 'encode' && !encodedFor(p))
    if (open.length === 0) return null
    // predicted savings per open title: saved_percent × its library size.
    // When the library join fails (suffix collisions) or size is unknown,
    // the entry's own estimated_size back-computes the source
    // (estimated = source × (1 − saved%)). Entries with neither a saved
    // percent nor a back-computable size contribute nothing; unmeasured
    // count separately so the headline cannot hide what it dropped.
    let unmeasured = 0
    const gb = open.reduce((sum, p) => {
      const pct = p.saved_percent
      if (pct == null || pct <= 0) {
        unmeasured += 1
        return sum
      }
      const m = titleOf(p)
      const sizeGb = m?.size != null && m.size > 0 ? m.size / 1024 ** 3 : p.estimated_size != null && pct < 100 ? p.estimated_size / (1 - pct / 100) / 1024 ** 3 : 0
      if (sizeGb === 0) {
        unmeasured += 1
        return sum
      }
      return sum + (sizeGb * pct) / 100
    }, 0)
    if (gb <= 0 && unmeasured === open.length) return null
    return { count: open.length, gb, unmeasured }
  })

  // ── resident-memory sparkline: the app watching itself ──

  /** The fail-row error currently expanded (one at a time). */
  let expandedErr = $state<string | null>(null)</script>

<div class="page page-in">
  <PageHeader title="Overview" description={`The library at a glance · VMAF target ${targetVmaf}`} />

  <!-- issue #633: the page answers "is everything OK?" before it says
       anything about its own internals -->
  <div class="status-line mono" class:work={runningJob !== null}>
    {statusAnswer({
      running: runningJob ? { movie: runningProgress?.movie ?? null } : null,
      etaSeconds: progressEta(runningProgress),
      queued: history.filter((j) => j.state === 'queued').length,
      needYou: failureCount,
      watching: status?.watcher === 'running',
      // stale data is not a snapshot of the queue's current state (issue #633)
      snapshotPresent: status != null && !stale,
    })}
  </div>

  <!-- ══ stat band ══ -->
  <div class="stats">
    <button class="stat" onclick={() => ongoto('library')}>
      <span class="legend">TITLES</span>
      <span class="stat-v mono">{movies.length}</span>
      <span class="stat-sub mono dim"
        >{buckets.encoded} encoded · {buckets.untouched} untouched{buckets.skipped > 0
          ? ` · ${buckets.skipped} skipped`
          : ''}{buckets.discarded > 0 ? ` · ${buckets.discarded} discarded` : ''}</span
      >
    </button>
    <button class="stat" onclick={() => ongoto('library')}>
      <span class="legend">RECLAIMED</span>
      <span class="stat-v mono">{bytes(savedTotalGb * 1024 ** 3)}</span>
      <span class="stat-sub mono dim">library delta + output-dir · of {bytes(totalSizeGb * 1024 ** 3)} library</span>
    </button>
    {#if reclaimable}
      <button class="stat" onclick={() => ongoto('library')} title="Plan-predicted savings on the {reclaimable.count} titles the last plan queued for encode — realized when they encode. Titles without a measured prediction are excluded, not estimated.">
        <span class="legend">RECLAIMABLE</span>
        <span class="stat-v mono">{bytes(reclaimable.gb * 1024 ** 3)}</span>
        <span class="stat-sub mono dim">{reclaimable.count} planned{reclaimable.unmeasured > 0 ? ` · ${reclaimable.unmeasured} unmeasured` : ''} · plan #{lastPlan?.id}</span>
      </button>
    {/if}
    {#if missingMovies.length > 0}
      <button class="stat" onclick={() => ongoto('library')}>
        <span class="legend">MISSING</span>
        <span class="stat-v mono bad">{missingMovies.length}</span>
        <span class="stat-sub mono dim">flagged by the last scan</span>
      </button>
    {/if}
  </div>

  <!-- ══ the figure in progress ══ -->
  {#if runningJob}
    <div class="running">
      <div class="running-head">
        <span class="legend amber">Working · {kindWord(runningJob.kind)}</span>
      </div>
      <div class="running-title">{runningProgress?.movie || (runningJob.payload?.path as string)?.split(/[\\/]/).pop() || kindWord(runningJob.kind)}</div>
      <WorkProgress
        progress={runningProgress}
        {stale}
        detail
        {targetVmaf}
        sourceBytes={runningSource?.size ?? null}
      />
    </div>
  {:else}
    {#if runSummary}
      <div class="quiet-strip done-strip">
        <span class="mono">
          <span class="legend">LAST RUN #{runSummary.id}</span>
          {runSummary.count} encoded · {runSummary.savedLabel}{runSummary.minVmaf != null ? ` · min VMAF ${vmaf(runSummary.minVmaf, targetVmaf)}` : ''}{runSummary.minVmaf != null && runSummary.minVmaf < targetVmaf ? ` (target ${targetVmaf})` : ''}{runSummary.wall ? ` · ${runSummary.wall} wall` : ''}
          {#if runSummary.failed > 0}<span class="bad"> · {runSummary.failed} failed</span>{/if}
        </span>
        <button class="nav-link" onclick={() => ongoto('jobs')}>JOBS →</button>
      </div>
    {:else}
      <div class="quiet-strip">
        <span class="mono dim">no active work</span>
        <button class="nav-link" onclick={() => ongoto('library')}>LIBRARY →</button>
      </div>
    {/if}
  {/if}

  <QueueOutlook jobs={history} recent={status?.recent_encodes ?? []} />

  <div class="cols">
    <!-- ══ failures ══ -->
    <section class="panel">
      <div class="panel-head">
        <span class="legend">ATTENTION — FAILURES</span>
        <span class="head-tools">
          {#if failureCount > 1}<button class="link legend" onclick={() => ondismiss('all')} aria-label="Dismiss all {failureCount} failures from the overview">DISMISS ALL</button>{/if}
          {#if failureCount > 0}<button class="nav-link" onclick={() => ongoto('jobs')}>JOBS →</button>{/if}
        </span>
      </div>
      {#if failureCount === 0}
        <div class="dim pad">no open failures</div>
      {:else}
        {#each showAllFailures ? failures : failures.slice(0, 4) as failure (failure.key)}
          {@const { run, file, outcome } = failure}
          {@const name = outcome ? outcome.movie || outcome.path || 'a file' : file ? file.path.split(/[\\/]/).at(-1) : `#${run?.id} ${kindWord(run?.kind ?? '')}`}
          {@const errText = failure.error ? humanizeError(null, failure.error) : ''}
          {@const target = file && byPath.get(pathKey(file.path))}
          <div class="fail-row">
            <div class="fail-text">
              <!-- files in different folders can share a name -->
              <span class="mono bad" title={file?.path ?? (outcome?.path || undefined)}>{name}</span>
              <!-- the error is the diagnosis: a long one becomes a button that
                   expands inline, so keyboard users can actually read it -->
              {#if errText.length > 60}
                <button
                  class="mono dim err err-expandable"
                  onclick={() => (expandedErr = expandedErr === failure.key ? null : failure.key)}
                  aria-expanded={expandedErr === failure.key}
                  title={errText}
                >
                  {errText}
                </button>
              {:else}
                <span class="mono dim err">{errText}</span>
              {/if}
            </div>
            {#if target}
              <button class="link mono" onclick={() => onopenmovie(target)} aria-label="Open details for {target.name}">DETAILS</button>
            {/if}
            <button class="link mono" onclick={() => ondismiss(failure)} aria-label="Dismiss the failure of {name} from the overview">DISMISS</button>
          </div>
        {/each}
        <!-- in the panel, not on the Jobs page: a failure outlives its job -->
        {#if failures.length > 4}
          <button class="link legend more" onclick={() => (showAllFailures = !showAllFailures)} aria-expanded={showAllFailures}>
            {showAllFailures ? 'SHOW LESS' : `SHOW ${failures.length - 4} MORE`}
          </button>
        {/if}
        {#if failureCount > failures.length}
          <div class="dim pad">not named here: {failureCount - failures.length} older</div>
        {/if}
      {/if}
    </section>
    <!-- ══ missing files ══ -->
    <section class="panel">
      <div class="panel-head">
        <span class="legend">MISSING FILES</span>
      </div>
      {#if missingMovies.length === 0}
        <div class="dim pad">every file accounted for at the last scan</div>
      {:else}
        {#each missingMovies.slice(0, 4) as movie (movie.path)}
          <div class="fail-row">
            <span class="mono bad">{movie.name}</span>
            <span class="mono dim err">absent since {movie.missing_since?.slice(0, 10) ?? 'last scan'}</span>
            <button class="link mono" onclick={() => onopenmovie(movie)} aria-label="Open details for missing file {movie.name}">DETAILS</button>
          </div>
        {/each}
        {#if missingMovies.length > 4}
          <button class="link legend more" onclick={() => ongoto('library')}>{missingMovies.length - 4} more →</button>
        {/if}
      {/if}
    </section>


    <!-- ══ measured quality: the score that justifies the whole product ══ -->
    <!-- lives in the attention row (4th panel): the user asked for the avg
         VMAF "as a small card like the attention cards" -->
    <section class="panel">
      <div class="panel-head">
        <span class="legend">MEASURED QUALITY — VMAF {targetVmaf} TARGET</span>
      </div>
      {#if measured.length === 0}
        <div class="dim pad">nothing measured yet — plan predicts, encode measures</div>
      {:else}
        <div class="quality mono">
          {#if measured.length > 1}
          <div class="q-head">
            <span class="q-big" class:warn={(minVmaf ?? 100) < targetVmaf}>{vmaf(meanVmaf, targetVmaf)}</span>
            <span class="q-label legend">MEAN</span>
            <!-- n=1 duplicates its own row ("min 90.3 · 1 measured" over
                 the single row carrying exactly that) — the sub-line only
                 earns its place with a spread to summarize -->
            <span class="q-sub mono dim">min {vmaf(minVmaf, targetVmaf)} · {measured.length} measured</span>
          </div>
          {/if}
          {#each measured.slice(0, 6) as m (m.path)}
            <div class="q-row" title="{m.name}: VMAF {vmaf(m.encode?.vmaf, targetVmaf)} (target {targetVmaf})">
              <span class="q-name">{m.name}</span>
              <span class="q-bar"><span class="q-fill" style="width: {Math.min(100, ((m.encode?.vmaf ?? 0) / 100) * 100)}%"></span></span>
              <span class="q-v mono" class:warn={(m.encode?.vmaf ?? 100) < targetVmaf}>{vmaf(m.encode?.vmaf, targetVmaf)}</span>
            </div>
          {/each}
          {#if measured.length > 6}
            <button class="link legend more" onclick={() => ongoto('library')}>{measured.length - 6} more →</button>
          {/if}
        </div>
      {/if}
    </section>

    <!-- ══ retained originals: the space the operator may reclaim ══ -->
    <!-- the ledger's rows are the Retained page's job; the overview totals
         them so the pile is visible without a click (issue #182). Show
         always — the pile IS actionable (delete in the file manager) — but
         a zero pile reads as noise, so it renders only when present rows
         exist -->
    {#if retainedFiles.filter((f) => f.present).length > 0}
      {@const present = retainedFiles.filter((f) => f.present)}
      {@const totalBytes = present.reduce((sum, f) => sum + f.size_before, 0)}
      <section class="panel">
        <div class="panel-head">
          <span class="legend">RETAINED ORIGINALS — RECLAIMABLE</span>
          <button class="nav-link" onclick={() => ongoto('retained')}>RETAINED →</button>
        </div>
        <div class="dim pad mono">
          {present.length} original{present.length === 1 ? '' : 's'} · {bytes(totalBytes)} held aside —
          each has a verified encode in the library; delete them in your file manager when satisfied
        </div>
      </section>
    {/if}
  </div>

  <!-- system line: the console's own telemetry (only what's not already
       on the rail badges and the stat band — those carry the counts) -->
  <div class="sysline mono dim">
    <span title="adaptive: 1s while work is queued/running, 3s idle, 10s in hidden tabs">POLL ADAPTIVE</span>
    <span>DB {status?.database?.split(/[\\/]/).pop() ?? '—'}</span>
    <span>{movies.length} TITLES · {measuredCount} MEASURED</span>
    <span class="spacer"></span>
    <span>{scanPaths.length} SOURCE{scanPaths.length === 1 ? '' : 'S'}</span>
  </div>

  <!-- ══ per-category bars: where the bytes live ══ -->
  {#if groupedCats.length > 0}
  <section class="panel wide">
    <div class="panel-head">
      <span class="legend">LIBRARY BY CATEGORY — SIZE AND RECLAIMED</span>
      <!-- the two visual encodings, stated once (round-6: the bars were
           never explained — grey vs teal hatch was tribal knowledge) -->
      <span class="legend bar-legend">BAR = SIZE · TEAL HATCH = RECLAIMED</span>
      <button class="nav-link" onclick={() => ongoto('library')}>LIBRARY →</button>
    </div>
    <div class="bars">
      <!-- top-8 cap orders the chart; the expander reveals the rest IN
           PANEL — a "more →" jump left the graph cut off (round-6) -->
      {#each visibleCats as bar (bar.name)}
        <div class="bar-row" title="{bar.name}: {bar.titles} titles · {bytes(bar.sizeGb * 1024 ** 3)} · {bytes(bar.reclaimedGb * 1024 ** 3)} reclaimed">
          <span class="bar-name">{bar.name}</span>
          <div class="bar-track">
            <div class="bar-size" style="width: {bar.sizeGb > 0 ? Math.max((bar.sizeGb / maxCatSize) * 100, 2) : 0}%"></div>
            <!-- hatch overlays the BAR's extent (same global-max scale):
                 share-of-category scaling let the hatch outrun the grey
                 bar it belongs to — claiming track space the category
                 does not have. The 1.5% floor keeps sub-1% wins findable
                 (exact figures live in the nums + row title). -->
            <div class="bar-reclaimed" style="width: {bar.reclaimedGb > 0 ? Math.max((bar.reclaimedGb / maxCatSize) * 100, 1.5) : 0}%"></div>
          </div>
          <span class="bar-nums mono dim">{bar.titles} · {bytes(bar.sizeGb * 1024 ** 3)}{bar.reclaimedGb > 0 ? ` · ${fmtReclaimed(bar.reclaimedGb, bar.sizeGb)}` : ''}</span>
        </div>
      {:else}
        <div class="dim pad">no titles scanned yet</div>
      {/each}
      {#if groupedCats.length > 8}
        <button class="link legend more" onclick={() => (showAllCats = !showAllCats)}>
          {showAllCats ? 'SHOW LESS' : `SHOW ${groupedCats.length - 8} MORE`}
        </button>
      {/if}
    </div>
  </section>
  {/if}

  <!-- ══ plan results: the prediction, visible ══ -->
  {#if planEntries.length > 0}
    <section class="panel wide">
      <div class="panel-head">
        <span class="legend">LAST PLAN — RUN #{lastPlan?.id}{planAge ? ` · ${planAge}` : ''}</span>
        <span class="mono dim">{planSummary}</span>
      </div>
      <div class="plan-list">
        <!-- SR context: the visual head row is aria-hidden (the round-4
             pattern), so screen readers get the column contract here -->
        <span class="sr-only">The plan table: per title the planned state, CRF, VMAF, size and saving, and the measured values once encoded. Measured cells name their predicted value in the tooltip.</span>
        <div class="plan-row plan-head mono legend" aria-hidden="true">
          <span class="p-name">TITLE</span>
          <span>STATE</span>
          <span class="p-num">CRF</span>
          <span class="p-num">VMAF</span>
          <span class="p-num">SIZE</span>
          <span class="p-num">SAVED</span>
          <span class="p-reason"></span>
        </div>
        <!-- no key: files in different folders can share a name -->
        {#each planEntries.slice(0, 8) as entry}
          {@const rec = encodedFor(entry)?.encode}
          {@const done = rec != null}
          {@const plannedCrf = entry.crf ?? null}
          {@const crfDelta = rec?.crf != null && plannedCrf != null ? rec.crf - plannedCrf : null}
          {@const plannedSaved = entry.saved_percent ?? null}
          {@const savedDelta = rec?.saved_percent != null && plannedSaved != null ? rec.saved_percent - plannedSaved : null}
          {@const verdict =
            rec == null
              ? reasonText(entry.reason ?? entry.error ?? '')
              : entry.state === 'skip'
                ? 'planned skip — encoded anyway'
                : rec.vmaf == null
                  ? plannedSaved != null && rec.saved_percent != null
                    ? // fixed-mode rows kept their measured truth dormant —
                      // the juxtaposition must fire for them too (round-6 P3)
                      `plan ${percent(plannedSaved)} → fixed-mode ${percent(rec.saved_percent)} (unmeasured)`
                    : 'encoded (fixed mode — no VMAF measurement)'
                  : savedDelta != null && savedDelta < -2
                    ? `plan ${percent(plannedSaved)} → measured ${percent(rec.saved_percent)}`
                    : plannedSaved != null
                      ? `plan ${percent(plannedSaved)} · measured ${percent(rec.saved_percent)}`
                      : 'measured'
          }
          <div class="plan-row mono" class:plan-done={done} title={done ? 'the prediction has been overtaken by a measurement — the row shows the measured values' : ''}>
            <span class="p-name">{entry.movie}</span>
            <span class="chip {done ? 'done' : entry.state === 'encode' ? 'planned' : entry.state === 'skip' ? 'skip' : 'failed'}">
              <span class="swatch"></span>{done ? 'Encoded' : verdictWord(entry.state)}
            </span>
            <span class="p-num p-crf" class:measured={done && rec?.crf != null} title={done && rec?.crf != null ? 'measured value — the plan predicted ' + (entry.crf ?? '—') : 'planned value'}>
              {#if done}{rec?.crf ?? '—'}{#if crfDelta != null && crfDelta !== 0}<span class="delta-mark"> ({crfDelta > 0 ? '+' : '−'}{Math.abs(crfDelta)})</span>{/if}{:else}{entry.crf ?? '—'}{/if}
            </span>
            <span class="p-num p-vmaf" class:measured={done && rec?.vmaf != null} title={done && rec?.vmaf != null ? 'measured value — the plan predicted ' + vmaf(entry.vmaf, planTargetVmaf) : 'planned value'}>
              {#if done}{vmaf(rec?.vmaf, planTargetVmaf)}{:else}{vmaf(entry.vmaf, planTargetVmaf)}{/if}
            </span>
            <span class="p-num p-size" class:measured={done && rec?.output_size != null} title={done && rec?.output_size != null ? 'measured value — the plan predicted ' + (entry.estimated_size != null ? bytes(entry.estimated_size) : '—') : 'planned value'}>
              {#if done}{bytes(rec?.output_size ?? null)}{:else}{entry.estimated_size != null ? bytes(entry.estimated_size) : '—'}{/if}
            </span>
            <span class="p-num p-saved" class:measured={done && rec?.vmaf != null} title={done && rec?.saved_percent != null ? 'measured value — the plan predicted ' + percent(plannedSaved) : 'planned value'}>
              {#if done}
                {@const saved = savedPercent(rec?.saved_percent)}
                {saved.text}
              {:else}
                {percent(plannedSaved)}
              {/if}
            </span>
            <span class="dim p-reason">{verdict}</span>
          </div>
        {/each}
      </div>
    </section>
  {/if}
</div>

<style>
  .page { display: flex; flex-direction: column; gap: 14px; }
  .dim { color: var(--ink-dim); }
  .warn { color: var(--amber); }
  .bad { color: var(--red); }
  .amber { color: var(--amber); }

  .status-line {
    padding: 2px 14px 10px;
    color: var(--ink-dim);
  }
  .status-line.work { color: var(--amber); }
  .sysline {
    display: flex;
    gap: 16px;
    align-items: baseline;
    font-size: 10.5px;
    letter-spacing: 0.4px;
    padding: 0 2px;
    flex-wrap: wrap;
  }
  .sysline .spacer { flex: 1; }

  /* stat band — dense, tile-sized, data-first; the band hugs its cards
     (a capped auto-fit left the unused tracks as dead seam ground —
     the "whitespace in the bar", round-6 user report) */
  .stats {
    display: flex;
    flex-wrap: wrap;
    gap: 1px;
    background: var(--seam);
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    overflow: hidden;
    width: fit-content;
    max-width: 100%;
  }
  .stat {
    flex: 0 0 auto;
    min-width: 128px;
    max-width: 220px;
    display: flex;
    flex-direction: column;
    gap: 2px;
    background: var(--panel);
    padding: 9px 12px;
    text-align: left;
    color: inherit;
    font: inherit;
    cursor: pointer;
    border: none;
  }
  .stat:hover { background: var(--panel-raised); }
  .stat-v { font-size: 22px; font-weight: 600; }
  .stat-sub { font-size: 10px; }

  /* running band */
  .running {
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    background: repeating-linear-gradient(45deg, var(--teal-glow) 0 4px, transparent 4px 8px), var(--panel);
    padding: 12px 16px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .running-head { display: flex; justify-content: space-between; align-items: center; }
  .running-title { font-weight: 600; font-size: 14px; }
  .quiet-strip {
    display: flex;
    justify-content: space-between;
    align-items: center;
    border: 1px dashed var(--seam);
    border-radius: var(--radius);
    padding: 10px 16px;
  }
  .done-strip { border-style: solid; border-color: var(--teal); background: var(--panel-active); }
  .done-strip .legend { margin-right: 8px; }

  /* columns */
  .cols {
    display: grid;
    /* the four attention panels form a 2×2: auto-fit wrapped them 3+1 and
       orphaned the fourth with two-thirds dead ground (round-5 P2) */
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
  }
  @media (max-width: 640px) {
    /* single column below 640px — with the 2-col clamps repeated: a bare
       `1fr` track does NOT clamp min-content, so the nowrap error text
       blew the page out to a 90,000px horizontal scroll (round-6 P1) */
    .cols {
      grid-template-columns: minmax(0, 1fr);
    }
  }
  .panel.wide { grid-column: 1 / -1; }

  /* category bars */
  .bars { display: flex; flex-direction: column; gap: 4px; padding: 10px 14px 14px; }
  .bar-row {
    display: grid;
    /* the numbers column is 224px, not 170px: the busiest category's
       figures measure 216px in mono and overflowed the page by 5px at
       desktop widths (issue #636's overflow probe) */
    grid-template-columns: 150px 1fr 224px;
    gap: 10px;
    align-items: center;
  }
  .bar-name {
    font-size: 11.5px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .bar-track {
    position: relative;
    height: 12px;
    background: var(--ground);
    border: 1px solid var(--row-line);
    border-radius: 2px;
    overflow: hidden;
  }
  .bar-size {
    position: absolute;
    inset: 0 auto 0 0;
    background: var(--seam);
    border-right: 1px solid var(--ink-dim);
  }
  .bar-reclaimed {
    position: absolute;
    inset: 0 auto 0 0;
    background: repeating-linear-gradient(45deg, var(--teal-glow) 0 3px, transparent 3px 6px);
    border-right: 1px solid var(--teal);
    box-shadow: inset -1px 0 0 var(--teal);
  }
  .bar-nums { font-size: 10px; text-align: right; white-space: nowrap; }

  /* below 768px the bar row's 150px+170px tracks plus gaps overflow a phone:
     the name, the track and the facts stack (issue #636) */
  @media (max-width: 768px) {
    .bar-row {
      grid-template-columns: minmax(0, 1fr);
      grid-template-areas:
        'name'
        'track'
        'nums';
      gap: 3px;
    }
    .bar-name { grid-area: name; }
    .bar-track { grid-area: track; }
    .bar-nums { grid-area: nums; text-align: left; white-space: normal; overflow-wrap: anywhere; }
    /* the legend annotation is nowrap on desktop; on a phone it would push
       the panel head past the viewport (probe: 267px nowrap at 320) */
    .bar-legend { white-space: normal; }
  }

  /* plan list */
  .plan-list { display: flex; flex-direction: column; padding: 4px 14px 14px; }
  .plan-row {
    display: grid;
    /* SAVED at 88px: '+26.3% larger' measures ~86px in 11px mono — 62px
       wrapped it onto two lines despite the round-5 comment claiming one
       (and 74px still wrapped the longest honest-growth label) */
    grid-template-columns: minmax(140px, 1.4fr) 110px 40px 50px 70px 88px 1fr;
    gap: 10px;
    align-items: center;
    padding: 4px 0;
    border-bottom: 1px solid var(--row-line);
    font-size: 11px;
  }
  .plan-row:last-child { border-bottom: none; }
  /* a plan row overtaken by a measurement: shows the MEASURED values */
  .plan-row.plan-done { opacity: 0.8; }
  .p-num.measured { color: var(--teal-ink); }
  .delta-mark { color: var(--ink-faint); font-size: 10px; }
  .plan-head {
    border-bottom: 1px solid var(--seam);
    color: var(--ink-faint);
    letter-spacing: 1px;
    font-size: 10px;
  }
  .plan-head .p-name { font-weight: 400; }
  .p-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
  .p-num { text-align: right; }
  /* sr-only column context (plan/enc heads are aria-hidden by design) */
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0 0 0 0);
    white-space: nowrap;
    border: 0;
  }
  .p-reason {
    font-size: 10px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .panel {
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    background: var(--panel);
    display: flex;
    flex-direction: column;
  }
  .panel-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 9px 14px;
    border-bottom: 1px solid var(--row-line);
    gap: 12px;
    /* a phone width cannot hold title + legend + action on one line: the
       head wraps and every item may shrink (issue #636, the 320 probe) */
    flex-wrap: wrap;
    row-gap: 2px;
  }
  .panel-head > * { min-width: 0; }
  .bar-legend { color: var(--ink-faint); white-space: normal; }
  .pad { padding: 16px 14px; }
  .fail-row {
    display: flex;
    align-items: baseline;
    gap: 10px;
    padding: 7px 14px;
    border-bottom: 1px solid var(--row-line);
    font-size: var(--fs-data);
  }
  .fail-row:last-of-type { border-bottom: none; }
  /* the error below the name: a file name is long enough to leave it no room
     beside it */
  .fail-text { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
  .fail-text .bad { overflow-wrap: anywhere; }
  .fail-text .err { flex: none; }
  .err { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
  /* long diagnoses must wrap when the grid collapses to one column — the
     nowrap ellipsis only works above the 640px breakpoint (round-6 P1) */
  @media (max-width: 640px) {
    .err {
      white-space: normal;
      word-break: break-word;
    }
  }
  /* keyboard-expandable error: the button resets to the span look, expanded
     state wraps the full diagnosis */
  button.err-expandable {
    background: transparent;
    border: none;
    padding: 0;
    font: inherit;
    color: var(--ink-dim);
    cursor: pointer;
    text-align: left;
  }
  button.err-expandable[aria-expanded='true'] { white-space: normal; word-break: break-word; }
  .link {
    background: transparent;
    border: none;
    color: var(--teal-ink);
    cursor: pointer;
    padding: 0;
    font-size: inherit;
    letter-spacing: inherit;
    text-transform: inherit;
  }
  .link:hover { text-decoration: underline; }

  /* the ONE cross-page navigation style: page name + arrow, quiet link,
     teal ink, underline on hover — band buttons and panel heads alike */
  .nav-link {
    background: transparent;
    border: none;
    color: var(--teal-ink);
    cursor: pointer;
    padding: 0;
    font: inherit;
    font-size: var(--fs-legend);
    letter-spacing: var(--track-legend);
    text-transform: uppercase;
    white-space: nowrap;
  }
  .nav-link:hover { text-decoration: underline; }
  .head-tools { display: flex; gap: 12px; align-items: center; }
  .more { padding: 8px 14px; text-align: left; }

  /* measured quality panel */
  .quality { padding: 8px 14px 12px; display: flex; flex-direction: column; gap: 4px; }
  .q-head { display: flex; align-items: baseline; gap: 8px; margin-bottom: 4px; }
  .q-big { font-size: 26px; font-weight: 600; color: var(--teal-ink); }
  .q-big.warn { color: var(--amber); }
  .q-label { color: var(--ink-faint); }
  .q-sub { margin-left: auto; font-size: 10px; }
  .q-row { display: grid; grid-template-columns: minmax(0, 1fr) 90px 38px; gap: 8px; align-items: center; }
  .q-name { font-size: 10.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .q-bar { height: 6px; background: var(--ground); border: 1px solid var(--row-line); border-radius: 3px; overflow: hidden; }
  .q-fill { display: block; height: 100%; background: var(--teal); }
  .q-v { font-size: 10.5px; text-align: right; }

  /* below 768px the seven-column plan row clips on a phone (its minimum is
     ~500px): the title spans the card and the five facts sit under it
     (issue #636) */
  @media (max-width: 768px) {
    .plan-head { display: none; }
    .plan-list { padding: 4px 10px 12px; }
    .plan-row {
      grid-template-columns: 1fr auto auto;
      grid-template-areas:
        'name name name'
        'state crf vmaf'
        'size saved saved'
        'reason reason reason';
      gap: 4px 10px;
      align-items: baseline;
      padding: 8px 0;
    }
    .p-name { grid-area: name; white-space: normal; word-break: break-word; }
    .plan-row > .chip { grid-area: state; justify-self: start; }
    .p-crf { grid-area: crf; }
    .p-vmaf { grid-area: vmaf; }
    .p-size { grid-area: size; }
    .p-saved { grid-area: saved; }
    .p-reason { grid-area: reason; white-space: normal; }
  }
</style>
