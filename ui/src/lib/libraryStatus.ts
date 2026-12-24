/**
 * The library's per-title status derivation (issue #634): one pure helper
 * answers "where does this title stand?" from the same sources every other
 * surface reads — the live progress model, the queue, the stored plan, the
 * encode record and the scan's missing flag — so the table's Status column,
 * the filter chips and the totals can never disagree. The engine's reason
 * strings never reach the screen: everything routes through `reasonText`
 * (format.ts, the DESIGN.md glossary's one voice).
 */

import { jobPaths, pathKey, type Job, type JobOutcome, type Movie } from './api'
import { absolute, bytes, crf, isFailedOutcome, isStageRow, reasonText, vmaf } from './format'
import { STAGE_LABELS } from './progress.svelte'

/** The one status a library row can carry. The keys are the Status
 * column's vocabulary; the chips group them (see LIBRARY_CHIPS). */
export type LibraryStatusKey =
  | 'in-progress'
  | 'queued'
  | 'planned'
  | 'skipped'
  | 'encoded'
  | 'discarded'
  | 'failed'
  | 'missing'
  | 'untouched'

export interface LibraryStatus {
  key: LibraryStatusKey
  /** The cell's sentence, in the glossary's voice. */
  text: string
  /** Tooltip detail that left the columns (the CRF, a measured VMAF). */
  detail?: string
}

/** The inputs a row's status reads, resolved by the caller (the page) from
 * the shell's shared state — the derivation itself stays pure. */
export interface LibraryStatusContext {
  /** A running job is on this exact path right now. */
  runningHere?: boolean
  /** The running file's current stage (progress.svelte's stage ids). */
  runningStage?: string | null
  /** A queued job targets this path. */
  queuedHere?: boolean
  /** This title's 1-based position in the queue, when queuedHere — the
   * issue's "Queued (#2 in line)". Null when the trail carries no id. */
  queuedPosition?: number | null
  /** This title's newest job-trail outcome's raw error or reason, when
   * that outcome failed (the page resolves it with `isFailedOutcome`,
   * issue #665) — a newer success or skip supersedes an older failure. */
  failedReason?: string | null
  /** When the run that reported `failedReason` ended; null when a stopped
   * run goes on: it still carries the outcomes from before the stop. */
  failedAt?: string | null
  /** The clock for "Missing since" — injectable, so tests never wait. */
  now?: Date
}

/**
 * Derives a title's status. Priority order (each rule wins over the ones
 * below it):
 *
 * 1. a running job on this path — the file is being worked on now;
 * 2. a queued job on this path;
 * 3. the scan flagged the file missing — nothing downstream (plan,
 *    encode) describes an absent file, so it wins over both;
 * 4. the encode record was discarded — a declined swap is reported as
 *    lost work (issue #625), not as a failure or a measurement, and this
 *    check runs before the job trail's failed outcome so the one event
 *    never reads twice;
 * 5. the job trail's newest outcome for this title, when it failed and
 *    no encode record is newer — the trail is newest-first, so a newer
 *    success or skip supersedes an older failure (a failed-then-encoded
 *    title reads its real state, issue #752 round 1). The record is asked
 *    too because the trail has gaps: the watcher's jobs have a cap of
 *    their own, so the job that encoded the file can be gone while the
 *    older run that failed is still listed (issue #799);
 * 6. a stored plan that is not stale — a stale plan's prediction no longer
 *    holds (the file's mtime moved), so it reads as undecided;
 * 7. the encode record itself (a skip, or an applied encode);
 * 8. nothing — "Not yet decided".
 */
