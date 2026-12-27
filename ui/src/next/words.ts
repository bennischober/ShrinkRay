/** The wording the new pages share (docs/dashboard-redesign/README.md). */

/** "today", "yesterday", then "19 Dec", and the clock time, both local. */
export function dayAndTime(at: number, now = Date.now()): { day: string; time: string } {
  const then = new Date(at)
  const midnight = (d: Date) => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate())
  const days = Math.round((midnight(new Date(now)) - midnight(then)) / 86_400_000)
  const day =
    days === 0
      ? 'today'
      : days === 1
        ? 'yesterday'
        : then.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })
  const time = then.toLocaleTimeString('en-GB', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
  return { day, time }
}

/** "/a", "/a and /b", "/a, /b and /c". */
export function listed(names: readonly string[]): string {
  if (names.length < 2) return names[0] ?? ''
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

/** A path as one shell argument, in single quotes, so that nothing in it runs.
 * Null for a name that is not valid UTF-8: a copied command would not name it.
 * The server sends such a byte as the text `\udcXX` (`servable`). */
export function quoted(path: string): string | null {
  if (/\\udc[89a-f][0-9a-f]/.test(path)) return null
  return `'${path.replaceAll("'", "'\\''")}'`
}

/** A size in decimal units: one decimal below 1 GB, whole below 1,000 GB, then
 * TB with one decimal. A no-break space keeps number and unit together. */
export function fileSize(bytes: number): string {
  const gb = bytes / 1e9
  const format = (value: number, digits: number) =>
    value.toLocaleString('en-US', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    })
  if (gb < 0.95) return `${format(gb, 1)}\u00a0GB`
  if (Math.round(gb) < 1000) return `${format(gb, 0)}\u00a0GB`
  return `${format(gb / 1000, 1)}\u00a0TB`
}
