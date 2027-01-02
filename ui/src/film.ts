/** What a film's page says (DESIGN.md, "The page of one
 * film"): the sizes, the quality, the original, the history and the technical
 * details, worked out from what the server sent. A value it did not send is
 * left out. */
import {
  pathKey,
  type EncodeRecord,
  type FileFailure,
  type Job,
  type LibraryPlan,
  type Movie,
  type MovieDetail,
  type RetainedFile,
} from './lib/api'
import { bitrate, isStageRow } from './lib/format'
import { verdict } from './status'
import { clockTime, fileSize, serverTime, spoken } from './words'

/** The newest record of a conversion that was applied. */
export function appliedRecord(detail: MovieDetail | null): EncodeRecord | undefined {
  return (detail?.history ?? [])
    .filter((row) => row.outcome === 'applied')
    .reduce<EncodeRecord | undefined>((newest, row) => ((row.id ?? 0) >= (newest?.id ?? 0) ? row : newest), undefined)
}

export function savedPercent(before: number | null | undefined, after: number | null | undefined): number | null {
  return before && after && after < before ? Math.round((1 - after / before) * 100) : null
}

export interface TestedSize {
  /** bytes */
  size: number
  /** whole percent smaller, rounded down; 0 means less than 1% */
  percent: number
}

/** The tested size of a film left alone after a test (issue #946): the plan
 * that left it alone measured a smaller output size at a CRF that met the
 * target. Null when the plan is stale, is not the plan that left the film
 * alone for the saving threshold, or has no tested size (an older record). */
export function testedSize(movie: Movie, plan: LibraryPlan | null | undefined): TestedSize | null {
  if (!plan || plan.stale || plan.skipped_reason !== 'saving below minimum') return null
  const decision = verdict(movie)
  if (decision.result !== 'left' || decision.reason !== plan.skipped_reason) return null
  const before = movie.size
  const size = plan.tested_size
  if (!before || size == null || size >= before) return null
  // rounded down, so "about N%" never reaches the threshold that skipped the
  // film (a saving of 14.9% under a 15% limit reads "about 14%")
  const percent = Math.floor(((before - size) / before) * 100 + 1e-9)
  return { size, percent }
}

export interface SizeBar {
  label: string
  value: string
  /** of the longest bar's width */
  fraction: number
  /** the new size is filled; the original is not */
  filled: boolean
  estimate?: boolean
}

export function sizeBars(
  before: [string, number],
  after: [string, number],
  estimate = false,
  afterValue?: string,
): SizeBar[] {
  const longest = Math.max(before[1], after[1])
  return [
    { label: before[0], value: fileSize(before[1]), fraction: before[1] / longest, filled: false },
    {
      label: after[0],
      value: afterValue ?? (estimate ? `about ${fileSize(after[1])}, estimated` : fileSize(after[1])),
      fraction: after[1] / longest,
      filled: true,
      estimate,
    },
  ]
}

export interface HistoryLine {
  at: number
  when: string
  text: string
}

export interface HistoryInput {
  movie: Movie
  /** null for a film that has no library row yet (still being copied) */
  detail: MovieDetail | null
  jobs: readonly Job[]
  failure: FileFailure | undefined
  original: RetainedFile | undefined
  /** the sentence a discarded attempt's reason reads as, with its space */
  notUsedReason: (reason: string) => string
  /** `config.app.auto_backlog`: a restart re-plans every unfinished film only
   * when it is on (default off) */
  autoBacklog?: boolean
  now: number
}

const byId = (a: Job, b: Job) => (b.id ?? 0) - (a.id ?? 0)

/** Why a conversion did not start at all. */
function didNotStart(job: Job): boolean {
  const error = job.error ?? (job.result?.error as string | undefined) ?? ''
  return (
    job.result?.skipped === true ||
    error.startsWith('not enough disk space') ||
    error.includes('not found!')
  )
}

