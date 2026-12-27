import { describe, expect, it, vi } from 'vitest'
import {
  failedRuns,
  humanizeError,
  isAuthFailure,
  jobPaths,
  storeToken,
  storedToken,
  type Job,
} from './api'

/** Builds a minimal Job; tests only touch the fields the helpers read. */
function job(overrides: Partial<Job> = {}): Job {
  return {
    id: 1,
    kind: 'encode',
    payload: {},
    state: 'done',
    result: null,
    error: null,
    ...overrides,
  }
}

describe('jobPaths (issue #100 regression)', () => {
  it('unions path and paths — the first target of a multi-folder batch is never dropped', () => {
    const j = job({ payload: { path: '/m/a', paths: ['/m/b', '/m/c'] } })
    expect(jobPaths(j)).toEqual(['/m/a', '/m/b', '/m/c'])
  })

  it('returns paths alone when no path key exists', () => {
    const j = job({ payload: { paths: ['/m/b'] } })
    expect(jobPaths(j)).toEqual(['/m/b'])
  })

  it('falls back to path when paths is empty', () => {
    const j = job({ payload: { path: '/m/a', paths: [] } })
    expect(jobPaths(j)).toEqual(['/m/a'])
  })

  it('deduplicates by separator, and by case where it does not matter', () => {
    const j = job({ payload: { path: 'D:\\Movies\\A', paths: ['d:/movies/a/'] } })
    expect(jobPaths(j)).toEqual(['D:\\Movies\\A'])
    const linux = job({ payload: { paths: ['/m/TV', '/m/TV/', '/m/tv'] } })
    expect(jobPaths(linux)).toEqual(['/m/TV', '/m/tv'])
  })

  it('returns empty for a payload without targets', () => {
    expect(jobPaths(job({ payload: {} }))).toEqual([])
  })
})

describe('failedRuns (issue #799)', () => {
  const over = (...paths: string[]) => ({ payload: { paths } })
  const watching = (roots: string[], ...jobs: Partial<Job>[]) =>
    failedRuns(
      jobs.map((j, i) => job({ id: 9 - i, state: 'failed', ...over('/m', '/n'), ...j })),
      roots,
    ).map((j) => j.id)
  const ids = (...jobs: Partial<Job>[]) => watching(['/'], ...jobs)

  it('the newest run of a kind over the same folders decides', () => {
    expect(ids({}, {})).toEqual([9])
    expect(ids({ state: 'done' }, {})).toEqual([])
    expect(ids({ payload: { paths: ['/n/', '/m'] }, state: 'done' }, {})).toEqual([])
    // a run that has not ended says nothing yet, and a stopped one never will
    for (const state of ['queued', 'running', 'cancelled', 'interrupted'] as const) {
      expect(ids({ state }, {})).toEqual([8])
    }
    // another kind, and another set of folders
    expect(ids({ state: 'done', kind: 'scan' }, {})).toEqual([8])
    expect(ids({ state: 'done', payload: { paths: ['/m'] } }, {})).toEqual([8])
    expect(ids({ kind: 'scan' }, {})).toEqual([9, 8])
  })

  it('a newer run settles the folders it covers', () => {
    const done = (...paths: string[]) => ({ state: 'done' as const, ...over(...paths) })
    // the operator added a folder, or watches the one above
    expect(ids(done('/m', '/n', '/new'), {})).toEqual([])
    expect(ids(done('/'), {})).toEqual([])
    expect(ids(done('/m'), over('/m/Show/x.mkv'))).toEqual([])
    // one after the other
    expect(ids(done('/n'), done('/m'), {})).toEqual([])
    expect(ids(done('/n'), done('/new'), {})).toEqual([7])
    // a part of the folder, and a neighbour whose name starts the same
    expect(ids(done('/m/Show'), over('/m'))).toEqual([8])
    expect(ids(done('/m'), over('/m2'))).toEqual([8])
    // a newer run that failed has its own row
    expect(ids(over('/m', '/n', '/new'), {})).toEqual([9])
    // an older run settles nothing
    expect(ids({}, done('/m', '/n'))).toEqual([9])
    expect(ids(done('D:\\movies'), over('d:/Movies/Show'))).toEqual([])
  })

  it('a folder that is not watched any more needs nobody', () => {
    expect(watching(['/new'], {})).toEqual([])
    expect(watching(['/n'], {})).toEqual([9])
    expect(watching(['/n'], { state: 'done', ...over('/n') }, {})).toEqual([])
    expect(watching(['/m/Show'], over('/m'))).toEqual([])
    expect(watching(['/m'], over('/m/Show/x.mkv'))).toEqual([9])
  })

  it('leaves out the jobs whose file has a failure of its own', () => {
    expect(ids({ payload: { paths: ['/m/a.mkv'], watcher: true } })).toEqual([])
    expect(ids({ kind: 'decision', payload: { paths: ['/m/a.mkv'], pipeline: 'encode' } })).toEqual([])
  })
})

