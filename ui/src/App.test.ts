import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, cleanup } from '@testing-library/svelte'
import { jobsWindow } from '../fixtureMock.js'

let mode: 'pending' | 'locked' | 'live' = 'pending'

const LIBRARY = [
  {
    path: '/media/Legend (2015)/Legend.mkv',
    name: 'Legend.mkv',
    category: 'C',
    size: 1024 ** 3,
    duration: '02:00:00',
    codec: 'h264',
    hdr: false,
  },
]

/** The jobs payload the live-mode snapshot serves; the SC 4.1.3 test flips
 * a job's state between polls to drive a milestone transition. */
let jobsPayload: unknown[] = []
/** The library the live-mode snapshot serves. */
let libraryPayload: unknown[] = LIBRARY
/** The encode history a title page's fetch answers with. */
let historyPayload: unknown[] = []
/** The live-mode snapshot's call count: the silence phase's proof that a
 * poll actually delivered the tick payload (issue #754 round 2, finding 2). */
let snapshotCalls = 0

/** The open failures the live-mode snapshot serves. */
let failuresPayload: { ids: number[]; newest: { id: number; path: string; error: string }[] } | null = {
  ids: [],
  newest: [],
}

vi.mock('./lib/api', async (importOriginal) => ({
  failedJobFiles: (await importOriginal<typeof import('./lib/api')>()).failedJobFiles,
  failedRuns: (await importOriginal<typeof import('./lib/api')>()).failedRuns,
  api: {
    snapshot: () => {
      if (mode === 'live') {
        snapshotCalls++
        return Promise.resolve({
          status: { watcher: 'running', worker: 'running', roots: ['/media'] },
          jobs: jobsPayload.length > 0 ? jobsPayload : [
            {
              id: 3,
              kind: 'encode',
              payload: { paths: ['/media/Legend (2015)/Legend.mkv'] },
              state: 'done',
              result: null,
              error: null,
            },
          ],
          failures: failuresPayload,
          library: libraryPayload,
        })
      }
      if (mode === 'locked') return Promise.reject(Object.assign(new Error('401'), { status: 401 }))
      return new Promise(() => {})
    },
    retained: () => Promise.resolve([]),
    config: () => Promise.resolve({}),
    movie: () => Promise.resolve({ file: LIBRARY[0], history: historyPayload, plan: null }),
  },
  isAuthFailure: (e: unknown) => (e as { status?: number })?.status === 401,
  isFailedOutcome: () => false,
  jobPaths: () => [],
  pathKey: (path: string) => path,
  movieOutcome: () => null,
  humanizeError: (_s: number | null, raw: string) => raw,
  failedOutcomeNote: () => '',
  storeToken: () => {},
  storedToken: () => null,
  TOKEN_KEY: 'shrinkray.token',
}))

vi.mock('./lib/progress.svelte', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./lib/progress.svelte')>()
  return {
    ...actual,
    connectEvents: () => {},
    fileProgressFor: () => null,
    eventsConnected: () => mode === 'live',
    resetEvents: () => {},
  }
})

import App from './App.svelte'
import { POLL_IDLE } from './lib/connection'

const TITLE_HASH = '#/title/' + encodeURIComponent('/media/Legend (2015)/Legend.mkv')

