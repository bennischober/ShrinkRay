/** The Films list (docs/dashboard-redesign/README.md, "Films"): which filter a
 * film belongs to, the order, and the search. The index is made once per
 * library, so that a keystroke only compares names (issue #819). */
import type { CopyingFile, FileFailure, Movie } from '../lib/api'
import { fileName } from './names'
import { verdict } from './status'
import { serverTime } from './words'

export type Filter = 'all' | 'errors' | 'smaller' | 'left' | 'waiting'

export interface Indexed {
  movie: Movie
  /** the file name as the search compares it */
  name: string
  /** the one filter beside "All" that holds the film while it is not at work */
  group: Exclude<Filter, 'all'>
}

/** A name or a typed word as the search compares it: without regard to case,
 * and composed, so that a decomposed accent (names from macOS) is the typed one. */
const comparable = (text: string) => text.normalize('NFC').toLowerCase()

/** The films in the list's order: errors, then the newest result first, then
 * those that wait, which keep the server's order. A film whose file the watcher
 * is still copying waits, also when it has a result from before (issue #945). */
export function filmIndex(
  library: readonly Movie[],
  failures: ReadonlyMap<string, FileFailure>,
  copying: ReadonlyMap<string, CopyingFile> = new Map(),
): Indexed[] {
  const errors: Indexed[] = []
  const results: (Indexed & { at: number })[] = []
  const waiting: Indexed[] = []
  for (const movie of library) {
    const name = comparable(fileName(movie.path))
    if (movie.missing || failures.has(movie.path)) {
      errors.push({ movie, name, group: 'errors' })
      continue
    }
    const { result, at } = verdict(movie, copying.get(movie.path) ?? null)
    if (result === 'waiting') waiting.push({ movie, name, group: 'waiting' })
    else results.push({ movie, name, group: result, at: serverTime(at) ?? 0 })
  }
  results.sort((a, b) => b.at - a.at)
  return [...errors, ...results, ...waiting]
}

export interface Found {
  rows: Movie[]
  /** the films each filter holds under the search */
  counts: Record<Filter, number>
}

/** A film matches when every typed word is part of its file name. The film at
 * work comes first and counts as waiting, unless it has an error. */
export function findFilms(index: readonly Indexed[], query: string, filter: Filter, atWork: string | null): Found {
  const words = comparable(query).split(/\s+/).filter(Boolean)
  const counts = { all: 0, errors: 0, smaller: 0, left: 0, waiting: 0 }
  const rows: Movie[] = []
  let first: Movie | null = null
  for (const { movie, name, group } of index) {
    if (words.some((word) => !name.includes(word))) continue
    const working = movie.path === atWork
    const held = working && group !== 'errors' ? 'waiting' : group
    counts.all += 1
    counts[held] += 1
    if (filter !== 'all' && filter !== held) continue
    if (working) first = movie
    else rows.push(movie)
  }
  return { rows: first ? [first, ...rows] : rows, counts }
}
