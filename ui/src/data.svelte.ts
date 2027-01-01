/** The dashboard's share of the data layer: it polls `api.snapshot` at the
 * cadences of `connection.ts` and holds the event stream of
 * `progress.svelte.ts` open. Its one request beside them is `/api/config`: on
 * start, after unlocking and every `CONFIG_MS`. */
import {
  api,
  failedJobFiles,
  failedRuns,
  storedToken,
  storeToken,
  type Config,
  type FileFailures,
  type Job,
  type Movie,
  type Status,
} from './lib/api'
import { deriveConnection, POLL_ACTIVE, POLL_HIDDEN, POLL_IDLE } from './lib/connection'
import { connectEvents, eventsConnected, fileProgressFor, resetEvents } from './lib/progress.svelte'
import { filmIndex } from './films'
import { copyingMovie, waitingFilms } from './library'
import { stateOf, watcherHold } from './state'

/** How long "Connecting" may wait for a first answer (the specification's
 * "First load"). */
const FIRST_LOAD_MS = 10_000

/** How long the live events may be away before the page says so: a page that
 * is being opened has none yet. */
const INTERRUPTED_MS = 10_000

/** A saved setting applies while the server runs, so it is asked for again. */
const CONFIG_MS = 30_000

/** Why the page cannot show the current state: still asking, no answer at all,
 * or an answer that is not the state. */
export type Trouble = 'connecting' | 'lost' | 'answer'

export const TROUBLE_LINES: Record<Trouble, string> = {
  connecting: 'Connecting',
  lost: 'No connection to server',
  answer: 'The server answers with an error',
}

/** Printable ASCII, the only keys the server can accept: configured tokens are
 * ASCII-only, and a non-ASCII presented key now gets 401. Keys outside it are
 * still refused here because `fetch` cannot encode every character outside
 * latin-1 in a header (it rejects before sending, which would read as a server
 * that is not there). */
const SENDABLE = /^[\x20-\x7e]+$/

export class DashboardData {
  /** null until the first answered poll */
  library = $state.raw<Movie[] | null>(null)
  /** the last status that arrived, kept while there is no contact */
  status = $state.raw<Status | null>(null)
  /** grows with each poll answered after contact was lost */
  reconnects = $state(0)
  jobs = $state.raw<Job[]>([])
  failures = $state.raw<FileFailures>({ ids: [], newest: [] })
  /** the settings in effect, for the words that name them; null while unknown */
  config = $state.raw<Config | null>(null)
  /** since when the live events are away; null while they are up */
  private eventsDownSince = $state<number | null>(null)
  locked = $state(false)
  /** the server did not accept the last key */
  refused = $state(false)
  /** when the last poll was answered */
  lastOkAt = $state<number | null>(null)
  /** why the last poll failed; `status` is the code of an error answer */
  private failure = $state.raw<{ trouble: 'lost' | 'answer'; status: string | null } | null>(null)
  private now = $state(Date.now())
  private busy = false
  private startedAt = Date.now()

  /** Not `deriveConnection`'s `stale` as it is: that is also true while only
   * the live events are interrupted, and the server still answers then. */
  private connection = $derived(
    deriveConnection({
      hasSnapshot: this.library !== null,
      locked: this.locked,
      lastOkAt: this.lastOkAt,
      eventsUp: true,
      now: this.now,
    }),
  )

  /** null while the data is current. */
  trouble = $derived.by((): Trouble | null => {
    if (this.connection === 'live' || this.connection === 'locked') return null
    if (this.failure !== null) return this.failure.trouble
    // a poll that never returns fails nothing: only the clock can tell
    if (this.connection === 'loading' && this.now - this.startedAt < FIRST_LOAD_MS)
      return 'connecting'
    return 'lost'
  })

  /** What the shell says about the connection; empty while the data is current. */
  stateLine = $derived(this.trouble === null ? '' : TROUBLE_LINES[this.trouble])

  /** What the error answer was, as a sentence. */
  answerError = $derived(
    this.failure?.status ? `Error ${this.failure.status}.` : 'The answer could not be read.',
  )

  /** Why a key that was just sent got no verdict; empty otherwise. A failed
   * background poll says nothing about a key, so only `unlock` sets it. */
  keyUnanswered = $state('')

  /** Films with an open error (the badge on "Films"), or 0 while the data is
   * not current: a count is never drawn from old data. A file with both a
   * failure and `missing` counts once. */
  errorFilms = $derived.by(() => {
    if (this.connection !== 'live') return 0
    const failed = new Set(this.failures.newest.map((f) => f.path))
    const gone = (this.library ?? []).filter((m) => m.missing && !failed.has(m.path))
    return this.failures.ids.length + gone.length
  })

