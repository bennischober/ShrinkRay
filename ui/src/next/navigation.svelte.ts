/** Hash routing that keeps the operator's place (issues #768, #815, #816): a
 * page opens at its top with focus on its heading; going back restores the
 * scroll, the number of rows shown and the focused row. */
import { tick } from 'svelte'
import { isNextHash, parseRoute, type Route } from './route'

/** A list shows this many rows, and "Show 30 more" adds as many. */
export const PAGE_SIZE = 30

interface Place {
  y: number
  shown: number
  focus: string | null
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

export class Navigation {
  route = $state.raw<Route>(parseRoute(location.hash))
  shown = $state(PAGE_SIZE)
  private places = new Map<number, Place>()
  /** starts at the clock, so a reload cannot reuse an older entry's key */
  private lastKey = Date.now()
  private entry: Entry = { key: 0, from: null }

  /** Takes over the history; returns the stop. */
  start(): () => void {
    history.scrollRestoration = 'manual'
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

  /** The film page's "All films": back in history when the list is there. */
  allFilms(): void {
    if (this.entry.from === 'films') history.back()
    else this.go('#/next/films')
  }

  /** Escape on a film page: back to wherever it was opened from. */
  private close(): void {
    if (this.entry.from !== null) history.back()
    else this.go('#/next/films')
  }

  go(hash: string, focus?: string): void {
    if (hash === location.hash) {
      scrollTo(0, 0)
      return
    }
    this.remember(focus)
    this.entry = { key: ++this.lastKey, from: this.route.page }
    history.pushState(this.entry, '', hash)
    void this.show(null)
  }

  /** The current history entry's own state, or a new one for an entry the
   * browser made itself (the address bar, a reload of a fresh tab). */
  private adopt(): void {
    const state = history.state as Entry | null
    this.entry = typeof state?.key === 'number' ? state : { key: ++this.lastKey, from: null }
    history.replaceState(this.entry, '')
  }

  private remember(focus?: string): void {
    this.places.set(this.entry.key, {
      y: scrollY,
      shown: this.shown,
      focus: focus ?? (document.activeElement as HTMLElement | null)?.dataset.key ?? null,
    })
  }

  private click(e: MouseEvent): void {
    if (e.defaultPrevented || !isPlainClick(e)) return
    const link = (e.target as Element).closest<HTMLAnchorElement>('a[href^="#/next"]')
    if (!link) return
    e.preventDefault()
    this.go(link.getAttribute('href')!, link.dataset.key)
  }

  private popstate(): void {
    if (!isNextHash(location.hash)) return // main.ts reloads
    this.remember()
    this.adopt()
    void this.show(this.places.get(this.entry.key) ?? null)
  }

  private async show(place: Place | null): Promise<void> {
    this.route = parseRoute(location.hash)
    this.shown = place?.shown ?? PAGE_SIZE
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
      document.querySelector<HTMLElement>('main h1')?.focus({ preventScroll: true })
    }
  }
}
