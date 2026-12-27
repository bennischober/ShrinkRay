/** The new dashboard's share of the data layer: it polls `api.snapshot` at the
 * cadences of `connection.ts` and holds the event stream of
 * `progress.svelte.ts` open. It adds no request of its own. */
import { api, isAuthFailure, type FileFailures, type Movie, type Status } from '../lib/api'
import { deriveConnection, POLL_ACTIVE, POLL_HIDDEN, POLL_IDLE } from '../lib/connection'
import { connectEvents } from '../lib/progress.svelte'

/** How long "Connecting" may wait for a first answer (the specification's
 * "First load"). */
const FIRST_LOAD_MS = 10_000

export class DashboardData {
  /** null until the first answered poll */
  library = $state.raw<Movie[] | null>(null)
  /** the last status that arrived, kept while there is no contact */
  status = $state.raw<Status | null>(null)
  /** grows with each poll answered after contact was lost */
  reconnects = $state(0)
  failures = $state.raw<FileFailures>({ ids: [], newest: [] })
  locked = $state(false)
  private lastOkAt = $state<number | null>(null)
  /** why the last poll failed, in the words the header shows */
  private failure = $state<string | null>(null)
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

  /** What the shell says about the connection; empty while the data is current. */
  stateLine = $derived.by(() => {
    if (this.connection === 'live' || this.connection === 'locked') return ''
    if (this.failure !== null) return this.failure
    // a poll that never returns fails nothing: only the clock can tell
    if (this.connection === 'loading' && this.now - this.startedAt < FIRST_LOAD_MS)
      return 'Connecting'
    return 'No connection to server'
  })

  /** Films with an open error (the badge on "Films"), or 0 while the data is
   * not current: a count is never drawn from old data. A file with both a
   * failure and `missing` counts once. */
  errorFilms = $derived.by(() => {
    if (this.connection !== 'live') return 0
    const failed = new Set(this.failures.newest.map((f) => f.path))
    const gone = (this.library ?? []).filter((m) => m.missing && !failed.has(m.path))
    return this.failures.ids.length + gone.length
  })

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
    const clock = setInterval(() => (this.now = Date.now()), 1000)
    void poll()
    connectEvents()
    return () => {
      stopped = true
      clearTimeout(timer)
      clearInterval(clock)
    }
  }

  private async refresh(): Promise<void> {
    try {
      const snap = await api.snapshot()
      this.status = snap.status
      // a poll that hung for long failed nothing, but contact was lost too
      if (this.failure !== null || this.connection === 'stale') this.reconnects += 1
      // null means unchanged since the last poll: keep the copy
      if (snap.library !== null) this.library = snap.library
      if (snap.failures !== null) this.failures = snap.failures
      if (snap.jobs !== null)
        this.busy = snap.jobs.some((j) => j.state === 'queued' || j.state === 'running')
      this.locked = false
      this.failure = null
      this.now = this.lastOkAt = Date.now()
    } catch (error) {
      if (isAuthFailure(error)) {
        this.locked = true
        return
      }
      console.warn(error)
      // fetch rejects with a TypeError when no answer arrived at all
      this.failure =
        error instanceof TypeError ? 'No connection to server' : 'The server answers with an error'
    }
  }
}