  /** Whether the live events have been away for long enough to say so. */
  interrupted = $derived(
    this.eventsDownSince !== null && this.now - this.eventsDownSince >= INTERRUPTED_MS,
  )

  failedRuns = $derived(failedRuns(this.jobs, this.status?.roots ?? []))

  /** Files and folders the newest finished (`done`) scan, plan or encode run
   * reports failed that no failure or library row names (issues #966, #1040). */
  jobFailures = $derived(
    failedJobFiles(this.jobs, this.status?.roots ?? [], {
      failures: this.failures.newest,
      library: this.library ?? [],
      unreadableFolders: this.status?.unreadable_folders ?? [],
      unreadableFoldersAt: this.status?.unreadable_folders_at ?? null,
    }),
  )

  /** The films with an open error, by path. */
  errorPaths = $derived(
    new Set([
      ...this.failures.newest.map((f) => f.path),
      ...(this.library ?? []).filter((m) => m.missing).map((m) => m.path),
    ]),
  )

  /** The newest open failure of each file that has one. */
  failureOf = $derived(new Map(this.failures.newest.map((f) => [f.path, f])))

  /** The files the watcher waits for because they are still being copied
   * (issue #945), and the one at each path. */
  copying = $derived(this.status?.copying ?? [])
  copyingOf = $derived(new Map(this.copying.map((file) => [file.path, file])))

  /** The watcher look at which each copying film was last listed: path -> the
   * `status.watcher_looked_at` of that status (issue #945). A film that left
   * `copying` while the watcher has not finished another look keeps its "not
   * listed" note instead of reading "moved, renamed or removed". */
  private copiedAtLook = $state.raw<Map<string, string>>(new Map())

  /** The catalogued films by path, as the server's library has them. */
  libraryFilms = $derived(new Map((this.library ?? []).map((m) => [m.path, m])))

  /** Every film the dashboard shows: the library plus a still-copied file
   * that has no row yet (issue #945). */
  displayFilms = $derived.by(() => {
    const library = this.library ?? []
    const known = new Set(library.map((movie) => movie.path))
    return [
      ...library,
      ...this.copying.filter((file) => !known.has(file.path)).map(copyingMovie),
    ]
  })

  /** The films by path, the still-copied ones included. */
  films = $derived(new Map(this.displayFilms.map((m) => [m.path, m])))

  /** The Films list's index, made again only when the library, the copying
   * files or the failures change. */
  filmIndex = $derived(filmIndex(this.displayFilms, this.failureOf, this.copyingOf))

  /** The path of the film at work; a path, so that a tick changes nothing. */
  atWork = $derived.by((): string | null => this.state.work?.path ?? null)

  /** The state in one sentence, on every page. */
  state = $derived.by(() => {
    const library = this.library ?? []
    const waiting = waitingFilms(library, this.errorPaths, null, this.copyingOf)
    return stateOf({
      trouble: this.trouble,
      status: this.status,
      jobs: this.jobs,
      library,
      config: this.config,
      view: fileProgressFor,
      eventsUp: eventsConnected(),
      errors:
        this.errorFilms +
        (this.connection === 'live'
          ? this.failedRuns.length +
            this.jobFailures.length +
            (this.status?.unreadable_folders?.length ?? 0)
          : 0),
      failedRuns: this.failedRuns,
      waiting: waiting.length,
      waitingOutsideCopying: waiting.filter((movie) => !this.copyingOf.has(movie.path)).length,
      now: this.now,
    })
  })

  /** What a film's page says while the data is not current: there is no
   * contact, or the server answered with an error (issue #945). */
  unansweredFilm = $derived(
    this.trouble === 'answer'
      ? 'The film shows once the server answers again.'
      : 'The film shows once there is contact with the server.',
  )

  /** Why the film at `path`, named by the address but absent from the list, is
   * not listed yet: no contact, the watcher is not looking, or its last look is
   * still owed; null while it looks normally, so the film may have been moved,
   * renamed or removed (issue #945). */
  notListedFor(path: string): string | null {
    if (this.trouble !== null) return this.unansweredFilm
    const hold = watcherHold(this.status, this.state.kind)
    if (hold !== null) return hold
    if (this.copiedAtLook.has(path))
      return 'ShrinkRay is looking through your folder again. It lists the film when it has finished.'
    return null
  }

  /** True when the server says it has nothing to list, and nothing that comes
   * first in the specification's order of states says otherwise. */
  noFilms = $derived(this.library !== null && this.state.kind === 'no-films')

