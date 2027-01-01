/** The dashboard's addresses: `#/` is the Overview, `#/films`,
 * `#/film/<path>`, `#/originals` and `#/settings`. Saved addresses of the
 * dashboard before issue #906 lead to the page that took their place. */
export type PageName = 'overview' | 'films' | 'originals' | 'settings'

export type Route =
  | { page: PageName }
  | { page: 'film'; path: string }
  | { page: 'invalid-link' }
  | { page: 'unknown' }

export const PAGES: { page: PageName; label: string; href: string }[] = [
  { page: 'overview', label: 'Overview', href: '#/' },
  { page: 'films', label: 'Films', href: '#/films' },
  { page: 'originals', label: 'Originals', href: '#/originals' },
  { page: 'settings', label: 'Settings', href: '#/settings' },
]

/** A film path from a hash segment: percent-escapes are decoded, a `%` that
 * does not start one is literal (as in a hand-typed `/media/100%.mkv`), and a
 * broken escape or UTF-8 sequence returns null. Both the old-title redirect
 * and `parseRoute` judge a segment by this one rule (issue #1032). */
function decodeFilmPath(segment: string): string | null {
  try {
    return decodeURIComponent(segment.replace(/%(?![0-9a-fA-F]{2})/g, '%25'))
  } catch {
    return null
  }
}

/** The address a saved link from the old dashboard stands for now, or null when
 * the hash is not one. `#/next` and other preview addresses are not redirected. */
export function redirectHash(hash: string): string | null {
  const raw = hash.startsWith('#') && !hash.startsWith('#/') ? `#/${hash.slice(1)}` : hash
  if (raw === '#/title' || raw === '#/title/') return '#/films'
  if (raw.startsWith('#/title/')) {
    const tail = raw.slice('#/title/'.length)
    const path = decodeFilmPath(tail)
    return path === null ? `#/film/${tail}` : `#/film/${encodeURIComponent(path)}`
  }
  const path = raw.split('?')[0]
  if (path === '#/overview' || path === '#/overview/') return '#/'
  if (path === '#/library' || path === '#/library/') return '#/films'
  if (path === '#/jobs' || path === '#/jobs/' || path.startsWith('#/jobs/')) return '#/'
  if (path === '#/retained' || path === '#/retained/') return '#/originals'
  if (path === '#/config' || path === '#/config/') return '#/settings'
  return null
}

/** A file name that is not valid UTF-8 reaches the browser with lone
 * surrogates, which `encodeURIComponent` refuses. They travel behind a NUL,
 * which no path holds. */
export function filmHref(path: string): string {
  const safe = path.replace(/\p{Surrogate}/gu, (c) => `\0${c.charCodeAt(0).toString(16)}`)
  return `#/film/${encodeURIComponent(safe)}`
}

export function parseRoute(hash: string): Route {
  const rest = hash
    .split('?')[0]
    .replace(/^#/, '')
    .replace(/^\//, '')
    .replace(/\/$/, '')
  if (rest === '') return { page: 'overview' }
  const film = /^film\/(.+)$/.exec(rest)
  if (film) {
    const decoded = decodeFilmPath(film[1])
    if (decoded === null) return { page: 'invalid-link' }
    const path = decoded.replace(/\0([0-9a-f]{4})/g, (_, code) =>
      String.fromCharCode(parseInt(code, 16)),
    )
    return { page: 'film', path }
  }
  const known = PAGES.find((p) => p.page === rest)
  return known ? { page: known.page } : { page: 'unknown' }
}
