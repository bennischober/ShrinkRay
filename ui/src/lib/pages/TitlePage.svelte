<script lang="ts">
  import {
    api,
    humanizeError,
    jobPaths,
    movieOutcome,
    pathKey,
    type FileFailure,
    type Job,
    type Movie,
    type EncodeRecord,
    type MoviePlan,
    type RetainedFile,
  } from '../api'
  import {
    bitrate,
    bytes,
    crf,
    duration,
    durationFromClock,
    gateExplanation,
    kindWord,
    reasonText,
    relative,
    savedPercent,
    stateWord,
    vmaf,
  } from '../format'
  import {
    STATUS_WORDS,
    failureOf,
    jobStatusContexts,
    libraryStatus,
    tellsFailure,
    type LibraryStatusKey,
  } from '../libraryStatus'
  import { workSummary, type FileProgressView } from '../progress.svelte'
  import FileName from '../components/FileName.svelte'
  import HintMark from './HintMark.svelte'
  import StatusBadge from '../components/StatusBadge.svelte'
  import Time from '../components/Time.svelte'
  import WorkProgress from '../components/WorkProgress.svelte'
  import type { Tone } from '../components/tone'

  /** The title page (issue #635): one file's whole story — where it stands
   * now, what was decided about it, what the CRF search measured, what
   * happened to it, and which jobs touched it. The URL carries the path
   * (#/title/<encoded path>), so the page is restorable, bookmarkable and
   * shareable; every displayed value comes from the shared formatter layer. */

  let {
    movie,
    targetVmaf,
    allJobs,
    failures = [],
    moreFailures = false,
    runningProgress = null,
    stale = false,
    revealAvailable = false,
    retainedFiles = [],
    onback,
    backTo = 'library',
  }: {
    movie: Movie
    targetVmaf: number
    /** The snapshot's job list — filtering it locally beats refetching
     * /api/jobs per title-open (zero extra round-trips). */
    allJobs: Job[]
    /** the open failures the server names (`Snapshot.failures.newest`) */
    failures?: readonly FileFailure[]
    /** the server has more open failures than it names */
    moreFailures?: boolean
    /** the ONE accumulated model for the running file (issue #631) */
    runningProgress?: FileProgressView | null
    stale?: boolean
    /** the server reports whether this host can open a file manager (issue #239) */
    revealAvailable?: boolean
    /** the retention ledger (issue #35): an applied encode's entry names
     * the retained original and whether it is still on disk */
    retainedFiles?: RetainedFile[]
    onback: () => void
    /** The page the title was opened from — the back link's word (the rail
     * keeps highlighting the same page; issue #635). */
    backTo?: 'overview' | 'library' | 'jobs'
  } = $props()

  let encodes = $state<EncodeRecord[] | null>(null)
  /** The stored plan (the prediction record): null when none recorded. */
  let plan = $state<MoviePlan | null>(null)
  /** The file row's generation (schema v7): 1 = original source, N+1 =
   * this file is the output of a previous encode row. */
  let fileGeneration = $state<number>(1)
  let revealBusy = $state(false)
  let revealError = $state<string | null>(null)
  let pageEl: HTMLElement | null = $state(null)

  /** Path comparison that survives Windows/Unix separators and case. */
  function normPath(v: string): string {
    return v.replace(/[\\/]+/g, '/').replace(/\/$/, '').toLowerCase()
  }

  const isRunning = $derived(
    runningProgress?.path != null && normPath(movie.path) === normPath(runningProgress.path),
  )

  // the header's status: the SAME derivation the Library's Status column
  // reads (one source, so the two surfaces cannot disagree), with the
  // live WorkProgress summary taking over while the file is in work
  const jobCtx = $derived(jobStatusContexts(allJobs, failures, moreFailures))
  const status = $derived(
    libraryStatus(movie, {
      runningHere: isRunning,
      runningStage: runningProgress?.stage ?? null,
      queuedHere: jobCtx.queuedPositions.has(normPath(movie.path)),
      queuedPosition: jobCtx.queuedPositions.get(normPath(movie.path)) ?? null,
      ...failureOf(jobCtx, movie),
    }),
  )
  const statusWord = $derived(STATUS_WORDS[status.key])
  const STATUS_BADGE: Record<LibraryStatusKey, { tone: Tone; shape: 'dot' | 'bar' | 'hatch' }> = {
    'in-progress': { tone: 'work', shape: 'hatch' },
    queued: { tone: 'idle', shape: 'dot' },
    planned: { tone: 'planned', shape: 'dot' },
    skipped: { tone: 'idle', shape: 'dot' },
    encoded: { tone: 'ok', shape: 'dot' },
    discarded: { tone: 'fail', shape: 'bar' },
    failed: { tone: 'fail', shape: 'bar' },
    missing: { tone: 'fail', shape: 'bar' },
    untouched: { tone: 'dim', shape: 'dot' },
  }
  const statusBadge = $derived(STATUS_BADGE[status.key])
  /** The wall clock the live summary's `finishes ≈ HH:MM` reads. It ticks
   * only while a running work is displayed and the data is current. */
  let now = $state(Date.now())
  $effect(() => {
    if (stale || !isRunning) return
    const timer = setInterval(() => (now = Date.now()), 1000)
    return () => clearInterval(timer)
  })
  /** The one-line summary beside the badge: the live work summary while
   * the file is in work, otherwise the status sentence without its leading
   * word (the badge already says it — the line answers "and?"). */
  const headerSummary = $derived(
    isRunning ? workSummary(runningProgress, now, stale) : afterWord(status.text, statusWord),
  )
  function afterWord(text: string, word: string): string {
    if (!text.startsWith(word)) return text
    return text.slice(word.length).replace(/^\s*[—·-]\s*/, '').trim()
  }

  const path = $derived(movie.path)
  /** A new failure of the file gets a new id (`FileFailure`). */
  const openId = $derived(failures.find((f) => normPath(f.path) === normPath(path))?.id ?? null)

  /** The library entry's latest encode: it changes when an attempt ends
   * without a failure, a skipped encode included. */
  const latestRecord = $derived([movie.encode?.encoded_at, movie.encode?.outcome].join('|'))

  $effect(() => {
    // again when the file's open failure or latest record changes: the
    // history fetched before does not tell that attempt (issue #800)
    void openId
    void latestRecord
    let current = true
    // the one fetch the title page truly needs: the COMPLETE encode
    // history (the library list carries only the latest encode per title)
    // plus the stored plan (the decision and CRF-search record)
    api
      .movie(path)
      .then((d) => {
        if (!current) return
        encodes = d.history ?? []
        plan = d.plan ?? null
        if (d.file?.generation != null) fileGeneration = d.file.generation
      })
      .catch(() => {
        if (current) encodes ??= []
      })
    return () => (current = false)
  })

  $effect(() => pageEl?.focus())

  function handleKeydown(e: KeyboardEvent) {
    if (e.key === 'Escape') onback()
  }
  const BACK_WORD: Record<'overview' | 'library' | 'jobs', string> = {
    overview: 'OVERVIEW',
    library: 'LIBRARY',
    jobs: 'JOBS',
  }

  function revealInExplorer() {
    if (revealBusy) return
    revealBusy = true
    api
      .reveal(movie.path)
      .catch((e) => (revealError = e instanceof Error ? e.message : String(e)))
      .finally(() => (revealBusy = false))
  }

  /** The file's containing folder, the header's copyable path. */
  const folderPath = $derived(movie.path.replace(/[\\/][^\\/]+$/, '') || movie.path)

  // ── the folder path's copy affordance ──
  let copied = $state<'ok' | 'fail' | null>(null)
  let copiedTimer: ReturnType<typeof setTimeout> | null = null
  async function copyFolder() {
    try {
      await navigator.clipboard.writeText(folderPath)
      copied = 'ok'
    } catch {
      copied = 'fail'
    }
    if (copiedTimer !== null) clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => (copied = null), 2000)
  }

  // ── encode history, newest first ──
  const encodesDesc = $derived(encodes ? [...encodes].reverse() : [])

  /** The most recent RECORD whose output claim matches the file being
   * viewed (the identity rule, issue #647): only that row produced the
   * file — an older row with a coinciding claim is history. */
  const currentEncodeId = $derived.by(() => {
    const matches = encodesDesc.filter(
      (r) =>
        r.outcome === 'applied' &&
        r.output_file != null &&
        normPath(r.output_file) === normPath(movie.path) &&
        r.output_size === movie.size,
    )
    return matches.length ? Math.max(...matches.map((r) => r.id ?? -1)) : null
  })

  /** The retention-ledger row for one encode: the original that the swap
   * retained beside the encode's own file. The ledger's source_path is the
   * pre-swap path — the encode row's file (in place, that is the encoded
   * file's own path). When several encodes of one path exist, the row
   * closest to (not after) the encode's date is the one. */
  function retainedFor(rec: EncodeRecord): RetainedFile | null {
    const source = normPath(rec.file_path ?? movie.path)
    const candidates = retainedFiles.filter((f) => normPath(f.source_path) === source)
    if (candidates.length === 0) return null
    const at = storedTime(rec.encoded_at)
    const before = candidates
      .filter((f) => (storedTime(f.created_at) || 0) <= (at || 0))
      .sort((a, b) => (storedTime(b.created_at) ?? 0) - (storedTime(a.created_at) ?? 0))
    return before[0] ?? candidates[candidates.length - 1]
  }

  // ── related jobs: exact per-file rows vs the library runs that merely
  // swept the containing folder (issue #635's complaint: nothing told the
  // two apart) ──
  const relatedJobs = $derived.by(() => {
    const m = normPath(movie.path)
    return allJobs
      .filter((j) => jobPaths(j).some((p) => normPath(p) === m))
      .sort((a, b) => (b.id ?? 0) - (a.id ?? 0))
  })
  const runJobs = $derived.by(() => {
    const m = normPath(movie.path)
    return allJobs
      .filter((j) => {
        if (jobPaths(j).some((p) => normPath(p) === m)) return false
        return jobPaths(j).some((p) => {
          const n = normPath(p)
          return m.startsWith(n + '/') || n.startsWith(m + '/')
        })
      })
      .sort((a, b) => (b.id ?? 0) - (a.id ?? 0))
  })

  // ── the "what happened" timeline (issue #635): one entry per meaningful
  // event, newest first. Every entry's data comes from the server fields
  // named here; the engine's reason strings never reach the screen. ──
  type TimelineEntry =
    | { type: 'now'; id: string; at: string | null }
    | { type: 'encode'; id: string; at: string | null; rec: EncodeRecord; producedThis: boolean }
    | { type: 'failed'; id: string; at: string | null; job: Job | null; reason: string }
    | { type: 'crf-search'; id: string; at: string | null; plan: MoviePlan }
    | { type: 'decision'; id: string; at: string | null; skippedReason: string | null }
    | { type: 'scanned'; id: string; at: string | null; missingSince: string | null; scannedAt?: string | null }

  /** SQLite datetimes parse as UTC; an already-ISO value is accepted. */
  function storedTime(iso: string | null | undefined): number {
    if (!iso) return Number.NaN
    const v = iso.includes('T') ? iso : `${iso.replace(' ', 'T')}Z`
    const t = Date.parse(v)
    return Number.isNaN(t) ? Number.NaN : t
  }

  /** The search-level skip reasons: the search RAN and found nothing worth
   * encoding. Every other skip reason is a gate that rejected the file
   * before the search — that is the Decision entry's story. */
  const SEARCH_SKIPS: readonly string[] = ['no size gain', 'target unreachable', 'saving below minimum']

  const timeline = $derived.by<TimelineEntry[] | null>(() => {
    if (encodes === null) return null
    const entries: TimelineEntry[] = []
    if (isRunning && runningProgress) entries.push({ type: 'now', id: 'now', at: null })
    for (const rec of encodesDesc) {
      entries.push({
        type: 'encode',
        id: `encode-${rec.id ?? rec.encoded_at ?? 'unknown'}`,
        at: rec.encoded_at,
        rec,
        producedThis:
          rec.id != null &&
          rec.id === currentEncodeId &&
          rec.output_file != null &&
          normPath(rec.output_file) === normPath(movie.path),
      })
    }
    // a FAILED attempt: the job trail's per-movie outcome, not a green
    // DONE. A declined swap is NOT here — the encodes table's discarded
    // row already tells that story, and the one event must never read
    // twice (the same order libraryStatus' derivation applies).
    const open = failures.find((f) => normPath(f.path) === normPath(movie.path))
    let openListed = false
    for (const job of allJobs) {
      const o = job.id != null ? movieOutcome(job, movie.path) : null
      // `not_used` is told by the discarded record, see above
      const recorded = o?.failure === 'decision' || o?.failure === 'encode'
      if (!o || (o.state !== 'failed' && o.state !== 'error' && !recorded)) continue
      entries.push({
        type: 'failed',
        id: `failed-${job.id}`,
        at: job.finished_at ?? job.started_at ?? null,
        job,
        reason: o.error ? humanizeError(null, o.error) : (o.reason ?? 'the encode failed'),
      })
      // the same event, once its run has ended
      openListed ||=
        o.error === open?.error &&
        !(storedTime(job.finished_at) < storedTime(open?.failed_at))
    }
    // a run that is still going has no outcomes yet (issue #800); a version
    // that was not used is already told by its discarded record
    if (open && !openListed && !tellsFailure(encodesDesc[0], open)) {
      entries.push({
        type: 'failed',
        id: `open-failure-${open.id}`,
        at: open.failed_at,
        job: null,
        reason: humanizeError(null, open.error),
      })
    }
    if (plan) {
      const searched =
        plan.crf != null ||
        (plan.skipped_reason != null && SEARCH_SKIPS.includes(plan.skipped_reason))
      if (searched) {
        entries.push({ type: 'crf-search', id: 'crf-search', at: plan.created_at, plan })
      }
      entries.push({
        type: 'decision',
        id: 'decision',
        at: plan.created_at,
        skippedReason: plan.skipped_reason,
      })
    } else if (movie.encode && movie.encode.outcome === 'applied') {
      // an encode without a plan record still proves the decision: the
      // file was eligible
      entries.push({ type: 'decision', id: 'decision', at: null, skippedReason: null })
    }
    // TODO(server): the Scanned entry renders from scanned_at and
    // missing_since — "first seen" has no schema column yet and is not
    // invented here. When a first_seen column lands, this entry shows it
    // beside the last-scan and missing dates.
    // the Scanned entry renders whenever the file carries a scan or a
    // missing date (issue #753 round 1, finding 4): a present file shows
    // its last scan; the missing date rides beside it when set
    if (movie.missing_since || movie.scanned_at) {
      entries.push({
        type: 'scanned',
        id: 'scanned',
        at: movie.scanned_at ?? movie.missing_since ?? null,
        missingSince: movie.missing_since ?? null,
        scannedAt: movie.scanned_at ?? null,
      })
    }
    // newest first: an unparseable timestamp sorts last, and the stable
    // sort keeps the insertion order (the issue's own order) on ties.
    // Nothing is newer than now: the live entry pins to the top
    // (issue #753 round 1, finding 3)
    return entries.sort((a, b) => {
      if (a.type === 'now') return -1
      if (b.type === 'now') return 1
      const ta = storedTime(a.at)
      const tb = storedTime(b.at)
      if (Number.isNaN(ta) && Number.isNaN(tb)) return 0
      if (Number.isNaN(ta)) return 1
      if (Number.isNaN(tb)) return -1
      return tb - ta
    })
  })

  const ENTRY_WORD: Record<TimelineEntry['type'], string> = {
    now: 'Now',
    encode: 'Encoded',
    failed: 'Failed',
    'crf-search': 'CRF search',
    decision: 'Decision',
    scanned: 'Scanned',
  }
  function encodeWord(rec: EncodeRecord): string {
    if (rec.outcome === 'discarded') return 'Discarded'
    if (rec.outcome === 'skipped' || (rec.preset ?? '').startsWith('skipped')) return 'Skipped'
    return 'Encoded'
  }
  function entryTone(e: TimelineEntry): Tone {
    switch (e.type) {
      case 'now':
        return 'work'
      case 'encode':
        return e.rec.outcome === 'discarded'
          ? 'fail'
          : e.rec.outcome === 'skipped' || (e.rec.preset ?? '').startsWith('skipped')
            ? 'idle'
            : 'ok'
      case 'failed':
        return 'fail'
      default:
        return 'idle'
    }
  }

  // ── the VMAF-vs-CRF chart (issue #635): the search's trail as a shape —
  // what the search measured, where it stopped, and the quality target it
  // was aiming at. Hand-rolled SVG, token-colored, no chart library; the
  // probe table beside it is the text alternative. ──
  const CHART_W = 560
  const CHART_H = 118
  const chartProbes = $derived(
    (plan?.probes ?? []).filter((p) => p.crf != null && p.vmaf != null),
  )
  const chartTarget = $derived(plan?.target_vmaf ?? targetVmaf)
  /** Fixed 85–100 VMAF domain, clamped — the same convention as the drift
   * chart's VMAF lane: a min-max axis would let one bad probe stretch the
   * distance-to-target silently (the table carries the exact numbers). */
  const vmafY = (v: number): number => 8 + ((100 - Math.min(100, Math.max(85, v))) / 15) * 62
  const probeX = (i: number, n: number): number =>
    n <= 1 ? CHART_W / 2 : 24 + (i * (CHART_W - 48)) / (n - 1)

  // ── source/output bitrate in kb/s (size per second) — the unit
  // format.bitrate reads, so every displayed bitrate goes through the
  // shared layer; returns a NUMBER so geometry and display share it. ──
  function bitrateKbps(size: number | null | undefined, dur: string | null): number | null {
    if (!size || !dur) return null
    const seconds = durationFromClock(dur)
    if (seconds == null || seconds <= 0) return null
    return (size * 8) / 1000 / seconds
  }
