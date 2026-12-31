/** The Films list (issue #903): which filter holds a film, the order, the
 * search and the one status line. */
import { describe, expect, it } from 'vitest'
import type { EncodeInfo, FileFailure, LibraryPlan, Movie } from './lib/api'
import { filmIndex, findFilms } from './films'
import { lowerTargetExample, statusLine } from './status'

const movie = (name: string, more: Partial<Movie> = {}): Movie =>
  ({
    path: `/media/${name}.mkv`,
    name,
    size: 10e9,
    encode: null,
    plan: null,
    missing: false,
    ...more,
  }) as Movie

const encode = (outcome: string, at: string, more: Partial<EncodeInfo> = {}): EncodeInfo =>
  ({ outcome, encoded_at: at, input_size: 27e9, output_size: 10e9, ...more }) as EncodeInfo

const failure = (path: string, more: Partial<FileFailure> = {}): FileFailure => ({
  id: 1,
  path,
  error: 'raw',
  failed_at: '2026-12-20 10:00:00',
  kind: 'failed',
  free_bytes: null,
  needed_bytes: null,
  path_empty: false,
  empty_now: null,
  ...more,
})

const library = [
  movie('Waiting one'),
  movie('Older result', { encode: encode('applied', '2026-12-01 10:00:00') }),
  movie('Newer result', { encode: encode('skipped', '2026-12-02 10:00:00', { outcome_reason: 'hdr not supported', preset: 'skipped' }) }),
  movie('Broken one'),
  movie('Gone one', { missing: true }),
]
const failures = new Map([['/media/Broken one.mkv', failure('/media/Broken one.mkv')]])
const index = filmIndex(library, failures)
const names = (rows: Movie[]) => rows.map((m) => m.name)

describe('the Films list', () => {
  // names copied from macOS are often decomposed; a keyboard types composed
  it('finds a decomposed name by the letters typed, and the other way round', () => {
    const composed = 'Am\u00e9lie'
    const decomposed = 'Ame\u0301lie'
    for (const [name, typed] of [[decomposed, composed], [composed, decomposed]]) {
      const found = findFilms(filmIndex([movie(name)], new Map()), typed, 'all', null)
      expect(found.rows.map((m) => m.path)).toEqual([`/media/${name}.mkv`])
    }
  })

  it('puts each film in exactly one filter and counts them', () => {
    const { counts } = findFilms(index, '', 'all', null)
    expect(counts).toEqual({ all: 5, errors: 2, smaller: 1, left: 1, waiting: 1 })
  })

  it('orders the film at work, errors, the newest result, then what waits', () => {
    expect(names(findFilms(index, '', 'all', '/media/Waiting one.mkv').rows)).toEqual([
      'Waiting one',
      'Broken one',
      'Gone one',
      'Newer result',
      'Older result',
    ])
  })

  it('counts the film at work as waiting, unless it has an error', () => {
    expect(findFilms(index, '', 'all', '/media/Older result.mkv').counts).toMatchObject({ smaller: 0, waiting: 2 })
    expect(findFilms(index, '', 'all', '/media/Broken one.mkv').counts).toMatchObject({ errors: 2, waiting: 1 })
  })

  it('matches every typed word in any order, without regard to case, and the counts follow', () => {
    const found = findFilms(index, '  RESULT newer ', 'all', null)
    expect(names(found.rows)).toEqual(['Newer result'])
    expect(found.counts).toMatchObject({ all: 1, left: 1, smaller: 0 })
    expect(findFilms(index, 'media', 'all', null).counts.all).toBe(0)
  })

  it('puts a catalogued film whose file is copied again under Waiting', () => {
    const film = movie('Rewritten', {
      encode: encode('applied', '2026-12-19 10:00:00'),
      first_seen: '2026-12-20 09:00:00',
    })
    const copying = new Map([[film.path, { path: film.path, first_seen: '2026-12-21 10:04:00' }]])
    const found = findFilms(filmIndex([film], new Map(), copying), '', 'all', null)
    expect(found.counts).toMatchObject({ all: 1, smaller: 0, waiting: 1 })
  })

  it('keeps two paths that differ only in letter case apart (issue #873)', () => {
    const twins = [movie('x', { path: '/m/Show/x.mkv' }), movie('x', { path: '/m/show/x.mkv' })]
    const found = findFilms(filmIndex(twins, new Map([['/m/Show/x.mkv', failure('/m/Show/x.mkv')]])), '', 'all', null)
    expect(found.counts).toMatchObject({ errors: 1, waiting: 1 })
  })
})