export function libraryStatus(movie: Movie, ctx: LibraryStatusContext = {}): LibraryStatus {
  const now = ctx.now ?? new Date()
  if (ctx.runningHere) {
    const stage = ctx.runningStage ?? null
    const label = stage != null ? (STAGE_LABELS[stage] ?? stage) : null
    return { key: 'in-progress', text: label ? `In progress — ${label}…` : 'In progress…' }
  }
  if (ctx.queuedHere) {
    return {
      key: 'queued',
      text: ctx.queuedPosition != null ? `Queued (#${ctx.queuedPosition} in line)` : 'Queued',
    }
  }
  if (movie.missing) {
    return {
      key: 'missing',
      text: movie.missing_since ? `Missing since ${absolute(movie.missing_since, now)}` : 'Missing',
    }
  }
  const encode = movie.encode
  if (encode?.outcome === 'discarded') {
    return {
      key: 'discarded',
      text: `Discarded — ${reasonText(encode.outcome_reason ?? 'the swap was declined')}`,
      detail: encode.crf != null ? `CRF ${crf(encode.crf)}` : undefined,
    }
  }
  // a run that is not over tries the file again, so its old outcome says
  // less than any record
  const encodedSince =
    encode?.encoded_at != null && (ctx.failedAt == null || encode.encoded_at >= ctx.failedAt)
  if (ctx.failedReason && !encodedSince) {
    return { key: 'failed', text: `Failed — ${reasonText(ctx.failedReason)}` }
  }
  const plan = movie.plan
  if (plan && !plan.stale) {
    if (plan.skipped_reason) {
      return { key: 'skipped', text: `Planned — skipped: ${reasonText(plan.skipped_reason)}` }
    }
    return {
      key: 'planned',
      text:
        plan.estimated_size != null
          ? `Planned — ≈${bytes(plan.estimated_size)} saving at CRF ${crf(plan.crf)}`
          : `Planned — at CRF ${crf(plan.crf)}`,
      detail: plan.achieved_vmaf != null ? `measured VMAF ${vmaf(plan.achieved_vmaf)}` : undefined,
    }
  }
  if (encode) {
    if ((encode.preset ?? '').startsWith('skipped') || encode.outcome === 'skipped') {
      return {
        key: 'skipped',
        text: encode.outcome_reason ? `Skipped — ${reasonText(encode.outcome_reason)}` : 'Skipped',
      }
    }
    if (encode.preset) {
      const saved =
        encode.input_size != null && encode.output_size != null
          ? encode.input_size - encode.output_size
          : null
      return {
        key: 'encoded',
        text: saved != null && saved > 0 ? `Encoded — saved ${bytes(saved)}` : 'Encoded',
        detail: encode.crf != null ? `CRF ${crf(encode.crf)}` : undefined,
      }
    }
  }
  return { key: 'untouched', text: 'Not yet decided' }
}

/** The glossary word for a status key: the title page's header badge and
 * any surface that shows the word beside the sentence (issue #635). */
export const STATUS_WORDS: Record<LibraryStatusKey, string> = {
  'in-progress': 'In progress',
  queued: 'Queued',
  planned: 'Planned',
  skipped: 'Skipped',
  encoded: 'Encoded',
  discarded: 'Discarded',
  failed: 'Failed',
  missing: 'Missing',
  untouched: 'Not yet decided',
}

/** A path's file name, which is all a per-file entry of a job carries. */
export const fileKey = (path: string): string => path.split(/[\\/]/).at(-1)!.toLowerCase()

const normPath = (path: string): string => path.replace(/[\\/]+/g, '/').toLowerCase()

/** A row of the job list whose failure still needs the operator, and why. */
export interface OpenFailure {
  job: Job
  error: string
}

interface DecidingRun {
  kind: string
  started: string
  /** what the run went over */
  roots: string[]
  /** the files it found, by name: how many have the name, and whether it left
   * one of them without a decision */
  found: Map<string, { count: number; undecided: boolean }>
}

/** The finished runs whose results are listed. One that found no file says
 * nothing about any: the media folder may not have been mounted yet. Nor does
 * one turned away as a whole: its entries name its own paths. A scan's result
 * has no entries, only the number of files. A file that an encode run skipped was decided about only if a
 * record says so (it may have been busy), a plan's entry says itself that it
 * left the file undecided, and an entry with an error is no decision. */
function decidingRuns(jobs: readonly Job[]): DecidingRun[] {
  const runs: DecidingRun[] = []
  for (const job of jobs) {
    const r = job.result as {
      outcomes?: JobOutcome[]
      plans?: JobOutcome[]
      movies?: number
    } | null
    const entries = r?.outcomes ?? r?.plans ?? []
    const files = r?.movies ?? entries.length
    if (job.state !== 'done' || !job.started_at || files === 0) continue
    const roots = jobPaths(job).map(pathKey)
    if (entries.some((o) => o.movie === '*' || roots.includes(pathKey(o.movie)))) continue
    const found: DecidingRun['found'] = new Map()
    for (const o of entries) {
      const undecided = o.undecided || o.state === 'skipped' || o.state === 'error'
      const same = found.get(fileKey(o.movie))
      found.set(fileKey(o.movie), {
        count: (same?.count ?? 0) + 1,
        undecided: undecided || same?.undecided === true,
      })
    }
    runs.push({ kind: job.kind as string, started: job.started_at, roots, found })
  }
  return runs
}

/** Whether `run` failed because `row`, a stage of one of its files, raised: the
 * row ended while it ran, and its own error is the row's with the exception's
 * type in front. The worker runs one job at a time. */
