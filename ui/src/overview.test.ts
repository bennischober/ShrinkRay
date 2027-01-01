/** The Overview (issue #902): each state of the specification against a
 * fixture the server could produce, through the real event stream model. */
import { flushSync, mount, unmount } from 'svelte'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, type Snapshot } from './lib/api'
import { fixtureMockClient } from './lib/fixtureMockClient'
import { resetEvents } from './lib/progress.svelte'
import App from './App.svelte'

/** What the fixture mock answers for one scenario, with changes on top. */
type Change = (snapshot: Snapshot) => void

describe('the Overview', () => {
  let app: Record<string, unknown> | null = null

  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    localStorage.clear()
  })

  afterEach(() => {
    if (app) void unmount(app)
    app = null
    resetEvents()
    document.body.innerHTML = ''
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  async function open(name: string, change: Change = () => {}, hash = '#/') {
    const request = fixtureMockClient()
    request(`/?fixture=${name}`)
    const get = (url: string) => JSON.parse(request(url).body!)
    vi.spyOn(api, 'snapshot').mockImplementation(async () => {
      const snapshot = get('/api/snapshot') as Snapshot
      change(snapshot)
      return snapshot
    })
    vi.spyOn(api, 'retained').mockImplementation(async () => get('/api/retained'))
    vi.spyOn(api, 'config').mockImplementation(async () => get('/api/config'))
    const stream = request('/api/events')
    vi.stubGlobal(
      'EventSource',
      class {
        readyState = 0
        onopen: (() => void) | null = null
        onmessage: ((e: { data: string }) => void) | null = null
        onerror: (() => void) | null = null
        addEventListener() {}
        close() {}
        constructor() {
          queueMicrotask(() => {
            if (stream.statusCode !== 200) return this.onerror?.()
            this.onopen?.()
            for (const frame of (stream.body ?? '').split('\n\n'))
              if (frame) this.onmessage?.({ data: frame.slice('data: '.length) })
          })
        }
      },
    )
    history.replaceState(null, '', hash)
    app = mount(App, { target: document.body.appendChild(document.createElement('div')) })
    flushSync()
    await settle()
  }

  async function settle(ms = 0) {
    await vi.advanceTimersByTimeAsync(ms)
    flushSync()
  }

  const clean = (text: string) => text.replace(/\s+/g, ' ').trim()
  const main = () => clean(document.querySelector('main')!.textContent!)
  const heading = () => clean(document.querySelector('h1')!.textContent!)
  const sections = () => [...document.querySelectorAll('main h2')].map((h) => clean(h.textContent!))
  /** the film paths (data-key) of one list section of the Overview */
  const rowsIn = (title: string) =>
    [
      ...([...document.querySelectorAll('main section')].find(
        (section) => clean(section.querySelector('h2')?.textContent ?? '') === title,
      )?.querySelectorAll('ul a') ?? []),
    ].map((a) => a.getAttribute('data-key')!)
  const commands = () => [...document.querySelectorAll('.command code')].map((c) => c.textContent)
  /** the page without what is folded away under Technical details */
  const unfolded = () => {
    const copy = document.querySelector('main')!.cloneNode(true) as Element
    for (const details of copy.querySelectorAll('details')) details.remove()
    return clean(copy.textContent!)
  }

  it('shows a conversion with what it has gained, what comes next and what finished', async () => {
    await open('overview')
    expect(heading()).toBe('Converting')
    expect(main()).toContain('88% done')
    expect(main()).toMatch(/About \d+ minutes? left, until around \d\d:\d\d/)
    expect(main()).toMatch(/\d+ min \d+ s of \d h \d+ min of film converted\./)
    expect(main()).toMatch(/File size: \d+(?:\.\d)?\s?(?:MB|GB|TB) now, about \d+(?:\.\d)?\s?(?:MB|GB|TB) after conversion \(estimate\)/)
    expect(sections()).toEqual([
      expect.stringMatching(/^\d+ films? now takes? .+ instead of .+$/),
      expect.stringMatching(/^\d+ films done, \d+ still waiting$/),
      'New in your folder',
      'Up next',
      'Finished last',
    ])
    expect(main()).toContain('Once you delete the originals')
    expect(main()).toContain('On your disk today')
    expect(main()).toMatch(/because ShrinkRay keeps the originals\. The space becomes free only when you delete them\./)
    expect(main()).toMatch(/Seen (today|yesterday|on .+) at \d\d:\d\d, waiting to be tested/)
    expect(main()).toMatch(/See all \d+ waiting films/)
    expect(main()).toMatch(/Made smaller \S+.*, from .+ to /)
  })

  it('names a file that is still being copied and says when it was seen', async () => {
    await open('overview-copying')
    expect(heading()).toBe('Being copied')
    expect(main()).toContain('7 films done, 1 still waiting')
    expect(main()).toContain('New in your folder')
    expect(main()).toContain('Being Copied (2026)')
    expect(main()).toMatch(
      /Seen (today|yesterday|on .+) at \d\d:\d\d, still being copied\. Its turn comes once the copy is complete\./,
    )
  })

  it('counts a film still being copied in the waiting totals, as the Films page does', async () => {
    const path = '/media/Copying.mkv'
    const first_seen = new Date(Date.now()).toISOString().slice(0, 19).replace('T', ' ')
    await open('overview-waiting', (snapshot) => {
      snapshot.status.copying = [{ path, first_seen }]
    })
    expect(heading()).toBe('Idle, 8 of 66 done')
    expect(main()).toContain('8 films done, 58 still waiting')
    expect(main()).toContain('See all 58 waiting films')
  })

  it('lists a film still being copied on the first day and counts it once', async () => {
    const path = '/media/Copying.mkv'
    const first_seen = new Date(Date.now()).toISOString().slice(0, 19).replace('T', ' ')
    await open('overview-first-day', (snapshot) => {
      snapshot.status.run = { ...snapshot.status.run!, total: snapshot.library!.length }
      snapshot.status.copying = [{ path, first_seen }]
    })
    expect(heading()).toBe('Testing film 1 of 54')
    expect(main()).toContain('ShrinkRay found 54 films')
    // no "Up next" on the first day, so the two newest waiting films stand here beside the copying film
    expect(rowsIn('New in your folder')).toEqual([
      path,
      '/media/Serien/Titel 1 (2001).mkv',
      '/media/Dokumentationen/Titel 2 (2002).mkv',
    ])
    const row = [...document.querySelectorAll('main section a')].find(
      (a) => a.getAttribute('data-key') === path,
    )!
    expect(clean(row.textContent!)).toMatch(
      /Seen (today|yesterday|on .+) at \d\d:\d\d, still being copied\. Its turn comes once the copy is complete\./,
    )
  })

  it('counts a stat-only library row still being copied once in the first-day numbers', async () => {
    const path = '/media/Arriving.mkv'
    const first_seen = new Date(Date.now()).toISOString().slice(0, 19).replace('T', ' ')
    await open('overview-first-day', (snapshot) => {
      const first = snapshot.library![0]
      snapshot.library = [
        ...snapshot.library!,
        {
          ...first,
          path,
          name: 'Arriving',
          duration: null,
          codec: null,
          size: null,
          first_seen,
          encode: null,
          plan: null,
        },
      ]
      // a folder run's walk lists the still-copied file, so run.total already includes it
      snapshot.status.run = { ...snapshot.status.run!, total: snapshot.library.length }
      snapshot.status.copying = [{ path, first_seen }]
    })
    expect(heading()).toBe('Testing film 1 of 54')
    expect(main()).toContain('ShrinkRay found 54 films')
  })

  it('counts a queued film copied again once in the first-day numbers', async () => {
    const first_seen = new Date(Date.now()).toISOString().slice(0, 19).replace('T', ' ')
    await open('overview-first-day', (snapshot) => {
      // the watcher's run counts every queued film, including the one copied again
      snapshot.status.run = { ...snapshot.status.run!, total: snapshot.library!.length }
      snapshot.status.copying = [{ path: snapshot.library![0].path, first_seen }]
    })
    expect(heading()).toBe('Testing film 1 of 53')
    expect(main()).toContain('ShrinkRay found 53 films')
  })

  it('counts a stat-only library row named as still being copied once and says Being copied', async () => {
    const path = '/media/Filme/Arriving (2026).mkv'
    const first_seen = new Date(Date.now()).toISOString().slice(0, 19).replace('T', ' ')
    await open('overview-copying', (snapshot) => {
      const first = snapshot.library![0]
      snapshot.library = [
        ...snapshot.library!,
        {
          ...first,
          path,
          name: 'Arriving (2026)',
          duration: null,
          codec: null,
          size: null,
          first_seen,
          encode: null,
          plan: null,
        },
      ]
      snapshot.status.copying = [...snapshot.status.copying!, { path, first_seen }]
    })
    expect(heading()).toBe('Being copied')
    expect(main()).toContain('7 films done, 2 still waiting')
    expect(main()).toContain('Arriving (2026)')
  })

  it('treats a catalogued film whose file is copied again as waiting, not finished', async () => {
    const first_seen = new Date(Date.now()).toISOString().slice(0, 19).replace('T', ' ')
    let chosen = ''
    await open('overview-done', (snapshot) => {
      const film = snapshot.library!.find((movie) => movie.encode?.outcome === 'applied')!
      chosen = film.path
      snapshot.status.copying = [{ path: film.path, first_seen }]
    })
    expect(heading()).toBe('Being copied')
    expect(main()).toContain('6 films done, 1 still waiting')
    expect(rowsIn('New in your folder')).toEqual([chosen])
    expect(rowsIn('Finished last')).not.toContain(chosen)
    const name = chosen.slice(chosen.lastIndexOf('/') + 1)
    const shown = [...document.querySelectorAll('main a')].filter(
      (a) => a.getAttribute('title') === name,
    ).length
    expect(shown).toBe(1)
    expect(main()).toMatch(
      /Seen (today|yesterday|on .+) at \d\d:\d\d, still being copied\. Its turn comes once the copy is complete\./,
    )
  })

  it.each(['overview', 'overview-waiting'])(
    'gives each film one place in the Overview lists (%s)',
    async (name) => {
      await open(name)
      const newest = rowsIn('New in your folder')
      const next = rowsIn('Up next')
      const last = rowsIn('Finished last')
      expect(newest.length).toBeGreaterThan(0)
      expect(next.length).toBeGreaterThan(0)
      const all = [...newest, ...next, ...last]
      expect(new Set(all).size).toBe(all.length)
    },
  )

  it('leaves out a film whose first sighting is unknown from the new arrivals', async () => {
    await open('overview-waiting', (snapshot) => {
      for (const movie of snapshot.library ?? []) movie.first_seen = null
    })
    expect(main()).not.toContain('New in your folder')
  })

  it('does not take a copying stamp for a library film whose first sighting is unknown', async () => {
    const first_seen = new Date(Date.now()).toISOString().slice(0, 19).replace('T', ' ')
    await open('overview-waiting', (snapshot) => {
      for (const movie of snapshot.library ?? []) movie.first_seen = null
      snapshot.status.copying = [{ path: snapshot.library![0].path, first_seen }]
    })
    expect(main()).not.toContain('New in your folder')
  })

  it('says how far the conversion is on the other pages', async () => {
    await open('overview', () => {}, '#/settings')
    expect(clean(document.querySelector('header .state')!.textContent!)).toBe('Converting, 88% done')
  })

  it('names a folder the watcher could not list as an error (issue #935)', async () => {
    await open('overview', (snapshot) => {
      snapshot.status.unreadable_folders = ['/media/Movies']
    })
    expect(heading()).toBe('Converting, 1 error')
    expect(sections()[0]).toBe('Errors (1)')
    expect(unfolded()).toContain('Folder cannot be read: /media/Movies')
    expect(unfolded()).toContain("ShrinkRay cannot list the folder '/media/Movies'.")
  })

  it.each([
    ['status lacks it', []],
    ['status lists it', ['/media/Movies']],
  ])(
    'names a folder a finished scan could not list once when %s (issue #1040)',
    async (_, statusFolders) => {
      const folder = '/media/Movies'
      const folderMessage = `Cannot list the folder '${folder}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`
      const scan = {
        id: 99,
        kind: 'scan' as const,
        payload: { paths: ['/media'] },
        state: 'done' as const,
        result: { errors: [folderMessage] },
        error: null,
        finished_at: '2026-12-27 09:00:00',
      }
      await open('overview', (snapshot) => {
        snapshot.status.unreadable_folders = statusFolders
        snapshot.status.unreadable_folders_at = statusFolders.length
          ? '2026-12-27 08:59:00'
          : null
        snapshot.jobs = [...(snapshot.jobs ?? []), scan]
      })
      expect(heading()).toBe('Converting, 1 error')
      expect(sections()[0]).toBe('Errors (1)')
      expect(unfolded()).toContain('Folder cannot be read: /media/Movies')
      expect(unfolded()).not.toContain('damaged')
    },
  )

  it('clears a finished scan folder error when a later watcher walk published the empty list (issue #1040)', async () => {
    const folder = '/media/Movies'
    const folderMessage = `Cannot list the folder '${folder}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`
    const scan = {
      id: 99,
      kind: 'scan' as const,
      payload: { paths: ['/media'] },
      state: 'done' as const,
      result: { errors: [folderMessage] },
      error: null,
      finished_at: '2026-12-27 09:00:00',
    }
    await open('overview', (snapshot) => {
      snapshot.status.unreadable_folders = []
      snapshot.status.unreadable_folders_at = '2026-12-27 09:05:00'
      snapshot.jobs = [...(snapshot.jobs ?? []), scan]
    })
    expect(heading()).toBe('Converting')
    expect(sections()).not.toContain('Errors (1)')
    expect(unfolded()).not.toContain('Folder cannot be read')
  })

  it('counts the errors in the sentence and shows each with three answers', async () => {
    await open('overview-errors')
    expect(heading()).toMatch(/^Converting, \d+ errors$/)
    expect(main()).toContain('Other films in the queue are not affected.')
    expect(sections()[0]).toMatch(/^Errors \(\d+\)$/)
    const first = document.querySelector('article')!
    expect([...first.querySelectorAll('dt')].map((dt) => dt.textContent)).toEqual(['Error', 'File status', 'Action'])
    // the server's text stands under Technical details only
    expect(unfolded()).not.toContain('HandBrake has exited')
    expect(unfolded()).not.toContain('database is locked')
    // the film's page has the server's text
    expect(first.querySelector('details')).toBeNull()
    expect(first.querySelector('a.button')!.textContent).toBe('Show details')
  })

  it.each([
    ['a test failed in this run', (s: Snapshot) => (s.status.run!.done = 1), 'Testing a film'],
    ['nothing has ended yet', () => {}, 'Testing the first film'],
  ])('names the film of the first day where %s', async (_, change, words) => {
    await open('overview-first-day', change)
    expect(document.querySelector('.steps dd')!.textContent).toBe(words)
  })

  it('says the space is free when only originals of other films are left', async () => {
    await open('overview')
    const rows = await api.retained()
    const other = { ...rows[0], source_path: '/media/gone.mkv', retained_path: '/media/gone.mkv.shrinkray-original' }
    vi.mocked(api.retained).mockResolvedValue([
      ...rows.map((row) => ({ ...row, present: false })),
      { ...other, present: true },
    ])
    document.dispatchEvent(new Event('visibilitychange'))
    await settle()
    expect(main()).toContain('No originals of these films are left, so the space saved is free.')
    expect(main()).not.toContain('ShrinkRay keeps the originals')
  })

  it('loads the originals again when the page is looked at again', async () => {
    await open('overview')
    const calls = vi.mocked(api.retained).mock.calls.length
    document.dispatchEvent(new Event('visibilitychange'))
    await settle()
    expect(api.retained).toHaveBeenCalledTimes(calls + 1)
  })

  it('loads the originals again from time to time', async () => {
    await open('overview')
    const calls = vi.mocked(api.retained).mock.calls.length
    // Advance the fake clock synchronously: with Vitest's async tick, this span
    // made the 1 s clock ticks and snapshot polls run hundreds of times, each
    // re-rendering the Overview; under load that could outrun the test timeout
    // (issue #1042). The 300 s originals interval still fires at 300 s and
    // calls api.retained() synchronously before its first await; settle() then
    // flushes the clock-jump reconnect, which would reload originals for a
    // reason of its own.
    vi.advanceTimersByTime(300_000)
    const afterTimer = vi.mocked(api.retained).mock.calls.length
    await settle()
    expect(afterTimer).toBeGreaterThan(calls)
  })

  it('loads the originals again when the free space of a full disk changes', async () => {
    let free: number | null = null
    await open('overview-disk-full', (s) => {
      if (free !== null) s.status.space_wait_free_bytes = free
    })
    const calls = vi.mocked(api.retained).mock.calls.length
    await settle(30_000)
    expect(api.retained).toHaveBeenCalledTimes(calls)
    free = 900_000_000
    await settle(30_000)
    expect(api.retained).toHaveBeenCalledTimes(calls + 1)
  })

  it('shows the test, its pieces and the limit', async () => {
    await open('overview-testing')
    expect(heading()).toBe('Testing')
    expect(main()).toMatch(/Test 2, piece 4 of \d+/)
    expect(main()).toContain('Last sign of progress a few seconds ago.')
    expect(main()).toContain('If the test saves less than 15%, the film is left alone.')
    expect(main()).not.toContain('left, until')
    expect(main()).not.toContain('% done')
  })

  it('has the first day without any result', async () => {
    await open('overview-first-day')
    // the run's own total (18) never falls below the 53 films the found line names
    expect(heading()).toBe('Testing film 1 of 53')
    expect(sections()).toEqual(['No results yet', 'New in your folder'])
    expect(main()).toMatch(/ShrinkRay found 53 films, .+ in all\. It takes them one at a time\./)
    expect(main()).toContain('Testing the first film')
  })

  it.each([
    ['overview-finishing', 'Finishing'],
    ['overview-pausing', 'Pausing after this film'],
    ['overview-manual', 'Waiting for a conversion you started yourself'],
    ['overview-window', 'Waiting until 22:00'],
    ['overview-disk-full', 'Stopped: disk almost full'],
    ['overview-scanning', 'Looking through your folder'],
    ['overview-preparing', 'Preparing'],
    ['overview-not-working', 'Stopped'],
    ['starting', 'Starting'],
    ['empty', 'No films listed'],
  ])('says in one sentence what %s is', async (name, sentence) => {
    await open(name)
    expect(heading()).toBe(sentence)
  })

  it('says since when it is paused and how to resume', async () => {
    await open('overview-paused')
    expect(heading()).toMatch(/^Paused since .+, \d\d:\d\d$/)
    expect(main()).toContain('No films are converted until you resume.')
    expect(commands()).toEqual(['docker exec -it shrinkray shrinkray setup'])
    expect(main()).toContain('container has another name')
  })

  it('names the hours of the time window', async () => {
    await open('overview-window')
    expect(main()).toContain('ShrinkRay converts films only between 22:00 and 06:00.')
  })

  it('says how much space is left and what to do', async () => {
    await open('overview-disk-full')
    expect(main()).toContain('600.0 MB left. New films wait until at least 1.1 GB is free.')
    expect(main()).toContain('Free up disk space.')
    expect(main()).toContain('See the originals')
  })

  it('counts films, not jobs, while nothing runs', async () => {
    await open('overview-waiting')
    expect(heading()).toMatch(/^Idle, \d+ of 65 done$/)
    expect(main()).toMatch(/\d+ films are waiting for their turn\./)
  })

  it.each([
    ['a current plan', false, 1, 'Left alone. It would not get enough smaller.'],
    ['a stale plan', true, 0, ''],
  ])('counts a film that only %s leaves alone as the specification says', async (_, stale, more, line) => {
    let plan = false
    await open('overview-waiting', (s) => {
      const film = s.library!.find((m) => !m.encode && !m.missing)!
      film.plan = plan
        ? {
            crf: null,
            achieved_vmaf: null,
            skipped_reason: 'saving below minimum',
            estimated_size: null,
            tested_size: null,
            tested_black_bars: null,
            created_at: '2099-01-01 00:00:00',
            encoder: null,
            encoder_preset: null,
            target_vmaf: 96,
            min_saving_percent: 15,
            stale,
          }
        : null
    })
    const done = () => Number(heading().match(/^Idle, (\d+) of/)![1])
    const before = done()
    plan = true
    await settle(30_000)
    expect(done()).toBe(before + more)
    if (line) expect(main()).toContain(line)
  })

  it('says that everything is done only when no film waits', async () => {
    await open('overview-done')
    expect(heading()).toMatch(/^Idle, (\d+) of \1 done$/)
    expect(main()).toMatch(/Queue is empty\. Last film finished \S+/)
    expect(sections()).not.toContain('Up next')
    expect(main()).toMatch(/were made smaller\. \d+ (was|were) left alone, because/)
  })

  it('names an operator-kept film in the left-alone explanation', async () => {
    await open('overview-done', (snapshot) => {
      const film = snapshot.library!.find((m) => m.encode?.outcome === 'applied')!
      film.encode = { ...film.encode!, outcome: 'skipped', outcome_reason: 'operator kept original' }
    })
    expect(main()).toContain('you kept the original')
    expect(main()).toContain('ShrinkRay couldn’t check the kept-original record')
  })

  it('does not turn a missing film into an all-clear', async () => {
    await open('overview-idle-errors')
    expect(heading()).toBe('Idle, 1 error')
    expect(main()).toContain('File missing: ')
    expect(main()).toContain('Unknown. The file was moved, renamed or deleted outside ShrinkRay.')
  })

  it('says that live progress is interrupted, after a while', async () => {
    await open('overview-interrupted')
    expect(heading()).toBe('Converting')
    expect(main()).not.toContain('Live progress is interrupted')
    await settle(11_000)
    expect(main()).toContain('Live progress is interrupted. It comes back by itself.')
    expect(main()).not.toContain('% done')
  })

  it('leaves the space story out where conversions go to another folder', async () => {
    await open('overview', (s) => (s.status.output_folder = '/output'))
    expect(main()).not.toContain('instead of')
  })

  it('does not show a count or a list once contact is lost', async () => {
    let gone = false
    await open('overview-errors', () => {
      if (gone) throw new TypeError('Failed to fetch')
    })
    gone = true
    await settle(30_000)
    expect(heading()).toBe('No connection to server')
    expect(sections()).toEqual(['What to check'])
    expect(main()).not.toContain('% done')
  })

  it('names no docker command where nothing says it runs in a container', async () => {
    await open('overview-paused', (s) => (s.status.in_container = null))
    expect(commands()).toEqual([])
  })
})
