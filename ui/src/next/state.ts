/** The state in one true sentence (docs/dashboard-redesign/README.md,
 * "States" and "Which state is shown"; issues #763, #769, #805). Several
 * conditions can hold at once, and the first in the specification's order
 * wins. Nothing here claims what the server did not say. */
import type { Config, Job, Movie, ProgressStage, Status } from '../lib/api'
import type { FileProgressView } from '../lib/progress.svelte'
import { counted, dayAndTime, serverTime } from './words'
import { finished, verdict } from './status'

export type StateKind =
  | 'connecting'
  | 'lost'
  | 'answer'
  | 'starting'
  | 'not-working'
  | 'converting'
  | 'finishing'
  | 'testing'
  | 'pausing'
  | 'paused'
  | 'manual'
  | 'scanning'
  | 'preparing'
  | 'disk'
  | 'copying'
  | 'no-films'
  | 'window'
  | 'done'
  | 'waiting'

/** The film at work. */
export interface Work {
  /** what is being done to it; "finishing" belongs to the conversion */
  phase: 'testing' | 'converting' | 'finishing'
  path: string
  /** the live model; null while it is not to be had */
  view: FileProgressView | null
}

export interface State {
  kind: StateKind
  /** the Overview's heading */
  sentence: string
  /** the line under it */
  line: string
  /** what the other pages say */
  short: string
  dot: 'ok' | 'mut' | 'err'
  work: Work | null
  firstDay: boolean
}

export interface StateInput {
  trouble: 'connecting' | 'lost' | 'answer' | null
  status: Status | null
  jobs: Job[]
  library: Movie[]
  config: Config | null
  /** the live model of a running job */
  view: (jobId: number) => FileProgressView | null
  eventsUp: boolean
  /** errors of films and failed runs together */
  errors: number
  failedRuns: Job[]
  /** films that are not done, the one at work among them; a film whose file
   * is still being copied counts as waiting too */
  waiting: number
  /** of those, the catalogued films whose file is not named by `status.copying`;
   * defaults to `waiting` when the caller does not separate them */
  waitingOutsideCopying?: number
  now: number
}

const TESTING: readonly ProgressStage[] = ['decision', 'bars', 'samples', 'crf-search']
const WORKING: readonly ProgressStage[] = [...TESTING, 'encode', 'verify', 'swap']

const runs = (job: Job) => job.state === 'running'
const stageRow = (job: Job) => typeof job.payload.pipeline === 'string'

/** The running jobs, and what they are doing: from the live events, and from
 * the jobs alone while there are none. */
function atWork(input: StateInput) {
  const running = input.jobs.filter(runs)
  const folder = running.find((job) => !stageRow(job) && (job.kind === 'plan' || job.kind === 'encode'))
  const view = input.eventsUp && folder?.id != null ? input.view(folder.id) : null
  const row = running.find((job) => stageRow(job))
  let work: Work | null = null
  if (view?.stage && WORKING.includes(view.stage) && view.path) {
    const phase = view.stage === 'encode' ? 'converting' : TESTING.includes(view.stage) ? 'testing' : 'finishing'
    work = { phase, path: view.path, view }
  } else if (!view?.stage && row) {
    const paths = row.payload.paths as string[] | undefined
    if (paths?.[0]) work = { phase: row.kind === 'encode' ? 'converting' : 'testing', path: paths[0], view: null }
  }
  const scanning = running.some(
    (job) => job.kind === 'scan' || (input.eventsUp && job.id != null && input.view(job.id)?.stage === 'scan'),
  )
  return { running, folder, view, work, scanning }
}

/** "3 days ago", "today", "yesterday". */
function ago(at: number, now: number): string {
  const { day } = dayAndTime(at, now)
  if (day === 'today' || day === 'yesterday') return day
  const midnight = (ms: number) => new Date(ms).setHours(0, 0, 0, 0)
  return `${Math.round((midnight(now) - midnight(at)) / 86_400_000)} days ago`
}