function endedBy(run: Job, row: Job): boolean {
  return (
    run.started_at != null &&
    run.finished_at != null &&
    row.finished_at != null &&
    run.started_at <= row.finished_at &&
    row.finished_at <= run.finished_at &&
    (run.error ?? '').endsWith(`: ${row.error ?? ''}`)
  )
}

/** The failures nothing has settled since, one row per file (issue #799: a run
 * stays listed until 100 newer ones have finished, long after the next run
 * encoded the file or failed on it again).
 *
 * A newer run of the same kind over the same folder decides again about every
 * file it finds there, so it settles what failed before it started: a file that
 * fails again has a newer row. For a decision or a search that failed, a plan
 * or an encode run does. A file that run left undecided stays open, and so does
 * one it did not find while the library has it: the folder could not be read,
 * or the library still waits for the file to come back (three scans, which one
 * start of the app can make). Without such a run, an
 * encode record from after the failure settles it; a discarded encode is lost
 * work itself and settles nothing. Of the open failures of one file only the
 * newest counts, and of the runs that failed as a whole the newest of its kind
 * over a folder. An encode that raised ends its run: its own row, which names
 * the file, stands for both. A stage row names its file by path, an outcome by
 * file name: titles that share the name count as one there, settled when all
 * are. */
export function openFailures(jobs: readonly Job[], movies: readonly Movie[]): OpenFailure[] {
  const titles = new Map<string, { id: string; settled: string }>()
  const pathsByName = new Map<string, string[]>()
  for (const m of movies) {
    const settled = m.encode?.outcome === 'discarded' ? '' : (m.encode?.encoded_at ?? '')
    const own = { id: pathKey(m.path), settled }
    titles.set(own.id, own)
    const name = fileKey(m.path)
    const paths = pathsByName.get(name) ?? []
    paths.push(own.id)
    pathsByName.set(name, paths)
    const shared = titles.get(name)
    titles.set(
      name,
      shared ? { id: name, settled: settled < shared.settled ? settled : shared.settled } : own,
    )
  }
  const runs = decidingRuns(jobs)
  const wentOver = (run: DecidingRun, path: string): boolean =>
    run.roots.some((root) => `${path}/`.startsWith(`${root}/`))
  const settles = (run: DecidingRun, name: string): boolean => {
    const { count, undecided } = run.found.get(name) ?? { count: 0, undecided: false }
    const known = (pathsByName.get(name) ?? []).filter((path) => wentOver(run, path))
    return !undecided && count >= known.length
  }
  const newerRunsOver = (job: Job): DecidingRun[] => {
    const paths = jobPaths(job).map(pathKey)
    const kinds = isStageRow(job) && job.kind !== 'encode' ? ['plan', 'encode'] : [job.kind]
    return runs.filter(
      (run) =>
        kinds.includes(run.kind) &&
        job.finished_at != null &&
        run.started > job.finished_at &&
        paths.length > 0 &&
        paths.every((path) => wentOver(run, path)),
    )
  }
  const reported = new Set<string>()
  const namedByRow = new Set<Job>()
  const open: OpenFailure[] = []
  for (const job of jobs) {
    if (namedByRow.has(job)) continue
    const newer = newerRunsOver(job)
    let failed: { file: string; error: string }[] = []
    if (job.state === 'failed') {
      const paths = jobPaths(job)
      failed = (paths.length > 0 ? paths : ['']).map((path) => ({
        file: pathKey(path),
        error: job.error ?? '',
      }))
    } else if (job.state === 'done') {
      const outcomes = (job.result as { outcomes?: JobOutcome[] } | null)?.outcomes ?? []
      failed = outcomes
        .filter(isFailedOutcome)
        .map((o) => ({ file: fileKey(o.movie), error: o.error ?? '' }))
    }
    let error: string | null = null
    for (const f of failed) {
      if (newer.some((run) => settles(run, fileKey(f.file)))) continue
      // a run over a folder is one failure per kind of run
      const title = titles.get(f.file) ?? {
        id: job.state === 'failed' && !isStageRow(job) ? `${job.kind} ${f.file}` : f.file,
        settled: '',
      }
      if (job.finished_at != null && title.settled >= job.finished_at) continue
      if (isStageRow(job)) {
        const run = jobs.find((other) => endedBy(other, job))
        if (run) namedByRow.add(run)
      }
      if (reported.has(title.id)) continue
      reported.add(title.id)
      error ??= f.error
    }
    if (error !== null) open.push({ job, error })
  }
  return open
}

