/** The page of one film (issue #903), rendered against what the server sends:
 * a converted film reads as converted once, its history shows each event once
 * and in order, and a quality is shown only for it. */
import { flushSync, mount, unmount } from 'svelte'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, type EncodeRecord, type Job, type Movie, type MovieDetail, type RetainedFile } from '../lib/api'
import App from './App.svelte'
import { filmHref } from './route'

vi.mock('../lib/progress.svelte', () => ({
  connectEvents: vi.fn(),
  resetEvents: vi.fn(),
  eventsConnected: () => true,
  fileProgressFor: () => null,
  encodeEta: () => null,
}))

const path = "/media/Night's Train (2009) - 1080p.mkv"

const record = (more: Partial<EncodeRecord> = {}): EncodeRecord =>
  ({
    id: 1,
    preset: 'VMAF>96.0',
    outcome: 'applied',
    encoded_at: '2026-12-25 16:31:00',
    encode_seconds: 22_200,
    input_size: 27e9,
    output_size: 10e9,
    input_bitrate: 30,
    vmaf: 96.12,
    target_vmaf: 96,
    crf: 27,
    probe_count: 5,
    source_codec: 'h264',
    source_file: path,
    output_file: path,
    output_elsewhere: null,
    black_bars: [0, 0, 0, 0],
    ...more,
  }) as EncodeRecord

const row = (more: Partial<Movie> = {}): Movie =>
  ({
    path,
    name: 'x',
    size: 10e9,
    duration: '01:58:00',
    codec: 'av1',
    missing: false,
    plan: null,
    encode: record(),
    ...more,
  }) as Movie

const job = (id: number, kind: Job['kind'], from: string, to: string, result: Job['result'], pipeline = 'plan'): Job => ({
  id,
  kind,
  state: 'done',
  payload: { paths: [path], pipeline },
  result,
  error: null,
  started_at: from,
  finished_at: to,
})

// the run that tested the film, and the one that converted it and wrote both again
const jobs = [
  job(5, 'crf-search', '2026-12-25 10:15:00', '2026-12-25 10:15:00', { source: 'plan' }, 'encode'),
  job(4, 'decision', '2026-12-25 10:15:00', '2026-12-25 10:15:00', { eligible: true }, 'encode'),
  job(2, 'crf-search', '2026-12-25 09:21:00', '2026-12-25 10:15:00', { source: 'measured' }),
  job(1, 'decision', '2026-12-25 09:20:00', '2026-12-25 09:20:00', { eligible: true }),
]

const original: RetainedFile = {
  source_path: path,
  retained_path: `${path}.shrinkray-original`,
  size_before: 27e9,
  size_after: 10e9,
  created_at: '2026-12-25 16:30:58',
  present: true,
  new_version: 'there',
}

