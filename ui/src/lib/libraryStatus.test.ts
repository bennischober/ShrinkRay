import { describe, expect, it } from 'vitest'
import {
  DEFAULT_LIBRARY_VIEW,
  LIBRARY_PAGE_SIZE,
  libraryStatus,
  libraryTotals,
  libraryViewHash,
  openFailures,
  parseLibraryView,
  savingBytes,
  type LibraryStatusContext,
} from './libraryStatus'
import type { EncodeInfo, Job, JobOutcome, Movie, MoviePlan } from './api'

const NOW = new Date('2026-11-28T12:00:00Z')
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

const ctx = (over: LibraryStatusContext = {}): LibraryStatusContext => ({ now: NOW, ...over })

// issue #634's decision table: one test per status, the engine's reason
// strings routed through reasonText, the clock frozen for "Missing since"
describe('libraryStatus — one test per status', () => {
  it('a running job on this path reads "In progress — <stage>…"', () => {
    expect(
      libraryStatus(movie(), ctx({ runningHere: true, runningStage: 'encode' })).text,
    ).toBe('In progress — Encode…')
    expect(
      libraryStatus(movie(), ctx({ runningHere: true, runningStage: 'crf-search' })).text,
    ).toBe('In progress — CRF search…')
  })

  it('a running file with no stage yet reads "In progress…"', () => {
    expect(libraryStatus(movie(), ctx({ runningHere: true })).text).toBe('In progress…')
  })

  it('a queued job on this path reads "Queued"', () => {
    const status = libraryStatus(movie(), ctx({ queuedHere: true }))
    expect(status.key).toBe('queued')
    expect(status.text).toBe('Queued')
  })

  it('a missing file reads "Missing since <date>" (frozen clock)', () => {
    const status = libraryStatus(
      movie({ missing: true, missing_since: '2026-11-28T12:30:00Z' }),
      ctx(),
    )
    expect(status.key).toBe('missing')
    // the clock renders in the viewer's timezone: the shape is pinned, the
    // wall time is the Time component's own concern (format.ts is tested)
    expect(status.text).toMatch(/^Missing since 28 Nov, \d{2}:\d{2}$/)
  })

  it('a missing file without a timestamp reads "Missing"', () => {
    expect(libraryStatus(movie({ missing: true }), ctx()).text).toBe('Missing')
  })

  it('a failed per-movie outcome reads "Failed — <reason>"', () => {
    const status = libraryStatus(movie(), ctx({ failedReason: 'HandBrake exited with code 1' }))
    expect(status.key).toBe('failed')
    expect(status.text).toBe('Failed — HandBrake exited with code 1')
  })

  it('a live plan reads "Planned — ≈<bytes> saving at CRF <crf>"', () => {
    const status = libraryStatus(movie({ plan: plan() }), ctx())
    expect(status.key).toBe('planned')
    expect(status.text).toBe('Planned — ≈1.00 GiB saving at CRF 22')
    expect(status.detail).toBe('measured VMAF 96.4')
  })

  it('a plan that decided to skip reads "Planned — skipped: <reason>" via reasonText', () => {
    const status = libraryStatus(
      movie({ plan: plan({ skipped_reason: 'hdr not supported', estimated_size: null }) }),
      ctx(),
    )
    expect(status.key).toBe('skipped')
    expect(status.text).toBe('Planned — skipped: HDR — not supported yet')
  })

  it('a STALE plan reads as undecided — its prediction no longer holds', () => {
    const status = libraryStatus(movie({ plan: plan({ stale: true }) }), ctx())
    expect(status.key).toBe('untouched')
    expect(status.text).toBe('Not yet decided')
  })

  it('an applied encode reads "Encoded — saved <bytes>" with the CRF in the tooltip', () => {
    const status = libraryStatus(movie({ encode: encode() }), ctx())
    expect(status.key).toBe('encoded')
    expect(status.text).toBe('Encoded — saved 2.00 GiB')
    expect(status.detail).toBe('CRF 24')
  })

  it('an applied encode without sizes still reads "Encoded"', () => {
    expect(
      libraryStatus(
        movie({ encode: encode({ input_size: null, output_size: null, saved_percent: null }) }),
        ctx(),
      ).text,
    ).toBe('Encoded')
  })

  it('a discarded swap reads "Discarded — <reason>", not a failure or a measurement', () => {
    const status = libraryStatus(
      movie({ encode: encode({ outcome: 'discarded', outcome_reason: 'no size gain' }) }),
      ctx(),
    )
    expect(status.key).toBe('discarded')
    expect(status.text).toBe('Discarded — No size gain')
  })

  it('a skipped encode record reads "Skipped — <reason>" via reasonText', () => {
    const status = libraryStatus(
      movie({
        encode: encode({
          preset: 'skipped: hdr not supported',
          outcome: 'skipped',
          outcome_reason: 'hdr not supported',
          input_size: null,
          output_size: null,
          saved_percent: null,
        }),
      }),
      ctx(),
    )
    expect(status.key).toBe('skipped')
    expect(status.text).toBe('Skipped — HDR — not supported yet')
  })

  it('a title nobody looked at reads "Not yet decided"', () => {
    const status = libraryStatus(movie(), ctx())
    expect(status.key).toBe('untouched')
    expect(status.text).toBe('Not yet decided')
  })
})

