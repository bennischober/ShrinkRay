/** The new dashboard's addresses. Everything lives under `#/next` until it
 * replaces the current dashboard (issue #906). */
export type PageName = 'overview' | 'films' | 'originals' | 'settings'

export type Route =
  | { page: PageName }
  | { page: 'film'; path: string }
  | { page: 'unknown' }

export const PAGES: { page: PageName; label: string; href: string }[] = [
  { page: 'overview', label: 'Overview', href: '#/next' },
  { page: 'films', label: 'Films', href: '#/next/films' },
  { page: 'originals', label: 'Originals', href: '#/next/originals' },
  { page: 'settings', label: 'Settings', href: '#/next/settings' },
]

export function isNextHash(hash: string): boolean {
  return hash === '#/next' || hash.startsWith('#/next/')
}

/** A file name that is not valid UTF-8 reaches the browser with lone
 * surrogates, which `encodeURIComponent` refuses. They travel behind a NUL,
 * which no path holds. */
export function filmHref(path: string): string {
  const safe = path.replace(/\p{Surrogate}/gu, (c) => `\0${c.charCodeAt(0).toString(16)}`)
  return `#/next/film/${encodeURIComponent(safe)}`
}

export function parseRoute(hash: string): Route {
  const rest = hash.slice('#/next'.length).replace(/^\//, '')
  const film = /^film\/([^/]+)$/.exec(rest)
  if (film) {
    try {
      const path = decodeURIComponent(film[1]).replace(/\0([0-9a-f]{4})/g, (_, code) =>
        String.fromCharCode(parseInt(code, 16)),
      )
      return { page: 'film', path }
    } catch {
      return { page: 'unknown' } // a broken escape names no film
    }
  }
  const name = rest.replace(/\/$/, '') || 'overview'
  const known = PAGES.find((p) => p.page === name)
  return known ? { page: known.page } : { page: 'unknown' }
}