/** The job-trail context the status derivation reads, resolved once for
 * a whole job list (the library page builds it per poll; the title page
 * reads the single entry it needs from the same maps — one derivation,
 * so the Status column and the title page's badge can never disagree).
 * Keys: normalized paths (queue) and movie names (failures). */
export interface JobStatusContexts {
  /** normalized path → the title's 1-based position in the queue */
  queuedPositions: Map<string, number>
  /** movie name (the server's outcomes and titles do not agree on it yet,
   * issue #801) → the newest outcome, when it FAILED (a newer success or
   * skip supersedes an older failure, issue #665): its raw reason and the
   * end of its run, as `libraryStatus` takes them */
  failures: Map<string, Pick<LibraryStatusContext, 'failedReason' | 'failedAt'>>
}

export function jobStatusContexts(jobs: readonly Job[]): JobStatusContexts {
  // the queue's line order is creation order (the job id): a queued job's
  // position is 1 + the queued jobs created before it — the trail's
  // newest-first order cannot carry it
  const queuedPositions = new Map<string, number>()
  const queued = jobs.filter((j) => j.state === 'queued' && j.id != null)
  ;[...queued]
    .sort((a, b) => (a.id as number) - (b.id as number))
    .forEach((j, i) => {
      for (const p of jobPaths(j)) {
        const key = normPath(p)
        if (!queuedPositions.has(key)) queuedPositions.set(key, i + 1)
      }
    })
  // the newest outcome per title name decides whether a failure still
  // reads: the trail is newest-first, so the first hit per name is the
  // newest (issue #665) — a title that failed once and was later encoded
  // or skipped shows its real state, not the superseded failure
  const newest = new Map<string, { failed: boolean; reason: string; at: string | null }>()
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
        at: job.finished_at ?? null,
      })
    }
  }
  const failures: JobStatusContexts['failures'] = new Map()
  for (const [name, o] of newest) {
    if (o.failed) failures.set(name, { failedReason: o.reason, failedAt: o.at })
  }
  return { queuedPositions, failures }
}

/** The density chip class (tokens.css) each status renders as. `discarded`
 * wears the red swatch — the glossary's "Discarded" is a lost-work bar, not
 * the amber skip hatch. */
export const STATUS_CHIP_CLASS: Record<LibraryStatusKey, string> = {
  'in-progress': 'progress',
  queued: 'untouched',
  planned: 'planned',
  skipped: 'skip',
  encoded: 'done',
  discarded: 'failed',
  failed: 'failed',
  missing: 'missing',
  untouched: 'untouched',
}

/** The ink tone each status' text carries: teal = planned (a prediction),
 * amber = work in progress, green = done, red = lost work, dim = no state. */
export const STATUS_TONE_CLASS: Record<LibraryStatusKey, string> = {
  'in-progress': 'tone-work',
  queued: 'tone-dim',
  planned: 'tone-planned',
  skipped: 'tone-dim',
  encoded: 'tone-ok',
  discarded: 'tone-fail',
  failed: 'tone-fail',
  missing: 'tone-fail',
  untouched: 'tone-dim',
}

/** Sort rank for the Status column: what needs attention first, what is
 * done next, what was never looked at last. */
export const STATUS_SORT_RANK: Record<LibraryStatusKey, number> = {
  'in-progress': 0,
  queued: 1,
  planned: 2,
  encoded: 3,
  skipped: 4,
  discarded: 5,
  failed: 6,
  missing: 7,
  untouched: 8,
}

/** One filter chip: the status keys it selects. The Skipped chip groups the
 * three states that hold no saving (a skip, a declined swap, a failed
 * attempt) — the totals' exclusion rule is the same grouping. */
export interface LibraryChip {
  key: StatusFilter
  label: string
  keys: readonly LibraryStatusKey[]
}

export type StatusFilter =
  | 'all'
  | 'in-progress'
  | 'queued'
  | 'planned'
  | 'encoded'
  | 'skipped'
  | 'untouched'
  | 'missing'

export const LIBRARY_CHIPS: readonly LibraryChip[] = [
  { key: 'all', label: 'All', keys: ['in-progress', 'queued', 'planned', 'skipped', 'encoded', 'discarded', 'failed', 'missing', 'untouched'] },
  { key: 'in-progress', label: 'In progress', keys: ['in-progress'] },
  { key: 'queued', label: 'Queued', keys: ['queued'] },
  { key: 'planned', label: 'Planned', keys: ['planned'] },
  { key: 'encoded', label: 'Encoded', keys: ['encoded'] },
  { key: 'skipped', label: 'Skipped', keys: ['skipped', 'discarded', 'failed'] },
  { key: 'untouched', label: 'Untouched', keys: ['untouched'] },
  { key: 'missing', label: 'Missing', keys: ['missing'] },
]

