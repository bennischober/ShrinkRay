/** The order in which the states apply (docs/dashboard-redesign/README.md,
 * "Which state is shown"). */
import { describe, expect, it } from 'vitest'
import type { Job, Movie, ProgressStage, Status } from '../lib/api'
import type { FileProgressView } from '../lib/progress.svelte'
import { stateOf, type StateInput } from './state'

const film = { path: '/media/a.mkv', encode: { outcome: 'skipped' } } as Movie
const run = { id: 1, kind: 'encode', state: 'running', payload: { paths: ['/media'] } } as unknown as Job

function input(status: Partial<Status> = {}, more: Partial<StateInput> = {}): StateInput {
  return {
    trouble: null,
    status: { watcher: 'running', worker: 'running', first_scan_done: true, ...status } as Status,
    jobs: [],
    library: [film],
    config: null,
    view: () => null,
    eventsUp: true,
    errors: 0,
    failedRuns: [],
    waiting: 0,
    now: Date.parse('2026-12-27T12:00:00Z'),
    ...more,
  }
}

const at = (stage: ProgressStage) => () => ({ stage, path: film.path }) as FileProgressView
const working = (stage: ProgressStage) => ({ jobs: [run], view: at(stage) })

describe('the state', () => {
  it.each<[string, Partial<Status>, Partial<StateInput>]>([
    ['Starting', { starting: true, worker: 'stopped' }, {}],
    ['Stopped', { worker: 'stopped', paused_by: 'operator' }, {}],
    ['Pausing after this film', { paused_by: 'operator' }, working('encode')],
    ['Converting', { encode_window: 'closed' }, working('encode')],
    ['Finishing', {}, working('swap')],
    ['Testing', {}, working('bars')],
    ['Paused', { paused_by: 'operator', encode_window: 'closed' }, {}],
    ['Looking through your folder', { first_scan_done: false }, { library: [] }],
    ['Waiting until 22:00', { first_scan_done: false, encode_window: 'closed' }, { library: [], config: { app: { encode_window_start: '22:00' } } }],
    ['Preparing', {}, { jobs: [run] }],
    ['Preparing', {}, working('paused')],
    ['No films listed', { watcher: 'stopped', first_scan_done: false }, { library: [] }],
    [
      'Being copied',
      { copying: [{ path: '/media/new.mkv', first_seen: '2026-12-27 11:00:00' }] },
      { library: [] },
    ],
    ['Idle, 1 of 1 done', {}, {}],
    ['Idle, 2 errors', {}, { errors: 2 }],
  ])('is "%s" with %o', (sentence, status, more) => {
    expect(stateOf(input(status, more)).sentence).toBe(sentence)
  })

  it('takes the stage from the jobs while there are no live events', () => {
    const row = { id: 2, kind: 'crf-search', state: 'running', payload: { paths: [film.path], pipeline: 'encode' } } as unknown as Job
    const state = stateOf(input({}, { jobs: [run, row], eventsUp: false, view: at('encode') }))
    expect([state.sentence, state.work?.path, state.work?.view]).toEqual(['Testing', film.path, null])
  })

  // the watcher waits below 1,073,741,824 bytes: the figure never rounds up to it
  it.each([
    [600_000_000, '0.6'],
    [1_060_000_000, '1.0'],
  ])('rounds %i free bytes down to %s GB', (free, shown) => {
    expect(stateOf(input({ space_wait_free_bytes: free })).line).toMatch(`${shown}\u00a0GB left.`)
  })

  it('says that the run which converts the waiting films failed', () => {
    const failed = { ...run, state: 'failed' } as Job
    expect(stateOf(input({}, { waiting: 2, failedRuns: [failed], errors: 1 })).line).toBe(
      '2 films are waiting. The run that converts them failed.',
    )
  })

  it('does not claim no films or all done while one is still being copied', () => {
    const copying = [{ path: '/media/new.mkv', first_seen: '2026-12-27 11:00:00' }]
    const empty = stateOf(input({ copying }, { library: [] }))
    expect(empty.sentence).toBe('Being copied')
    expect(empty.line).toBe(
      '1 film is still being copied. Its turn comes once the copy is complete.',
    )
    const done = stateOf(input({ copying }, { waiting: 0 }))
    expect(done.sentence).toBe('Being copied')
  })

  it('counts a film still being copied as waiting in the totals, as the Films page does', () => {
    const copying = [{ path: '/media/new.mkv', first_seen: '2026-12-27 11:00:00' }]
    const waitingFilm = { path: '/media/b.mkv', encode: null, plan: null, missing: false } as Movie
    const state = stateOf(
      input({ copying }, { library: [film, waitingFilm], waiting: 1 }),
    )
    expect(state.kind).toBe('waiting')
    expect(state.sentence).toBe('Idle, 1 of 3 done')
    expect(state.line).toBe('2 films are waiting for their turn.')
  })
})
