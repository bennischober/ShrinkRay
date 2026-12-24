import { describe, expect, it } from 'vitest'
import type { ViteDevServer } from 'vite'
import { fixtureMock, jobsWindow } from '../../fixtureMock.js'
import { busy } from '../../fixtures/generated.js'
import type { Job, Movie } from './api'
import { jobStatusContexts, libraryStatus, openFailures } from './libraryStatus'

/** The fixture mock's jobs window (issue #799): the mock must answer the
 * way the resident app's `all_jobs` does after the fix — real (non-stage)
 * jobs and young stage rows each get the limit for themselves, and every
 * running or queued row is served whatever the limit holds. A naive first-N
 * slice of the fixture array would reproduce the exact crowd-out that made
 * the dashboard report idle mid-run. */

const NOW = Date.parse('2026-12-15T12:00:00Z')

function job(
  id: number,
  state: Job['state'],
  kind: Job['kind'],
  createdHoursAgo: number,
  stage = false,
): Job {
  const created = new Date(NOW - createdHoursAgo * 3600_000).toISOString()
  return {
    id,
    kind,
    state,
    payload: stage
      ? { paths: [`/m/file-${id}.mkv`], pipeline: 'encode' }
      : { paths: [`/m/file-${id}.mkv`] },
    result: null,
    error: null,
    created_at: created,
    started_at: state === 'queued' ? null : created,
    finished_at: state === 'done' || state === 'failed' ? created : null,
  }
}

/** The #799 shape: real terminated rows at low ids, stage rows newer. */
function crowdedHistory(realCount: number, stageCount: number): Job[] {
  const jobs: Job[] = []
  for (let i = 0; i < stageCount; i += 1) {
    jobs.push(job(realCount + 1 + i, 'done', 'crf-search', 1, true))
  }
  for (let i = realCount; i >= 1; i -= 1) {
    jobs.push(job(i, 'done', 'encode', 2))
  }
  return jobs
}

