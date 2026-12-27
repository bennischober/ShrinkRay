/**
 * The library's per-title status derivation (issue #634): one pure helper
 * answers "where does this title stand?" from the same sources every other
 * surface reads — the live progress model, the queue, the stored plan, the
 * encode record and the scan's missing flag — so the table's Status column,
 * the filter chips and the totals can never disagree. The engine's reason
 * strings never reach the screen: everything routes through `reasonText`
 * (format.ts, the DESIGN.md glossary's one voice).
 */

import { jobPaths, pathKey, type FileFailure, type Job, type JobOutcome, type LibraryPlan, type Movie } from './api'
import { absolute, bytes, crf, parseStored, reasonText, vmaf } from './format'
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
  /** Why this title failed (`failureOf`): its open failure's error, or
   * the raw error or reason of its unsettled job-trail failure. */
  failedReason?: string | null
  /** The failure is one that a discarded record neither tells nor
   * follows (`failureOf`). */
  failedSinceDiscard?: boolean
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
 *    check runs before the failure so the one event never reads twice. A
 *    failure (open, or else from the job trail) that the record neither
 *    tells nor follows is a later attempt's, and wins over the old discard
 *    (issue #800);
 * 5. the file's open failure, which the server lists from the moment it
 *    happens (issue #800). Where the server has more open failures than it
 *    names, also a failure that the job trail recorded for this title and
 *    that nothing newer in it has settled (a failed-then-encoded title reads
 *    its real state, issue #752 round 1);
 * 6. a stored plan that is not stale, unless the encode record says more
 *    about the file (`recordStands`) — a stale plan's prediction no longer
 *    holds (the file's mtime or size moved, or a conversion replaced it
 *    since the last scan);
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
  if (encode?.outcome === 'discarded' && !ctx.failedSinceDiscard) {
    return {
      key: 'discarded',
      text: `Discarded — ${reasonText(encode.outcome_reason ?? 'the swap was declined')}`,
      detail: encode.crf != null ? `CRF ${crf(encode.crf)}` : undefined,
    }
  }
  if (ctx.failedReason) {
    return { key: 'failed', text: `Failed — ${reasonText(ctx.failedReason)}` }
  }
  const plan = movie.plan
  if (plan && !plan.stale && !recordStands(movie, plan)) {
    if (plan.skipped_reason) {
      return { key: 'skipped', text: `Planned — skipped: ${reasonText(plan.skipped_reason)}` }
    }
    // the plan's estimated size is the output's, not the saving
    const saving =
      plan.estimated_size != null && movie.size != null ? movie.size - plan.estimated_size : null
    return {
      key: 'planned',
      text:
        saving != null && saving > 0
          ? `Planned — ≈${bytes(saving)} saving at CRF ${crf(plan.crf)}`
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

/** Whether the last encode record says more about the file than its stored
 * plan. A plan stays stored after what was done with it, and a later run can
 * store it again without adding a record (issue #780). */
function recordStands(movie: Movie, plan: LibraryPlan): boolean {
  const encode = movie.encode
  if (!encode) return false
  if (encode.outcome === 'skipped' || (encode.preset ?? '').startsWith('skipped')) {
    if (!(storedMs(plan.created_at) > storedMs(encode.encoded_at))) return true
    // a skip older than the reasons has none, as a plan to convert has none
    if (plan.skipped_reason != null && plan.skipped_reason === encode.outcome_reason) return true
    return encode.outcome_reason === 'output not smaller' && plan.crf === encode.crf
  }
  // a finished encode stands while the file is what it read or wrote
  return encode.input_size === movie.size || encode.output_size === movie.size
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

/** A failure as a job's result records it: the raw reason, when the job
 * ended, and the server's mark. */
interface TrailFailure {
  reason: string
  at: string | null
  kind: NonNullable<JobOutcome['failure']>
}

/** The job-trail context the status derivation reads, resolved once for
 * a whole job list (the library page builds it per poll; the title page
 * reads the single entry it needs from the same maps — one derivation,
 * so the Status column and the title page's badge can never disagree).
 * Keys: normalized paths (queue, open failures) and `pathKey`s (the job
 * trail's failures). */
export interface JobStatusContexts {
  /** normalized path → the title's 1-based position in the queue */
  queuedPositions: Map<string, number>
  /** `pathKey` of the file → its newest failure that nothing newer has
   * settled (issue #665). Empty while the server names every open failure. */
  failedReasons: Map<string, TrailFailure>
  /** normalized path → the file's open failure */
  openFailures: Map<string, FileFailure>
}

const norm = (p: string): string => p.replace(/[\\/]+/g, '/').toLowerCase()

/** The open failure is the event a discarded record tells: a version that
 * was not used, for the reason the record names. */
export function tellsFailure(
  record: { outcome?: string; outcome_reason?: string | null } | null | undefined,
  open: FileFailure,
): boolean {
  if (record?.outcome !== 'discarded' || open.kind !== 'not_used') return false
  return record.outcome_reason != null && open.error.includes(record.outcome_reason)
}

const storedMs = (at: string | null | undefined): number =>
  (at ? parseStored(at)?.getTime() : undefined) ?? Number.NaN

/** The failure part of a title's status context. The open failure comes
 * first: a run that is still going has no outcome list yet. */
export function failureOf(
  ctx: JobStatusContexts,
  movie: Movie,
): Pick<LibraryStatusContext, 'failedReason' | 'failedSinceDiscard'> {
  const open = ctx.openFailures.get(norm(movie.path))
  // an encode record written after the job ended settled its failure
  const past = ctx.failedReasons.get(pathKey(movie.path))
  const settled = storedMs(movie.encode?.encoded_at) > storedMs(past?.at)
  return {
    failedReason: open?.error ?? (settled ? null : (past?.reason ?? null)),
    // a failure without a kind is older than the server's kinds: it may be
    // the discard itself. A record written after the failure is a later
    // attempt's (`shrinkray encode` leaves the older failure open). In the
    // job trail, a version not used is the discard's own event
    failedSinceDiscard: open
      ? open.kind != null &&
        !tellsFailure(movie.encode, open) &&
        !(storedMs(movie.encode?.encoded_at) > storedMs(open.failed_at))
      : past != null && past.kind !== 'not_used' && storedMs(past.at) > storedMs(movie.encode?.encoded_at),
  }
}

export function jobStatusContexts(
  jobs: readonly Job[],
  failures: readonly FileFailure[] = [],
  moreFailures = false,
): JobStatusContexts {
  // the queue's line order is creation order (the job id): a queued job's
  // position is 1 + the queued jobs created before it — the trail's
  // newest-first order cannot carry it
  const queuedPositions = new Map<string, number>()
  const queued = jobs.filter((j) => j.state === 'queued' && j.id != null)
  ;[...queued]
    .sort((a, b) => (a.id as number) - (b.id as number))
    .forEach((j, i) => {
      for (const p of jobPaths(j)) {
        const key = norm(p)
        if (!queuedPositions.has(key)) queuedPositions.set(key, i + 1)
      }
    })
  // the newest outcome that settled something decides whether an older failure
  // still reads: the trail is newest-first, so the first such hit per path wins
  // (issue #665). By path, not by name: a row's name is never the outcome's
  // `movie` (issue #801). What counts as a failure, and what decided nothing,
  // is the server's mark: a `skipped` entry can be either
  //
  // The job trail is read only while the server has more open failures than it
  // names, for the older ones: it settles failures without writing a job
  // (`shrinkray encode`), so a list that names all of them is the whole truth.
  // A truncated list switches the trail on for every title, so a failure settled
  // without a newer encode record can still read from an old result (#952).
  const newest = new Map<string, TrailFailure | null>()
  const planned = new Set<string>()
  for (const job of moreFailures ? jobs : []) {
    if (job.kind !== 'encode' && job.kind !== 'plan') continue
    const r = job.result as { outcomes?: JobOutcome[]; plans?: JobOutcome[] } | null
    const list = job.kind === 'encode' ? r?.outcomes : r?.plans
    if (!list) continue
    for (const o of list) {
      if (o.path == null || o.undecided) continue
      const key = pathKey(o.path)
      if (newest.has(key)) continue
      if (o.failure != null) {
        // a later plan settled a failed decision, not a failed encode
        if (o.failure === 'decision' && planned.has(key)) continue
        newest.set(key, {
          reason: o.error ?? o.reason ?? 'the encode failed',
          at: job.finished_at ?? null,
          kind: o.failure,
        })
      } else if (job.kind === 'plan') {
        planned.add(key)
      } else {
        newest.set(key, null)
      }
    }
  }
  const failedReasons = new Map<string, TrailFailure>()
  for (const [key, o] of newest) if (o) failedReasons.set(key, o)
  const openFailures = new Map(failures.map((f) => [norm(f.path), f]))
  return { queuedPositions, failedReasons, openFailures }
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