describe('the status line', () => {
  const context = { config: null, now: Date.parse('2026-12-21T12:00:00Z') }
  /** A local time as the server's UTC stamp, so the wording does not depend on the test's zone. */
  const localStamp = (hour: number, minute: number) =>
    new Date(2026, 11, 21, hour, minute, 0).toISOString().slice(0, 19).replace('T', ' ')
  const line = (film: Movie, open?: Partial<FileFailure>) =>
    statusLine(film, { ...context, failure: open && failure(film.path, open) }).replace(/\u00a0/g, ' ')

  it('words an open failure by its kind, before the outcome', () => {
    const film = movie('a', { encode: encode('discarded', '2026-12-01 10:00:00') })
    expect(line(film, {})).toBe('Conversion failed')
    expect(line(film, { kind: null })).toBe('Conversion failed')
    expect(line(film, { kind: 'not_used' })).toBe('Conversion finished, new version not used')
    expect(line(film, { kind: 'after_replace' })).toBe('Error after converting')
    expect(line(film, { kind: 'folder_unusable' })).toBe('Not converted: folder not usable')
    expect(line(film)).toBe('Conversion finished, new version not used')
  })

  it('says what became of an emptied place before "File missing"', () => {
    const gone = movie('a', { missing: true })
    expect(line(gone)).toBe('File missing')
    expect(line(gone, { path_empty: true, empty_now: true })).toBe('Film not in its place, original kept')
    expect(line(gone, { path_empty: true, empty_now: true, error: 'only a staging copy remains' })).toBe('Film not in its place, one copy kept')
    expect(line(gone, { path_empty: true, empty_now: null })).toBe('Film may not be in its place')
    expect(line(gone, { path_empty: true, empty_now: false })).toBe('Replacing did not finish')
  })

  it('says when a film was made smaller, or why it was left alone', () => {
    expect(line(movie('a', { encode: encode('applied', '2026-12-20 10:00:00') }))).toBe('Made smaller yesterday, from 27 GB to 10 GB')
    const plan = { skipped_reason: 'target unreachable', created_at: '2026-12-20 10:00:00', stale: false } as LibraryPlan
    expect(line(movie('a', { plan }))).toBe('Left alone. It can’t get smaller without visibly losing quality.')
    const kept = { ...plan, skipped_reason: 'operator kept original' } as LibraryPlan
    expect(line(movie('a', { plan: kept }))).toBe('Left alone. You kept the original.')
    const unreadable = { ...plan, skipped_reason: 'kept-original check failed' } as LibraryPlan
    expect(line(movie('a', { plan: unreadable }))).toBe(
      'Left alone. ShrinkRay couldn’t check the kept-original record.',
    )
    expect(line(movie('a', { plan: { ...plan, skipped_reason: 'something new' } }))).toBe('Left alone.')
  })

  it('computes the lower-target example below the best score and above the floor', () => {
    expect(lowerTargetExample(95.87)).toBe(95.8)
    expect(lowerTargetExample(95.8)).toBe(95.7)
    expect(lowerTargetExample(80.01)).toBe(80.0)
    expect(lowerTargetExample(80.004)).toBeNull()
    expect(lowerTargetExample(80.001)).toBeNull()
    expect(lowerTargetExample(80)).toBeNull()
    expect(lowerTargetExample(79.5)).toBeNull()
  })

  it('says that another file has taken the place a smaller version was made from', () => {
    const film = movie('a', {
      size: 12e9,
      encode: encode('applied', '2026-12-20 10:00:00', { output_elsewhere: '/out/a.mkv' }),
    })
    expect(line(film)).toBe('Another file is here now')
  })

  it('says when a film was first seen, and that it is still being copied', () => {
    const seen = localStamp(10, 4)
    const film = movie('a', { first_seen: seen })
    const copying = { path: film.path, first_seen: seen }
    expect(statusLine(film, { ...context, copying })).toBe(
      'Seen today at 10:04, still being copied. Its turn comes once the copy is complete.',
    )
    expect(statusLine(film, { ...context, copying, arrival: true })).toBe(
      'Seen today at 10:04, still being copied. Its turn comes once the copy is complete.',
    )
    // unknown first sighting is never a guess
    const unknown = movie('b')
    expect(
      statusLine(unknown, { ...context, copying: { path: unknown.path, first_seen: '' } }),
    ).toBe('Still being copied. Its turn comes once the copy is complete.')
    // a library row's explicit null stays unknown while its file is copied again
    const unknownRow = movie('b', { first_seen: null })
    expect(
      statusLine(unknownRow, {
        ...context,
        copying: { path: unknownRow.path, first_seen: localStamp(10, 4) },
      }),
    ).toBe('Still being copied. Its turn comes once the copy is complete.')
    expect(statusLine(unknown, { ...context, arrival: true })).toBe('Waiting to be tested')
    expect(statusLine(movie('c', { first_seen: localStamp(9, 12) }), { ...context, arrival: true })).toBe(
      'Seen today at 09:12, waiting to be tested',
    )
    expect(line(movie('c', { first_seen: localStamp(9, 12) }))).toBe('Waiting to be tested')
    // a film copied again is dated by this copy, not its older first sighting
    const again = movie('d', { first_seen: '2026-12-20 09:00:00', encode: encode('applied', '2026-12-19 10:00:00') })
    expect(
      statusLine(again, { ...context, copying: { path: again.path, first_seen: localStamp(10, 4) } }),
    ).toBe('Seen today at 10:04, still being copied. Its turn comes once the copy is complete.')
  })

  it('shows a still-copied film before an open failure that did not empty its place', () => {
    const film = movie('a')
    const copying = { path: film.path, first_seen: localStamp(10, 4) }
    expect(
      statusLine(film, { ...context, copying, failure: failure(film.path, { kind: 'failed' }) }),
    ).toBe('Seen today at 10:04, still being copied. Its turn comes once the copy is complete.')
    expect(
      statusLine(film, { ...context, copying, failure: failure(film.path, { path_empty: true, empty_now: true }) }),
    ).toBe('Film not in its place, original kept')
    expect(
      statusLine(movie('m', { missing: true, first_seen: localStamp(10, 4) }), {
        ...context,
        copying,
      }),
    ).toBe('File missing')
  })
})