describe('jobsWindow (the fixture mock mirrors all_jobs, issue #799)', () => {
  it('real jobs and stage rows each get the limit for themselves', () => {
    const window = jobsWindow(crowdedHistory(150, 300), 100, new Date(NOW))
    const ids = window.map((j) => j.id as number)
    // the newest 100 real rows survive the limit, and the newest 100 of the
    // 300 stage rows are served beside them, never instead of them
    expect(window.length).toBe(200)
    expect(ids.filter((id) => id <= 150)).toEqual(
      Array.from({ length: 100 }, (_, i) => 150 - i),
    )
    expect(ids.filter((id) => id > 150)).toEqual(
      Array.from({ length: 100 }, (_, i) => 450 - i),
    )
  })

  it('a stage row older than the age window is not served', () => {
    const jobs = [
      job(2, 'done', 'crf-search', 25, true),
      job(3, 'done', 'crf-search', 1, true),
      job(1, 'done', 'encode', 2),
    ]
    const ids = jobsWindow(jobs, 100, new Date(NOW)).map((j) => j.id)
    expect(ids).toEqual([3, 1])
  })

  it('a failed stage row has a limit of its own and no age window', () => {
    const jobs = [
      ...Array.from({ length: 120 }, (_, i) => job(300 + i, 'done', 'crf-search', 1, true)),
      ...Array.from({ length: 105 }, (_, i) => job(100 + i, 'failed', 'decision', 25, true)),
      job(1, 'done', 'encode', 2),
    ]
    const window = jobsWindow(jobs, 100, new Date(NOW))
    expect(window).toHaveLength(201)
    expect(window.filter((j) => j.state === 'failed').map((j) => j.id)).toEqual(
      Array.from({ length: 100 }, (_, i) => 204 - i),
    )
  })

  it('every running and queued row rides along whatever the window holds', () => {
    const jobs: Job[] = [
      job(1, 'running', 'encode', 3),
      job(2, 'queued', 'encode', 0),
    ]
    for (let i = 152; i >= 3; i -= 1) jobs.push(job(i, 'done', 'encode', 2))
    const ids = jobsWindow(jobs, 100, new Date(NOW)).map((j) => j.id as number)
    // a full window of newer real rows must not hide the live work
    expect(ids).toContain(1)
    expect(ids).toContain(2)
    expect(ids.length).toBe(102)
  })

  it('the result is newest-id first and carries every row once', () => {
    const jobs: Job[] = [
      job(10, 'running', 'crf-search', 0, true),
      job(1, 'running', 'encode', 3),
      job(9, 'done', 'encode', 1),
    ]
    const window = jobsWindow(jobs, 2, new Date(NOW))
    const ids = window.map((j) => j.id)
    expect(ids).toEqual([10, 9, 1])
  })

  it("the watcher's one-file jobs have a limit of their own", () => {
    const jobs: Job[] = [job(1, 'done', 'encode', 2)]
    for (let i = 2; i <= 151; i += 1) {
      const file = job(i, 'done', 'encode', 1)
      jobs.push({ ...file, payload: { ...file.payload, watcher: true } })
    }
    const ids = jobsWindow(jobs, 100, new Date(NOW)).map((j) => j.id)
    expect(ids).toHaveLength(101)
    expect(ids).toContain(1)
  })

  it('a file that failed outlasts the one-file jobs that worked', () => {
    const file = (id: number, state: string, error?: string): Job => ({
      ...job(id, 'done', 'encode', 1),
      payload: { path: `/m/${id}.mkv`, watcher: true },
      result: { outcomes: [{ movie: `${id}.mkv`, state, error }] },
    })
    const raised = { ...file(3, ''), state: 'failed', result: null, error: 'gone' } as Job
    const jobs = [
      job(0, 'done', 'encode', 2),
      file(1, 'failed', 'HandBrakeCLI exited with 3'),
      file(2, 'skipped', 'the swap was declined: the source changed'),
      raised,
      ...Array.from({ length: 100 }, (_, i) => file(4 + i, i % 2 ? 'encoded' : 'skipped')),
    ]
    const window = jobsWindow(jobs, 100, new Date(NOW))
    expect(window).toHaveLength(104)
    expect(openFailures(window, []).map((f) => f.job.id)).toEqual([3, 2, 1])
    expect(jobsWindow(jobs, 2, new Date(NOW)).map((j) => j.id)).toEqual([103, 102, 3, 2, 0])
    const later = [...jobs, file(104, 'failed', 'HandBrakeCLI exited with 3')]
    expect(jobsWindow(later, 2, new Date(NOW)).map((j) => j.id)).toEqual([104, 103, 102, 3, 0])
  })

  it('lists every run and sends only the newest results of a kind', () => {
    const run = (id: number, kind: Job['kind']): Job => ({
      ...job(id, 'done', kind, 1),
      result: { outcomes: ['x'.repeat(300 * 1024)] } as unknown as Job['result'],
    })
    const jobs = [1, 2, 3].map((id) => run(id, 'encode')).concat([4, 5, 6].map((id) => run(id, 'plan')))
    const listed = jobsWindow(jobs, 100, new Date(NOW))
    expect(listed.map((j) => j.id)).toEqual([6, 5, 4, 3, 2, 1])
    expect(listed.filter((j) => j.result_omitted).map((j) => j.id)).toEqual([4, 1])
    expect(listed.filter((j) => j.result === null).map((j) => j.id)).toEqual([4, 1])
  })

  it('a stopped run never takes the results of the last finished one', () => {
    const run = (id: number, state: Job['state']): Job => ({
      ...job(id, state, 'encode', 1),
      result: { outcomes: ['x'.repeat(600 * 1024)] } as unknown as Job['result'],
    })
    const jobs = [run(1, 'done'), run(2, 'cancelled'), run(3, 'running')]
    expect(jobsWindow(jobs, 100, new Date(NOW)).filter((j) => j.result_omitted)).toEqual([])
  })

  it('a failure stays taken back when the later encode has left the window', () => {
    // the watcher's jobs have a cap of their own, so the job that encoded the
    // file goes before the older folder run in which it failed
    const run = (id: number, hoursAgo: number, outcome: object, watcher = false): Job => ({
      ...job(id, 'done', 'encode', hoursAgo),
      payload: watcher ? { path: `/m/${id}.mkv`, watcher: true } : { path: '/m' },
      result: { outcomes: [outcome] } as unknown as Job['result'],
    })
    const jobs = [
      run(1, 5, { movie: 'x.mkv', state: 'failed', error: 'HandBrake exited with 3' }),
      run(2, 4, { movie: 'x.mkv', state: 'done' }, true),
      ...Array.from({ length: 100 }, (_, i) =>
        run(3 + i, 1, { movie: `file-${3 + i}.mkv`, state: 'done' }, true),
      ),
    ]
    const window = jobsWindow(jobs, 100, new Date(NOW))
    expect(window.some((j) => j.id === 1)).toBe(true)
    expect(window.some((j) => j.id === 2)).toBe(false)
    const status = (encodedAt: string | null | undefined) =>
      libraryStatus(
        {
          name: 'x.mkv',
          encode: { preset: 'av1', outcome: 'applied', encoded_at: encodedAt },
        } as Movie,
        jobStatusContexts(window).failures.get('x.mkv'),
      ).key
    expect(status(jobs[1].finished_at)).toBe('encoded')
    // the record is written before the run ends, both in the same second
    expect(status(jobs[0].finished_at)).toBe('encoded')
    // an encode from before the failed run takes nothing back
    expect(status(job(0, 'done', 'encode', 6).finished_at)).toBe('failed')
    expect(status(null)).toBe('failed')
  })

  it('a resumed run does not call a file failed that it has encoded since', () => {
    // it keeps the outcomes from before the stop until it ends
    const outcomes = [{ movie: 'x.mkv', state: 'failed', error: 'HandBrake exited with 3' }]
    for (const state of ['queued', 'running'] as const) {
      const resumed: Job = {
        ...job(1, state, 'encode', 5),
        result: { outcomes } as unknown as Job['result'],
      }
      const failure = jobStatusContexts([resumed]).failures.get('x.mkv')
      const encode = { preset: 'av1', outcome: 'applied', encoded_at: '2026-12-15 08:00:00' }
      expect(libraryStatus({ name: 'x.mkv', encode } as Movie, failure).key).toBe('encoded')
      expect(libraryStatus({ name: 'x.mkv', encode: null } as Movie, failure).key).toBe('failed')
    }
  })

  it('a deep queue does not use up the limit of the finished rows', () => {
    const jobs: Job[] = [job(1, 'done', 'encode', 2)]
    for (let i = 2; i <= 121; i += 1) jobs.push(job(i, 'queued', 'encode', 0))
    const ids = jobsWindow(jobs, 100, new Date(NOW)).map((j) => j.id)
    expect(ids).toHaveLength(121)
    expect(ids).toContain(1)
  })

  it('a non-positive limit empties the window but keeps the live rows', () => {
    const jobs: Job[] = [job(1, 'running', 'encode', 3), job(2, 'done', 'encode', 2)]
    for (const limit of [0, -1]) {
      expect(jobsWindow(jobs, limit, new Date(NOW)).map((j) => j.id)).toEqual([1])
    }
  })
})