export function stateOf(input: StateInput): State {
  const { status, library, errors, waiting, now } = input
  const firstDay = library.length > 0 && !library.some((movie) => finished(movie))
  const make = (
    kind: StateKind,
    sentence: string,
    line = '',
    dot: State['dot'] = 'ok',
    work: Work | null = null,
    short = sentence,
  ): State => ({ kind, sentence, line, short, dot, work, firstDay })

  if (input.trouble === 'connecting' || (input.trouble === null && status === null))
    return make('connecting', 'Connecting', '', 'mut')
  if (input.trouble === 'lost') return make('lost', 'No connection to server', '', 'err')
  if (input.trouble === 'answer' || status === null)
    return make('answer', 'The server answers with an error', '', 'err')
  if (status.starting)
    return make('starting', 'Starting', 'ShrinkRay is checking for interrupted work. This can take a few minutes.', 'mut')
  if (status.worker === 'stopped')
    return make('not-working', 'Stopped', 'ShrinkRay can’t work on films. Restart it on the server.', 'err')

  const copying = status.copying ?? []
  // A film whose file the watcher is still copying is a film on the Films page
  // in Waiting, whether or not it has a library row, so the counts and step 12
  // include it there (issue #945).
  const catalogued = new Set(library.map((movie) => movie.path))
  const copyingOnly = copying.filter((file) => !catalogued.has(file.path)).length
  const cataloguedCopying = copying.length - copyingOnly
  const shown = library.length + copyingOnly
  const waitingAll = waiting + copyingOnly
  const waitingOutsideCopying =
    input.waitingOutsideCopying ?? Math.max(0, waiting - cataloguedCopying)

  const { running, folder, view, work, scanning } = atWork(input)
  const errorWords = errors > 0 ? counted(errors, 'error') : ''
  const withErrors = (word: string) => (errorWords ? `${word}, ${errorWords}` : word)

  if (work) {
    if (status.paused_by) return make('pausing', 'Pausing after this film', '', 'mut', work)
    if (work.phase === 'converting') {
      const percent = work.view?.encode?.percent
      return make(
        'converting',
        withErrors('Converting'),
        errors > 0 && input.failedRuns.length === 0 ? 'Other films in the queue are not affected.' : '',
        'ok',
        work,
        errors > 0 || percent == null ? withErrors('Converting') : `Converting, ${Math.floor(percent)}% done`,
      )
    }
    if (work.phase === 'finishing') return make('finishing', 'Finishing', '', 'ok', work)
    const run = status.run
    // the films still being copied are not in the run yet; count them so the
    // heading names the same films as the first day's found line (issue #945)
    const total = run ? run.total + copying.length : 0
    const sentence =
      firstDay && run && run.job_id === folder?.id
        ? `Testing film ${(run.done + 1).toLocaleString('en-US')} of ${total.toLocaleString('en-US')}`
        : 'Testing'
    return make('testing', sentence, '', 'ok', work)
  }

  if (status.paused_by === 'operator') {
    const since = serverTime(status.paused_since)
    let sentence = 'Paused'
    if (since !== null) {
      const { day, time } = dayAndTime(since, now)
      sentence = `Paused since ${day}, ${time}`
    }
    return make('paused', sentence, 'No films are converted until you resume.', 'mut')
  }
  if (status.paused_by === 'manual_encode')
    return make('manual', 'Waiting for a conversion you started yourself', '', 'mut')

  const spaceWait = typeof status.space_wait_free_bytes === 'number'
  const closed = status.encode_window === 'closed'
  if (
    scanning ||
    (library.length === 0 && !status.first_scan_done && status.watcher === 'running' && !closed && !spaceWait)
  )
    return make('scanning', 'Looking through your folder')
  if (folder || running.some((job) => job.kind === 'plan' || job.kind === 'encode') || view?.stage === 'paused')
    return make('preparing', withErrors('Preparing'), 'ShrinkRay is checking which films are next.')
  if (spaceWait) {
    // rounded down, so that it never reads as the floor the watcher waits for
    const free = (Math.floor(status.space_wait_free_bytes! / 1e8) / 10).toFixed(1)
    return make(
      'disk',
      'Stopped: disk almost full',
      `${free}\u00a0GB left. New films wait until at least 1.1\u00a0GB is free. ShrinkRay then goes on by itself.`,
      'err',
    )
  }
  if (copying.length > 0 && (library.length === 0 || waitingOutsideCopying === 0)) {
    const n = copying.length
    return make(
      'copying',
      withErrors('Being copied'),
      `${counted(n, 'film')} ${n === 1 ? 'is' : 'are'} still being copied. ` +
        `${n === 1 ? 'Its turn comes' : 'Their turns come'} once ` +
        `${n === 1 ? 'the copy is' : 'the copies are'} complete.`,
    )
  }
  if (library.length === 0 && (status.first_scan_done || status.watcher === 'stopped'))
    return make('no-films', 'No films listed', '', 'err')
  if (closed) {
    const from = input.config?.app?.encode_window_start
    const to = input.config?.app?.encode_window_end
    return make(
      'window',
      from ? `Waiting until ${from}` : 'Waiting for the time window',
      from && to ? `ShrinkRay converts films only between ${from} and ${to}.` : '',
      'mut',
    )
  }

  const done = `${(shown - waitingAll).toLocaleString('en-US')} of ${shown.toLocaleString('en-US')} done`
  const sentence = errorWords ? `Idle, ${errorWords}` : `Idle, ${done}`
  if (waitingAll === 0 && !input.jobs.some((job) => job.state === 'queued' || job.state === 'running')) {
    const last = Math.max(
      ...library.filter((m) => finished(m)).map((m) => serverTime(verdict(m).at) ?? -Infinity),
      -Infinity,
    )
    const since = Number.isFinite(last) ? ` Last film finished ${ago(last, now)}.` : ''
    return make('done', sentence, `Queue is empty.${since}`)
  }
  let line = ''
  if (waitingAll > 0) {
    const films = `${counted(waitingAll, 'film')} ${waitingAll === 1 ? 'is' : 'are'} waiting`
    line = input.failedRuns.some((job) => job.kind === 'encode')
      ? `${films}. The run that converts them failed.`
      : `${films} for ${waitingAll === 1 ? 'its' : 'their'} turn.`
  }
  return make('waiting', sentence, line)
}

