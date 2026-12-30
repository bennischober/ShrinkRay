import { describe, expect, it } from 'vitest'
import {
  DEFAULT_LIBRARY_VIEW,
  LIBRARY_PAGE_SIZE,
  libraryStatus,
  libraryTotals,
  libraryViewHash,
  parseLibraryView,
  savingBytes,
  type LibraryStatusContext,
} from './libraryStatus'
import type { EncodeInfo, LibraryPlan, Movie } from './api'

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

function plan(overrides: Partial<LibraryPlan> = {}): LibraryPlan {
  return {
    crf: 22,
    achieved_vmaf: 96.4,
    skipped_reason: null,
    estimated_size: GIB,
    tested_size: null,
    tested_black_bars: null,
    created_at: '2026-11-27T10:00:00Z',
    encoder: 'svt-av1',
    encoder_preset: '6',
    target_vmaf: 96,
    min_saving_percent: 15,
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

// issue #802: the server sends a plan with every library row, so a plan and a
// record meet on real data. The record stands when it tells a later or the
// same thing
describe('libraryStatus — a stored plan beside the last record', () => {
  const skip = (overrides: Partial<EncodeInfo> = {}) =>
    encode({
      preset: 'skipped (quality target unreachable)',
      crf: 27,
      input_size: 0,
      output_size: 0,
      outcome: 'skipped',
      outcome_reason: 'quality target unreachable',
      encoded_at: '2026-11-20 10:00:00',
      ...overrides,
    })
  const statusOf = (m: Partial<Movie>) => libraryStatus(movie(m), ctx()).text

  it('names what the conversion would save, not the size it would end at', () => {
    const m = movie({ size: 3 * GIB, plan: plan() })
    expect(libraryStatus(m, ctx()).text).toBe('Planned — ≈2.00 GiB saving at CRF 22')
  })

  it('a plan made after a skip replaces it', () => {
    expect(statusOf({ encode: skip(), plan: plan({ created_at: '2026-11-21 09:00:00' }) })).toMatch(
      /^Planned — ≈/,
    )
  })

  it('a skip recorded after the plan stands', () => {
    expect(statusOf({ encode: skip(), plan: plan({ created_at: '2026-11-20 10:00:00' }) })).toBe(
      'Skipped — quality target unreachable',
    )
  })

  it('a skip from before reasons were recorded gives way to a newer plan', () => {
    // neither side has a reason: that is not the same verdict
    const unnamed = skip({ outcome_reason: null })
    const newer = plan({ created_at: '2026-11-21 09:00:00' })
    expect(statusOf({ encode: unnamed, plan: newer })).toMatch(/^Planned — ≈/)
    expect(statusOf({ encode: unnamed, plan: plan({ created_at: '2026-11-20 09:00:00' }) })).toBe(
      'Skipped',
    )
  })

  it('a plan that repeats the skip does not turn it into a planned one', () => {
    const again = plan({
      created_at: '2026-11-20 10:00:01',
      skipped_reason: 'quality target unreachable',
      estimated_size: null,
    })
    expect(statusOf({ encode: skip(), plan: again })).toBe('Skipped — quality target unreachable')
  })

  it('an encode that did not shrink the file stands against a plan for the same CRF', () => {
    // the next run searches again, finds the same CRF and leaves the file
    const same = skip({ outcome_reason: 'output not smaller', crf: 22 })
    const newer = plan({ created_at: '2026-11-21 09:00:00' })
    expect(statusOf({ encode: same, plan: newer })).toBe('Skipped — Output not smaller')
    expect(statusOf({ encode: same, plan: { ...newer, crf: 25 } })).toMatch(/^Planned — ≈/)
  })

  it('a converted film stays converted beside the plan of its conversion', () => {
    // what the server sends for an AV1 file that has a stored prediction
    const av1 = plan({ skipped_reason: 'already AV1 (the output format)', estimated_size: null })
    expect(statusOf({ size: GIB, encode: encode(), plan: av1 })).toBe('Encoded — saved 2.00 GiB')
    // converted into an output folder: the source is as the plan saw it
    expect(statusOf({ size: 3 * GIB, encode: encode(), plan: plan() })).toBe('Encoded — saved 2.00 GiB')
  })
})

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

  it('a tested size on a skip plan is not a predicted saving', () => {
    const tested = plan({ skipped_reason: 'saving below minimum', estimated_size: null, tested_size: GIB })
    const m = movie({ size: 3 * GIB, plan: tested })
    const status = libraryStatus(m, ctx())
    expect(status.key).toBe('skipped')
    expect(savingBytes(m, status)).toBe(0)
    expect(libraryTotals([m], (movie) => libraryStatus(movie, ctx())).predicted).toBe(0)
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
