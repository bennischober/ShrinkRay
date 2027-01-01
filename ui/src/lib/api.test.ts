import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it, vi } from 'vitest'
import {
  failedJobFiles,
  failedRuns,
  humanizeError,
  jobPaths,
  storeToken,
  storedToken,
  UNSTORABLE_REASON,
  unstorablePath,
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

describe('failedJobFiles (issue #966)', () => {
  const failedOutcome = (path: string, error = 'boom') => ({
    movie: path.split('/').at(-1)!,
    path,
    state: 'failed',
    error,
  })
  const find = (
    jobs: Partial<Job>[],
    options: {
      failures?: { path: string }[]
      library?: { path: string }[]
      unreadableFolders?: string[]
      unreadableFoldersAt?: string | null
    } = {},
  ) =>
    failedJobFiles(
      jobs.map((over, i) => job({ id: 9 - i, payload: { paths: ['/media'] }, ...over })),
      ['/media'],
      {
        failures: options.failures ?? [],
        library: options.library ?? [],
        unreadableFolders: options.unreadableFolders ?? [],
        unreadableFoldersAt: options.unreadableFoldersAt ?? null,
      },
    )
  const odd = '/media/caf\\udce9.mkv'
  const oddMessage = `'${odd}': the path is not valid UTF-8, so ShrinkRay cannot handle it; rename the file or folder to a valid UTF-8 name and run again`

  it('reads a failed scan error, plan entry and encode outcome by file', () => {
    const scan = find([
      { kind: 'scan', result: { movies: 1, categories: 1, errors: [oddMessage], cancelled: false } },
    ])
    expect(scan).toHaveLength(1)
    expect(scan[0]).toMatchObject({ kind: 'scan', path: odd, movie: 'caf\\udce9.mkv', error: oddMessage })

    const plan = find([
      {
        kind: 'plan',
        result: {
          plans: [
            { movie: 'caf\\udce9.mkv', path: odd, state: 'error', error: oddMessage, failure: 'decision' },
            { movie: 'ok.mkv', path: '/media/ok.mkv', state: 'skip', reason: 'no size gain' },
          ],
        },
      },
    ])
    expect(plan.map((file) => file.path)).toEqual([odd])

    const encode = find([
      {
        result: {
          outcomes: [
            { movie: 'a.mkv', path: '/media/a.mkv', state: 'failed', error: 'boom' },
            { movie: 'b.mkv', path: '/media/b.mkv', state: 'encoded' },
            { movie: 'c.mkv', path: '/media/c.mkv', state: 'skipped', error: 'hdr not supported' },
          ],
        },
      },
    ])
    expect(encode).toEqual([
      expect.objectContaining({ kind: 'encode', path: '/media/a.mkv', movie: 'a.mkv', error: 'boom' }),
    ])
  })

  it('reads a scan read error by the file in its message', () => {
    const message = "A reading error occured in 'x' at '/media/x.mkv'. Exception: boom"
    expect(find([{ kind: 'scan', result: { errors: [message] } }])).toEqual([
      expect.objectContaining({ path: '/media/x.mkv', movie: 'x.mkv', error: message, unstorable: false }),
    ])
    // a name with a newline or quotes still keeps its path
    const newline = "A reading error occured in 'x\ny' at '/media/x\ny.mkv'. Exception: boom"
    expect(find([{ kind: 'scan', result: { errors: [newline] } }])[0]).toMatchObject({
      path: '/media/x\ny.mkv',
      movie: 'x\ny.mkv',
    })
    const quoted = "A reading error occured in 'a' at 'b' at '/media/a' at 'b.mkv'. Exception: boom"
    expect(find([{ kind: 'scan', result: { errors: [quoted] } }])[0]).toMatchObject({
      path: "/media/a' at 'b.mkv",
      movie: "a' at 'b.mkv",
    })
    // a name that merely says "not valid UTF-8" is a read error, not a bad name
    const named = "A reading error occured in 'not valid UTF-8' at '/media/not valid UTF-8.mkv'. Exception: boom"
    expect(find([{ kind: 'scan', result: { errors: [named] } }])[0]).toMatchObject({
      path: '/media/not valid UTF-8.mkv',
      unstorable: false,
    })
    // an unknown message still stays visible, without a name to show
    expect(find([{ kind: 'scan', result: { errors: ['something odd'] } }])).toEqual([
      expect.objectContaining({ path: '', movie: '', error: 'something odd' }),
    ])
  })

  it('recognises only the exact server unstorable message', () => {
    expect(unstorablePath(oddMessage)).toBe(odd)
    expect(unstorablePath("A reading error occured in 'x' at '/media/x.mkv'. Exception: not valid UTF-8")).toBeNull()
    expect(
      find([{ kind: 'scan', result: { errors: [oddMessage] } }])[0].unstorable,
    ).toBe(true)
  })

  it('lets the newest finished run of a kind over the folder decide, and a newer clean one settle it', () => {
    const failed = { result: { outcomes: [failedOutcome('/media/a.mkv')] } }
    const clean = { result: { outcomes: [{ movie: 'a.mkv', path: '/media/a.mkv', state: 'encoded' }] } }
    expect(find([clean, failed]).map((file) => file.path)).toEqual([])
    expect(find([failed, clean]).map((file) => file.path)).toEqual(['/media/a.mkv'])
    // one that has not ended, or was stopped, says nothing yet and settles nothing
    for (const state of ['queued', 'running', 'cancelled', 'interrupted'] as const) {
      expect(find([{ state, result: clean.result }, failed]).map((file) => file.path)).toEqual([
        '/media/a.mkv',
      ])
    }
    // the newest failed run's failed files win over an older run's
    expect(
      find([
        { result: { outcomes: [failedOutcome('/media/b.mkv')] } },
        { result: { outcomes: [failedOutcome('/media/a.mkv')] } },
      ]).map((file) => file.path),
    ).toEqual(['/media/b.mkv'])
  })

  it('settles a file when a newer run of the same kind covers its folder, not another kind', () => {
    const failed = {
      result: {
        outcomes: [failedOutcome('/media/Show/a.mkv'), failedOutcome('/media/Other/b.mkv')],
      },
    }
    // a newer run over the subfolder covers the file there, not the sibling
    expect(
      find([{ payload: { paths: ['/media/Show'] }, result: { outcomes: [] } }, failed]).map(
        (file) => file.path,
      ),
    ).toEqual(['/media/Other/b.mkv'])
    // a newer run of another kind does not settle it
    expect(find([{ kind: 'plan', result: { plans: [] } }, failed]).map((file) => file.path)).toEqual([
      '/media/Show/a.mkv',
      '/media/Other/b.mkv',
    ])
    // an unwatched folder needs nobody
    expect(
      failedJobFiles([job(failed)], ['/other'], {
        failures: [],
        library: [],
        unreadableFolders: [],
        unreadableFoldersAt: null,
      }),
    ).toEqual([])
  })

  it('lets a newer finished scan settle every kind, and a failed or stopped run settles nothing', () => {
    const plan = {
      kind: 'plan' as const,
      result: { plans: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'error', error: oddMessage }] },
    }
    const encode = {
      result: { outcomes: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'failed', error: oddMessage }] },
    }
    const scan = (state: 'done' | 'failed' = 'done', errors: string[] = []) => ({
      kind: 'scan' as const,
      state,
      result: state === 'done' ? { errors } : null,
    })
    // a newer finished scan over the folder settles what an older plan or encode reported
    expect(find([scan(), encode, plan])).toEqual([])
    // a scan that failed as a whole, or is still running, did not finish looking
    expect(find([scan('failed'), encode, plan]).map((file) => file.path)).toEqual([odd])
    expect(find([{ ...scan(), state: 'running' }, encode, plan]).map((file) => file.path)).toEqual([odd])
    // a newer failed run does not settle an older run of its own kind either
    const olderScan = { kind: 'scan' as const, result: { errors: [oddMessage] } }
    expect(find([scan('failed'), olderScan]).map((file) => file.path)).toEqual([odd])
    expect(find([{ kind: 'plan', state: 'failed', result: null }, plan]).map((file) => file.path)).toEqual([
      odd,
    ])
    expect(find([{ state: 'failed', result: null }, encode]).map((file) => file.path)).toEqual([odd])
    // a newer scan that still reports the file keeps it, once, from the scan
    const still = find([scan('done', [oddMessage]), encode, plan])
    expect(still).toHaveLength(1)
    expect(still[0].kind).toBe('scan')
    // a newer scan over another folder does not settle it
    expect(
      find([{ ...scan(), payload: { paths: ['/media/Other'] } }, encode]).map((file) => file.path),
    ).toEqual([odd])
  })

  it('shows a failed file once, from the newest run that reported it', () => {
    const scan = { kind: 'scan' as const, result: { errors: [oddMessage] } }
    const plan = {
      kind: 'plan' as const,
      result: { plans: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'error', error: oddMessage }] },
    }
    const encode = {
      result: {
        outcomes: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'failed', error: oddMessage }],
      },
    }
    const files = find([encode, plan, scan])
    expect(files).toHaveLength(1)
    expect(files[0].kind).toBe('encode')
  })

  it('leaves out a file a failures row or library row already names', () => {
    const failed = { result: { outcomes: [failedOutcome('/media/a.mkv')] } }
    expect(find([failed], { failures: [{ path: '/media/a.mkv' }] })).toEqual([])
    expect(find([failed], { library: [{ path: '/media/a.mkv' }] })).toEqual([])
    expect(find([failed], { library: [{ path: '/media/other.mkv' }] })).toHaveLength(1)
  })

  it('leaves out stage rows, watcher jobs and runs that name no file', () => {
    const result = { outcomes: [failedOutcome('/media/a.mkv')] }
    expect(
      find([{ kind: 'decision', payload: { paths: ['/media/a.mkv'], pipeline: 'encode' }, result }]),
    ).toEqual([])
    expect(find([{ payload: { paths: ['/media/a.mkv'], watcher: true }, result }])).toEqual([])
    expect(
      find([{ result: { outcomes: [{ movie: 'a.mkv', state: 'failed', error: 'boom' }] } }]),
    ).toEqual([])
  })

  it('leaves out a scan folder error status lists, and keeps it as a folder failure when status lacks it', () => {
    const folder = '/media/Movies'
    const folderMessage = `Cannot list the folder '${folder}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`
    const readMessage = "A reading error occured in 'x' at '/media/x.mkv'. Exception: boom"
    expect(
      find([{ kind: 'scan', result: { errors: [folderMessage] } }], { unreadableFolders: [folder] }),
    ).toEqual([])
    expect(
      find([{ kind: 'scan', result: { errors: [folderMessage, readMessage] } }], {
        unreadableFolders: [folder],
      }),
    ).toEqual([
      expect.objectContaining({ path: '/media/x.mkv', movie: 'x.mkv', error: readMessage }),
    ])
    expect(find([{ kind: 'scan', result: { errors: [folderMessage] } }])).toEqual([
      expect.objectContaining({
        kind: 'scan',
        path: folder,
        error: folderMessage,
        folder: true,
      }),
    ])
    expect(
      find([{ kind: 'scan', result: { errors: [folderMessage, readMessage] } }]).map((file) => ({
        path: file.path,
        folder: file.folder,
      })),
    ).toEqual([
      { path: folder, folder: true },
      { path: '/media/x.mkv', folder: false },
    ])
  })

  it('matches status and message folder spellings, and shows a folder error once', () => {
    // the server escapes odd names with `db.escaped_text` in both the status
    // list and a scan job's folder message (`_unreadable_folders_field`,
    // `engine/scan.py`)
    const folder = '/media/Movies\\x0a2026'
    const message = `Cannot list the folder '${folder}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`
    expect(
      find([{ kind: 'scan', result: { errors: [message] } }], { unreadableFolders: [folder] }),
    ).toEqual([])
    expect(find([{ kind: 'scan', result: { errors: [message] } }])[0]).toMatchObject({
      path: '/media/Movies\\x0a2026',
      folder: true,
    })
    // an apostrophe and escaped odd bytes are part of the folder's name
    const odd = "/media/Bob\\udcff's Movies"
    const oddMessage = `Cannot list the folder '${odd}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`
    expect(
      find([{ kind: 'scan', result: { errors: [oddMessage] } }], { unreadableFolders: [odd] }),
    ).toEqual([])
    expect(find([{ kind: 'scan', result: { errors: [oddMessage] } }])[0]).toMatchObject({
      path: odd,
      folder: true,
    })
    const scan = (errors: string[]) => ({ kind: 'scan' as const, result: { errors } })
    expect(find([scan([message]), scan([message])])).toHaveLength(1)
    expect(find([scan([]), scan([message])])).toEqual([])
  })

  it('settles a scan folder error once a later watcher walk published the status list', () => {
    const folder = '/media/Movies'
    const folderMessage = `Cannot list the folder '${folder}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`
    const scan = {
      kind: 'scan' as const,
      finished_at: '2026-12-27 09:00:00',
      result: { errors: [folderMessage] },
    }
    const walk = (unreadableFolders: string[], unreadableFoldersAt: string | null) =>
      find([scan], { unreadableFolders, unreadableFoldersAt })
    // the watcher is stopped (no current walk) or its last walk predates the
    // scan: the scan's message stands while the list lacks the folder
    expect(walk([], null)).toHaveLength(1)
    expect(walk([], '2026-12-27 08:59:59')).toHaveLength(1)
    // a walk after the scan that did not list the folder settles the message,
    // also after the list named the folder and later cleared it (a held-back
    // read-only walk sets the same stamp without updating watcher_looked_at)
    expect(walk([], '2026-12-27 09:00:01')).toEqual([])
    expect(walk([folder], '2026-12-27 09:00:01')).toEqual([])
    expect(walk([], '2026-12-27 09:05:00')).toEqual([])
  })
})

describe('server message forms (issue #966)', () => {
  it('matches the strings the server writes', () => {
    const server = resolve(process.cwd(), '../src/shrinkray')
    const db = readFileSync(resolve(server, 'db.py'), 'utf8')
    const block = /UNSTORABLE_REASON = \(\s*"([^"]*)"\s*"([^"]*)"\s*\)/.exec(db)
    expect(block).not.toBeNull()
    expect(`${block![1]}${block![2]}`).toBe(UNSTORABLE_REASON)
    expect(db).toContain(`return f"'{escaped_text(str(bad))}': {UNSTORABLE_REASON}"`)
    const scan = readFileSync(resolve(server, 'engine/scan.py'), 'utf8')
    expect(scan).toContain(`f"A reading error occured in '{name}' at '{filename}'. Exception: {e}"`)
    expect(scan).toContain(`f"Cannot list the folder '{name}': what it holds is unknown => "`)
    expect(scan).toContain('"check that it is there and that ShrinkRay may enter and read it."')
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