/** The mock's middleware applied to the generated busy fixture: the wiring
 * under test, not only the rule. */
type MiddlewareHandler = (req: unknown, res: unknown, next: () => void) => void

function driveMiddleware(url: string): { body: string | undefined } {
  let handler: MiddlewareHandler | undefined
  const plugin = fixtureMock('/nonexistent')
  const hook = plugin.configureServer
  // Vite's Plugin hooks are ObjectHooks: the function itself, or {handler}.
  // The mock's configureServer uses no `this`, so the hook is called as a
  // plain function here.
  const register = (typeof hook === 'function' ? hook : hook?.handler) as (
    server: ViteDevServer,
  ) => void
  if (!register) throw new Error('the mock never registered its middleware')
  register({
    middlewares: {
      use: (h: MiddlewareHandler) => {
        handler = h
      },
    },
  } as unknown as ViteDevServer)
  if (!handler) throw new Error('the mock never registered its middleware')
  const res = {
    statusCode: 0,
    setHeader: () => {},
    end: (body?: string) => {
      res.body = body
    },
    body: undefined as string | undefined,
  }
  handler({ url, headers: {} }, res, () => {
    throw new Error(`next() called for ${url}`)
  })
  return res
}

describe('fixtureMock honours the jobs limit (issue #799)', () => {
  it('the snapshot route slices with the window rule, not first-N', () => {
    const response = driveMiddleware('/api/snapshot?fixture=busy&jobs_limit=5')
    const body = JSON.parse(response.body!) as { jobs: Job[] }
    const ids = body.jobs.map((j) => j.id as number)
    // busy carries one running stage row (1000), the running folder job (1),
    // 40 queued rows (2-41) and 300 finished rows (42-341): at limit 5 the
    // window is the five newest real rows, and the live rows ride along
    expect(body.jobs.length).toBe(47)
    for (let id = 337; id <= 341; id += 1) expect(ids).toContain(id)
    expect(ids).not.toContain(336)
    expect(ids).toContain(1)
    expect(ids).toContain(1000)
    // the fixture's own array starts with the stage row: a naive first-N
    // slice would have answered 1000 first and never 341
    expect(busy().jobs.slice(0, 5).map((j) => j.id)).toEqual([1000, 1, 2, 3, 4])
  })

  it('the jobs route answers through the same window rule', () => {
    const response = driveMiddleware('/api/jobs?fixture=busy&limit=3')
    const body = JSON.parse(response.body!) as Job[]
    // 3 newest real rows + the 42 live rows (folder, queue, stage)
    expect(body.length).toBe(45)
    expect(body.map((j) => j.id as number)).toContain(1)
  })
})
