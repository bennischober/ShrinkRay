/** The list of originals (`/api/retained`). It is kept here and not in the
 * page, so that going back to the page finds its rows at once. */
import { api, type RetainedFile } from '../lib/api'

export type Order = 'biggest' | 'oldest'

export class Originals {
  /** null until a load has answered, and again after one that failed: an old
   * or missing answer must never read as "none" */
  list = $state.raw<RetainedFile[] | null>(null)
  failed = $state(false)
  order = $state<Order>('biggest')
  private latest = 0
  /** whether the latest load still waits for its answer */
  private loading = false

  /** Forgets the list, for when it may be out of date as a whole. */
  forget(): void {
    this.list = null
    this.latest += 1
    this.loading = false
  }

  /** Loads again unless an answer is still awaited: a load supersedes the one
   * before, so asking again would discard every answer slower than the retry. */
  retry(): void {
    if (!this.loading) void this.load()
  }

  async load(): Promise<void> {
    const request = ++this.latest
    this.loading = true
    // "No originals" from before is not said again while the server is asked
    if (this.list?.length === 0) this.list = null
    try {
      const list = await api.retained()
      if (request !== this.latest) return
      this.list = list
      this.failed = false
    } catch (error) {
      if (request !== this.latest) return
      console.warn(error)
      this.list = null
      this.failed = true
    }
    this.loading = false
  }
}