describe('the page of one film', () => {
  let app: Record<string, unknown> | null = null
  let film: Movie
  let detail: MovieDetail
  let retained: RetainedFile[]
  let failures: object[]

  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-26T12:00:00Z'))
    vi.spyOn(console, 'warn').mockImplementation(() => {})
    film = row()
    detail = {
      file: { ...row(), scanned_at: '2026-12-26 03:10:00', generation: 1 },
      history: [record()],
      plan: null,
    } as unknown as MovieDetail
    retained = [original]
    failures = []
    vi.spyOn(api, 'snapshot').mockImplementation(
      async () =>
        ({
          status: { in_container: true, roots: ['/media'], first_scan_done: true },
          jobs,
          library: [film],
          failures: { ids: failures.map((_, i) => i), newest: failures },
        }) as never,
    )
    vi.spyOn(api, 'movie').mockImplementation(async () => detail)
    vi.spyOn(api, 'retained').mockImplementation(async () => retained)
    vi.spyOn(api, 'config').mockRejectedValue(new Error('API 500: config'))
  })

  afterEach(() => {
    if (app) void unmount(app)
    app = null
    document.body.innerHTML = ''
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  async function open(hash = filmHref(path)) {
    history.replaceState(null, '', hash)
    app = mount(App, { target: document.body.appendChild(document.createElement('div')) })
    flushSync()
    await vi.advanceTimersByTimeAsync(0)
    flushSync()
  }

  const clean = (text: string) => text.replace(/\s+/g, ' ').trim() // no-break spaces too
  const main = () => clean(document.querySelector('main')!.textContent!)
  const headings = () => [...document.querySelectorAll('main h2')].map((h) => clean(h.textContent!))
  const events = () => [...document.querySelectorAll('ol li span:last-child')].map((s) => clean(s.textContent!))
  const commands = () => [...document.querySelectorAll('.command code')].map((c) => c.textContent)
  const leftAlonePlan = (more: Record<string, unknown> = {}) => ({
    crf: 24,
    achieved_vmaf: 96.4,
    skipped_reason: 'saving below minimum',
    estimated_size: 24.84e9,
    created_at: '2026-12-25 02:00:00',
    encoder: 'svt_av1',
    encoder_preset: '5',
    probe_encoder_preset: '5',
    target_vmaf: 96,
    stale: false,
    probes: [{ crf: 24, vmaf: 96.4, measured_at: null, cached: false }],
    estimate_note: null,
    ...more,
  })

  it('reads a converted film as converted once, each event once and in order', async () => {
    await open()
    expect(headings()).toEqual([
      '63% smaller, replaced yesterday',
      'Quality: 96.1 out of 100',
      'Your original is still there',
      'History',
    ])
    expect(events()).toEqual([
      'Checked. Worth trying.',
      'Tested short pieces for 54 minutes.',
      'Converted the whole film in 6 hours 10 minutes.',
      'Took the original’s place. The original was kept.',
    ])
    expect(main()).toContain('Original27 GB')
    expect(main()).toContain('Now10 GB')
    expect(commands()).toEqual([
      `${path}.shrinkray-original`,
      `docker exec shrinkray mv '/media/Night'\\''s Train (2009) - 1080p.mkv.shrinkray-original' '/media/Night'\\''s Train (2009) - 1080p.mkv'`,
    ])
    const technical = clean(document.querySelector('details')!.textContent!)
    for (const line of ['h264, 27 GB, 30.0 Mbps', 'VMAF 96.1 (target 96)', 'Black bars none', 'Last looked at'])
      expect(technical).toContain(line)
  })

  const declined = 'could not stage the output next to the source: [Errno 13] Permission denied'
  const open_failure = {
    id: 1, path, error: 'HandBrake has exited', failed_at: null, kind: 'failed',
    free_bytes: null, needed_bytes: null, path_empty: false, empty_now: null,
  }
  const technicalText = () => clean(document.querySelector('details')!.textContent!)

  it('keeps the server’s reason for a version that was not used under Technical details', async () => {
    const made = record({ outcome: 'discarded', outcome_reason: declined })
    film = row({ encode: made, size: 27e9, codec: 'h264' })
    detail = { ...detail, file: { ...detail.file, ...film }, history: [made] }
    retained = []
    await open()
    expect(technicalText()).toContain(declined)
    // an open failure has its own text, and the record's is not added to it
    void unmount(app!)
    document.body.innerHTML = ''
    failures = [open_failure]
    await open()
    expect(technicalText()).toContain('HandBrake has exited')
    expect(technicalText()).not.toContain(declined)
  })

  it('has a failure’s text while the film’s record cannot be loaded', async () => {
    vi.mocked(api.movie).mockRejectedValue(new Error('API 500: movie'))
    failures = [open_failure]
    await open()
    expect(technicalText()).toContain('HandBrake has exited')
  })

  it('isolates the whole name in the title of an error', async () => {
    const name = '12 קופים (1995).mkv'
    const at = `/media/${name}`
    film = row({ path: at, encode: null })
    failures = [{ ...open_failure, path: at }]
    await open('#/next')
    const title = document.querySelector('article h3')!
    expect(clean(title.textContent!)).toBe(`Conversion failed: ${name}`)
    expect([...title.querySelectorAll('bdi')].map((b) => b.textContent)).toEqual(['12 קופים'])
  })

  it('disables the delete button and offers none for what may be the only copy', async () => {
    await open()
    expect(document.querySelector('button[aria-disabled="true"]')!.textContent).toMatch(/Delete original \(27\sGB\)/)
    void unmount(app!)
    document.body.innerHTML = ''
    retained = [{ ...original, new_version: 'gone' }]
    await open()
    expect(document.querySelector('button[aria-disabled="true"]')).toBeNull()
    expect(main()).toContain('this may be the only copy of the film. Do not delete it.')
    expect(commands()[1]).toMatch(/^docker exec shrinkray mv -n /)
    void unmount(app!)
    document.body.innerHTML = ''
    retained = [{ ...original, new_version: 'other' }]
    await open()
    expect(main()).toContain('Do not delete it before you have compared the two.')
    expect(commands()).toEqual([`${path}.shrinkray-original`])
  })

  it('does not call an original lost that may have been brought back', async () => {
    // the ledger row stays after `mv`: nothing is at the retained name any more
    retained = [{ ...original, present: false, new_version: 'other' }]
    film = row({ encode: null, size: 27e9, codec: 'h264' })
    detail = { ...detail, file: { ...detail.file, ...film } }
    await open()
    expect(headings()).toContain('The original is no longer beside the film')
    expect(main()).toContain('The film has the original’s size again, so the original was probably brought back.')
    expect(main()).not.toContain('can’t be brought back')

    // not scanned since: the size is still the smaller version's
    void unmount(app!)
    document.body.innerHTML = ''
    film = row()
    await open()
    expect(main()).toContain('It may be the original, brought back.')
    expect(main()).not.toContain('can’t be brought back')

    // the smaller version is in its place, so the original really is gone
    void unmount(app!)
    document.body.innerHTML = ''
    retained = [{ ...original, present: false }]
    await open()
    expect(headings()).toContain('The original is no longer there')
    expect(main()).toContain('can’t be brought back')
  })

  it.each([
    ['whose original was brought back', { encode: null, size: 27e9, codec: 'h264' }],
    [
      'replaced since the smaller version went to another folder',
      { encode: record({ output_file: '/out/a.mkv', output_elsewhere: '/out/a.mkv' }), size: 30e9, codec: 'h264' },
    ],
  ])('keeps an old conversion out of the technical details of a film %s', async (_, more) => {
    film = row(more)
    detail = { ...detail, file: { ...detail.file, ...film } }
    retained = []
    await open()
    const technical = clean(document.querySelector('details')!.textContent!)
    expect(technical).toContain('Last looked at')
    for (const label of ['New format', 'Original', 'VMAF', 'CRF', 'Probes', 'Black bars'])
      expect(technical).not.toContain(label)
  })

  it.each([
    ['gone', 'It is no longer there.'],
    ['other', 'Another file is at that path now.'],
  ] as const)('says nothing more about a smaller version that is %s', async (state, line) => {
    const made = record({ output_file: '/out/a.mkv', output_elsewhere: '/out/a.mkv', output_state: state })
    film = row({ encode: made, size: 27e9, codec: 'h264' })
    detail = { ...detail, file: { ...detail.file, ...film }, history: [made] }
    retained = []
    await open()
    expect(main()).toContain(line)
    expect(main()).not.toContain('Your film is unchanged')
  })

  it('does not say on the smaller version’s own page that it was put elsewhere', async () => {
    const made = record({ source_file: '/in/a.mkv', output_file: path, output_elsewhere: path })
    film = row({ encode: null })
    detail = { ...detail, file: { ...detail.file, ...film }, history: [made] }
    retained = []
    await open()
    expect(main()).toContain('Converted the whole film')
    expect(main()).not.toContain('put in another folder')
  })

  it('shows no quality for a film that was not converted', async () => {
    const skipped = record({ outcome: 'skipped', outcome_reason: 'hdr not supported', vmaf: 97, encode_seconds: null })
    film = row({ encode: skipped, size: 27e9 })
    detail = { ...detail, history: [skipped] }
    retained = []
    await open()
    expect(headings()[0]).toBe('Left alone. It is an HDR film, which ShrinkRay can’t handle yet.')
    expect(main()).not.toContain('Quality')
    expect(main()).not.toContain('original of this film')
  })

  it('claims no saving in the history of a film left alone for coming out bigger', async () => {
    const skipped = record({ outcome: 'skipped', outcome_reason: 'output not smaller' })
    film = row({ encode: skipped, size: 10e9 })
    detail = {
      ...detail,
      file: { ...detail.file, ...film },
      history: [skipped],
      plan: { estimated_size: 6e9, skipped_reason: null, stale: false, created_at: '2026-12-25 02:00:00', probes: [{}] },
    } as unknown as MovieDetail
    retained = []
    await open()
    expect(headings()[0]).toBe('Left alone. It would not get smaller.')
    expect(events().join(' ')).toContain('Tested short pieces')
    expect(events().join(' ')).not.toContain('best size saved')
  })

  it('shows how close a film left alone after a test came', async () => {
    const plan = leftAlonePlan()
    film = row({ encode: null, size: 27e9, codec: 'h264', plan: plan as unknown as Movie['plan'] })
    detail = {
      ...detail,
      file: { ...detail.file, ...film },
      history: [],
      plan: plan as unknown as MovieDetail['plan'],
    }
    retained = []
    await open()
    expect(headings()[0]).toBe('Left alone. It would not get enough smaller.')
    expect(main()).toContain(
      'It would only get about 8% smaller, and ShrinkRay replaces a film only when that saves at least 15%. The film is unchanged and there is nothing to do.',
    )
    expect(main()).toContain('Now27 GB')
    expect(main()).toContain('Smallest size that still looked the sameabout 25 GB, estimated')
    expect(events().join(' ')).toContain('Tested short pieces')
    expect(events().join(' ')).not.toContain('best size saved')
  })

  it.each([
    [
      '14.9%',
      Math.trunc(27e9 * 0.851),
      'It would only get about 14% smaller, and ShrinkRay replaces a film only when that saves at least 15%.',
    ],
    [
      '0.1%',
      Math.trunc(27e9 * 0.999),
      'It would only get less than 1% smaller, and ShrinkRay replaces a film only when that saves at least 15%.',
    ],
  ])('words a %s saving below the limit without reaching it', async (_, estimated, sentence) => {
    const plan = leftAlonePlan({ estimated_size: estimated })
    film = row({ encode: null, size: 27e9, codec: 'h264', plan: plan as unknown as Movie['plan'] })
    detail = {
      ...detail,
      file: { ...detail.file, ...film },
      history: [],
      plan: plan as unknown as MovieDetail['plan'],
    }
    retained = []
    await open()
    expect(main()).toContain(sentence)
    expect(main()).not.toContain('about 15%')
    expect(main()).not.toContain('about 0%')
  })

  it('leaves out the saving when the plan was skipped under a stricter threshold than the one in force', async () => {
    vi.mocked(api.config).mockResolvedValue({ quality: { min_saving_percent: 5 } } as never)
    const plan = leftAlonePlan()
    film = row({ encode: null, size: 27e9, codec: 'h264', plan: plan as unknown as Movie['plan'] })
    detail = {
      ...detail,
      file: { ...detail.file, ...film },
      history: [],
      plan: plan as unknown as MovieDetail['plan'],
    }
    retained = []
    await open()
    expect(main()).toContain(
      'ShrinkRay replaces a film only when that saves at least 5%. The film is unchanged and there is nothing to do.',
    )
    expect(main()).not.toContain('It would only get')
    expect(main()).toContain('Smallest size that still looked the sameabout 25 GB, estimated')
  })

  it('keeps the tested size from the snapshot when the film detail fails to load', async () => {
    const plan = leftAlonePlan()
    film = row({ encode: null, size: 27e9, codec: 'h264', plan: plan as unknown as Movie['plan'] })
    vi.mocked(api.movie).mockRejectedValue(new Error('API 500'))
    retained = []
    await open()
    expect(headings()[0]).toBe('Left alone. It would not get enough smaller.')
    expect(main()).toContain(
      'It would only get about 8% smaller, and ShrinkRay replaces a film only when that saves at least 15%.',
    )
    expect(main()).toContain('Now27 GB')
    expect(main()).toContain('Smallest size that still looked the sameabout 25 GB, estimated')
    expect(main()).toContain('The film’s history could not be loaded.')
  })

  it.each([
    [
      'stale',
      record({ outcome: 'skipped', outcome_reason: 'saving below minimum' }),
      { stale: true },
    ],
    ['recorded without a tested size', null, { estimated_size: null }],
  ])('shows no tested size when the plan is %s', async (_, encode, more) => {
    const plan = leftAlonePlan(more)
    film = row({ encode, size: 27e9, codec: 'h264', plan: plan as unknown as Movie['plan'] })
    detail = {
      ...detail,
      file: { ...detail.file, ...film },
      history: encode ? [encode] : [],
      plan: plan as unknown as MovieDetail['plan'],
    }
    retained = []
    await open()
    expect(headings()[0]).toBe('Left alone. It would not get enough smaller.')
    expect(main()).toContain(
      'ShrinkRay replaces a film only when that saves at least 15%. The film is unchanged and there is nothing to do.',
    )
    expect(main()).not.toContain('It would only get')
    expect(main()).not.toContain('Smallest size that still looked the same')
  })

  it('shows a failure with what it means for the file and what to do', async () => {
    film = row({ encode: null, size: 27e9 })
    detail = { ...detail, history: [] }
    retained = []
    failures = [
      { id: 1, path, error: 'HandBrake has exited', kind: 'failed', failed_at: '2026-12-26 00:35:00', path_empty: false, empty_now: null, free_bytes: null, needed_bytes: null },
    ]
    await open()
    expect(headings()[0]).toBe('Conversion failed')
    expect([...document.querySelectorAll('h3')].map((h) => h.textContent)).toEqual(['File status', 'Action'])
    expect(events()).toContain('Conversion failed. Original unchanged.')
    expect(clean(document.querySelector('details')!.textContent!)).toContain('HandBrake has exited')
  })

  it('offers the way back for an emptied place that the scan also calls missing', async () => {
    film = row({ encode: null, missing: true, missing_since: '2026-12-26 01:00:00' })
    detail = { ...detail, history: [] }
    retained = []
    failures = [
      { id: 1, path, error: 'interrupted', kind: 'swap_interrupted', failed_at: '2026-12-26 00:35:00', path_empty: true, empty_now: true, free_bytes: null, needed_bytes: null },
    ]
    await open()
    expect(headings()[0]).toBe('Film not in its place')
    expect(commands()).toEqual(["docker exec shrinkray shrinkray retained recover --dir '/media'"])
    expect(events()).toEqual(expect.arrayContaining(['File not found.']))
    expect(events()).not.toContain('Conversion failed. Original unchanged.')
  })

  it('takes no event of a film whose path differs only in letter case (issue #873)', async () => {
    const lower = path.toLowerCase()
    film = row({ path: lower })
    detail = { ...detail, history: [] }
    await open(filmHref(lower))
    expect(events()).toEqual([])
  })

  it('keeps the search and the filter on the way back to the list', async () => {
    await open('#/next/films')
    const input = document.querySelector('input')!
    input.value = 'train'
    input.dispatchEvent(new Event('input', { bubbles: true }))
    flushSync()
    expect(main()).toContain('1 film of 1.')
    document.querySelector<HTMLAnchorElement>('main li a')!.click()
    await vi.advanceTimersByTimeAsync(0)
    flushSync()
    history.back()
    await vi.advanceTimersByTimeAsync(100)
    flushSync()
    expect(document.querySelector('input')!.value).toBe('train')
  })
})