function failedAfterStart(job: Job): boolean {
  if (job.result?.encoded || job.result?.declined || didNotStart(job)) return false
  return job.state === 'failed' || (job.state === 'done' && !!job.result?.error)
}

/** Which check and which test count: a run that converts writes both again,
 * although it only takes over the test's result. */
function checkAndTest(stages: Job[], input: HistoryInput): { at: number; text: string }[] {
  const { detail, movie } = input
  const done = (kind: Job['kind']) => stages.filter((job) => job.kind === kind && job.state === 'done').sort(byId)
  const searches = done('crf-search')
  const plan = detail?.plan

  let test: { at: number; text: string } | null = null
  /** when the test started: a check after it is a repetition */
  let started = Infinity
  const measured = searches.find((job) => job.result?.source === 'measured')
  if (measured) {
    const from = serverTime(measured.started_at)
    const to = serverTime(measured.finished_at)
    if (from !== null) {
      started = from
      const took = to === null ? '' : ` for ${spoken((to - from) / 1000)}`
      test = { at: from, text: `Tested short pieces${took}.` }
    }
  } else {
    const at = searches.length
      ? serverTime(searches[0].result?.measured_at as string | null | undefined)
      : plan?.probes?.length
        ? serverTime(plan.created_at)
        : null
    if (at !== null) {
      started = at
      test = { at, text: 'Tested short pieces.' }
    }
  }

  const replaced = appliedRecord(detail) !== undefined && !appliedRecord(detail)!.output_elsewhere
  const left = verdict(movie).result === 'left'
  if (test && plan && !plan.stale && !plan.skipped_reason && !replaced && !left) {
    const saved = savedPercent(movie.size, plan.estimated_size)
    if (saved !== null) test.text += ` The best size saved about ${saved}%.`
  }

  const check = done('decision').find((job) => {
    const at = serverTime(job.finished_at)
    return at !== null && at <= started
  })
  const lines: { at: number; text: string }[] = []
  if (check)
    lines.push({
      at: serverTime(check.finished_at)!,
      text: check.result?.eligible === true ? 'Checked. Worth trying.' : 'Checked.',
    })
  if (test) lines.push(test)
  return lines
}

/** The film's events, oldest first, each once. */
export function history(input: HistoryInput): HistoryLine[] {
  const { movie, detail, jobs, failure, original, now } = input
  const key = pathKey(movie.path)
  const stages = jobs.filter((job) => {
    const paths = job.payload.paths as string[] | undefined
    return isStageRow(job) && !!paths?.[0] && pathKey(paths[0]) === key
  })
  const lines: { at: number; text: string }[] = []
  const add = (at: number | null, text: string) => {
    if (at !== null) lines.push({ at, text })
  }

  add(serverTime(detail?.file.first_seen ?? movie.first_seen), 'Noticed in the folder.')
  lines.push(...checkAndTest(stages, input))

  const conversion = stages.filter((job) => job.kind === 'encode').sort(byId)[0]
  if (conversion && (conversion.state === 'running' || failedAfterStart(conversion)))
    add(serverTime(conversion.started_at), 'Started converting.')

  const applied = appliedRecord(detail)
  const records = [...(detail?.history ?? [])].sort((a, b) => (a.id ?? 0) - (b.id ?? 0))
  for (const row of records) {
    const at = serverTime(row.encoded_at)
    const converted = `Converted the whole film${row.encode_seconds ? ` in ${spoken(row.encode_seconds)}` : ''}.`
    if (row.outcome === 'applied') {
      add(at, converted)
      // not on the page of that smaller version itself
      if (row.output_elsewhere && pathKey(row.output_elsewhere) !== key)
        add(
          at,
          `The smaller version was put in another folder.${movie.size === row.input_size ? ' The film is unchanged.' : ''}`,
        )
    } else if (row.outcome === 'discarded') {
      add(at, converted)
      add(at, `The new version was not used.${input.notUsedReason(row.outcome_reason ?? '')}`)
    } else if (row.outcome === 'skipped') {
      if (row.encode_seconds) add(at, converted)
      add(
        at,
        row.outcome_reason === 'operator kept original'
          ? 'Restored the original. ShrinkRay leaves it alone until its bytes change.'
          : row.outcome_reason === 'kept-original check failed'
            ? 'Decided to leave it alone. ShrinkRay tries again if the file changes, after a restart with “Work the backlog on start” on, or when a new plan or encode job covers the film.'
            : input.autoBacklog
              ? 'Decided to leave it alone. ShrinkRay looks at it again if the file changes, or after a restart, which looks at every unfinished film again.'
              : 'Decided to leave it alone. ShrinkRay looks at it again if the file changes.',
      )
    }
  }

  if (original && applied && !applied.output_elsewhere) {
    // the swap comes before its record is written: never ahead of the conversion
    const kept = serverTime(original.created_at)
    if (kept !== null)
      add(Math.max(kept, serverTime(applied.encoded_at) ?? kept), 'Took the original’s place. The original was kept.')
  }

  if (failure && !failure.path_empty && ['failed', 'no_space', 'folder_unusable'].includes(failure.kind ?? ''))
    add(
      serverTime(failure.failed_at),
      `Conversion ${conversion && didNotStart(conversion) ? 'not started' : 'failed'}. Original unchanged.`,
    )

  if (movie.missing) add(serverTime(movie.missing_since), 'File not found.')

  return lines
    .sort((a, b) => a.at - b.at)
    .map(({ at, text }) => {
      const when = clockTime(at, now)
      return { at, text, when: when[0].toUpperCase() + when.slice(1) }
    })
}