describe('libraryStatus — precedence', () => {
  it('a running job wins over the queue, a queue over a missing flag', () => {
    const m = movie({ missing: true })
    expect(
      libraryStatus(m, ctx({ runningHere: true, runningStage: 'encode', queuedHere: true })).key,
    ).toBe('in-progress')
    expect(libraryStatus(m, ctx({ queuedHere: true })).key).toBe('queued')
  })

  it('a missing file wins over a plan and an encode record', () => {
    const m = movie({ missing: true, plan: plan(), encode: encode() })
    expect(libraryStatus(m, ctx()).key).toBe('missing')
  })

  it('a discarded swap wins over the job trail\'s failed outcome (one event, one reading)', () => {
    const m = movie({ encode: encode({ outcome: 'discarded', outcome_reason: 'no size gain' }) })
    expect(libraryStatus(m, ctx({ failedReason: 'the swap was declined' })).key).toBe('discarded')
  })

  it('a live plan wins over an older encode record', () => {
    const m = movie({ plan: plan(), encode: encode() })
    expect(libraryStatus(m, ctx()).key).toBe('planned')
  })
})

// issue #634's totals rule: only an applied encode contributes to the
// realised sum, only a live plan to the predicted one — skipped, discarded
// and failed rows add nothing to any saving sum (test-pinned)
describe('libraryTotals — the exclusion pin', () => {
  const movies = [
    // encoded: realised 2 GiB (3 in → 1 out)
    movie({ path: '/1', name: 'one', size: 3 * GIB, encode: encode() }),
    // planned: predicted 1 GiB (2 GiB → estimated 1 GiB)
    movie({ path: '/2', name: 'two', size: 2 * GIB, plan: plan() }),
    // skipped: holds no saving, its 5 GiB size counts toward size only
    movie({
      path: '/3',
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
    // discarded: a 3 GiB measurement that was thrown away — must add nothing
    movie({ path: '/4', name: 'four', size: 4 * GIB, encode: encode({ outcome: 'discarded', outcome_reason: 'no size gain' }) }),
    // untouched: nothing measured, nothing predicted
    movie({ path: '/5', name: 'five', size: GIB }),
  ]

  it('sums size over every row, savings only over encoded and planned rows', () => {
    const totals = libraryTotals(movies, (m) => libraryStatus(m, { now: NOW }))
    expect(totals.titles).toBe(5)
    expect(totals.size).toBe(15 * GIB)
    expect(totals.realised).toBe(2 * GIB)
    expect(totals.predicted).toBe(1 * GIB)
  })

  it('savingBytes agrees: realised for encoded, the plan for planned, 0 otherwise', () => {
    expect(savingBytes(movies[0], libraryStatus(movies[0], { now: NOW }))).toBe(2 * GIB)
    expect(savingBytes(movies[1], libraryStatus(movies[1], { now: NOW }))).toBe(1 * GIB)
    expect(savingBytes(movies[2], libraryStatus(movies[2], { now: NOW }))).toBe(0)
    expect(savingBytes(movies[3], libraryStatus(movies[3], { now: NOW }))).toBe(0)
    expect(savingBytes(movies[4], libraryStatus(movies[4], { now: NOW }))).toBe(0)
  })
})

describe('the library view hash (issue #634 requirement 3)', () => {
  it('round-trips status, search, folder, sort, direction and page', () => {
    const hash =
      '#/library?status=skipped&sort=size&dir=desc&q=zebra&folder=Filme%2FLang&page=3'
    expect(parseLibraryView(hash)).toEqual({
      status: 'skipped',
      query: 'zebra',
      folder: 'Filme/Lang',
      sort: 'size',
      asc: false,
      page: 3,
    })
    expect(libraryViewHash(parseLibraryView(hash))).toBe(
      '#/library?status=skipped&q=zebra&folder=Filme%2FLang&sort=size&dir=desc&page=3',
    )
  })

  it('a bare hash restores the defaults', () => {
    expect(parseLibraryView('#/library')).toEqual(DEFAULT_LIBRARY_VIEW)
    expect(libraryViewHash(DEFAULT_LIBRARY_VIEW)).toBe('#/library')
  })

  it('unknown values fall back to the defaults instead of breaking the page', () => {
    const view = parseLibraryView('#/library?status=nonsense&sort=nonsense&page=-2')
    expect(view.status).toBe('all')
    expect(view.sort).toBe('file')
    expect(view.page).toBe(1)
  })

  it('pagination is 100 per page', () => {
    expect(LIBRARY_PAGE_SIZE).toBe(100)
  })
})

describe('openFailures — the failures that still need the operator (issue #799)', () => {
  const ran = (id: number, hour: number, over: Record<string, unknown> = {}): Job =>
    ({
      id,
      kind: 'encode',
      state: 'done',
      payload: { paths: ['/m'] },
      error: null,
      finished_at: `2026-12-15 ${hour}:00:00`,
      result: { outcomes: [{ movie: 'S01E01.mkv', state: 'failed', error: `run ${id}` }] },
      ...over,
    }) as unknown as Job
  // a decision or a search that raised: the run calls the file skipped, only
  // the stage row holds the failure
  const stage = (id: number, hour: number, folder: string): Job =>
    ran(id, hour, {
      kind: 'crf-search',
      state: 'failed',
      payload: { paths: [`/m/${folder}/S01E01.mkv`], pipeline: 'encode' },
      error: `search ${id}`,
      result: null,
    })
  const LATER = { encoded_at: '2026-12-15 11:00:00' }
  const title = (folder: string, over: Partial<EncodeInfo> | null, name = 'S01E01.mkv'): Movie =>
    movie({ path: `/m/${folder}/${name}`, encode: over && encode(over) })
  const open = (jobs: Job[], ...movies: Movie[]) => openFailures(jobs, movies).map((f) => f.error)

  it('a later encode or skip settles a failure, an earlier one does not', () => {
    for (const [failed, error] of [[ran(1, 10), 'run 1'], [stage(1, 10, 'A'), 'search 1']] as const) {
      expect(open([failed], title('A', LATER))).toEqual([])
      expect(open([failed], title('A', { ...LATER, outcome: 'skipped' }))).toEqual([])
      expect(open([failed], title('A', { encoded_at: '2026-12-15 10:00:00' }))).toEqual([])
      expect(open([failed], title('A', { encoded_at: '2026-12-15 09:00:00' }))).toEqual([error])
    }
  })

  it('nothing else does', () => {
    expect(open([ran(1, 10)])).toEqual(['run 1'])
    expect(open([ran(1, 10)], title('A', null))).toEqual(['run 1'])
    expect(open([ran(1, 10)], title('A', { encoded_at: null }))).toEqual(['run 1'])
    // of a stopped run nothing is reported
    expect(open([ran(1, 10, { state: 'cancelled' })])).toEqual([])
    // a declined swap is lost work itself
    expect(open([ran(1, 10)], title('A', { ...LATER, outcome: 'discarded' }))).toEqual(['run 1'])
    // a run that failed as a whole is no file's failure
    const whole = ran(1, 10, { state: 'failed', error: 'boom', result: null })
    expect(open([whole], title('A', LATER))).toEqual(['boom'])
  })

  it('a file that fails in every run counts once, by its newest failure', () => {
    expect(open([ran(5, 14), ran(3, 12), ran(1, 10)], title('A', null))).toEqual(['run 5'])
    expect(open([stage(6, 14, 'A'), ran(3, 12), stage(2, 10, 'A')], title('A', null))).toEqual(['search 6'])
    const both = ran(1, 10, {
      result: {
        outcomes: [
          { movie: 'S01E01.mkv', state: 'failed', error: 'known' },
          { movie: 'S01E02.mkv', state: 'failed', error: 'only here' },
        ],
      },
    })
    expect(open([ran(3, 12), both], title('A', null))).toEqual(['run 3', 'only here'])
    expect(open([both], title('A', null))).toEqual(['known'])
    // whatever the stage, also for a file that is not in the library
    const decision = { ...stage(2, 10, 'A'), kind: 'decision' } as Job
    expect(open([stage(6, 14, 'A'), decision])).toEqual(['search 6'])
  })

  it('a run that fails as a whole at every start counts once', () => {
    const crash = (id: number, hour: number, over: Record<string, unknown> = {}) =>
      ran(id, hour, { state: 'failed', error: `crash ${id}`, result: null, ...over })
    expect(open([crash(5, 14), crash(3, 12), crash(1, 10)])).toEqual(['crash 5'])
    // another folder, another kind of run and a job without a path are other failures
    const other = [
      crash(5, 14),
      crash(4, 13, { payload: { paths: ['/n'] } }),
      crash(3, 12, { kind: 'scan' }),
      crash(2, 11, { payload: {} }),
    ]
    expect(open(other)).toEqual(['crash 5', 'crash 4', 'crash 3', 'crash 2'])
  })

  it('an encode that raised is one failure, although its run fails with it', () => {
    const raised = (id: number, hour: number, paths: string[]): Job[] => [
      {
        ...stage(id + 1, hour, 'A'),
        kind: 'encode',
        error: 'disk full',
        started_at: `2026-12-15 ${hour - 1}:45:00`,
      } as Job,
      ran(id, hour, {
        state: 'failed',
        payload: { paths },
        error: 'OSError: disk full',
        result: null,
        started_at: `2026-12-15 ${hour - 1}:30:00`,
      }),
    ]
    const A = title('A', null)
    // the stage row names the file, so it is the one that stays
    for (const paths of [['/m'], ['/m/A/S01E01.mkv']]) {
      expect(open(raised(1, 11, paths), A)).toEqual(['disk full'])
      expect(open([...raised(5, 13, paths), ...raised(1, 11, paths)], A)).toEqual(['disk full'])
    }
    // each of the two alone is still a failure: an older version deleted the run's row
    const [row, run] = raised(1, 11, ['/m'])
    expect(open([row], A)).toEqual(['disk full'])
    expect(open([run], A)).toEqual(['OSError: disk full'])
    // the run stopped there: the file's own record does not settle the folder's
    expect(open([row, run], title('A', { encoded_at: '2026-12-15 11:30:00' }))).toEqual(['OSError: disk full'])
    expect(open(raised(1, 11, ['/m/A/S01E01.mkv']), title('A', { encoded_at: '2026-12-15 11:30:00' }))).toEqual([])
    // an older run whose own row is gone is not this one's
    const [newerRow] = raised(5, 13, ['/m'])
    expect(open([newerRow, run], A)).toEqual(['disk full', 'OSError: disk full'])
    // a run that failed for another reason is another failure
    expect(open([row, { ...run, error: 'boom' }], A)).toEqual(['disk full', 'boom'])
    expect(open([{ ...row, error: '' }, { ...run, error: 'boom' }], A)).toEqual(['', 'boom'])
    // a plan does not encode again
    const plan = ran(9, 14, {
      kind: 'plan',
      started_at: '2026-12-15 12:00:00',
      result: { plans: [{ movie: 'S01E01.mkv', state: 'encode' }] },
    })
    expect(open([plan, row], A)).toEqual(['disk full'])
  })

  it('a newer run that left the file undecided settles nothing', () => {
    // the file was busy: skipped, and no record says that it was decided
    const later = (paths: string[], entries: Record<string, string>[]) =>
      ran(9, 13, { started_at: '2026-12-15 12:00:00', payload: { paths }, result: { outcomes: entries } })
    const busy = { movie: 'S01E01.mkv', state: 'skipped', error: 'another encoder is using it' }
    const found = { movie: 'S01E01.mkv', state: 'encoded' }
    for (const paths of [['/m'], ['/m/A/S01E01.mkv']]) {
      for (const failed of [ran(1, 10, { payload: { paths } }), stage(1, 10, 'A')]) {
        expect(open([later(paths, [busy]), failed], title('A', null))).toHaveLength(1)
        expect(open([later(paths, [found]), failed], title('A', null))).toEqual([])
      }
    }
    // a plan that could not read the file, or found it still being copied
    const plan = (state: string, over: Partial<JobOutcome> = {}) =>
      ran(9, 13, {
        kind: 'plan',
        started_at: '2026-12-15 12:00:00',
        result: { plans: [{ movie: 'S01E01.mkv', state, ...over }] },
      })
    for (const left of [plan('error', { error: 'gone' }), plan('skip', { undecided: true })]) {
      expect(open([left, stage(1, 10, 'A')], title('A', null))).toEqual(['search 1'])
    }
    // one that decided to skip it
    expect(open([plan('skip'), stage(1, 10, 'A')], title('A', null))).toEqual([])
    // the finished encode row of the file that was busy is no run over it
    const row = ran(10, 13, {
      started_at: '2026-12-15 12:30:00',
      payload: { paths: ['/m/A/S01E01.mkv'], pipeline: 'encode' },
      result: { skipped: true, error: 'another encoder is using it' },
    })
    expect(open([row, later(['/m'], [busy]), ran(1, 10)], title('A', null))).toEqual(['run 1'])
    const raised = { ...stage(1, 10, 'A'), kind: 'encode' } as Job
    expect(open([row, later(['/m'], [busy]), raised], title('A', null))).toEqual(['search 1'])
    // a file name with a backslash is a file, not a path of the run
    const odd = { movie: 'Show\\S01E02.mkv', state: 'skipped' }
    expect(open([later(['/m'], [odd, found]), ran(1, 10)], title('A', null))).toEqual([])
  })

  it('a newer run that did not find the file settles nothing while the library has it', () => {
    const later = (paths: string[], ...names: string[]) =>
      ran(9, 13, {
        started_at: '2026-12-15 12:00:00',
        payload: { paths },
        result: { outcomes: names.map((name) => ({ movie: name, state: 'encoded' })) },
      })
    const missing = { ...title('A', null), missing: true }
    const whole = ran(1, 10, { state: 'failed', error: 'boom', result: null })
    for (const failed of [ran(1, 10), stage(1, 10, 'A')]) {
      // its folder could not be read, or the library still waits for it to come back
      for (const known of [title('A', null), missing]) {
        expect(open([later(['/m'], 'other.mkv'), failed], known)).toHaveLength(1)
      }
      // the library has given it up
      expect(open([later(['/m'], 'other.mkv'), failed], title('A', null, 'other.mkv'))).toEqual([])
    }
    // the media folder was not mounted yet: a run without a file says nothing
    for (const failed of [ran(1, 10), stage(1, 10, 'A'), whole]) {
      expect(open([later(['/m']), failed])).toHaveLength(1)
      expect(open([{ ...later(['/m']), kind: 'plan', result: { plans: [] } }, failed])).toHaveLength(1)
    }
    // a scan names no files, only how many it found
    const scan = (id: number, movies: number): Job => ({
      ...later(['/m']),
      id,
      kind: 'scan',
      result: { movies, categories: 1, errors: [], cancelled: false },
    })
    const full: Job = { ...whole, kind: 'scan', error: 'database or disk is full' }
    expect(open([scan(9, 2), full])).toEqual([])
    expect(open([scan(9, 0), full])).toEqual(['database or disk is full'])
    expect(open([scan(9, 2), ran(1, 10)])).toEqual(['run 1'])
    // an entry has no folder: with a shared name there must be one for each title
    const both = [title('A', null), title('B', null)]
    expect(open([later(['/m'], 'S01E01.mkv'), stage(1, 10, 'A')], ...both)).toEqual(['search 1'])
    expect(open([later(['/m'], 'S01E01.mkv', 'S01E01.mkv'), stage(1, 10, 'A')], ...both)).toEqual([])
    expect(open([later(['/m/A'], 'S01E01.mkv'), stage(1, 10, 'A')], ...both)).toEqual([])
    const busy = later(['/m'])
    busy.result = { outcomes: ['skipped', 'encoded'].map((state) => ({ movie: 'S01E01.mkv', state })) }
    expect(open([busy, stage(1, 10, 'A')], ...both)).toEqual(['search 1'])
  })

  it('a settled failure does not hide one that ended after the record', () => {
    // the long run started first and ended last
    expect(open([ran(2, 10), ran(1, 12)], title('A', LATER))).toEqual(['run 1'])
  })

  it('a newer run over the folder decides again about all that failed before', () => {
    // the file is gone, or was decided without a failure this time
    const again = (over: Record<string, unknown> = {}): Job =>
      ran(9, 13, {
        started_at: '2026-12-15 12:00:00',
        result: { outcomes: [{ movie: 'other.mkv', state: 'skipped' }] },
        ...over,
      })
    const whole = ran(1, 10, { state: 'failed', error: 'boom', result: null })
    for (const failed of [ran(1, 10), stage(1, 10, 'A'), whole]) {
      expect(open([again(), failed])).toEqual([])
      expect(open([again({ payload: { path: '/m/' } }), failed])).toEqual([])
      const kept = [
        // it started before the failure: the run the stage row belongs to
        again({ started_at: '2026-12-15 09:00:00' }),
        again({ started_at: '2026-12-15 10:00:00' }),
        again({ payload: { paths: ['/media'] } }),
        again({ payload: { paths: ['/m/B'] } }),
        again({ state: 'cancelled' }),
        again({ kind: 'scan', result: {} }),
        // its results are not in the list, so nothing says what it found
        again({ result: null, result_omitted: true }),
        // turned away as a whole, before it looked at a file
        again({ result: { outcomes: [{ movie: '/m', state: 'skipped', error: 'stale' }] } }),
        again({ result: { outcomes: [{ movie: '*', state: 'skipped', error: 'stale' }] } }),
      ]
      for (const run of kept) expect(open([run, failed])).toHaveLength(1)
    }
    // the root of a drive or a share keeps its slash in the entry
    for (const root of ['D:\\', '\\\\nas\\media\\', '/']) {
      const at = { payload: { paths: [root] } }
      const away = again({ ...at, result: { outcomes: [{ movie: root, state: 'skipped' }] } })
      expect(open([away, ran(1, 10, at)])).toEqual(['run 1'])
      expect(open([again(at), ran(1, 10, at)])).toEqual([])
    }
    // Windows does not mind the case, Linux does, and /media is not a folder in /m
    for (const [one, other, left] of [
      ['D:\\TV', 'd:/tv/', []],
      ['\\\\NAS\\TV', '\\\\nas\\tv', []],
      ['/media/TV', '/media/tv', ['run 1']],
    ] as const) {
      const run = again({ payload: { paths: [other] } })
      expect(open([run, ran(1, 10, { payload: { paths: [one] } })])).toEqual(left)
    }
    expect(open([again(), ran(1, 10, { payload: { paths: ['/media'] } })])).toEqual(['run 1'])
    // a job without a path is not one over this folder
    expect(open([again(), { ...whole, payload: {} } as Job])).toEqual(['boom'])
    // an encode run is no answer to a plan that failed
    expect(open([again(), { ...whole, kind: 'plan' } as Job])).toEqual(['boom'])
    // a run over two folders failed: one over only the first is no answer to it
    const both = { ...whole, payload: { paths: ['/m', '/n'] } } as Job
    expect(open([again(), both])).toEqual(['boom'])
    expect(open([again({ payload: { paths: ['/n', '/m'] } }), both])).toEqual([])
    // a plan decides and searches again, it does not encode
    const plan = again({ kind: 'plan', result: { plans: [{ movie: 'other.mkv', state: 'skip' }] } })
    expect(open([plan, stage(1, 10, 'A')])).toEqual([])
    expect(open([plan, ran(1, 10)])).toEqual(['run 1'])
  })

  it('files whose names differ only in case are two files on Linux', () => {
    const at = (path: string, over: Partial<EncodeInfo> | null) => movie({ path, encode: over && encode(over) })
    const failed = (id: number, path: string) =>
      ({ ...stage(id, 10, 'A'), payload: { paths: [path], pipeline: 'encode' } }) as Job
    const pair = [at('/m/A/x.mkv', null), at('/m/a/x.mkv', LATER)]
    for (const movies of [pair, [...pair].reverse()]) {
      expect(open([failed(1, '/m/A/x.mkv')], ...movies)).toEqual(['search 1'])
      expect(open([failed(1, '/m/a/x.mkv')], ...movies)).toEqual([])
    }
    const both = [failed(2, '/m/a/x.mkv'), failed(1, '/m/A/x.mkv')]
    expect(open(both, at('/m/A/x.mkv', null), at('/m/a/x.mkv', null))).toEqual(['search 2', 'search 1'])
    // one file on Windows, however a row spells it
    expect(open([failed(1, 'd:/m/a/x.mkv')], at('D:\\M\\A\\x.mkv', LATER))).toEqual([])
  })

  it('files that share a name stay apart as far as the rows tell them apart', () => {
    expect(open([ran(1, 10)], title('A', LATER), title('B', null))).toEqual(['run 1'])
    expect(open([ran(1, 10)], title('B', null), title('A', LATER))).toEqual(['run 1'])
    expect(open([ran(1, 10)], title('A', LATER), title('B', LATER))).toEqual([])
    expect(open([stage(3, 10, 'B'), stage(2, 10, 'A')], title('A', null), title('B', null))).toEqual([
      'search 3',
      'search 2',
    ])
    expect(open([stage(2, 10, 'A')], title('A', LATER), title('B', null))).toEqual([])
    for (const folder of ['A', 'B']) {
      const both = [stage(3, 12, folder), ran(1, 10)]
      expect(open(both, title('A', null), title('B', null))).toEqual(['search 3', 'run 1'])
    }
  })
})
