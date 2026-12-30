import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte'
import LibraryPage from './LibraryPage.svelte'
import type { EncodeInfo, Job, JobOutcome, Movie, MoviePlan } from '../api'
import type { FileProgressView } from '../progress.svelte'

const GIB = 1024 ** 3

function encode(overrides: Partial<EncodeInfo> = {}): EncodeInfo {
  return {
    preset: 'av1 cpu',
    crf: 24,
    vmaf: 96.2,
    input_size: 3 * GIB,
    output_size: GIB,
    saved_percent: 66.7,
    outcome: 'applied',
    outcome_reason: null,
    ...overrides,
  }
}

function plan(overrides: Partial<MoviePlan> = {}): MoviePlan {
  return {
    crf: 22,
    achieved_vmaf: 96.4,
    skipped_reason: null,
    estimated_size: GIB,
    created_at: '2026-11-27T10:00:00Z',
    encoder: 'svt-av1',
    encoder_preset: '6',
    target_vmaf: 96,
    stale: false,
    ...overrides,
  }
}

function movie(overrides: Partial<Movie> = {}): Movie {
  return {
    path: '/m/a.mkv',
    name: 'a.mkv',
    category: 'Filme',
    size: 2 * GIB,
    duration: '01:00:00',
    codec: 'h264',
    hdr: false,
    reclaimed_bytes: 0,
    encode: null,
    ...overrides,
  } as Movie
}

function failedJob(name: string): Job {
  return {
    id: 1,
    kind: 'encode',
    payload: { path: '/m/x' },
    state: 'done',
    result: { outcomes: [{ movie: name, path: `/m/${name}`, state: 'failed', error: 'HandBrake exited with code 1', failure: 'encode' }] },
    error: null,
  }
}

function renderLibrary(
  opts: {
    movies?: Movie[]
    jobs?: Job[]
    /** the server has more open failures than it names */
    moreFailures?: boolean
    libraryHash?: string
    runningProgress?: FileProgressView | null
    onopenmovie?: (m: Movie) => void
    onviewstate?: (hash: string) => void
  } = {},
) {
  return render(LibraryPage, {
    movies: opts.movies ?? [movie(), movie({ path: '/m/b.mkv', name: 'b.mkv' })],
    jobs: opts.jobs ?? [],
    moreFailures: opts.moreFailures ?? false,
    targetVmaf: 96,
    libraryHash: opts.libraryHash ?? '#/library',
    runningProgress: opts.runningProgress ?? null,
    onopenmovie: opts.onopenmovie ?? (() => {}),
    onviewstate: opts.onviewstate,
    stale: false,
  })
}

