import type { Job, Status } from '../src/lib/api.js'
import type { Fixture } from '../src/lib/fixtures.js'
import { FIXTURE_NOW, stamp, workload } from './generated.js'

/** The states of the Overview
 * (DESIGN.md, "States"): each one is the small
 * workload of `busy` with what the server would send differently then, so it
 * is held to the same checks as `busy`. */

const minutesAgo = (minutes: number): string => stamp(FIXTURE_NOW - minutes * 60_000)

/** A library small enough to read: 60 titles, 12 of them through a job. */
const base = (finished = 12): Fixture => workload({ titles: 53 + finished, finished })

const runs = (job: Job | Fixture['jobs'][number]) => job.state === 'running'

const status = (fixture: Fixture, more: Partial<Status>): Fixture => ({
  ...fixture,
  status: { ...fixture.status, ...more },
})

/** Nothing at work: no running job, no event, no run position. */
function still(fixture: Fixture, more: Partial<Status> = {}): Fixture {
  return status(
    { ...fixture, jobs: fixture.jobs.filter((job) => !runs(job)), events: [] },
    { run: null, ...more },
  )
}

/** Without an open failure. */
const settled = (fixture: Fixture): Fixture => ({ ...fixture, failures: { ids: [], newest: [] } })

/** The search still runs: no encode yet, one CRF tried and the next under way. */
function testing(fixture: Fixture): Fixture {
  const rows = fixture.jobs.filter((job) => runs(job) && job.payload.pipeline)
  const encode = rows[0]
  const search = fixture.jobs.find((job) => job.id === encode.id! - 1)!
  const events = fixture.events as { stage: string; probe?: { index: number; sample: number; vmaf: number | null }; chosen?: unknown }[]
  const until = events.findIndex(
    (event) => event.probe?.index === 2 && event.probe.sample === 4 && event.probe.vmaf === null,
  )
  const [path] = encode.payload.paths as string[]
  const { [path]: _notYet, ...plans } = fixture.plans
  return {
    ...fixture,
    plans,
    events: events.slice(0, until + 1),
    jobs: fixture.jobs
      .filter((job) => job !== encode)
      .map((job) =>
        job === search ? { ...job, state: 'running', result: null, finished_at: null } : job,
      ),
  }
}

/** The encode is over; the new version is being checked. */
function finishing(fixture: Fixture): Fixture {
  const last = fixture.events.at(-1) as { file: object }
  return {
    ...fixture,
    events: [
      ...fixture.events,
      {
        ...last,
        stage: 'verify',
        file: { ...last.file, stage: 'verify', step: 6 },
        detail: 'checking the encoded artifact',
      },
    ],
  }
}

/** Only the films that are through, and what belongs to them. */
function done(fixture: Fixture): Fixture {
  const library = fixture.library.filter(
    (movie) => movie.encode?.outcome === 'applied' || movie.encode?.outcome === 'skipped',
  )
  const paths = new Set(library.map((movie) => movie.path))
  const kept = (job: Fixture['jobs'][number]) =>
    !runs(job) &&
    job.state === 'done' &&
    (job.payload.paths as string[]).every((path) => paths.has(path))
  return still(settled({ ...fixture, library, jobs: fixture.jobs.filter(kept) }))
}

/** One of the finished films is gone from the folder. */
function oneMissing(fixture: Fixture): Fixture {
  const gone = fixture.library.find((movie) => movie.encode?.outcome_reason === 'hdr not supported')!
  return {
    ...fixture,
    library: fixture.library.map((movie) =>
      movie === gone ? { ...movie, missing: true, missing_since: minutesAgo(90) } : movie,
    ),
  }
}

export const OVERVIEW: Record<string, () => Fixture> = {
  overview: () => settled(base()),
  'overview-errors': () => base(),
  'overview-testing': () => testing(settled(base())),
  'overview-first-day': () => testing(base(0)),
  'overview-finishing': () => finishing(settled(base())),
  'overview-pausing': () =>
    status(settled(base()), {
      paused: 'paused by operator',
      paused_by: 'operator',
      paused_since: minutesAgo(5),
    }),
  'overview-paused': () =>
    still(settled(base()), {
      paused: 'paused by operator',
      paused_by: 'operator',
      paused_since: minutesAgo(900),
    }),
  'overview-manual': () =>
    still(settled(base()), {
      paused: 'a manual encode is running',
      paused_by: 'manual_encode',
      paused_since: minutesAgo(12),
    }),
  'overview-window': () => ({
    ...still(settled(base()), { encode_window: 'closed' }),
    config: { app: { auto_backlog: true, encode_window_start: '22:00', encode_window_end: '06:00' } },
  }),
  'overview-disk-full': () => still(settled(base()), { space_wait_free_bytes: 600_000_000 }),
  'overview-scanning': () => {
    // the watcher has not finished a walk yet: no clean-walk stamp is sent
    const fixture = still(settled(base()), { first_scan_done: false, unreadable_folders_at: null })
    const scan: Fixture['jobs'][number] = {
      id: Math.max(...fixture.jobs.map((job) => job.id!)) + 1,
      kind: 'scan',
      state: 'running',
      payload: { paths: ['/media'] },
      result: null,
      error: null,
      created_at: minutesAgo(1),
      started_at: minutesAgo(1),
      finished_at: null,
      result_omitted: false,
    }
    return { ...fixture, jobs: [scan, ...fixture.jobs] }
  },
  'overview-preparing': () => {
    const fixture = settled(base())
    return status(
      {
        ...fixture,
        events: [],
        jobs: fixture.jobs.filter((job) => !(runs(job) && job.payload.pipeline)),
      },
      { run: null },
    )
  },
  'overview-not-working': () =>
    still(settled(base()), {
      worker: 'stopped',
      worker_error: 'the worker gave up after 5 consecutive failed iterations; the last: database is locked',
    }),
  'overview-waiting': () => still(settled(base())),
  'overview-copying': () =>
    status(done(base()), {
      copying: [{ path: '/media/Filme/Being Copied (2026).mkv', first_seen: minutesAgo(4) }],
      watcher_looked_at: minutesAgo(1),
    }),
  'overview-done': () => done(base()),
  'overview-idle-errors': () => oneMissing(done(base())),
  'overview-interrupted': () => settled(base()),
}
