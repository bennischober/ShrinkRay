/** Hash routing that keeps the operator's place (issues #768, #815, #816): a
 * page opens at its top with focus on its heading; going back restores the
 * scroll, the number of rows shown and the focused row. */
import { tick } from 'svelte'
import type { Filter } from './films'
import { parseRoute, redirectHash, type Route } from './route'

/** A list shows this many rows, and "Show 30 more" adds as many. */
export const PAGE_SIZE = 30

/** The session storage name of an entry's place, before the entry's key. */
const PLACE = 'shrinkray.place.'

interface Place {
  y: number
  shown: number
  focus: string | null
  /** the search and the filter of the Films list */
  query?: string
  filter?: Filter
}

/** What a history entry of this dashboard carries. */
interface Entry {
  key: number
  /** the page this entry was opened from, or null when opened by its address */
  from: Route['page'] | null
}

/** A click the page may answer itself. Any other button, or a held key, asks
 * the browser for something else, such as a new tab. */
export function isPlainClick(e: MouseEvent): boolean {
  return e.button === 0 && !(e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)
}

/** A saved address from before issue #906 leads to the page that took its
 * place, in the browser's own address too. */
function settleHash(): void {
  const target = redirectHash(location.hash)
  if (target !== null) history.replaceState(history.state, '', target)
}

export class Navigation {
  route = $state.raw<Route>((settleHash(), parseRoute(location.hash)))
  shown = $state(PAGE_SIZE)
  query = $state('')
  filter = $state<Filter>('all')
  private places = new Map<number, Place>()
  private listsThere = new Set<Route['page']>()
  /** a list's place that waits for the list: it has no rows to restore yet */
  private pending: Place | null = null
  /** starts at the clock, so a reload cannot reuse an older entry's key */
  private lastKey = Date.now()
  private entry: Entry = { key: 0, from: null }

  /** Takes over the history; returns the stop. */
  start(): () => void {
    history.scrollRestoration = 'manual'
    settleHash()
    this.adopt()
    const click = (e: MouseEvent) => this.click(e)
    const popstate = () => this.popstate()
    const keydown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented && this.route.page === 'film') this.close()
    }
    window.addEventListener('click', click)
    window.addEventListener('popstate', popstate)
    window.addEventListener('keydown', keydown)
    return () => {
      window.removeEventListener('click', click)
      window.removeEventListener('popstate', popstate)
      window.removeEventListener('keydown', keydown)
    }
  }

  /** A list has arrived, so a place that waited for it can be restored. */
  listArrived(page: 'films' | 'originals'): void {
    this.listsThere.add(page)
    if (this.route.page !== page) return
    const place = this.pending
    this.pending = null
    if (place) void this.restore(place)
  }

  /** A list is not there any more, so a place on it has to wait for it again. */
  listGone(page: 'originals'): void {
    this.listsThere.delete(page)
  }

  /** The film page's "All films": back in history when the list is there. */
  allFilms(): void {
    if (this.entry.from === 'films') history.back()
    else this.go('#/films')
  }

  /** Escape on a film page: back to wherever it was opened from. */
  private close(): void {
    if (this.entry.from !== null) history.back()
    else this.go('#/films')
  }

  /** A new search or filter shows its first rows. */
  search(query: string, filter: Filter): void {
    this.query = query
    this.filter = filter
    this.shown = PAGE_SIZE
  }

  go(hash: string, focus?: string, filter?: Filter): void {
    if (hash === location.hash) {
      scrollTo(0, 0)
      return
    }
    this.remember(focus)
    this.entry = { key: ++this.lastKey, from: this.route.page }
    history.pushState(this.entry, '', hash)
    void this.show(null)
    if (filter) this.filter = filter
  }

  /** The current history entry's own state, or a new one for an entry the
   * browser made itself (the address bar, a reload of a fresh tab). */
  private adopt(): void {
    const state = history.state as Entry | null
    this.entry = typeof state?.key === 'number' ? state : { key: ++this.lastKey, from: null }
    history.replaceState(this.entry, '')
  }

  /** A heading that appears, or replaces the one that had the focus, takes it.
   * The focus stays wherever else the operator has put it. */
  focusHeading(): void {
    if (document.activeElement === document.body) this.heading()
  }

  private heading(): void {
    document.querySelector<HTMLElement>('main h1')?.focus({ preventScroll: true })
  }

  /** Keeps the place of the entry that is being left, by a link or by the
   * browser's Back and Forward. Session storage holds it over a reload; where
   * the browser refuses storage, it lasts as long as the page. */
  private remember(focus?: string): void {
    // left again before its list arrived: the place is still the waiting one
    const place = this.pending ?? {
      y: scrollY,
      shown: this.shown,
      focus: focus ?? (document.activeElement as HTMLElement | null)?.dataset.key ?? null,
      query: this.query,
      filter: this.filter,
    }
    this.places.set(this.entry.key, place)
    try {
      sessionStorage.setItem(PLACE + this.entry.key, JSON.stringify(place))
    } catch {
      // storage blocked or full: `places` still has it
    }
  }

  private recall(key: number): Place | null {
    const place = this.places.get(key)
    if (place) return place
    try {
      return JSON.parse(sessionStorage.getItem(PLACE + key) ?? 'null') as Place | null
    } catch {
      return null // storage blocked: the page opens at its top
    }
  }

  private click(e: MouseEvent): void {
    if (e.defaultPrevented || !isPlainClick(e)) return
    const link = (e.target as Element).closest<HTMLAnchorElement>('a[href^="#/"]')
    if (!link) return
    e.preventDefault()
    this.go(link.getAttribute('href')!, link.dataset.key, link.dataset.filter as Filter | undefined)
  }

  private popstate(): void {
    settleHash()
    this.remember()
    this.adopt()
    void this.show(this.recall(this.entry.key))
  }

  private async show(place: Place | null): Promise<void> {
    this.route = parseRoute(location.hash)
    this.shown = place?.shown ?? PAGE_SIZE
    this.query = place?.query ?? ''
    this.filter = place?.filter ?? 'all'
    const { page } = this.route
    const waits = (page === 'films' || page === 'originals') && !this.listsThere.has(page)
    this.pending = waits ? place : null
    await this.restore(place)
  }

  private async restore(place: Place | null): Promise<void> {
    await tick()
    scrollTo(0, place?.y ?? 0)
    const row = place?.focus
      ? [...document.querySelectorAll<HTMLElement>('[data-key]')].find(
          (el) => el.dataset.key === place.focus,
        )
      : undefined
    if (row) {
      row.focus({ preventScroll: true })
      row.scrollIntoView({ block: 'nearest' })
    } else {
      this.heading()
    }
  }
}