/** The bytes a row's Saving column stands for: realised for an applied
 * encode, the plan's prediction for a planned one, 0 for everything else —
 * a skipped, discarded or failed row holds no saving (issue #634's totals
 * rule applies to the column and the sort too). */
export function savingBytes(movie: Movie, status: LibraryStatus): number {
  const encode = movie.encode
  if (status.key === 'encoded' && encode?.input_size != null && encode.output_size != null) {
    return encode.input_size - encode.output_size
  }
  const plan = movie.plan
  if (status.key === 'planned' && plan?.estimated_size != null && movie.size != null) {
    return movie.size - plan.estimated_size
  }
  return 0
}

export interface LibraryTotals {
  titles: number
  /** The files' current size on disk, over the whole filtered set. */
  size: number
  /** Bytes the applied encodes realised. */
  realised: number
  /** Bytes the plans predict, if they hold. */
  predicted: number
}

/**
 * The totals bar's sums over the WHOLE filtered set (never the page slice).
 * Only an applied encode contributes to `realised` and only a live plan to
 * `predicted` — skipped, discarded and failed rows are excluded from every
 * saving sum (issue #634, test-pinned), and so are untouched, missing,
 * queued and running rows, which have neither a measurement nor a plan.
 */
export function libraryTotals(
  movies: readonly Movie[],
  statusOf: (movie: Movie) => LibraryStatus,
): LibraryTotals {
  let size = 0
  let realised = 0
  let predicted = 0
  for (const m of movies) {
    size += m.size ?? 0
    const key = statusOf(m).key
    const encode = m.encode
    if (key === 'encoded' && encode?.input_size != null && encode.output_size != null) {
      realised += encode.input_size - encode.output_size
    }
    const plan = m.plan
    if (key === 'planned' && plan?.estimated_size != null && m.size != null) {
      predicted += m.size - plan.estimated_size
    }
  }
  return { titles: movies.length, size, realised, predicted }
}

// ── view state: filter, search, folder, sort, page — mirrored into the
// library's hash (#/library?status=skipped&sort=size) so a link, a bookmark
// and a reload restore the same view (issue #634) ──

export type LibrarySortKey = 'file' | 'status' | 'size' | 'saving' | 'quality'

export interface LibraryView {
  status: StatusFilter
  query: string
  folder: string | null
  sort: LibrarySortKey
  asc: boolean
  page: number
}

export const LIBRARY_PAGE_SIZE = 100

export const DEFAULT_LIBRARY_VIEW: LibraryView = {
  status: 'all',
  query: '',
  folder: null,
  sort: 'file',
  asc: true,
  page: 1,
}

const SORT_KEYS: readonly string[] = ['file', 'status', 'size', 'saving', 'quality']
const STATUS_FILTER_KEYS: readonly string[] = [
  'all',
  'in-progress',
  'queued',
  'planned',
  'encoded',
  'skipped',
  'untouched',
  'missing',
]

/** Parses the library's hash (`#/library?status=skipped&sort=size`). An
 * unknown or missing value falls back to the default, so an old link or a
 * typo can never break the page. */
export function parseLibraryView(hash: string): LibraryView {
  const view: LibraryView = { ...DEFAULT_LIBRARY_VIEW }
  const query = hash.split('?')[1]
  if (!query) return view
  const params = new URLSearchParams(query)
  const status = params.get('status')
  if (status != null && STATUS_FILTER_KEYS.includes(status)) {
    view.status = status as StatusFilter
  }
  const sort = params.get('sort')
  if (sort != null && SORT_KEYS.includes(sort)) view.sort = sort as LibrarySortKey
  if (params.get('dir') === 'desc') view.asc = false
  view.query = params.get('q') ?? ''
  const folder = params.get('folder')
  view.folder = folder ? folder : null
  const page = Number(params.get('page'))
  if (Number.isInteger(page) && page >= 1) view.page = page
  return view
}

/** Serialises the view back into its hash; defaults are omitted, so the
 * plain view stays `#/library`. */
export function libraryViewHash(view: LibraryView): string {
  const params = new URLSearchParams()
  if (view.status !== 'all') params.set('status', view.status)
  if (view.query.trim() !== '') params.set('q', view.query.trim())
  if (view.folder != null) params.set('folder', view.folder)
  if (view.sort !== 'file') params.set('sort', view.sort)
  if (!view.asc) params.set('dir', 'desc')
  if (view.page > 1) params.set('page', String(view.page))
  const serialized = params.toString()
  return serialized === '' ? '#/library' : `#/library?${serialized}`
}
