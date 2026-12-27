/** What the Overview says about the whole collection: the space it took and
 * takes, how far it is, what comes next and what finished last. */
import type { Job, Movie, RetainedFile } from '../lib/api'
import { finished } from './status'
import { serverTime } from './words'

/** Films that are done: every one that is not under "Waiting". */
export function waitingFilms(library: Movie[], errors: ReadonlySet<string>, atWork: string | null): Movie[] {
  return library.filter((m) => !errors.has(m.path) && (m.path === atWork || !finished(m)))
}

export interface SpaceStory {
  films: number
  before: number
  after: number
  /** the originals of these films that are still there; null while the list is
   * not loaded or one of them could not be checked */
  kept: number | null
  /** all originals that are there, as the Originals page counts them */
  originals: number | null
  /** true when the server says that no original is left at all */
  noneLeft: boolean
}

/** The films made smaller and still there. Null when there are none. */
export function spaceStory(library: Movie[], originals: RetainedFile[] | null): SpaceStory | null {
  const smaller = library.filter(
    (m) => m.encode?.outcome === 'applied' && !m.encode.output_elsewhere && !m.missing,
  )
  if (smaller.length === 0) return null
  const after = smaller.reduce((sum, m) => sum + (m.size ?? 0), 0)
  const before = after + smaller.reduce((sum, m) => sum + m.reclaimed_bytes, 0)
  const paths = new Set(smaller.map((m) => m.path))
  const own = (originals ?? []).filter((o) => paths.has(o.source_path))
  return {
    films: smaller.length,
    before,
    after,
    kept:
      originals === null || own.some((o) => o.present === null)
        ? null
        : own.filter((o) => o.present).reduce((sum, o) => sum + o.size_before, 0),
    originals: originals === null ? null : originals.filter((o) => o.present === true).length,
    noneLeft: originals !== null && originals.every((o) => o.present === false),
  }
}

/** The films of the queued jobs that name one, in the order they were queued. */
export function upNext(jobs: Job[], waiting: Movie[], atWork: string | null): Movie[] {
  const films = new Map(waiting.map((m) => [m.path, m]))
  const next = new Set<Movie>()
  const queued = jobs.filter((job) => job.state === 'queued').sort((a, b) => (a.id ?? 0) - (b.id ?? 0))
  for (const job of queued) {
    const paths = job.payload.paths as string[] | undefined
    const movie = paths?.length === 1 && paths[0] !== atWork ? films.get(paths[0]) : undefined
    if (movie) next.add(movie)
  }
  return [...next]
}

/** The films made smaller or left alone, the newest first. */
export function finishedLast(library: Movie[], errors: ReadonlySet<string>, atWork: string | null): Movie[] {
  return library
    .filter((m) => finished(m) && !errors.has(m.path) && m.path !== atWork)
    .sort((a, b) => (serverTime(b.encode!.encoded_at) ?? 0) - (serverTime(a.encode!.encoded_at) ?? 0))
}