/** Why the watcher is not listing films right now, for a film address that is
 * not in the list; null while ShrinkRay looks normally, so a film the list does
 * not hold may have been moved, renamed or removed (issue #945). */
export function watcherHold(status: Status | null, kind: StateKind): string | null {
  if (status === null) return null
  if (status.starting)
    return 'ShrinkRay is starting. It lists the film again once it has looked through your folder.'
  if (status.watcher === 'stopped')
    return 'ShrinkRay stopped watching your folder. It lists the film again once it is running.'
  if (status.paused_by === 'operator')
    return 'ShrinkRay is paused. It lists the film again when you resume.'
  if (status.paused_by === 'manual_encode')
    return 'ShrinkRay is waiting for a conversion you started yourself. It lists the film again when it continues.'
  if (status.encode_window === 'closed')
    return 'ShrinkRay is not looking for new films until its time window opens. It lists the film again then.'
  if (typeof status.space_wait_free_bytes === 'number')
    return 'ShrinkRay is waiting for free disk space. It lists the film again when it continues.'
  if (!status.first_scan_done)
    return 'ShrinkRay has not finished looking through your folder. It lists the film when it has.'
  if (kind === 'scanning')
    return 'ShrinkRay is looking through your folder. It lists the film when it has finished.'
  return null
}