describe('the shell data states (issue #629)', () => {
  afterEach(() => {
    cleanup()
    window.location.hash = ''
  })

  it('renders no count and no all-clear while loading', () => {
    mode = 'pending'
    const { container } = render(App)
    expect(container.textContent).toContain('Loading library…')
    expect(container.textContent).not.toContain('no open failures')
    expect(container.textContent).not.toContain('accounted for')
    expect(container.textContent).not.toContain('TITLES')
  })

  it('renders no page content and no badge while locked', async () => {
    mode = 'locked'
    const { container } = render(App)
    await screen.findByText('ShrinkRay needs a token')
    expect(container.textContent).not.toContain('no open failures')
    expect(container.textContent).not.toContain('accounted for')
    expect(container.textContent).not.toContain('TITLES')
    expect(container.querySelectorAll('.rail-badge')).toHaveLength(0)
    expect(container.textContent).toContain('Locked')
  })
  it('asks for attention for every open failure, until it is settled or dismissed (issue #799)', async () => {
    mode = 'live'
    jobsPayload = [
      { id: 4, kind: 'scan', payload: { paths: ['/media'] }, state: 'failed', result: null, error: 'the mount went away' },
      // over a folder that the server does not watch any more
      { id: 3, kind: 'plan', payload: { paths: ['/old'] }, state: 'failed', result: null, error: 'boom' },
    ]
    vi.useFakeTimers()
    const files = (...ids: number[]) =>
      ids.map((id) => ({ id, path: `/media/File ${id}.mkv`, error: `HandBrakeCLI exited with ${id}` }))
    const { container } = render(App)
    const rows = () => [...container.querySelectorAll('.fail-row .bad')].map((row) => row.textContent)
    const badge = () => container.querySelector('.rail-badge.bad')?.textContent
    const button = (label: string) => [...container.querySelectorAll('button')].find((b) => b.textContent === label)!
    const answer = async (failures: typeof failuresPayload) => {
      failuresPayload = failures
      const calls = snapshotCalls
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      expect(snapshotCalls).toBe(calls + 1)
    }
    try {
      await vi.waitFor(() => expect(container.textContent).toContain('1 need you'))
      expect(rows()).toEqual(['#4 Library scan'])
      // the server names the newest files and counts the others
      await answer({ ids: [9, 7, 6, 4, 1], newest: files(9, 7) })
      expect(rows()).toEqual(['#4 Library scan', 'File 9.mkv', 'File 7.mkv'])
      expect(container.textContent).toContain('6 need you')
      expect(container.textContent).toContain('not named here: 3 older')
      expect(badge()).toBe('6')
      for (const [row, left] of [['File 9.mkv', '5'], ['#4 Library scan', '4']]) {
        container.querySelector<HTMLButtonElement>(`button[aria-label="Dismiss the failure of ${row} from the overview"]`)!.click()
        await vi.waitFor(() => expect(badge()).toBe(left))
      }
      expect(rows()).toEqual(['File 7.mkv'])
      // unchanged since the last poll: the list stays
      await answer(null)
      expect(badge()).toBe('4')
      // newer failures push the dismissed file 9 out of the names: it stays dismissed
      await answer({ ids: [11, 10, 9, 7, 6, 4, 1], newest: files(11, 10) })
      expect(badge()).toBe('6')
      expect(container.textContent).toContain('not named here: 4 older')
      button('DISMISS ALL').click()
      await vi.waitFor(() => expect(container.textContent).toContain('no open failures'))
      expect(badge()).toBeUndefined()
      // a file that fails again has a new id, and one more is only counted now
      await answer({ ids: [14, 12, 6, 4, 1], newest: files(14, 12) })
      expect(rows()).toEqual(['File 14.mkv', 'File 12.mkv'])
      expect(badge()).toBe('2')
      // the ids have gaps, so they are counted, not estimated
      await answer({ ids: [19, 16, 14, 12, 6, 1], newest: files(19, 16) })
      expect(badge()).toBe('4')
      await answer({ ids: [], newest: [] })
      expect(container.textContent).toContain('no open failures')
    } finally {
      vi.useRealTimers()
      jobsPayload = []
      failuresPayload = { ids: [], newest: [] }
    }
  })

  it('shows a file a finished run reports failed without a failure row, until a newer run settles it (issue #966)', async () => {
    mode = 'live'
    const odd = '/media/caf\\udce9.mkv'
    const failed = {
      id: 5,
      kind: 'encode',
      payload: { paths: ['/media'] },
      state: 'done',
      result: {
        outcomes: [
          {
            movie: 'caf\\udce9.mkv',
            path: odd,
            state: 'failed',
            error: `'${odd}': the path is not valid UTF-8, so ShrinkRay cannot handle it; rename the file or folder to a valid UTF-8 name and run again`,
          },
        ],
      },
      error: null,
    }
    jobsPayload = [failed]
    failuresPayload = { ids: [], newest: [] }
    vi.useFakeTimers()
    try {
      const { container } = render(App)
      await vi.waitFor(() => expect(container.textContent).toContain('1 need you'))
      expect(container.querySelector('.fail-row .bad')?.textContent).toBe('caf\\udce9.mkv')
      expect(container.textContent).not.toContain('no open failures')
      expect(container.querySelector('.rail-badge.bad')?.textContent).toBe('1')
      jobsPayload = [
        {
          id: 6,
          kind: 'encode',
          payload: { paths: ['/media'] },
          state: 'done',
          result: {
            outcomes: [
              { movie: 'Legend.mkv', path: LIBRARY[0].path, state: 'encoded' },
            ],
          },
          error: null,
        },
        failed,
      ]
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      expect(container.textContent).toContain('no open failures')
      expect(container.textContent).not.toContain('need you')
      expect(container.querySelector('.rail-badge.bad')).toBeNull()
    } finally {
      vi.useRealTimers()
      jobsPayload = []
    }
  })

  it('shows a failure of a run that is still going on the three surfaces (issue #800)', async () => {
    mode = 'live'
    const path = '/media/Legend (2015)/Legend.mkv'
    jobsPayload = [
      { id: 1, kind: 'encode', payload: { paths: ['/media'] }, state: 'running', result: null, error: null },
    ]
    failuresPayload = { ids: [1], newest: [{ id: 1, path, error: 'HandBrakeCLI exited with 3' }] }
    try {
      const { container } = render(App)
      await vi.waitFor(() => expect(container.textContent).toContain('1 need you'))
      expect(container.querySelector('.rail-badge.bad')?.textContent).toBe('1')
      expect(container.querySelector('.fail-row .bad')?.textContent).toBe('Legend.mkv')
      window.location.hash = TITLE_HASH
      await vi.waitFor(() => expect(screen.getByText('WHAT HAPPENED — NEWEST FIRST')).toBeTruthy())
      const page = screen.getByText('WHAT HAPPENED — NEWEST FIRST').closest('section')!
      await vi.waitFor(() => expect(page.textContent).toContain('HandBrakeCLI exited with 3'))
      expect(container.textContent).not.toContain('Not yet decided')
    } finally {
      jobsPayload = []
      failuresPayload = { ids: [], newest: [] }
    }
  })

  it('keeps an open title page current when a version is not used again (issue #800)', async () => {
    mode = 'live'
    const path = '/media/Legend (2015)/Legend.mkv'
    const record = (id: number, reason: string) => ({
      id,
      outcome: 'discarded',
      outcome_reason: reason,
      encoded_at: `2026-11-27 1${id}:00:00`,
    })
    const first = record(1, 'output not smaller')
    const second = record(2, 'a subtitle track was lost')
    libraryPayload = [{ ...LIBRARY[0], encode: first }]
    historyPayload = [first]
    vi.useFakeTimers()
    try {
      window.location.hash = TITLE_HASH
      const { container } = render(App)
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      const header = () => container.querySelector('.status-line')!.textContent
      expect(header()).toContain('not smaller')

      libraryPayload = [{ ...LIBRARY[0], encode: second }]
      historyPayload = [first, second]
      const error = 'the swap was declined: a subtitle track was lost (the encode is discarded)'
      failuresPayload = { ids: [2], newest: [{ id: 2, path, error, kind: 'not_used' } as never] }
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      expect(header()).toContain('subtitle track')
      const page = screen.getByText('WHAT HAPPENED — NEWEST FIRST').closest('section')!
      expect(page.textContent).toContain('subtitle track')
    } finally {
      vi.useRealTimers()
      libraryPayload = LIBRARY
      historyPayload = []
      failuresPayload = { ids: [], newest: [] }
    }
  })

  it.each<[string, object, string]>([
    [
      'an encode',
      { outcome: 'applied', saved_percent: 30, encoded_at: '2026-11-27 11:00:00' },
      'DURATION',
    ],
    [
      'a skip',
      // the row `save_skip` writes
      {
        preset: 'skipped (no size gain)',
        outcome: 'skipped',
        outcome_reason: 'no size gain',
        encoded_at: '2026-11-27 11:00:00',
      },
      'Skipped',
    ],
  ])('fetches an open title page\'s history again after %s (issue #800)', async (_, encode, told) => {
    mode = 'live'
    vi.useFakeTimers()
    try {
      window.location.hash = TITLE_HASH
      render(App)
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      const page = () => screen.getByText('WHAT HAPPENED — NEWEST FIRST').closest('section')!
      expect(page().textContent).not.toContain(told)

      libraryPayload = [{ ...LIBRARY[0], encode }]
      historyPayload = [{ id: 1, ...encode }]
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      await vi.advanceTimersByTimeAsync(POLL_IDLE)
      expect(page().textContent).toContain(told)
    } finally {
      vi.useRealTimers()
      libraryPayload = LIBRARY
      historyPayload = []
    }
  })

  it('reads a job\'s failure once the server names only some open ones (issue #801)', async () => {
    mode = 'live'
    const path = '/media/Legend (2015)/Legend.mkv'
    const outcome = { movie: 'Legend.mkv', path, state: 'skipped', error: 'CRF search failed', failure: 'decision' }
    jobsPayload = [
      { id: 1, kind: 'encode', payload: { paths: ['/media'] }, state: 'done', result: { outcomes: [outcome] }, error: null },
    ]
    failuresPayload = { ids: [1], newest: [] }
    try {
      window.location.hash = '#/library'
      const { container } = render(App)
      await vi.waitFor(() => expect(container.querySelector('.lib-body .lib-row')?.textContent).toContain('Failed'))
      window.location.hash = TITLE_HASH
      await vi.waitFor(() => expect(container.querySelector('.status-line')?.textContent).toContain('Failed'))
    } finally {
      jobsPayload = []
      failuresPayload = { ids: [], newest: [] }
    }
  })

  it('keeps reporting a run whose stage rows outnumber the window (issue #799)', async () => {
    // what the server answers after about 100 stage rows: the stage rows are
    // newer than the running folder job and fill the list above it
    mode = 'live'
    const stage = (id: number) => ({
      id,
      kind: 'decision',
      payload: { paths: [`/media/${id}.mkv`], pipeline: 'encode' },
      state: 'done',
      result: null,
      error: null,
      finished_at: new Date().toISOString(),
    })
    const folder = {
      id: 1,
      kind: 'encode',
      payload: { paths: ['/media'] },
      state: 'running',
      result: null,
      error: null,
    }
    jobsPayload = jobsWindow([...Array.from({ length: 300 }, (_, i) => stage(i + 2)), folder], 100)
    expect(jobsPayload).toHaveLength(101)
    try {
      const { container } = render(App)
      await vi.waitFor(() => expect(container.textContent).toContain('● Working'))
      expect(container.textContent).not.toContain('all caught up')
    } finally {
      jobsPayload = []
    }
  })

  it('marks the current page for assistive technology, not by colour alone (issue #636)', async () => {
    mode = 'live'
    const { container } = render(App)
    const current = container.querySelectorAll('[aria-current="page"]')
    expect(current).toHaveLength(1)
    expect(current[0].textContent).toContain('Overview')
  })

  it('renders five tab items, each pairing its label with an icon (issue #636)', () => {
    mode = 'live'
    const { container } = render(App)
    const items = container.querySelectorAll('.rail-item')
    expect(items).toHaveLength(5)
    // the phone tab bar pairs every label with its glyph; the icons live in
    // the DOM at every width (the media query only resizes them)
    expect(container.querySelectorAll('.rail-item .rail-icon')).toHaveLength(5)
    // the active tab is marked beyond colour: aria-current AND the active
    // class land on the same element
    const active = container.querySelector('.rail-item.active')!
    expect(active.getAttribute('aria-current')).toBe('page')
  })

  it('the legend and the keyboard map agree: every promised page key navigates (issue #636)', async () => {
    mode = 'live'
    const { container } = render(App)
    // the legend advertises the map's keys (fixed in #701): the pin keeps
    // the two from drifting apart again
    const legend = container.querySelector('.shortcut-hint')!
    expect(legend.textContent).toContain('1–4')
    const expected = ['Overview', 'Library', 'Jobs', 'Config']
    for (let i = 0; i < 4; i += 1) {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: String(i + 1) }))
      // the page state flushes on a microtask: wait for it, then read the rail
      await vi.waitFor(() =>
        expect(container.querySelector('.rail-item.active')!.textContent).toContain(expected[i]),
      )
    }
  })

  it("'/' reaches the library's search from the keyboard (issue #636)", async () => {
    mode = 'live'
    const { container } = render(App)
    expect(container.querySelector('.shortcut-hint')!.textContent).toContain('/')
    window.dispatchEvent(new KeyboardEvent('keydown', { key: '/' }))
    // '/' navigates to the library first; the focus lands on the next frame
    await vi.waitFor(() =>
      expect(document.activeElement?.classList.contains('search')).toBe(true),
    )
  })

  it('restores the title from its own URL — on reload and in a new tab (issue #635)', async () => {
    // a fresh render with only the hash set IS both a reload and a new-tab
    // open: no sessionStorage, no other state carries the title
    mode = 'live'
    window.location.hash = TITLE_HASH
    const { container } = render(App)
    // the hero only renders on the title page: asserting the name alone passed
    // with the fix reverted, because the library listing carries it too
    await vi.waitFor(() => expect(container.querySelector('.hero h2')).not.toBeNull(), {
      timeout: 3000,
    })
    expect(container.querySelector('.hero h2')!.textContent).toContain('Legend')
    window.location.hash = ''
  })

  it('the title deep link has no origin: the rail reads Library (issue #635)', async () => {
    mode = 'live'
    window.location.hash = TITLE_HASH
    const { container } = render(App)
    await vi.waitFor(() => expect(container.querySelector('.hero h2')).not.toBeNull(), {
      timeout: 3000,
    })
    const active = container.querySelector('.rail-item.active')!
    expect(active.textContent).toContain('Library')
    window.location.hash = ''
  })

  it('the library view mirror never rewrites a non-library hash — the deep link stays routable', () => {
    mode = 'pending'
    window.location.hash = TITLE_HASH
    const { unmount } = render(App)
    // at load on #/title/… the shell parks on the library and resolves the
    // pending path when the snapshot arrives: the view mirror must leave a
    // hash that is not the library's untouched, or a reload loses the deep
    // link (issue #752 round 1, finding 2)
    expect(window.location.hash).toBe(TITLE_HASH)
    unmount()
    window.location.hash = ''
  })

  it('the back link returns to the origin with its filtered view intact (issue #635)', async () => {
    mode = 'live'
    window.location.hash = '#/library?status=untouched'
    const { container } = render(App)
    // the library page adopts the filtered hash
    await vi.waitFor(() => expect(container.querySelector('.lib-body .lib-row')).not.toBeNull(), {
      timeout: 3000,
    })
    // open the title from the library row (the row is the click target; the
    // anchor's href pin below proves the URL it would navigate to)
    const link = container.querySelector<HTMLAnchorElement>('a.file-link')!
    expect(link.getAttribute('href')).toBe(TITLE_HASH)
    container.querySelector<HTMLElement>('.lib-body .lib-row')!.click()
    await vi.waitFor(() => expect(container.querySelector('.hero h2')).not.toBeNull(), {
      timeout: 3000,
    })
    expect(window.location.hash).toBe(TITLE_HASH)
    // the back link returns to the library with its view — the filtered
    // hash rides libraryHash across the round-trip
    const back = container.querySelector<HTMLButtonElement>('.page-head .back')!
    expect(back.textContent).toContain('LIBRARY')
    back.click()
    await vi.waitFor(
      () => expect(container.querySelector('.hero h2')).toBeNull(),
      { timeout: 3000 },
    )
    expect(window.location.hash).toBe('#/library?status=untouched')
    const active = container.querySelector('.rail-item.active')!
    expect(active.textContent).toContain('Library')
    // the untouched filter is restored (the view seeds from the kept hash)
    const untouchedChip = [...container.querySelectorAll('.chip-btn')].find((b) =>
      b.textContent?.includes('Untouched'),
    )!
    expect(untouchedChip.getAttribute('aria-pressed')).toBe('true')
    window.location.hash = ''
  })

  it('the rail keeps highlighting Jobs while a title opened from Jobs is open (issue #635)', async () => {
    mode = 'live'
    window.location.hash = '#/jobs'
    const { container } = render(App)
    // the mocked run log holds one single-movie job: its row carries the
    // title link, the only caller of the shell's openDetailFromJobs
    await vi.waitFor(() => expect(container.querySelector('.movie-link')).not.toBeNull(), {
      timeout: 3000,
    })
    container.querySelector<HTMLElement>('.movie-link')!.click()
    await vi.waitFor(() => expect(container.querySelector('.hero h2')).not.toBeNull(), {
      timeout: 3000,
    })
    // the rail follows the origin: Jobs, not Library (the issue's complaint)
    const active = container.querySelector('.rail-item.active')!
    expect(active.textContent).toContain('Jobs')
    // the back link names the origin too
    expect(container.querySelector('.page-head .back')!.textContent).toContain('JOBS')
    window.location.hash = ''
  })

  it('the rail returns to the origin across the browser back from a Library-opened title (issue #635)', async () => {
    mode = 'live'
    window.location.hash = '#/library'
    const { container } = render(App)
    await vi.waitFor(() => expect(container.querySelector('.lib-row')).not.toBeNull(), {
      timeout: 3000,
    })
    // open from the library, then walk the browser back to the origin hash:
    // the rail must show Library again, not a stale page
    container.querySelector<HTMLElement>('.lib-body .lib-row')!.click()
    await vi.waitFor(() => expect(container.querySelector('.hero h2')).not.toBeNull(), {
      timeout: 3000,
    })
    // while the title is open the rail stays on the origin (Library here)
    let active = container.querySelector('.rail-item.active')!
    expect(active.textContent).toContain('Library')
    // browser back: the hash leaves the title, the detail unmounts
    window.location.hash = '#/library'
    await vi.waitFor(() => expect(container.querySelector('.hero h2')).toBeNull(), {
      timeout: 3000,
    })
    active = container.querySelector('.rail-item.active')!
    expect(active.textContent).toContain('Library')
    window.location.hash = ''
  })
  it('a #/jobs/<id> deep link opens the Jobs page (issue #753 round 1, finding 1)', async () => {
    mode = 'live'
    window.location.hash = '#/jobs/5'
    const { container } = render(App)
    await vi.waitFor(
      () => expect(container.querySelector('.rail-item.active')!.textContent).toContain('Jobs'),
      { timeout: 3000 },
    )
    // the deep link lands on Jobs, never on Overview (the old mapping
    // closed a title page opened from a related-jobs row): the rail's
    // active item is the discriminator
    window.location.hash = ''
  })
  it('job milestones announce through the polite live region; ticks never do (SC 4.1.3, issue #636)', async () => {
    mode = 'live'
    jobsPayload = [
      { id: 5, kind: 'encode', payload: { paths: ['/media/Legend (2015)/Legend.mkv'] }, state: 'running', result: null, error: null },
    ]
    const { container } = render(App)
    const region = () => container.querySelector('[role="status"]')
    await vi.waitFor(() => expect(region()).not.toBeNull(), { timeout: 3000 })
    expect(region()!.textContent).toBe('')
    // the transition running -> done is a milestone: one line announces it
    jobsPayload = [
      { id: 5, kind: 'encode', payload: { paths: ['/media/Legend (2015)/Legend.mkv'] }, state: 'done', result: null, error: null },
    ]
    await vi.waitFor(() => expect(region()!.textContent).toContain('Encode job 5 finished'), { timeout: 4000 })
    const announced = region()!.textContent
    // a percent tick (the same state, a new result payload) announces
    // nothing: the phase waits for the tick's poll to actually DELIVER
    // (the call count grows), then holds the region's text (issue #754
    // round 2, finding 2 — the bare waitFor passed on its first check
    // before any poll ran and pinned nothing)
    jobsPayload = [
      { id: 5, kind: 'encode', payload: { paths: ['/media/Legend (2015)/Legend.mkv'] }, state: 'done', result: { percent: 99 }, error: null },
    ]
    const callsBeforeTick = snapshotCalls
    await vi.waitFor(() => expect(snapshotCalls).toBeGreaterThan(callsBeforeTick), { timeout: 4000 })
    expect(region()!.textContent).toBe(announced)
    window.location.hash = ''
  })
})