</script>

<svelte:window onkeydown={handleKeydown} />

<div class="page page-in" tabindex="-1" bind:this={pageEl}>
  <header class="page-head">
    <button class="nav-link back" onclick={onback}>← {BACK_WORD[backTo]}</button>
  </header>

  <!-- ══ hero: the file name — the one place it renders whole ══ -->
  <section class="hero">
    <div class="hero-main">
      <h2 class="hero-name"><FileName path={movie.path} hero clamp="full" /></h2>
      <!-- the folder path, copyable: the operator pastes it into their own tools -->
      <p class="folder">
        <button class="folder-btn mono" onclick={copyFolder} title="Copy the folder path">
          {folderPath}
        </button>
        {#if copied === 'ok'}<span class="copied mono" role="status">COPIED</span>{/if}
        {#if copied === 'fail'}<span class="copied mono fail" role="status">COPY FAILED</span>{/if}
      </p>
      <!-- the current status: the glossary badge + its one-line summary -->
      <p class="status-line">
        <StatusBadge label={statusWord} tone={statusBadge.tone} shape={statusBadge.shape} />
        {#if headerSummary}<span class="mono summary" class:work={isRunning}>{headerSummary}</span>{/if}
      </p>
      <div class="chips">
        <span class="chip neutral"><span class="swatch"></span>{movie.category.toUpperCase()}</span>
        {#if movie.hdr}<span class="chip neutral"><span class="swatch"></span>HDR</span>{/if}
        {#if fileGeneration > 1}<span class="chip progress" title="This file is itself the output of a previous encode (generation chain)"><span class="swatch"></span>GENERATION {fileGeneration}</span>{/if}
      </div>
    </div>
    <div class="hero-actions">
      {#if revealAvailable}
        {#if revealError}<span class="mono bad reveal-err">{revealError}</span>{/if}
        <button class="act quiet" onclick={revealInExplorer} disabled={revealBusy} title="Open the containing folder in the file manager">
          {revealBusy ? 'OPENING…' : 'FOLDER'}
        </button>
      {/if}
    </div>
  </section>

  <div class="cols">
    <!-- ══ source facts ══ -->
    <section class="panel">
      <div class="panel-head"><span class="legend">SOURCE</span></div>
      <div class="facts">
        <div class="fact">
          <span class="legend">RESOLUTION <HintMark text="Frame dimensions in pixels (width × height). ShrinkRay only re-encodes the 1080p class and up." /></span>
          <span class="mono">{movie.resolution?.join('×') ?? '—'}</span>
        </div>
        <div class="fact">
          <span class="legend">{movie.hdr ? 'RANGE' : 'RANGE'} <HintMark text="High dynamic range (HDR) carries more contrast and colour than SDR; ShrinkRay cannot re-encode HDR sources yet." /></span>
          <span class="mono">{movie.hdr ? 'HDR' : 'SDR'}</span>
        </div>
        <div class="fact">
          <span class="legend">CODEC <HintMark text="The compression format of the video stream. ShrinkRay re-encodes h264, hevc and vp9 sources to AV1." /></span>
          <span class="mono">{movie.codec ?? '—'}</span>
        </div>
        <div class="fact"><span class="legend">DURATION</span><span class="mono">{duration(durationFromClock(movie.duration))}</span></div>
        <div class="fact"><span class="legend">SIZE</span><span class="mono">{bytes(movie.size)}</span></div>
        <div class="fact">
          <span class="legend">BITRATE <HintMark text="Data per second of video. A lower bitrate at the same visual quality means a smaller file." /></span>
          <span class="mono">{bitrate(bitrateKbps(movie.size, movie.duration))}</span>
        </div>
        {#if fileGeneration > 1}
          <div class="fact">
            <span class="legend">GENERATION</span>
            <span class="mono">#{fileGeneration} — an encode of an encode</span>
          </div>
        {/if}
      </div>
    </section>

    <!-- ══ result facts: what the encode produced ══ -->
    <section class="panel">
      <div class="panel-head"><span class="legend">RESULT</span></div>
      {#if movie.encode && movie.encode.outcome === 'applied'}
        <div class="facts">
          <div class="fact">
            <span class="legend">CODEC <HintMark text="The output codec is always AV1 — the modern format every re-encode produces." /></span>
            <span class="mono">AV1</span>
          </div>
          <div class="fact">
            <span class="legend">SIZE <HintMark text="The encoded file's size on disk; the source's size stands in the SOURCE panel." /></span>
            <span class="mono">{bytes(movie.encode.output_size)}</span>
          </div>
          <div class="fact">
            <span class="legend">BITRATE</span>
            <span class="mono">
              {#if movie.encode.output_bitrate != null}
                {bitrate(movie.encode.output_bitrate * 1000)}
              {:else}
                {bitrate(bitrateKbps(movie.encode.output_size, movie.duration))}
              {/if}
            </span>
          </div>
          <div class="fact">
            <span class="legend">QUALITY <HintMark text="VMAF, a 0–100 score for how close the encode looks to the source. The target is the quality floor the engine never drops below." /></span>
            {#if movie.encode.vmaf != null}
              <span class="mono measured">{vmaf(movie.encode.vmaf, targetVmaf)} <span class="dim">of target {targetVmaf}</span></span>
            {:else}
              <span class="mono">—</span>
            {/if}
          </div>
        </div>
      {:else if movie.encode}
        <div class="facts">
          <div class="fact big">
            <span class="legend">LATEST ATTEMPT</span>
            <span class="mono result warn">
              {encodeWord(movie.encode as EncodeRecord)} — {reasonText(movie.encode.outcome_reason ?? 'no size gain')}
            </span>
          </div>
          <div class="dim pad">no applied encode — the file on disk is the untouched original</div>
        </div>
      {:else}
        <div class="dim pad">not encoded yet — plan predicts, encode measures</div>
      {/if}
    </section>

    <!-- ══ the "what happened" timeline, newest first ══ -->
    <section class="panel wide">
      <div class="panel-head"><span class="legend">WHAT HAPPENED — NEWEST FIRST</span></div>
      {#if timeline === null}
        <div class="dim pad">loading…</div>
      {:else if timeline.length === 0}
        <div class="dim pad">nothing has happened to this file yet — the resident app decides it on the next scan or plan</div>
      {:else}
        <div class="timeline">
          {#each timeline as e (e.id)}
            <div class="entry">
              <div class="entry-head">
                <span class="e-word {entryTone(e)}">{e.type === 'encode' ? encodeWord(e.rec) : ENTRY_WORD[e.type]}</span>
                {#if e.type === 'encode' && (e.rec.generation ?? 1) > 1}
                  <span class="e-gen mono">GEN {e.rec.generation}</span>
                {/if}
                {#if e.type === 'encode' && e.rec.file_path != null && normPath(e.rec.file_path) !== normPath(movie.path)}
                  <span class="e-gen mono" title="this row belongs to the parent encode's file">from {e.rec.file_name}</span>
                {/if}
                {#if e.type === 'encode' && e.producedThis}
                  <span class="e-current mono" title="this row produced the file being viewed">this file</span>
                {/if}
                <span class="e-when"><Time iso={e.at} /></span>
              </div>

              {#if e.type === 'now'}
                <div class="entry-body">
                  <WorkProgress progress={runningProgress} {stale} detail {targetVmaf} sourceBytes={movie.size} />
                </div>
              {:else if e.type === 'encode'}
                <div class="entry-body facts">
                  {#if e.rec.outcome === 'discarded'}
                    <div class="fact">
                      <span class="legend">REASON</span>
                      <span class="mono warn">{reasonText(e.rec.outcome_reason ?? 'the swap was declined')} — original untouched</span>
                    </div>
                  {:else if e.rec.outcome === 'skipped' || (e.rec.preset ?? '').startsWith('skipped')}
                    <div class="fact">
                      <span class="legend">REASON</span>
                      <span class="mono">{reasonText(e.rec.outcome_reason ?? 'no size gain')}</span>
                    </div>
                  {/if}
                  {#if e.rec.outcome !== 'skipped' && !(e.rec.preset ?? '').startsWith('skipped')}
                    <div class="fact">
                      <span class="legend">DURATION</span>
                      <span class="mono">{e.rec.encode_seconds != null ? duration(e.rec.encode_seconds) : '—'}</span>
                    </div>
                    <div class="fact">
                      <span class="legend">CRF</span>
                      <span class="mono">{crf(e.rec.crf)}</span>
                    </div>
                    <div class="fact">
                      <span class="legend">VMAF</span>
                      <span class="mono" class:measured={e.rec.vmaf != null}>
                        {vmaf(e.rec.vmaf, targetVmaf)} <span class="dim">of target {targetVmaf}</span>
                      </span>
                    </div>
                    <div class="fact">
                      <span class="legend">SIZE</span>
                      <span class="mono">
                        {bytes(e.rec.input_size)} → {bytes(e.rec.output_size)}
                        {#if e.rec.saved_percent != null && e.rec.outcome !== 'discarded'}
                          <!-- a discarded attempt's percent describes an artifact that was
                               thrown away (issue #625): the sizes alone are the honest record -->
                          <span class={savedPercent(e.rec.saved_percent).grew ? 'bad' : 'ok'}>· {savedPercent(e.rec.saved_percent).text}</span>
                        {/if}
                      </span>
                    </div>
                    {#if e.rec.outcome === 'applied'}
                      {@const retained = retainedFor(e.rec)}
                      {#if retained}
                        <div class="fact">
                          <span class="legend">ORIGINAL <HintMark text="The swap keeps the original beside the encode, renamed with the .shrinkray-original suffix — nothing is deleted." /></span>
                          <span class="mono path" class:dim={retained.present === false}>{retained.retained_path} — {retained.present === null ? 'cannot be checked' : retained.present ? 'still present' : 'removed'}</span>
                        </div>
                      {/if}
                    {/if}
                  {/if}
                </div>
              {:else if e.type === 'failed'}
                <div class="entry-body facts">
                  <div class="fact">
                    <span class="legend">REASON</span>
                    <span class="mono bad">{e.reason}</span>
                  </div>
                  {#if e.job}
                    <div class="fact"><span class="legend">JOB</span><span class="mono">#{e.job.id} · {kindWord(e.job.kind)}</span></div>
                  {/if}
                </div>
              {:else if e.type === 'crf-search'}
                <div class="entry-body">
                  {#if e.plan.crf != null && e.plan.achieved_vmaf != null}
                    <p class="headline mono">
                      Found CRF {crf(e.plan.crf)} — VMAF {vmaf(e.plan.achieved_vmaf, e.plan.target_vmaf ?? targetVmaf)}
                      (target {e.plan.target_vmaf ?? targetVmaf}){#if e.plan.estimated_size != null && e.plan.skipped_reason == null} · predicted {bytes(e.plan.estimated_size)}{/if}
                    </p>
                  {:else if e.plan.skipped_reason === 'no size gain'}
                    <p class="headline mono">No CRF saves space at this quality</p>
                  {:else if e.plan.skipped_reason != null}
                    <p class="headline mono">Will not encode — {reasonText(e.plan.skipped_reason)}</p>
                  {/if}
                  {#if e.plan.stale}<p class="mono warn note">the file changed since this measurement</p>{/if}
                  {#if chartProbes.length > 0}
                    {@const n = chartProbes.length}
                    <!-- the chart carries the SHAPE; the table below is its
                         text alternative (issue #635's DoD) -->
                    <div
                      class="chart"
                      role="img"
                      aria-label="VMAF against CRF across {n} probes; the dashed amber line is the quality target VMAF {chartTarget}. The probe table holds the exact values."
                    >
                      <svg viewBox="0 0 {CHART_W} {CHART_H}" preserveAspectRatio="xMidYMid meet" aria-hidden="true">
                        <!-- bounds labels of the fixed 85–100 domain -->
                        <text x="2" y="12" class="axis-label">100</text>
                        <text x="2" y="72" class="axis-label">85</text>
                        <!-- the target line -->
                        <line x1="18" y1="{vmafY(chartTarget)}" x2="{CHART_W - 4}" y2="{vmafY(chartTarget)}" class="target-rule"></line>
                        <text x="{CHART_W - 4}" y="{vmafY(chartTarget) - 3}" class="target-label" text-anchor="end">TARGET {chartTarget}</text>
                        <!-- the measured trail -->
                        <polyline
                          points={chartProbes.map((p, i) => `${probeX(i, n)},${vmafY(p.vmaf ?? 0)}`).join(' ')}
                          class="trail"
                        ></polyline>
                        {#each chartProbes as p, i (i)}
                          <circle
                            cx={probeX(i, n)}
                            cy={vmafY(p.vmaf ?? 0)}
                            r="3"
                            class="dot"
                            class:under={(p.vmaf ?? 0) < chartTarget}
                          ></circle>
                          <text x={probeX(i, n)} y="92" class="axis-label" text-anchor="middle">CRF {p.crf}</text>
                        {/each}
                      </svg>
                    </div>
                    <table class="probes">
                      <thead>
                        <tr><th>CRF</th><th>VMAF</th><th>Verdict</th></tr>
                      </thead>
                      <tbody>
                        {#each chartProbes as p, i (i)}
                          <tr>
                            <td class="mono">CRF {crf(p.crf)}</td>
                            <td class="mono">{vmaf(p.vmaf, chartTarget)}</td>
                            <td class="mono" class:below={(p.vmaf ?? 0) < chartTarget} class:pass={(p.vmaf ?? 0) >= chartTarget}>
                              {(p.vmaf ?? 0) >= chartTarget ? '✓' : '✗ below target'}
                            </td>
                          </tr>
                        {/each}
                      </tbody>
                    </table>
                  {/if}
                </div>
              {:else if e.type === 'decision'}
                <div class="entry-body facts">
                  {#if e.skippedReason}
                    <div class="fact">
                      <span class="legend">VERDICT</span>
                      <span class="mono warn">Skipped — {reasonText(e.skippedReason)}</span>
                    </div>
                    {#if gateExplanation(e.skippedReason)}
                      <p class="explain dim">{gateExplanation(e.skippedReason)}</p>
                    {/if}
                  {:else}
                    <div class="fact">
                      <span class="legend">VERDICT</span>
                      <span class="mono measured">Eligible</span>
                    </div>
                    <p class="explain dim">The file qualifies for a measured re-encode: codec, resolution and size are inside the gates.</p>
                  {/if}
                </div>
              {:else if e.type === 'scanned'}
                <div class="entry-body facts">
                  {#if e.scannedAt}
                    <div class="fact">
                      <span class="legend">LAST SCANNED</span>
                      <span class="mono"><Time iso={e.scannedAt} /></span>
                    </div>
                  {/if}
                  {#if e.missingSince}
                    <div class="fact">
                      <span class="legend">MISSING SINCE</span>
                      <span class="mono bad"><Time iso={e.missingSince} /></span>
                    </div>
                  {/if}
                </div>
              {/if}
            </div>
          {/each}
        </div>
      {/if}
    </section>

    <!-- ══ related jobs: this file's own rows; the library runs collapsed ══ -->
    <section class="panel wide">
      <div class="panel-head"><span class="legend">RELATED JOBS</span></div>
      {#if relatedJobs.length === 0 && runJobs.length === 0}
        <div class="dim pad">no jobs for this file yet</div>
      {:else}
        <div class="job-list">
          {#each relatedJobs as job (job.id ?? `j-${job.kind}`)}
            {#if job.id != null}
              <a class="job-row mono" href={`#/jobs/${job.id}`} title="Open the job in the run log">
                <span class="j-id dim">#{job.id}</span>
                <span class="j-kind">{kindWord(job.kind)}</span>
                <span class="j-state {job.state === 'failed' ? 'bad' : job.state === 'done' ? 'ok' : 'dim'}">{stateWord(job.state)}</span>
                <span class="j-when dim">{job.started_at ? relative(job.started_at) : ''}</span>
              </a>
            {:else}
              <div class="job-row mono">
                <span class="j-id dim">—</span>
                <span class="j-kind">{kindWord(job.kind)}</span>
                <span class="j-state {job.state === 'failed' ? 'bad' : job.state === 'done' ? 'ok' : 'dim'}">{stateWord(job.state)}</span>
                <span class="j-when dim">{job.started_at ? relative(job.started_at) : ''}</span>
              </div>
            {/if}
          {/each}
          {#if runJobs.length > 0}
            <details class="runs">
              <summary class="mono dim">part of {runJobs.length} library run{runJobs.length === 1 ? '' : 's'}</summary>
              {#each runJobs as job (job.id ?? `r-${job.kind}`)}
                {#if job.id != null}
                  <a class="job-row mono" href={`#/jobs/${job.id}`} title="Open the job in the run log">
                    <span class="j-id dim">#{job.id}</span>
                    <span class="j-kind">{kindWord(job.kind)}</span>
                    <span class="j-state {job.state === 'failed' ? 'bad' : job.state === 'done' ? 'ok' : 'dim'}">{stateWord(job.state)}</span>
                    <span class="j-when dim">{job.started_at ? relative(job.started_at) : ''}</span>
                  </a>
                {:else}
                  <div class="job-row mono">
                    <span class="j-id dim">—</span>
                    <span class="j-kind">{kindWord(job.kind)}</span>
                    <span class="j-state {job.state === 'failed' ? 'bad' : job.state === 'done' ? 'ok' : 'dim'}">{stateWord(job.state)}</span>
                    <span class="j-when dim">{job.started_at ? relative(job.started_at) : ''}</span>
                  </div>
                {/if}
              {/each}
            </details>
          {/if}
        </div>
      {/if}
    </section>
  </div>
</div>

<style>
  .page { display: flex; flex-direction: column; gap: 14px; outline: none; }
  .page-head { display: flex; justify-content: space-between; align-items: baseline; }
  .back {
    background: transparent;
    border: none;
    color: var(--teal-ink);
    cursor: pointer;
    padding: 0;
    align-self: flex-start;
    font-size: var(--fs-legend);
    letter-spacing: var(--track-legend);
    text-transform: uppercase;
    /* SC 2.5.8 pointer-target floor */
    min-height: 24px;
  }
  .back:hover { text-decoration: underline; }
  .dim { color: var(--ink-dim); }
  .bad { color: var(--red); }
  .ok { color: var(--teal-ink); }
  .warn { color: var(--amber); }
  .measured { color: var(--teal-ink); font-weight: 600; }

  .hero {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 18px;
    flex-wrap: wrap;
  }
  .hero-name { margin: 0; }
  .folder { margin: 6px 0 8px; display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap; }
  .folder-btn {
    background: transparent;
    border: 1px dashed var(--seam);
    border-radius: var(--radius);
    color: var(--ink-dim);
    padding: 2px 8px;
    cursor: copy;
    text-align: left;
    /* a folder path is a token stream with no guaranteed break points */
    overflow-wrap: anywhere;
  }
  .folder-btn:hover { color: var(--ink); border-color: var(--ink-dim); }
  .copied { color: var(--teal-ink); }
  .copied.fail { color: var(--red); }
  .status-line { margin: 0 0 10px; display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap; }
  .status-line .summary.work { color: var(--amber); }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; }
  .hero-actions { display: flex; gap: 8px; align-items: center; }
  .reveal-err { max-width: 260px; word-break: break-word; }

  .act {
    background: var(--panel-raised);
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    color: var(--ink);
    padding: 6px 16px;
    cursor: pointer;
    font-size: var(--fs-legend);
    letter-spacing: var(--track-legend);
    text-transform: uppercase;
  }
  .act:hover:not(:disabled) { border-color: var(--teal); color: var(--teal-ink); }
  .act.quiet { border-color: var(--seam); color: var(--ink-dim); }
  .act:disabled { opacity: 0.4; cursor: default; }

  .cols {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }
  .panel {
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    background: var(--panel);
  }
  .panel.wide { grid-column: 1 / -1; }
  .panel-head {
    padding: 9px 14px;
    border-bottom: 1px solid var(--row-line);
  }
  .facts { display: flex; flex-direction: column; gap: 5px; padding: 12px 14px 14px; }
  .fact { display: flex; justify-content: space-between; gap: 12px; align-items: baseline; }
  .fact .legend { display: inline-flex; gap: 4px; align-items: center; }
  .fact.big .result { font-size: 15px; font-weight: 600; color: var(--amber); }
  .mono.path { word-break: break-all; text-align: right; }
  .pad { padding: 16px 14px; }

  /* ── timeline ── */
  .timeline { display: flex; flex-direction: column; }
  .entry { padding: 10px 14px; border-bottom: 1px solid var(--row-line); }
  .entry:last-child { border-bottom: none; }
  .entry-head { display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap; }
  .e-word {
    font-size: var(--fs-legend);
    letter-spacing: var(--track-legend);
    text-transform: uppercase;
    font-weight: 600;
  }
  .e-word.ok { color: var(--ok); }
  .e-word.work { color: var(--amber); }
  .e-word.fail { color: var(--red); }
  .e-word.idle { color: var(--ink-dim); }
  .e-word.dim { color: var(--ink-faint); }
  .e-gen { color: var(--ink-faint); font-size: 10.5px; }
  .e-current {
    color: var(--teal-ink);
    border: 1px solid var(--teal);
    border-radius: 2px;
    padding: 0 5px;
    font-size: 10.5px;
  }
  .e-when { margin-left: auto; }
  .entry-body { margin-top: 8px; min-width: 0; }
  .headline { margin: 0; color: var(--ink); }
  .note { margin: 6px 0 0; font-size: var(--fs-data); }
  .explain { margin: 2px 0 0; font-size: var(--fs-data); }
  .facts.entry-body { padding: 0; }

  /* ── the VMAF-vs-CRF chart ── */
  .chart { max-width: 560px; margin-top: 8px; }
  .chart svg { display: block; width: 100%; height: auto; }
  .axis-label { fill: var(--ink-faint); font-size: 8px; font-family: var(--font-mono); }
  .target-rule { stroke: var(--amber); stroke-width: 1; stroke-dasharray: 4 3; }
  .target-label { fill: var(--amber); font-size: 7.5px; letter-spacing: 0.5px; font-family: var(--font-mono); }
  .trail { fill: none; stroke: var(--teal); stroke-width: 1.5; }
  .dot { fill: var(--teal); }
  /* under-target: amber ring, teal fill — the drift chart's own convention */
  .dot.under { stroke: var(--amber); stroke-width: 1.5; }
  .probes {
    border-collapse: collapse;
    font-size: var(--fs-data);
    margin-top: 8px;
  }
  .probes th, .probes td {
    text-align: left;
    padding: 2px 10px 2px 0;
    border-bottom: 1px solid var(--row-line);
  }
  .probes th { color: var(--ink-faint); font-weight: 400; }
  .below { color: var(--red); }
  .pass { color: var(--teal-ink); }

  /* ── related jobs ── */
  .job-list { display: flex; flex-direction: column; padding: 6px 14px 12px; }
  .job-row {
    display: flex;
    gap: 14px;
    padding: 5px 0;
    border-bottom: 1px solid var(--row-line);
    font-size: var(--fs-data);
    color: var(--ink);
    text-decoration: none;
    min-width: 0;
  }
  .job-row:hover { color: var(--teal-ink); }
  .job-row:last-child { border-bottom: none; }
  .job-row .bad { color: var(--red); }
  .job-row .ok { color: var(--teal-ink); }
  .j-when { margin-left: auto; }
  .runs { padding: 4px 0; }
  .runs summary { cursor: pointer; padding: 4px 0; min-height: 24px; }
  .runs summary:hover { color: var(--ink); }

  /* below 768px a trail row becomes a card: the four inline cells wrap and
     clip on a phone; the card keeps #id + kind as the primary fact, the
     state and the time beneath (issue #636) */
  @media (max-width: 768px) {
    .job-row {
      display: grid;
      grid-template-columns: 1fr auto;
      grid-template-areas:
        'id kind'
        'state when';
      gap: 2px 10px;
      padding: 9px 0;
    }
    .j-id { grid-area: id; }
    .j-kind { grid-area: kind; font-weight: 600; }
    .j-state { grid-area: state; }
    .j-when { grid-area: when; margin-left: 0; }
  }

  @media (max-width: 820px) {
    /* same min-content clamp as the overview's 640px rule: a bare `1fr`
       track lets nowrap content set the track width */
    .cols { grid-template-columns: minmax(0, 1fr); }
  }
</style>
