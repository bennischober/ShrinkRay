/** What the Overview says about the whole collection: the space it took and
 * takes, how far it is, what comes next and what finished last. */
import type { CopyingFile, Job, Movie, RetainedFile } from '../lib/api'
import { fileName } from './names'
import { copyingSeen, finished, verdict } from './status'
import { serverTime } from './words'

/** A file the watcher is waiting on while it is copied, shown as a film before
 * it has a library row (issue #945). */
export function copyingMovie(file: CopyingFile): Movie {
  return {
    path: file.path,
    name: fileName(file.path).replace(/\.[^.]+$/, ''),
    category: '',
    duration: null,
    codec: null,
    resolution: null,
    size: null,
    reclaimed_bytes: 0,
    hdr: false,
    missing: false,
    missing_since: null,
    first_seen: file.first_seen,
    encode: null,
    plan: null,
  }
}

export interface Arrival {
  movie: Movie
  copying: CopyingFile | null
}

/** The newest arrivals that have not finished yet, up to `limit`, newest
 * first: still being copied, or waiting to be tested (issue #945). A film
 * whose first sighting is unknown cannot be ranked and is left out, and a film
 * already shown in "Up next" is left out through `exclude`. */
export function newestArrivals(
  films: readonly Movie[],
  copying: ReadonlyMap<string, CopyingFile>,
  errors: ReadonlySet<string>,
  atWork: string | null,
  limit = 3,
  exclude: ReadonlySet<string> = new Set(),
): Arrival[] {
  const found: (Arrival & { at: number })[] = []
  for (const movie of films) {
    if (errors.has(movie.path) || movie.missing || movie.path === atWork) continue
    if (exclude.has(movie.path)) continue
    const copy = copying.get(movie.path) ?? null
    if (!copy && verdict(movie).result !== 'waiting') continue
    // a library row's explicit null is an unknown first sighting, not a gap to
    // fill from the copy's own stamp; a copy in progress uses its own sighting (issue #945)
    const firstSeen = copy ? copyingSeen(movie, copy) : movie.first_seen
    const at = serverTime(firstSeen)
    if (at === null) continue
    found.push({ movie, copying: copy, at })
  }
  found.sort((a, b) => b.at - a.at)
  return found.slice(0, limit).map(({ movie, copying }) => ({ movie, copying }))
}

/** Films that are waiting: every one that is not done, including a film whose
 * file the watcher is still copying. */
export function waitingFilms(
  library: Movie[],
  errors: ReadonlySet<string>,
  atWork: string | null,
  copying: ReadonlyMap<string, CopyingFile> = new Map(),
): Movie[] {
  return library.filter(
    (m) =>
      !errors.has(m.path) &&
      (m.path === atWork || !finished(m, copying.get(m.path) ?? null)),
  )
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
}

/** The films made smaller and still there. Null when there are none. A film
 * whose file is being copied again is not counted until its copy is done. */
export function spaceStory(
  library: Movie[],
  originals: RetainedFile[] | null,
  copying: ReadonlyMap<string, CopyingFile> = new Map(),
): SpaceStory | null {
  const smaller = library.filter(
    (m) =>
      verdict(m, copying.get(m.path) ?? null).result === 'smaller' &&
      !m.encode!.output_elsewhere &&
      !m.missing,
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

/** The films made smaller or left alone, the newest first. A film whose file
 * is being copied again is waiting, not finished. */
export function finishedLast(
  library: Movie[],
  errors: ReadonlySet<string>,
  atWork: string | null,
  copying: ReadonlyMap<string, CopyingFile> = new Map(),
): Movie[] {
  return library
    .filter(
      (m) =>
        finished(m, copying.get(m.path) ?? null) &&
        !errors.has(m.path) &&
        m.path !== atWork,
    )
    .sort(
      (a, b) =>
        (serverTime(verdict(b, copying.get(b.path) ?? null).at) ?? 0) -
        (serverTime(verdict(a, copying.get(a.path) ?? null).at) ?? 0),
    )
}
