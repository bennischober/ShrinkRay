import { flushSync } from 'svelte'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../lib/progress.svelte', () => ({
  connectEvents: vi.fn(),
  eventsConnected: () => true,
  fileProgressFor: () => null,
}))

describe('what the shell knows from the poll', () => {
  const snapshot = vi.fn()
  let stop: () => void = () => {}

  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    snapshot.mockReset()
  })

  afterEach(() => {
    stop()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  async function start() {
    const { api } = await import('../lib/api')
    vi.spyOn(api, 'snapshot').mockImplementation(snapshot)
    vi.spyOn(api, 'config').mockResolvedValue({})
    const { DashboardData } = await import('./data.svelte')
    const data = new DashboardData()
    stop = data.start()
    return data
  }

  const answer = (more: object = {}) => ({
    status: {},
    jobs: [],
    library: [
      { path: '/media/a.mkv', missing: true },
      { path: '/media/b.mkv', missing: true },
    ],
    failures: { ids: [1, 2], newest: [{ id: 1, path: '/media/a.mkv', error: 'x' }] },
    ...more,
  })

  it('counts a film with a failure that is also missing once', async () => {
    snapshot.mockResolvedValue(answer())
    const data = await start()
    await vi.advanceTimersByTimeAsync(0)
    expect(data.errorFilms).toBe(3)
    expect(data.stateLine).toBe('')
  })

  it.each([
    [new TypeError('Failed to fetch'), 'No connection to server'],
    [new Error('API 502: snapshot'), 'The server answers with an error'],
  ])('says %s as what it is, before the first answer', async (error, line) => {
    snapshot.mockRejectedValue(error)
    const data = await start()
    expect(data.stateLine).toBe('Connecting')
    await vi.advanceTimersByTimeAsync(0)
    expect(data.stateLine).toBe(line)
    expect(data.library).toBeNull()
  })

  it('shows no count and says why once the data is old', async () => {
    snapshot.mockResolvedValueOnce(answer()).mockRejectedValue(new TypeError('Failed to fetch'))
    const data = await start()
    await vi.advanceTimersByTimeAsync(0)
    await vi.advanceTimersByTimeAsync(25_000)
    flushSync()
    expect(data.stateLine).toBe('No connection to server')
    expect(data.errorFilms).toBe(0)
    expect(data.library).toHaveLength(2)
  })

  it('says there is no contact when a poll never returns', async () => {
    snapshot.mockResolvedValueOnce(answer()).mockReturnValue(new Promise(() => {}))
    const data = await start()
    await vi.advanceTimersByTimeAsync(0)
    await vi.advanceTimersByTimeAsync(60_000)
    flushSync()
    expect(data.errorFilms).toBe(0)
    expect(data.stateLine).toBe('No connection to server')
  })

  it('stops saying "Connecting" when the first poll never returns', async () => {
    snapshot.mockReturnValue(new Promise(() => {}))
    const data = await start()
    await vi.advanceTimersByTimeAsync(9_000)
    flushSync()
    expect(data.stateLine).toBe('Connecting')
    await vi.advanceTimersByTimeAsync(2_000)
    flushSync()
    expect(data.stateLine).toBe('No connection to server')
  })

  it('asks for the key after a 401', async () => {
    snapshot.mockRejectedValue(new Error('API 401: snapshot'))
    const data = await start()
    await vi.advanceTimersByTimeAsync(0)
    expect(data.locked).toBe(true)
  })

  it('counts a file a finished job reports failed in the state sentence (issue #966)', async () => {
    snapshot.mockResolvedValue(
      answer({
        status: { watcher: 'running', roots: ['/media'] },
        library: [
          {
            path: '/media/a.mkv',
            missing: false,
            encode: { outcome: 'applied', encoded_at: '2026-12-27 09:00:00' },
          },
        ],
        failures: { ids: [], newest: [] },
        jobs: [
          {
            id: 1,
            kind: 'encode',
            payload: { paths: ['/media'] },
            state: 'done',
            result: {
              outcomes: [
                { movie: 'odd.mkv', path: '/media/caf\\udce9.mkv', state: 'failed', error: 'not valid UTF-8' },
              ],
            },
            error: null,
          },
        ],
      }),
    )
    const data = await start()
    await vi.advanceTimersByTimeAsync(0)
    // the badge on "Films" names library films only; the state sentence adds the file
    expect(data.errorFilms).toBe(0)
    expect(data.jobFailures).toHaveLength(1)
    expect(data.state.sentence).toBe('Idle, 1 error')
  })
})