describe('LibraryPage', () => {
  afterEach(() => cleanup())

  // the server's shapes: a row's name has no extension, an outcome's `movie` has
  // one, and two folders can hold the same file name (issue #801)
  it('reads "Failed" on the title whose path the job outcome names', () => {
    const titles = ['A', 'B'].map((folder) =>
      movie({ path: `/media/${folder}/Title (2000)/Title (2000).mkv`, name: 'Title (2000)' }),
    )
    renderLibrary({
      movies: titles,
      jobs: [
        {
          ...failedJob('Title (2000).mkv'),
          result: {
            outcomes: [
              { movie: 'Title (2000).mkv', path: titles[1].path, state: 'failed', error: 'HandBrake exited with code 1', failure: 'encode' },
            ],
          },
        },
      ],
      moreFailures: true,
    })
    const [, first, second] = screen.getAllByRole('row')
    expect(within(first).queryByText(/^Failed/)).toBeNull()
    expect(within(second).getByText(/^Failed/)).toBeTruthy()
  })

  it('leaves a job failure the server no longer lists as open (issue #801)', () => {
    // `shrinkray encode` settled it: that writes no job row
    renderLibrary({ movies: [movie({ encode: encode() })], jobs: [failedJob('a.mkv')] })
    expect(screen.queryByText(/^Failed/)).toBeNull()
    expect(screen.getByText(/^Encoded — saved/)).toBeTruthy()
  })

  it('leaves a job failure that a later encode record follows (issue #801)', () => {
    renderLibrary({
      movies: [movie({ encode: encode({ encoded_at: '2026-11-27 12:00:00' }) })],
      jobs: [{ ...failedJob('a.mkv'), finished_at: '2026-11-27 11:00:00' }],
      moreFailures: true,
    })
    expect(screen.queryByText(/^Failed/)).toBeNull()
  })

  it('keeps a failure through a run that was stopped before the file (issue #801)', () => {
    const stopped: Job = {
      ...failedJob('a.mkv'),
      id: 2,
      result: { outcomes: [{ movie: 'a.mkv', path: '/m/a.mkv', state: 'cancelled', undecided: true }] },
    }
    renderLibrary({ movies: [movie()], jobs: [stopped, failedJob('a.mkv')], moreFailures: true })
    expect(screen.getByText(/^Failed/)).toBeTruthy()
  })

  // newest first, as the server sends the jobs
  function trail(...runs: [Job['kind'], Partial<JobOutcome>][]): Job[] {
    return runs.map(([kind, outcome], i) => {
      const entry = { movie: 'a.mkv', path: '/m/a.mkv', state: 'skipped', ...outcome }
      return {
        ...failedJob('a.mkv'),
        id: runs.length - i,
        kind,
        result: kind === 'plan' ? { plans: [entry] } : { outcomes: [entry] },
      }
    })
  }

  const searchFailed: Partial<JobOutcome> = { error: 'CRF search failed', failure: 'decision' }
  const encodeFailed: Partial<JobOutcome> = { error: 'CRF search failed', failure: 'encode' }
  const busy: Partial<JobOutcome> = { error: 'another encode holds the folder', undecided: true }

  it.each<[string, [Job['kind'], Partial<JobOutcome>][], boolean]>([
    ['a failure that the job reports as skipped', [['encode', searchFailed]], true],
    ['an earlier failure behind a busy skip', [['encode', busy], ['encode', searchFailed]], true],
    ['a failed encode behind a later plan', [['plan', { state: 'skip' }], ['encode', encodeFailed]], true],
    ['a failed decision that a later plan settled', [['plan', { state: 'skip' }], ['plan', searchFailed]], false],
    ['a failure that a later skip settled', [['encode', { error: 'hdr' }], ['encode', encodeFailed]], false],
  ])('reads %s from the job trail (issue #801)', (_, runs, failed) => {
    renderLibrary({ movies: [movie()], jobs: trail(...runs), moreFailures: true })
    expect(screen.queryByText(/^Failed — /) != null).toBe(failed)
  })

  it('treats a finished plan job whose result migration 28 cleared as settling an older decision failure', () => {
    const [failed] = trail(['encode', searchFailed])
    const cleared: Job = {
      ...failedJob('a.mkv'),
      id: 2,
      kind: 'plan',
      state: 'done',
      // the boot backlog's plan job names the library roots, not the files
      payload: { paths: ['/m'] },
      result: null,
    }
    renderLibrary({ movies: [movie()], jobs: [cleared, failed], moreFailures: true })
    expect(screen.queryByText(/^Failed — /)).toBeNull()
  })

  it('does not settle a decision failure outside the roots of a cleared plan job', () => {
    const [failed] = trail(['encode', searchFailed])
    const cleared: Job = {
      ...failedJob('a.mkv'),
      id: 2,
      kind: 'plan',
      state: 'done',
      payload: { paths: ['/other'] },
      result: null,
    }
    renderLibrary({ movies: [movie()], jobs: [cleared, failed], moreFailures: true })
    expect(screen.queryByText(/^Failed — /) != null).toBe(true)
  })

  it.each<[NonNullable<JobOutcome['failure']>, string, RegExp]>([
    ['decision', '2026-11-27 11:00:00', /^Failed — /],
    ['encode', '2026-11-27 11:00:00', /^Failed — /],
    // the discarded record tells it: one event
    ['not_used', '2026-11-27 11:00:00', /^Discarded — /],
    // the record is a later attempt's
    ['encode', '2026-11-27 09:00:00', /^Discarded — /],
  ])('reads a %s failure of the job trail, ended %s, beside a discarded record (issue #801)', (failure, at, status) => {
    const record = encode({ outcome: 'discarded', outcome_reason: 'output not smaller', encoded_at: '2026-11-27 10:00:00' })
    const [job] = trail(['encode', { error: 'CRF search failed', failure }])
    renderLibrary({ movies: [movie({ encode: record })], jobs: [{ ...job, finished_at: at }], moreFailures: true })
    expect(screen.getByText(status)).toBeTruthy()
  })

  it('reads an open failure before the run that found it has ended (issue #800)', () => {
    render(LibraryPage, {
      movies: [movie()],
      failures: [{ path: '/m/a.mkv', error: 'HandBrakeCLI exited with 3' }] as never,
      targetVmaf: 96,
      onopenmovie: () => {},
    })
    expect(screen.getByText(/^Failed — /).textContent).toContain('HandBrakeCLI exited with 3')
  })

  it('reads a later failure over an older discarded record (issue #800)', () => {
    render(LibraryPage, {
      movies: [movie({ encode: { outcome: 'discarded', outcome_reason: 'output not smaller' } as never })],
      failures: [{ path: '/m/a.mkv', error: 'HandBrakeCLI exited with 3', kind: 'failed' }] as never,
      targetVmaf: 96,
      onopenmovie: () => {},
    })
    expect(screen.getByText(/^Failed — /).textContent).toContain('HandBrakeCLI exited with 3')
    expect(screen.queryByText(/^Discarded — /)).toBeNull()
  })

  it('reads a later discarded record over an older open failure (issue #800)', () => {
    const encode = { outcome: 'discarded', outcome_reason: 'output not smaller', encoded_at: '2026-11-27 11:00:00' }
    const failure = { path: '/m/a.mkv', error: 'HandBrakeCLI exited with 3', kind: 'failed', failed_at: '2026-11-27 10:00:00' }
    render(LibraryPage, {
      movies: [movie({ encode: encode as never })],
      failures: [failure] as never,
      targetVmaf: 96,
      onopenmovie: () => {},
    })
    expect(screen.getByText(/^Discarded — /)).toBeTruthy()
    expect(screen.queryByText(/^Failed — /)).toBeNull()
  })

  // issue #698: the roles live on divs, so the accessibility tree does not
  // depend on the display mode that turns rows into phone cards
  it('pins the table, rowgroup, row, columnheader and cell roles', () => {
    renderLibrary()
    const table = screen.getByRole('table', { name: /library catalog/i })
    expect(within(table).getAllByRole('rowgroup')).toHaveLength(2)
    expect(within(table).getAllByRole('row')).toHaveLength(3)
    expect(within(table).getAllByRole('columnheader')).toHaveLength(5)
    expect(within(table).getAllByRole('cell')).toHaveLength(10)
    for (const name of ['File', 'Status', 'Size now', 'Saving', 'Quality']) {
      expect(within(table).getByRole('columnheader', { name })).toBeTruthy()
    }
  })

  // issue #634 DoD: the selection is gone — no checkbox, no select-all, no
  // bulk bar anywhere in the page
  it('renders no selection: no checkboxes, no select-all, no bulk bar', () => {
    const { container } = renderLibrary()
    expect(container.querySelectorAll('input[type="checkbox"]')).toHaveLength(0)
    expect(screen.queryByText(/SELECTED/i)).toBeNull()
    expect(screen.queryByText(/tick titles/i)).toBeNull()
  })

  it('the filter chips carry live counts; a stale plan counts as untouched', () => {
    renderLibrary({
      movies: [
        movie({ path: '/m/one.mkv', name: 'one', encode: encode() }),
        movie({ path: '/m/two.mkv', name: 'two' }),
        movie({ path: '/m/three.mkv', name: 'three', plan: plan() }),
        movie({ path: '/m/four.mkv', name: 'four', plan: plan({ stale: true }) }),
      ],
    })
    expect(screen.getByRole('button', { name: 'All 4' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Encoded 1' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Planned 1' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Untouched 2' })).toBeTruthy()
  })

  it('clicking a chip filters the table', async () => {
    renderLibrary({
      movies: [
        movie({ path: '/m/one.mkv', name: 'one', encode: encode() }),
        movie({ path: '/m/two.mkv', name: 'two' }),
      ],
    })
    await fireEvent.click(screen.getByRole('button', { name: 'Encoded 1' }))
    expect(screen.getByText('one.mkv')).toBeTruthy()
    expect(screen.queryByText('two.mkv')).toBeNull()
  })

  it('restores filter and sort from the URL hash (issue #634 requirement 3)', () => {
    renderLibrary({
      libraryHash: '#/library?status=encoded&sort=size&dir=desc',
      movies: [
        movie({ path: '/m/small.mkv', name: 'small', size: GIB, encode: encode({ input_size: GIB, output_size: GIB / 2, saved_percent: 50 }) }),
        movie({ path: '/m/big.mkv', name: 'big', size: 4 * GIB, encode: encode({ input_size: 4 * GIB, output_size: GIB, saved_percent: 75 }) }),
        movie({ path: '/m/plain.mkv', name: 'plain' }),
      ],
    })
    // the status filter kept only the encoded rows, size desc put the big one first
    const rows = screen.getAllByRole('row')
    expect(rows[1].textContent).toContain('big')
    expect(rows[2].textContent).toContain('small')
    expect(screen.queryByText('plain')).toBeNull()
  })

  it('mirrors the view back into the library hash', () => {
    const seen: string[] = []
    renderLibrary({ libraryHash: '#/library?status=encoded', onviewstate: (h) => seen.push(h) })
    expect(seen[0]).toBe('#/library?status=encoded')
  })

  // issue #634's totals rule, on the rendered bar: skipped, discarded and
  // failed rows add nothing to any saving sum
  it('totals the filter and excludes skipped, discarded and failed rows from every saving sum', () => {
    const { container } = renderLibrary({
      movies: [
        movie({ path: '/m/one.mkv', name: 'one', size: 3 * GIB, encode: encode() }),
        movie({ path: '/m/two.mkv', name: 'two', size: 2 * GIB, plan: plan() }),
        movie({
          path: '/m/three.mkv',
          name: 'three',
          size: 5 * GIB,
          encode: encode({
            preset: 'skipped: hdr not supported',
            outcome: 'skipped',
            outcome_reason: 'hdr not supported',
            input_size: null,
            output_size: null,
            saved_percent: null,
          }),
        }),
        movie({ path: '/m/four.mkv', name: 'four', size: 4 * GIB, encode: encode({ outcome: 'discarded', outcome_reason: 'no size gain' }) }),
        movie({ path: '/m/five.mkv', name: 'five', size: GIB }),
      ],
      jobs: [failedJob('five')],
      moreFailures: true,
    })
    const totals = container.querySelector('.totals') as HTMLElement
    expect(totals.textContent).toContain('5')
    expect(within(totals).getByText('15.00 GiB')).toBeTruthy() // size: 3+2+5+4+1
    expect(within(totals).getByText('2.00 GiB')).toBeTruthy() // realised: only the encoded row
    expect(within(totals).getByText(/1\.00 GiB more if the plan holds/)).toBeTruthy() // predicted: only the planned row
  })

  it('paginates at 100 with a visible range, buttons and arrow keys', async () => {
    const movies = Array.from({ length: 150 }, (_, i) => {
      const id = String(i).padStart(3, '0')
      return movie({ path: `/m/${id}.mkv`, name: id })
    })
    const onviewstate = vi.fn()
    const { container } = renderLibrary({ movies, onviewstate })
    expect(screen.getByText('1–100 of 150')).toBeTruthy()
    const nav = container.querySelector('.pager') as HTMLElement
    await fireEvent.click(within(nav).getByRole('button', { name: 'Next page' }))
    expect(screen.getByText('101–150 of 150')).toBeTruthy()
    expect(screen.getByText('100.mkv')).toBeTruthy() // the first file of page 2
    expect(onviewstate).toHaveBeenCalledWith('#/library?page=2')
    await fireEvent.keyDown(nav, { key: 'ArrowLeft' })
    expect(screen.getByText('1–100 of 150')).toBeTruthy()
  })

  it('the row opens the title, the file cell carries the real link, the link does not double-fire', async () => {
    const onopenmovie = vi.fn()
    const { container } = renderLibrary({ onopenmovie })
    const link = container.querySelector('a.file-link') as HTMLAnchorElement
    expect(link.getAttribute('href')).toBe(`#/title/${encodeURIComponent('/m/a.mkv')}`)
    await fireEvent.click(link)
    expect(onopenmovie).not.toHaveBeenCalled()
    const row = link.closest('[role="row"]') as HTMLElement
    await fireEvent.click(row)
    expect(onopenmovie).toHaveBeenCalledTimes(1)
    expect(onopenmovie.mock.calls[0][0].path).toBe('/m/a.mkv')
  })

  // Zef-X's recorded decision on #634: 'Category' left the vocabulary — the
  // filter is a folder filter over the top-level folder (get_category's
  // first path part), and both layouts show real folder values
  it('the folder filter lists both layouts and no Category vocabulary remains', () => {
    renderLibrary({
      movies: [
        movie({ path: '/root/Zerberus/a.mkv', name: 'a', category: 'Zerberus' }),
        movie({ path: '/root/Movies/Zerberus Archiv/b.mkv', name: 'b', category: 'Movies' }),
      ],
    })
    const select = screen.getByLabelText('Filter by folder') as HTMLSelectElement
    const options = [...select.options].map((o) => o.value)
    expect(options).toContain('Zerberus')
    expect(options).toContain('Movies')
    expect(screen.queryByText(/^Category/)).toBeNull()
    expect(screen.getByRole('columnheader', { name: 'File' })).toBeTruthy()
  })

  it('the Status column reads the plan and the encode record; the CRF lives in the tooltip', () => {
    const { container } = renderLibrary({
      movies: [
        movie({ path: '/m/one.mkv', name: 'one', size: 2 * GIB, plan: plan() }),
        movie({ path: '/m/two.mkv', name: 'two', encode: encode({ crf: 26 }) }),
      ],
    })
    expect(screen.getByText('Planned — ≈1.00 GiB saving at CRF 22')).toBeTruthy()
    // the status sentence is its own text node; the chip's tooltip carries
    // the CRF that left the columns
    const encodedText = [...container.querySelectorAll('.status-text')].find((el) =>
      (el.textContent ?? '').trim().startsWith('Encoded'),
    )
    expect(encodedText?.textContent?.trim()).toBe('Encoded — saved 2.00 GiB')
    expect(encodedText?.parentElement?.getAttribute('title')).toBe('CRF 26')
  })

  it('a stale plan renders as undecided — its prediction no longer holds', () => {
    const { container } = renderLibrary({
      movies: [movie({ path: '/m/one.mkv', name: 'one', plan: plan({ stale: true }) })],
    })
    const swatch = container.querySelector('.bare-swatch') as HTMLElement
    expect(swatch.getAttribute('title')).toBe('Not yet decided')
  })

  // issue #752 round 1 finding 1: a failure only reads while it is the
  // title's NEWEST outcome — a title that failed once and was later
  // encoded shows its real state, and its realised saving counts
  it('a superseded failure does not keep the row Failed', () => {
    renderLibrary({
      movies: [movie({ path: '/m/a.mkv', name: 'a.mkv', size: 3 * GIB, encode: encode() })],
      jobs: [
        // the trail is newest-first: the later, successful encode job first
        {
          id: 2,
          kind: 'encode',
          payload: { path: '/m/a.mkv' },
          state: 'done',
          result: {
            outcomes: [
              { movie: 'a.mkv', path: '/m/a.mkv', state: 'encoded', input_size: 3 * GIB, output_size: GIB },
            ],
          },
          error: null,
        },
        {
          id: 1,
          kind: 'encode',
          payload: { path: '/m/a.mkv' },
          state: 'done',
          result: {
            outcomes: [{ movie: 'a.mkv', path: '/m/a.mkv', state: 'failed', error: 'HandBrake exited with code 1', failure: 'encode' }],
          },
          error: null,
        },
      ],
      moreFailures: true,
    })
    expect(screen.getByText(/^Encoded — saved/)).toBeTruthy()
    expect(screen.queryByText(/^Failed/)).toBeNull()
  })

  // issue #752 round 1 finding 5: the queued status carries its position
  // in line (the issue's "Queued (#2 in line)") — by job id, the queue's
  // creation order, regardless of the trail's newest-first order
  it('a queued title reads its position in line', () => {
    renderLibrary({
      movies: [movie({ path: '/m/a.mkv', name: 'a.mkv' })],
      jobs: [
        { id: 7, kind: 'encode', payload: { path: '/m/a.mkv' }, state: 'queued', result: null, error: null },
        { id: 3, kind: 'encode', payload: { path: '/m/b.mkv' }, state: 'queued', result: null, error: null },
      ],
    })
    expect(screen.getByText('Queued (#2 in line)')).toBeTruthy()
  })

  // issue #752 round 3 finding 1: a library hash arriving while the page
  // is mounted (a bookmark click, a pasted link, back/forward) is adopted
  it('adopts a library hash arriving from outside the page while mounted', async () => {
    const base = {
      movies: [movie(), movie({ path: '/m/b.mkv', name: 'b.mkv', encode: encode() })],
      jobs: [],
      targetVmaf: 96,
      libraryHash: '#/library?status=skipped',
      onopenmovie: () => {},
    }
    const { rerender } = render(LibraryPage, base)
    // the skipped filter is active: the encoded row is filtered out
    expect(screen.queryByText(/^Encoded — saved/)).toBeNull()
    await rerender({ ...base, libraryHash: '#/library?status=encoded' })
    expect(screen.getByText(/^Encoded — saved/)).toBeTruthy()
    expect(screen.queryByText(/^Not yet decided/)).toBeNull()
  })

  it('the mirror echo settles: the adoption guard never re-adopts its own hash', async () => {
    const onviewstate = vi.fn()
    const base = {
      movies: [movie()],
      jobs: [],
      targetVmaf: 96,
      libraryHash: '#/library',
      onopenmovie: () => {},
      onviewstate,
    }
    const { rerender } = render(LibraryPage, base)
    expect(onviewstate).toHaveBeenCalledTimes(1)
    // the shell echoes the emitted hash back through the prop; the test
    // harness's props-object swap re-runs every prop-reading effect, so
    // the mirror emits the SAME hash once more — but the guard must stop
    // the adopt → re-parse → re-emit cycle: the count settles at 2 and
    // the second emission carries the first's hash
    await rerender({ ...base, libraryHash: onviewstate.mock.calls[0][0] })
    expect(onviewstate).toHaveBeenCalledTimes(2)
    expect(onviewstate).toHaveBeenLastCalledWith(onviewstate.mock.calls[0][0])
  })

  it('a running job on this path renders the shared live-progress surface', () => {
    const progress = {
      jobId: 1,
      stage: 'encode',
      movie: 'a',
      path: '/m/a.mkv',
      step: 5,
      steps: 7,
      run: null,
      probe: null,
      probes: [],
      targetVmaf: 96,
      chosen: null,
      encode: { percent: 30, fps: null, avg_fps: null, eta_seconds: null },
      sample: null,
      detail: null,
      source: null,
      measuredAt: null,
      etaSmoothed: null,
      encodeTicks: [],
      probeTicks: [],
    } as unknown as FileProgressView
    const { container } = renderLibrary({ movies: [movie()], runningProgress: progress })
    expect(container.querySelector('[data-work-progress]')).toBeTruthy()
  })

  it('the search box narrows across name, folder and path', async () => {
    renderLibrary({
      movies: [
        movie({ path: '/x/Alpha/one.mkv', name: 'one', category: 'Alpha' }),
        movie({ path: '/y/Beta/two.mkv', name: 'two', category: 'Beta' }),
      ],
    })
    const input = screen.getByLabelText('Search files, folders and paths') as HTMLInputElement
    await fireEvent.input(input, { target: { value: 'beta' } })
    expect(screen.queryByText('one.mkv')).toBeNull()
    expect(screen.getByText('two.mkv')).toBeTruthy()
  })
})
