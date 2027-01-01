/** The Originals page (issue #904): what it counts, which originals it never
 * advises deleting, and that its delete buttons do nothing. */
import { flushSync, mount, unmount } from 'svelte'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, type RetainedFile } from './lib/api'
import App from './App.svelte'

vi.mock('./lib/progress.svelte', () => ({
  connectEvents: vi.fn(),
  eventsConnected: () => true,
  fileProgressFor: () => null,
}))

const original = (name: string, more: Partial<RetainedFile> = {}): RetainedFile => ({
  source_path: `/media/${name}.mkv`,
  retained_path: `/media/${name}.mkv.shrinkray-original`,
  size_before: 42e9,
  size_after: 15e9,
  created_at: '2026-12-07 10:00:00',
  present: true,
  new_version: 'there',
  ...more,
})

const movie = (name: string, size: number, encodedAt: string) => ({
  path: `/media/${name}.mkv`,
  size,
  encode: { outcome: 'applied', vmaf: 96.42, encoded_at: encodedAt },
})

const KEPT = 'ShrinkRay leaves the film alone until its bytes change.'

describe('the Originals page', () => {
  let app: Record<string, unknown> | null = null
  const poll = vi.fn()
  const retained = vi.fn()
  let library: object[] | null = []
  let inContainer: boolean | null = true

  beforeEach(() => {
    vi.useFakeTimers()
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    library = []
    inContainer = true
    poll.mockReset().mockImplementation(async () => ({
      status: { queue: [], in_container: inContainer },
      jobs: [],
      library,
      failures: { ids: [], newest: [] },
    }))
    retained.mockReset().mockResolvedValue([])
    vi.spyOn(api, 'snapshot').mockImplementation(poll)
    vi.spyOn(api, 'retained').mockImplementation(retained)
    vi.spyOn(api, 'config').mockRejectedValue(new Error('API 500: config'))
  })

  afterEach(() => {
    if (app) void unmount(app)
    app = null
    document.body.innerHTML = ''
    vi.useRealTimers()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  async function settle(ms = 0) {
    await vi.advanceTimersByTimeAsync(ms)
    flushSync()
  }

  async function open(hash = '#/originals') {
    history.replaceState(null, '', hash)
    app = mount(App, { target: document.body.appendChild(document.createElement('div')) })
    flushSync()
    await settle()
  }

  const plain = (s: string) => s.replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim()
  const text = () => plain(document.querySelector('main')!.textContent!)
  const heading = () => plain(document.querySelector('h1')!.textContent!)
  const rows = () => [...document.querySelectorAll('main li')]
  const names = () => rows().map((li) => li.querySelector('.head')!.textContent)
  const commands = () => [...document.querySelectorAll('.command code')].map((c) => c.textContent)
  const buttons = (label: RegExp) =>
    [...document.querySelectorAll('button')].filter((b) => label.test(plain(b.textContent!)))
  const press = async (label: RegExp) => {
    buttons(label)[0].click()
    await settle()
  }

  it('says how much the originals take up, and lists them with their new version', async () => {
    library = [movie('Little Bridge - 2160p', 15e9, '2026-12-07 10:00:00')]
    retained.mockResolvedValue([original('Little Bridge - 2160p')])
    await open()
    expect(heading()).toBe('1 original takes up 42 GB')
    expect(text()).toContain('Would free 42 GB.')
    expect(text()).toContain('New version 15 GB, quality 96.4 of 100, replaced on 7 Dec')
    expect(rows()[0].querySelector('.tail')!.textContent).toBe('2160p.mkv')
    expect(commands()).toEqual(['docker exec shrinkray shrinkray retained list'])
    expect(text()).toContain('If your container has another name')
    expect(text()).toContain('To bring one back, on the server, run shrinkray retained restore with the film’s path.')
    expect(text()).toContain(KEPT)
  })

  it('shows disabled delete buttons that say why and send nothing', async () => {
    retained.mockResolvedValue([original('A - x'), original('B')])
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    await open()
    const deletes = buttons(/^Delete/)
    expect(deletes.map((b) => b.getAttribute('aria-label') ?? plain(b.textContent!))).toEqual([
      'Delete all originals (84 GB)',
      'Delete the original of A',
      'Delete the original of B.mkv',
    ])
    for (const button of deletes) {
      expect(button.getAttribute('aria-disabled')).toBe('true')
      const why = document.getElementById(button.getAttribute('aria-describedby')!)!
      expect(plain(why.textContent!)).toBe(
        'Deleting from the dashboard isn’t available yet. Until then, delete originals in your file manager.',
      )
    }
    const calls = [retained.mock.calls.length, poll.mock.calls.length]
    for (const button of deletes) button.click()
    await settle()
    expect([retained.mock.calls.length, poll.mock.calls.length]).toEqual(calls)
    expect(fetch).not.toHaveBeenCalled()
    expect(rows()).toHaveLength(2)
  })

  it('never advises deleting an original that may be the only copy', async () => {
    retained.mockResolvedValue([
      original('Kept', { size_before: 4e12 }),
      original('Gone', { new_version: 'gone' }),
      original("It's unknown", { new_version: null }),
      original('Other', { new_version: 'other' }),
      original('Unchecked', { present: null, new_version: null }),
      original('Deleted', { present: false }),
    ])
    await open()
    expect(heading()).toBe('4 originals take up 4.1 TB')
    expect(names()).toEqual(['Gone.mkv', "It's unknown.mkv", 'Other.mkv', 'Unchecked.mkv', 'Kept.mkv'])
    expect(text()).toContain('These may be the only copy')
    expect(text()).toContain('Would free 4.0 TB.')
    expect(text()).toContain('Not counted: 3 originals that may be the only copy.')
    expect(text()).toContain('The list also contains originals that may be the only copy.')
    expect(buttons(/^Delete 1 original \(4.0 TB\)$/)).toHaveLength(1)
    const [gone, unknown, other, unchecked] = rows().map((li) => plain(li.textContent!))
    expect(gone).toContain('The smaller version was not found. Do not delete this original.')
    expect(unknown).toContain('ShrinkRay could not check the smaller version.')
    expect(other).toContain('before you have compared the two.')
    expect(unchecked).toContain('ShrinkRay could not check this original.')
    for (const row of rows().slice(0, 4)) {
      expect(row.textContent).not.toContain('New version')
      expect(row.querySelector('button[aria-disabled]')).toBeNull()
    }
    expect(commands().slice(1)).toEqual([
      "docker exec shrinkray shrinkray retained restore '/media/Gone.mkv'",
      "docker exec shrinkray shrinkray retained restore '/media/It'\\''s unknown.mkv'",
    ])
  })

  it('says the restored film is left alone wherever it offers a way back', async () => {
    retained.mockResolvedValue([original('Gone', { new_version: 'gone' })])
    await open()
    expect(text()).toContain(KEPT)
    expect(text()).not.toContain('in place of the smaller version')
    void unmount(app!)
    retained.mockResolvedValue([original('Other', { new_version: 'other' })])
    await open()
    expect(text()).not.toContain(KEPT)
  })

  it('shows no docker command outside a container, or for a name it cannot write', async () => {
    inContainer = null
    retained.mockResolvedValue([original('Gone', { new_version: 'gone' })])
    await open()
    expect(commands()).toEqual([])
    expect(text()).not.toContain('docker')
    expect(text()).toContain('Each original sits beside its film')
    expect(text()).toContain('run shrinkray retained restore with the film’s path. It puts the original back')
    expect(text()).toContain(KEPT)
    expect(text()).not.toContain('Do not replace a file that has that name')
  })

  it('lists restored originals and the smaller version kept aside', async () => {
    retained.mockResolvedValue([
      original('Restored', {
        present: false,
        new_version: 'other',
        restored: true,
        kept: true,
        aside_path: '/media/Restored.mkv.shrinkray-previous',
        aside_size: 15e9,
      }),
    ])
    await open()
    expect(heading()).toBe('1 original was restored')
    expect(text()).toContain('Restored originals')
    expect(text()).toContain('ShrinkRay put the original back at the film’s place and kept the smaller version as .shrinkray-previous.')
    expect(text()).toContain('Smaller version kept as /media/Restored.mkv.shrinkray-previous')
    expect(text()).toContain('15 GB')
    expect(text()).not.toContain('No active kept-original record')
    expect(text()).not.toContain('No originals')
    expect(buttons(/^Copy path$/).map((b) => b.getAttribute('aria-label'))).toEqual([
      'Copy path of the smaller version of Restored.mkv',
    ])
  })

  it('does not name an aside when none is kept, and says a restore without an active record is decided again', async () => {
    retained.mockResolvedValue([
      original('No Aside', {
        present: false,
        new_version: 'other',
        restored: true,
        kept: true,
      }),
    ])
    await open()
    expect(text()).toContain('Restored originals')
    expect(text()).toContain('ShrinkRay put the original back at the film’s place; no smaller version is kept beside it.')
    expect(text()).not.toContain('.shrinkray-previous')
    expect(text()).toContain('No smaller version is kept aside')
    expect(text()).not.toContain('No active kept-original record')
    void unmount(app!)
    document.body.innerHTML = ''
    retained.mockResolvedValue([
      original('Hand', {
        present: false,
        new_version: 'other',
        restored: true,
        kept: false,
      }),
    ])
    await open()
    expect(text()).toContain('No active kept-original record; ShrinkRay decides it again.')
    expect(text()).not.toContain(KEPT)
    expect(text()).not.toContain('.shrinkray-previous')
  })

  it('offers no command for a path that is not valid UTF-8', async () => {
    retained.mockResolvedValue([original('broken \\udcff', { new_version: 'gone' })])
    await open()
    expect(commands()).toEqual(['docker exec shrinkray shrinkray retained list'])
    expect(text()).toContain('run shrinkray retained restore with the film’s path.')
  })

  it('says "No originals" only when the server said there are none', async () => {
    retained.mockReturnValue(new Promise(() => {}))
    await open()
    expect(heading()).toBe('Originals')
    expect(text()).toContain('Loading the list.')
    void unmount(app!)
    retained.mockResolvedValue([original('Deleted', { present: false })])
    await open()
    expect(heading()).toBe('No originals')
    expect(rows()).toHaveLength(0)
    expect(text()).not.toContain('Delete')
    expect(commands()).toEqual(['docker exec shrinkray shrinkray retained list'])
    void unmount(app!)
    retained.mockResolvedValue([original('Unchecked', { present: null })])
    await open()
    expect(heading()).toBe('Originals')
  })

  it('says a list that could not be loaded, and tries again', async () => {
    retained.mockRejectedValue(new Error('API 500: retained'))
    await open()
    expect(heading()).toBe('Originals')
    expect(text()).toContain('The list of originals could not be loaded.')
    retained.mockResolvedValue([original('A')])
    await settle(3_000)
    expect(heading()).toBe('1 original takes up 42 GB')
  })

  it('takes an answer that is slower than the retry, without asking twice at once', async () => {
    retained.mockRejectedValueOnce(new Error('API 500: retained'))
    retained.mockImplementation(
      () => new Promise((answer) => setTimeout(() => answer([original('A')]), 4_000)),
    )
    await open()
    await settle(3_000)
    await settle(4_000)
    expect(heading()).toBe('1 original takes up 42 GB')
    expect(retained).toHaveBeenCalledTimes(2)
  })

  it('reloads after a new conversion, once the film has its new size', async () => {
    library = [movie('A', 42e9, '2026-12-07 10:00:00')]
    await open()
    expect(heading()).toBe('No originals')
    const before = retained.mock.calls.length
    await settle(10_000)
    expect(retained.mock.calls.length).toBe(before)
    // the swap: the row is written first, the film's new size after it
    retained.mockResolvedValue([original('A')])
    library = [movie('A', 15e9, '2026-12-07 10:00:00')]
    await settle(3_000)
    expect(heading()).toBe('1 original takes up 42 GB')
  })

  it('reloads after a reconnect, and shows no list without contact', async () => {
    retained.mockResolvedValue([original('A')])
    await open()
    const answer = poll.getMockImplementation()!
    poll.mockRejectedValue(new TypeError('Failed to fetch'))
    await settle(30_000)
    expect(heading()).toBe('Originals')
    expect(text()).toContain('once there is contact with the server')
    expect(rows()).toHaveLength(0)
    retained.mockResolvedValue([original('A'), original('B')])
    poll.mockImplementation(answer)
    await settle(3_000)
    expect(heading()).toBe('2 originals take up 84 GB')
  })

  it('finds the place again with Back after contact was lost', async () => {
    const scrollTo = vi.fn()
    vi.stubGlobal('scrollTo', scrollTo)
    vi.stubGlobal('scrollY', 500)
    retained.mockResolvedValue([original('A')])
    await open()
    document.querySelector<HTMLAnchorElement>('a[href="#/settings"]')!.click()
    await settle()
    const answer = poll.getMockImplementation()!
    poll.mockRejectedValue(new TypeError('Failed to fetch'))
    await settle(30_000)
    poll.mockImplementation(answer)
    await settle(3_000)
    retained.mockImplementation(
      () => new Promise((done) => setTimeout(() => done([original('A')]), 1_000)),
    )
    history.back()
    await settle(100)
    expect(text()).toContain('Loading the list.')
    scrollTo.mockClear()
    await settle(1_000)
    expect(scrollTo).toHaveBeenCalledWith(0, 500)
  })

  it('shows each original’s folder, and names it where rows would read the same', async () => {
    const at = (path: string) =>
      original('x', { source_path: path, retained_path: `${path}.shrinkray-original` })
    retained.mockResolvedValue([
      at('/media/A/title_t00.mkv'),
      at('/media/B/title_t00.mkv'),
      at('D:\\Films\\Other.mkv'),
    ])
    await open()
    expect(rows().map((li) => li.querySelector('.folder')!.textContent)).toEqual([
      'In /media/A',
      'In /media/B',
      'In D:\\Films',
    ])
    expect(buttons(/^Delete$/).map((b) => b.getAttribute('aria-label'))).toEqual([
      'Delete the original of title_t00.mkv in /media/A',
      'Delete the original of title_t00.mkv in /media/B',
      'Delete the original of Other.mkv',
    ])
    expect(buttons(/^Copy path$/).map((b) => b.getAttribute('aria-label'))).toEqual([
      'Copy path of the original of title_t00.mkv in /media/A',
      'Copy path of the original of title_t00.mkv in /media/B',
      'Copy path of the original of Other.mkv',
    ])
  })

  it('orders the biggest first, or the oldest first', async () => {
    retained.mockResolvedValue([
      original('Small old', { size_before: 1e9, created_at: '2026-11-01 10:00:00' }),
      original('Big new', { size_before: 9e9 }),
    ])
    await open()
    expect(names()).toEqual(['Big new.mkv', 'Small old.mkv'])
    await press(/^Oldest first$/)
    expect(names()).toEqual(['Small old.mkv', 'Big new.mkv'])
    expect(buttons(/^Oldest first$/)[0].getAttribute('aria-pressed')).toBe('true')
  })

  it('shows thousands 30 at a time', async () => {
    retained.mockResolvedValue(
      Array.from({ length: 3000 }, (_, i) => original(`Film ${i}`, { size_before: 3000e6 + i })),
    )
    await open()
    expect(heading()).toBe('3,000 originals take up 9.0 TB')
    expect(rows()).toHaveLength(30)
    await press(/^Show 30 more$/)
    expect(rows()).toHaveLength(60)
  })

  it('copies a path, and shows it selected where the browser cannot', async () => {
    retained.mockResolvedValue([original('A')])
    vi.stubGlobal('navigator', { clipboard: { writeText: () => Promise.reject(new Error('http')) } })
    await open()
    await press(/^Copy path$/)
    expect(commands()).toContain('/media/A.mkv.shrinkray-original')
    expect(getSelection()!.toString()).toBe('/media/A.mkv.shrinkray-original')
  })

  it('reloads when the page is looked at again, keeping the rows shown and scroll position', async () => {
    const all = Array.from({ length: 65 }, (_, i) => original(`Film ${i}`, { size_before: 65e9 - i }))
    retained.mockResolvedValue(all)
    await open()
    await press(/^Show 30 more$/)
    expect(rows()).toHaveLength(60)
    const calls = retained.mock.calls.length
    const scrollTo = vi.fn()
    vi.stubGlobal('scrollTo', scrollTo)
    vi.stubGlobal('scrollY', 500)
    const hidden = vi.spyOn(document, 'hidden', 'get')

    hidden.mockReturnValue(true)
    document.dispatchEvent(new Event('visibilitychange'))
    await settle()
    expect(retained).toHaveBeenCalledTimes(calls)

    retained.mockResolvedValue(all.slice(1))
    hidden.mockReturnValue(false)
    document.dispatchEvent(new Event('visibilitychange'))
    await settle()
    expect(heading()).toMatch(/^64 originals take up /)
    expect(rows()).toHaveLength(60)
    expect(scrollTo).not.toHaveBeenCalled()
  })

  it('reloads on a slow timer while open, without losing scroll position', async () => {
    retained.mockResolvedValue([original('A'), original('B')])
    await open()
    expect(heading()).toBe('2 originals take up 84 GB')
    const scrollTo = vi.fn()
    vi.stubGlobal('scrollTo', scrollTo)

    retained.mockResolvedValue([original('A')])
    await settle(300_000)
    expect(heading()).toBe('1 original takes up 42 GB')
    expect(names()).toEqual(['A.mkv'])
    expect(scrollTo).not.toHaveBeenCalled()
  })
})