  /** Changes with every conversion that is applied: its record, and then the
   * film's new size, which the server writes after the original was set
   * aside. */
  conversions = $derived(
    (this.library ?? [])
      .filter((m) => m.encode?.outcome === 'applied')
      .map((m) => `${m.encode!.encoded_at} ${m.size} ${m.path}`)
      .join('\n'),
  )

  /** Starts polling; returns the stop. */
  start(): () => void {
    let timer: ReturnType<typeof setTimeout> | undefined
    let stopped = false
    this.startedAt = this.now = Date.now()
    const poll = async () => {
      await this.refresh()
      if (stopped) return
      timer = setTimeout(poll, document.hidden ? POLL_HIDDEN : this.busy ? POLL_ACTIVE : POLL_IDLE)
    }
    const clock = setInterval(() => {
      this.now = Date.now()
      this.eventsDownSince = eventsConnected() ? null : (this.eventsDownSince ?? this.now)
    }, 1000)
    this.eventsDownSince = eventsConnected() ? null : this.now
    const settings = setInterval(() => void this.loadConfig(), CONFIG_MS)
    void this.loadConfig()
    void poll()
    connectEvents()
    return () => {
      stopped = true
      clearTimeout(timer)
      clearInterval(clock)
      clearInterval(settings)
    }
  }

  /** Tries the key the operator typed. A refused one leaves `refused` set. */
  async unlock(typed: string): Promise<void> {
    this.refused = false
    this.failure = null
    this.keyUnanswered = ''
    const key = typed.trim()
    if (!key) return
    if (!SENDABLE.test(key)) {
      this.refused = true
      return
    }
    storeToken(key)
    await this.refresh()
    if (this.locked) {
      // the cast undoes TypeScript's narrowing by the assignment above
      const failure = this.failure as DashboardData['failure']
      this.keyUnanswered = failure === null ? '' : TROUBLE_LINES[failure.trouble]
      return
    }
    // the stream was refused without the key: open it again now, not after
    // its backoff
    resetEvents()
    connectEvents()
    void this.loadConfig()
  }

  /** Remembers the copying films of this status against its watcher look. */
  private rememberCopying(status: Status): void {
    const looked = status.watcher_looked_at ?? null
    const listing = new Set((status.copying ?? []).map((file) => file.path))
    const known = new Set((this.library ?? []).map((movie) => movie.path))
    const next = new Map<string, string>()
    for (const [path, stamp] of this.copiedAtLook) {
      if (listing.has(path) || known.has(path)) continue
      if (stamp === looked) next.set(path, stamp)
    }
    if (looked !== null) for (const path of listing) next.set(path, looked)
    this.copiedAtLook = next
  }

  /** A setting that cannot be read is left out of the sentences that name it;
   * the Settings page says that it could not be loaded. */
  private async loadConfig(): Promise<void> {
    try {
      this.config = await api.config()
    } catch (error) {
      console.warn(error)
      this.config = null
    }
  }

  private async refresh(): Promise<void> {
    let key = storedToken()
    // one an earlier dashboard stored may be such a key
    if (key !== null && !SENDABLE.test(key)) {
      storeToken(null)
      this.refused = true
      key = null
    }
    try {
      const snap = await api.snapshot()
      // a 200 from something else, such as a proxy's page
      if (!snap?.status) throw new SyntaxError('not a snapshot')
      this.status = snap.status
      // a poll that hung for long failed nothing, but contact was lost too
      if (this.failure !== null || this.connection === 'stale') this.reconnects += 1
      // null means unchanged since the last poll: keep the copy
      if (snap.library !== null) this.library = snap.library
      if (snap.failures !== null) this.failures = snap.failures
      if (snap.jobs !== null) {
        this.jobs = snap.jobs
        this.busy = snap.jobs.some((j) => j.state === 'queued' || j.state === 'running')
      }
      this.locked = false
      this.refused = false
      this.failure = null
      this.keyUnanswered = ''
      this.now = this.lastOkAt = Date.now()
      this.rememberCopying(snap.status)
    } catch (error) {
      // the status alone: a parse error's text can hold "401" (a position)
      const status = /^API (\d+)/.exec((error as Error).message)?.[1] ?? null
      if (status === '401') {
        // an answer to an earlier key says nothing about the one stored now
        if (storedToken() !== key) return
        if (key) {
          storeToken(null)
          this.refused = true
        }
        this.failure = null
        this.keyUnanswered = ''
        this.locked = true
        return
      }
      console.warn(error)
      // fetch rejects with a TypeError when no answer arrived at all
      this.failure =
        error instanceof TypeError
          ? { trouble: 'lost', status: null }
          : { trouble: 'answer', status }
    }
  }
}