export interface Detail {
  label: string
  value: string
}

/** Technical details: the only place for the server's own words and for CRF,
 * VMAF and internal reasons. */
export function technical(
  movie: Movie,
  detail: MovieDetail | null,
  applied: EncodeRecord | undefined,
  skipReason: string | null | undefined,
  error: string | null,
  now: number,
): Detail[] {
  const rows: Detail[] = [{ label: 'File', value: movie.path }]
  const add = (label: string, value: string | number | null | undefined) => {
    if (value !== null && value !== undefined && value !== '') rows.push({ label, value: String(value) })
  }
  if (applied) {
    add('New format', applied.output_elsewhere ? 'AV1' : detail?.file.codec?.toUpperCase())
    add(
      'Original',
      [
        applied.source_codec,
        applied.input_size ? fileSize(applied.input_size) : null,
        applied.input_bitrate ? bitrate(applied.input_bitrate * 1000) : null,
      ]
        .filter(Boolean)
        .join(', '),
    )
    if (applied.vmaf != null)
      add('VMAF', `${applied.vmaf.toFixed(1)}${applied.target_vmaf ? ` (target ${applied.target_vmaf})` : ''}`)
    add('CRF', applied.crf)
    add('Probes', applied.probe_count)
    if (applied.black_bars)
      add('Black bars', applied.black_bars.every((side) => side === 0) ? 'none' : 'removed')
  }
  add('Skip reason', skipReason)
  const plan = detail?.plan
  if (
    skipReason === 'target unreachable' &&
    plan?.skipped_reason === 'target unreachable' &&
    !plan.stale
  ) {
    if (plan.best_probe_vmaf != null) add('Best probe VMAF', plan.best_probe_vmaf.toFixed(2))
    if (plan.best_probe_crf != null) add('Best probe CRF', plan.best_probe_crf)
  }
  add('Error', error)
  // without an open failure nothing else holds why a version was not used
  if (error === null && movie.encode?.outcome === 'discarded') add('Not used because', movie.encode.outcome_reason)
  const scanned = serverTime(detail?.file.scanned_at)
  if (scanned !== null) add('Last looked at', clockTime(scanned, now))
  return rows
}
