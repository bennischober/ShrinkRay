/** The pages of issue #905: Settings, the access key, and what replaces the
 * Overview without contact or without films. */
import { flushSync, mount, unmount } from 'svelte'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, storedToken, storeToken } from './lib/api'
import App from './App.svelte'

vi.mock('./lib/progress.svelte', () => ({
  connectEvents: vi.fn(),
  resetEvents: vi.fn(),
  eventsConnected: () => true,
  fileProgressFor: () => null,
}))

const status = (more: object = {}) => ({
  copying: [],
  first_scan_done: true,
  watcher: 'running',
  worker: 'running',
  roots: ['/media'],
  in_container: true,
  version: '0.8.0',
  data_folder: '/data',
  output_folder: null,
  ...more,
})

const snapshot = (more: object = {}, rest: object = {}) => ({
  status: status(more),
  jobs: [],
  library: [],
  failures: { ids: [], newest: [] },
  ...rest,
})

const config = {
  quality: { target_vmaf: 96, min_saving_percent: 15 },
  eligibility: { min_source_size_gb: 0 },
  app: { auto_backlog: true, encode_window_start: '', encode_window_end: '' },
}

describe('the pages of the dashboard', () => {
  let app: Record<string, unknown> | null = null
  const poll = vi.fn()

  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.spyOn(api, 'snapshot').mockImplementation(poll)
    vi.spyOn(api, 'config').mockResolvedValue(config)
    vi.spyOn(api, 'retained').mockResolvedValue([])
    poll.mockReset()
    localStorage.clear()
  })

  afterEach(() => {
    if (app) void unmount(app)
    app = null
    document.body.innerHTML = ''
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  async function settle(ms = 0) {
    await vi.advanceTimersByTimeAsync(ms)
    flushSync()
  }

  async function open(hash = '#/') {
    history.replaceState(null, '', hash)
    app = mount(App, { target: document.body.appendChild(document.createElement('div')) })
    flushSync()
    await settle()
  }

  const text = () => document.querySelector('main')!.textContent!.replace(/\s+/g, ' ')
  const heading = () => document.querySelector('h1')!.textContent!.trim()
  /** the commands with a Copy button */
  const commands = () => [...document.querySelectorAll('.command code')].map((c) => c.textContent)

  it('shows the settings in effect, none empty, with where each is changed', async () => {
    poll.mockResolvedValue(snapshot())
    await open('#/settings')
    for (const line of [
      'Quality: at least 96 out of 100',
      'Smallest saving worth it: 15%',
      'Your films are in /media',
      'Smallest file size: no limit',
      'Time of day: any time',
      'After a restart: every unfinished film',
      'Films are replaced in place',
      'ShrinkRay 0.8.0',
      'Data folder: /data',
      'A change you save there applies from the next film',
      '“Work the backlog on start”, “Below-normal priority” and “File extensions” wait for the next start of ShrinkRay.',
    ])
      expect(text()).toContain(line)
    expect(commands()).toEqual([
      'docker exec -it shrinkray shrinkray setup',
      'docker exec shrinkray shrinkray retained list',
      'docker logs shrinkray',
    ])
  })

  it('shows the values that differ from an unconfigured installation', async () => {
    vi.mocked(api.config).mockResolvedValue({
      quality: { target_vmaf: 94.5, min_saving_percent: 0 },
      eligibility: { min_source_size_gb: 2.5 },
      app: { auto_backlog: false, encode_window_start: '22:00', encode_window_end: '06:00' },
    })
    poll.mockResolvedValue(snapshot({ output_folder: '/output', roots: ['/a', '/b'] }))
    await open('#/settings')
    for (const line of [
      'Quality: at least 94.5 out of 100',
      'Smallest saving worth it: any',
      'Your films are in /a and /b',
      'Smallest file size: 2.5 GB',
      'Time of day: work starts from 22:00 to 06:00',
      'After a restart: only new and changed films',
      'Smaller versions go to /output',
    ])
      expect(text()).toContain(line)
  })

  it('names no docker command where nothing says it runs in a container', async () => {
    poll.mockResolvedValue(snapshot({ in_container: null }))
    await open('#/settings')
    expect(commands()).toEqual([])
    expect(document.querySelector('main code')!.textContent).toBe('shrinkray setup')
    expect(text()).not.toContain('container has another name')
  })

  it('says that the settings could not be loaded instead of showing blanks', async () => {
    vi.mocked(api.config).mockRejectedValue(new Error('API 500: config'))
    poll.mockResolvedValue(snapshot())
    await open('#/settings')
    expect(text()).toContain('The settings could not be loaded.')
    expect(text()).not.toContain('Quality:')
  })

  it('says that the settings file was not accepted', async () => {
    poll.mockResolvedValue(snapshot({ config_error: 'bad json' }))
    await open('#/settings')
    expect(text()).toContain('Settings not applied')
    expect(text()).toContain('bad json')
  })

  it('says why there is no contact on a failed first load, and recovers', async () => {
    poll.mockRejectedValueOnce(new Error('API 502: snapshot')).mockResolvedValue(snapshot())
    await open()
    expect(heading()).toBe('The server answers with an error')
    expect(text()).toContain('Error 502. Current status unknown.')
    expect(text()).not.toContain('Last contact')
    expect(text()).toContain('This page tries again by itself.')
    // no status was ever read: nothing says it runs in a container
    expect(commands()).toEqual([])
    await settle(5_000)
    expect(heading()).toBe('No films listed')
  })

  it('says that an answer could not be read', async () => {
    poll.mockRejectedValue(new SyntaxError('Unexpected token <'))
    await open()
    expect(heading()).toBe('The server answers with an error')
    expect(text()).toContain('The answer could not be read. Current status unknown.')
  })

  it('names the command and the last contact once the server is gone', async () => {
    poll.mockResolvedValueOnce(snapshot()).mockRejectedValue(new TypeError('Failed to fetch'))
    await open()
    await settle(30_000)
    expect(heading()).toBe('No connection to server')
    expect(text()).toMatch(/Current status unknown\. Last contact today at \d\d:\d\d\./)
    expect(commands()).toEqual(['docker start shrinkray'])
    expect(text()).toContain('What to check')
    expect(text()).toContain('An unfinished conversion never replaces a film.')
    expect(document.querySelector('header')!.textContent).toMatch(/Last contact \d\d:\d\d/)
  })

  it('shows what to check where no film is listed', async () => {
    poll.mockResolvedValue(snapshot({ roots: ["/me dia/it's"] }))
    await open()
    expect(heading()).toBe('No films listed')
    expect(text()).toContain("It looked through /me dia/it's and has no film in its list.")
    expect(commands()).toEqual([`docker exec shrinkray ls '/me dia/it'\\''s'`])
    expect(text()).toContain('ShrinkRay looks again every few minutes.')
  })

  it('offers no command for a folder whose name is not UTF-8', async () => {
    // what the server sends for the byte 0xE9: the escape as plain text
    poll.mockResolvedValue(snapshot({ roots: ['/media/Caf\\udce9'] }))
    await open()
    expect(heading()).toBe('No films listed')
    expect(commands()).toEqual([])
    expect(text()).toContain('Look at it in a terminal on the server. It should list your films.')
  })

  /** where the hint about another container name stands: after these commands */
  const hinted = () =>
    [...document.querySelectorAll('main p')]
      .filter((p) => p.textContent!.includes('container has another name'))
      .map((hint) =>
        [...document.querySelectorAll('.command code')]
          .filter((c) => c.compareDocumentPosition(hint) & Node.DOCUMENT_POSITION_FOLLOWING)
          .map((c) => c.textContent),
      )

  // with the second folder no `ls` command follows the failed runs
  it.each(['/media', '/media/Caf\\udce9'])(
    'puts the container name hint once, under the first command (root %s)',
    async (root) => {
      const run = (id: number) => ({
        id,
        kind: 'scan',
        state: 'failed',
        payload: { path: `${root}/${id}` },
        result: null,
        error: 'Permission denied',
      })
      poll.mockResolvedValue(snapshot({ roots: [root] }, { jobs: [run(1), run(2)] }))
      await open()
      expect(commands()[0]).toBe('docker restart shrinkray')
      expect(hinted()).toEqual([['docker restart shrinkray']])
    },
  )

  it.each([
    { starting: true },
    { worker: 'stopped' },
    { paused_by: 'operator' },
    { space_wait_free_bytes: 5 },
    { first_scan_done: false },
  ])('does not claim an empty list while %o', async (more) => {
    poll.mockResolvedValue(snapshot(more))
    await open()
    expect(heading()).not.toBe('No films listed')
  })

  it('does not claim an empty list while a job runs', async () => {
    poll.mockResolvedValue(
      snapshot({}, { jobs: [{ id: 1, kind: 'scan', state: 'running', payload: {} }] }),
    )
    await open()
    expect(heading()).not.toBe('No films listed')
  })

  it('does not say it looks every few minutes while the time window is closed', async () => {
    poll.mockResolvedValue(snapshot({ encode_window: 'closed' }))
    await open()
    expect(heading()).toBe('No films listed')
    expect(text()).not.toContain('every few minutes')
    expect(text()).toContain(
      'ShrinkRay does not look for new films until its time window opens. Settings shows the hours under “Time of day”.',
    )
  })

  it('says that nothing is watched, and why, where no film is listed', async () => {
    poll.mockResolvedValue(
      snapshot({ watcher: 'stopped', watcher_error: 'another watcher holds the lock' }),
    )
    await open()
    expect(heading()).toBe('No films listed')
    expect(text()).toContain('New films are not noticed')
    expect(text()).toContain('ShrinkRay stopped watching your folder. Restart it on the server.')
    expect(text()).toContain('another watcher holds the lock')
  })

  it('says that the settings file was not accepted where no film is listed', async () => {
    poll.mockResolvedValue(snapshot({ config_error: 'bad json' }))
    await open()
    expect(text()).toContain('Settings not applied')
    expect(text()).toContain('bad json')
    expect(text()).not.toContain('New films are not noticed')
  })

  it('keeps a failed run in sight where no film is listed', async () => {
    const run = {
      id: 3,
      kind: 'scan',
      state: 'failed',
      payload: { path: '/media' },
      result: null,
      error: 'Permission denied',
    }
    poll.mockResolvedValue(snapshot({ watcher: 'stopped' }, { jobs: [run] }))
    await open()
    expect(text()).toContain('ShrinkRay could not finish looking through /media.')
    expect(text()).toContain('Looking through /media failed')
    expect(text()).toContain('Permission denied')
    expect(commands()).toContain('docker restart shrinkray')
    expect(text()).not.toContain('looks again every few minutes')
  })

  it.each(['/media', '/a'])(
    'promises no new run after a restart without looking at the setting (root %s)',
    async (root) => {
      const run = {
        id: 3,
        kind: 'encode',
        state: 'failed',
        payload: { paths: [root] },
        result: null,
        error: 'Permission denied',
      }
      poll.mockResolvedValue(snapshot({ roots: [root] }, { jobs: [run] }))
      await open()
      expect(text()).toContain(
        'If Settings says “After a restart: every unfinished film”, ShrinkRay then takes these films up again. If not, the run does not start again by itself.',
      )
    },
  )

  it('claims no other reason is missing where any saving is enough', async () => {
    vi.mocked(api.config).mockResolvedValue({
      ...config,
      quality: { target_vmaf: 96, min_saving_percent: 0 },
    })
    poll.mockResolvedValue(snapshot())
    await open('#/settings')
    expect(text()).toContain(
      'No film is left alone because the saving is too small, as long as it gets smaller.',
    )
  })

  async function enter(key: string) {
    const field = document.querySelector('input')!
    field.value = key
    field.dispatchEvent(new Event('input', { bubbles: true }))
    document.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }))
    await settle()
  }

  function behindKey() {
    poll.mockImplementation(async () => {
      if (localStorage.getItem('shrinkray.token') !== 'right') throw new Error('API 401: snapshot')
      return snapshot()
    })
  }

  it('refuses a wrong key, keeps the form and the text, then opens with the right one', async () => {
    behindKey()
    await open()
    const field = document.querySelector('input')!
    expect(field.type).toBe('password')
    expect(document.activeElement).toBe(field)
    field.blur()
    await enter('wrong')
    expect(document.querySelector('input')).toBe(field)
    expect(field.value).toBe('wrong')
    expect(document.activeElement).toBe(field)
    const message = document.getElementById(field.getAttribute('aria-describedby')!)!
    expect(message.textContent).toBe(
      'This key was not accepted. Check that you copied all of it.',
    )
    expect(localStorage.getItem('shrinkray.token')).toBeNull()
    await enter('  right\n')
    expect(localStorage.getItem('shrinkray.token')).toBe('right')
    expect(heading()).toBe('No films listed')
  })

  it('removes a stored key the server refuses, and says so', async () => {
    localStorage.setItem('shrinkray.token', 'old')
    behindKey()
    await open()
    expect(heading()).toBe('Enter your access key')
    expect(localStorage.getItem('shrinkray.token')).toBeNull()
    expect(text()).toContain('This key was not accepted.')
  })

  // no header carries the first; the server compares no other than ASCII
  it.each(['ключ', 'schlüssel', 'a\tb'])(
    'refuses the key %j without asking the server',
    async (key) => {
      behindKey()
      await open()
      const calls = poll.mock.calls.length
      await enter(key)
      expect(text()).toContain('This key was not accepted.')
      expect(localStorage.getItem('shrinkray.token')).toBeNull()
      expect(poll.mock.calls.length).toBe(calls)
    },
  )

  it('opens with the key where the browser refuses to store it', async () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('denied')
    })
    poll.mockImplementation(async () => {
      if (storedToken() !== 'right') throw new Error('API 401: snapshot')
      return snapshot()
    })
    await open()
    await enter('right')
    expect(heading()).toBe('No films listed')
    storeToken(null)
  })

  it.each(['ключ', 'schlüssel'])('drops the stored key %s', async (key) => {
    localStorage.setItem('shrinkray.token', key)
    behindKey()
    await open()
    expect(localStorage.getItem('shrinkray.token')).toBeNull()
    expect(text()).toContain('This key was not accepted.')
  })

  it('keeps the key when a cut-off answer names a position that holds 401', async () => {
    localStorage.setItem('shrinkray.token', 'right')
    poll.mockRejectedValue(new SyntaxError('Unterminated string in JSON at position 4016'))
    await open()
    expect(localStorage.getItem('shrinkray.token')).toBe('right')
    expect(text()).toContain('The answer could not be read. Current status unknown.')
  })

  it('says nothing about a key nobody sent when the server goes away', async () => {
    poll
      .mockRejectedValueOnce(new Error('API 401: snapshot'))
      .mockRejectedValue(new TypeError('Failed to fetch'))
    await open()
    await settle(30_000)
    expect(heading()).toBe('Enter your access key')
    expect(document.getElementById('access-key-message')!.textContent).toBe('')
  })

  it('says that the server did not answer a submitted key', async () => {
    poll
      .mockRejectedValueOnce(new Error('API 401: snapshot'))
      .mockRejectedValue(new TypeError('Failed to fetch'))
    await open()
    await enter('right')
    expect(text()).toContain('No connection to server. Try again.')
    expect(localStorage.getItem('shrinkray.token')).toBe('right')
  })

  it('calls a film link with a broken percent-encoding an invalid link (issue #1032)', async () => {
    poll.mockResolvedValue(snapshot())
    await open('#/title/%E0%A4%A')
    expect(heading()).toBe('Invalid link')
    expect(document.title).toBe('Invalid link · ShrinkRay')
    expect(text()).toContain(
      'This address has a broken % code. Open the film from the Films list instead.',
    )
    expect(document.querySelector('main a')!.textContent).toBe('Go to the Films')
    expect(document.querySelector('nav a[aria-current="page"]')!.textContent).toContain('Films')
    expect(location.hash).toBe('#/film/%E0%A4%A')
  })
})