describe('humanizeError', () => {
  it('extracts status + detail from API error bodies', () => {
    const raw = 'API 400: {"detail":"output directory is not inside an allowlisted root"}'
    expect(humanizeError(400, raw)).toContain('400')
    expect(humanizeError(400, raw)).toContain('allowlisted root')
  })

  it('translates known failures into operator language', () => {
    expect(humanizeError(null, 'API 503: Service Unavailable')).toContain('still starting')
    expect(humanizeError(null, "[Errno 2] No such file or directory: '/m/x/y.mkv'")).toContain('y.mkv')
  })

  it('passes unknown text through untouched', () => {
    const raw = 'something completely unexpected'
    expect(humanizeError(null, raw)).toBe(raw)
  })
})

describe('token storage (issue #36 auth)', () => {
  it('stores and clears the token in localStorage', () => {
    storeToken('secret')
    expect(storedToken()).toBe('secret')
    storeToken(null)
    expect(storedToken()).toBeNull()
  })

  it('isAuthFailure only fires on 401 errors', () => {
    expect(isAuthFailure(new Error('API 401: unauthorized'))).toBe(true)
    expect(isAuthFailure(new Error('API 500: boom'))).toBe(false)
    expect(isAuthFailure('401')).toBe(false)
  })
})

describe('snapshot conditional requests (issue #661)', () => {
  it('sends the known ETags and passes unchanged collections through as null', async () => {
    vi.resetModules()
    const { api } = await import('./api')
    const calls: { url: string; headers: Record<string, string> }[] = []
    const bodies = [
      {
        status: { watcher: 'running' },
        jobs: [{ id: 1, kind: 'encode', payload: {}, state: 'running', result: null, error: null }],
        jobs_etag: '"jobs-1"',
        library: [
          {
            path: '/media/a.mkv',
            name: 'a.mkv',
            category: 'C',
            duration: null,
            codec: 'h264',
            resolution: [1920, 1080],
            size: 1,
            reclaimed_bytes: 0,
            hdr: false,
            encode: null,
          },
        ],
        library_etag: '"lib-1"',
      },
      {
        status: { watcher: 'running' },
        jobs: null,
        jobs_etag: '"jobs-1"',
        library: null,
        library_etag: '"lib-1"',
      },
    ]
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({
          url: String(input),
          headers: (init?.headers ?? {}) as Record<string, string>,
        })
        return {
          ok: true,
          status: 200,
          json: async () => bodies[calls.length - 1],
        } as Response
      }),
    )
    try {
      const first = await api.snapshot()
      const second = await api.snapshot()
      // the second poll names both known tags; the server answers null for
      // both collections, which is the contract that keeps the arrays intact
      expect(calls[1].headers['If-None-Match']).toBe('"lib-1", "jobs-1"')
      expect(first.library).not.toBeNull()
      expect(first.jobs).not.toBeNull()
      expect(second.library).toBeNull()
      expect(second.jobs).toBeNull()
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
