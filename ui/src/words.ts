/** The wording the pages share (DESIGN.md). */

/** "today", "yesterday", then "19 Dec" (with the year when it is not this
 * year), and the clock time, both local. */
export function dayAndTime(at: number, now = Date.now()): { day: string; time: string } {
  const then = new Date(at)
  const midnight = (d: Date) => Date.UTC(d.getFullYear(), d.getMonth(), d.getDate())
  const days = Math.round((midnight(new Date(now)) - midnight(then)) / 86_400_000)
  const day =
    days === 0
      ? 'today'
      : days === 1
        ? 'yesterday'
        : then.toLocaleDateString(
            'en-GB',
            then.getFullYear() === new Date(now).getFullYear()
              ? { day: 'numeric', month: 'short' }
              : { day: 'numeric', month: 'short', year: 'numeric' },
          )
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

const formatSize = (value: number, digits: number) =>
  value.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })

/** A size in decimal units: MB with one decimal below 1 GB (a non-zero size
 * below 0.05 MB as "< 0.1 MB"), whole GB below 1,000 GB, then TB with one
 * decimal. A no-break space keeps number and unit together. */
export function fileSize(bytes: number): string {
  if (bytes < 1e9) {
    const mb = bytes / 1e6
    if (bytes > 0 && mb < 0.05) return '<\u00a00.1\u00a0MB'
    return `${formatSize(mb, 1)}\u00a0MB`
  }
  const gb = bytes / 1e9
  if (Math.round(gb) < 1000) return `${formatSize(gb, 0)}\u00a0GB`
  return `${formatSize(gb / 1000, 1)}\u00a0TB`
}

/** Free space for the "Disk almost full" line: the same units as `fileSize`,
 * rounded down so the line never reaches the 1.1 GB the watcher waits for,
 * and never zero for a non-zero amount. */
export function spaceLeft(bytes: number): string {
  if (bytes < 1e9) {
    const tenths = Math.floor(bytes / 1e5) / 10
    if (bytes > 0 && tenths === 0) return '<\u00a00.1\u00a0MB'
    return `${formatSize(tenths, 1)}\u00a0MB`
  }
  const gb = bytes / 1e9
  if (gb < 1000) return `${formatSize(Math.floor(gb), 0)}\u00a0GB`
  return `${formatSize(Math.floor(gb / 100) / 10, 1)}\u00a0TB`
}

/** A count with a thousands comma, and its noun. */
export function counted(n: number, one: string, many = `${one}s`): string {
  return `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`
}

/** A time of the server (UTC, "2026-12-27 09:20:00") in milliseconds, or null. */
export function serverTime(text: string | null | undefined): number | null {
  if (!text) return null
  const at = Date.parse(/Z|\+/.test(text) ? text : `${text.replace(' ', 'T')}Z`)
  return Number.isNaN(at) ? null : at
}

/** "today, 09:20", "25 Dec, 09:20". */
export function clockTime(at: number, now = Date.now()): string {
  const { day, time } = dayAndTime(at, now)
  return `${day}, ${time}`
}

/** "8 min 16 s", "1 h 58 min". */
export function length(seconds: number): string {
  const whole = Math.round(seconds)
  if (whole >= 3600) return `${Math.floor(whole / 3600)} h ${Math.floor((whole % 3600) / 60)} min`
  return `${Math.floor(whole / 60)} min ${whole % 60} s`
}

/** How long is left, as roughly as it is known. */
export function timeLeft(seconds: number): string {
  if (seconds >= 3570) return `About ${counted(Math.round(seconds / 3600), 'hour')} left`
  if (seconds >= 60) return `About ${counted(Math.round(seconds / 60), 'minute')} left`
  return 'Less than a minute left'
}

/** "6 hours 10 minutes", "54 minutes": how long something took. */
export function spoken(seconds: number): string {
  const minutes = Math.round(seconds / 60)
  if (minutes < 1) return 'less than a minute'
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return [hours ? counted(hours, 'hour') : '', rest ? counted(rest, 'minute') : ''].filter(Boolean).join(' ')
}

/** "today", "yesterday", "on 19 Dec". */
export function onDay(at: number, now = Date.now()): string {
  const { day } = dayAndTime(at, now)
  return day === 'today' || day === 'yesterday' ? day : `on ${day}`
}
