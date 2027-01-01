import type { JobOutcome, LibraryPlan, Movie } from './api'

const LOCALE = 'en-GB'

const MINUTE = 60
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

export function duration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '—'
  const total = Math.round(seconds)
  if (total < MINUTE) return `${total} s`
  if (total < HOUR) return `${Math.floor(total / MINUTE)} min`
  if (total < DAY) {
    const h = Math.floor(total / HOUR)
    const m = Math.floor((total % HOUR) / MINUTE)
    return m === 0 ? `${h} h` : `${h} h ${m} min`
  }
  const d = Math.floor(total / DAY)
  const h = Math.floor((total % DAY) / HOUR)
  return h === 0 ? `${d} d` : `${d} d ${h} h`
}

/** A clock-string duration as the engine stores it ("02:41:41") in
 * seconds; null when the string is not a clock time. */
export function durationFromClock(raw: string | null | undefined): number | null {
  if (!raw) return null
  const parts = raw.split(':').map(Number)
  if (parts.length !== 3 || parts.some(Number.isNaN)) return null
  return parts[0] * 3600 + parts[1] * 60 + parts[2]
}

function parseStored(iso: string): Date | null {
  const d = new Date(iso.endsWith('Z') || iso.includes('+') ? iso : iso + 'Z')
  return Number.isNaN(d.getTime()) ? null : d
}

function clock(date: Date): string {
  return date.toLocaleTimeString(LOCALE, {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

export function bytes(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n) || n <= 0) return '—'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let value = n
  let unit = 0
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024
    unit += 1
  }
  return unit === 0 ? `${value} B` : `${value.toFixed(2)} ${units[unit]}`
}

export function percent(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return `${value.toFixed(1)}%`
}

export function vmaf(score: number | null | undefined, target?: number | null): string {
  if (score == null) return '—'
  const rounded = Number(score.toFixed(1))
  if (target == null) return rounded.toFixed(1)
  if (score < target && rounded >= target) return (rounded - 0.1).toFixed(1)
  if (score > target && rounded <= target) return (rounded + 0.1).toFixed(1)
  return rounded.toFixed(1)
}

/** A frame rate as the engine reports it: one decimal, always labelled. */
export function fps(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return `${value.toFixed(1)} fps`
}

export function crf(value: number | null | undefined): string {
  return value == null ? '—' : String(value)
}

export function bitrate(kbps: number | null | undefined): string {
  if (kbps == null || !Number.isFinite(kbps) || kbps <= 0) return '—'
  return kbps >= 1000 ? `${(kbps / 1000).toFixed(1)} Mbps` : `${Math.round(kbps)} kb/s`
}

/** `finishes ≈ HH:MM` when more than 10 min are left (issue #631): the
 * wall time the operator can plan around, next to `about X left`. */
export function finishesAt(seconds: number | null | undefined, now: number): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 600) return ''
  const at = new Date(now + seconds * 1000)
  return `finishes ≈ ${clock(at)}`
}

/** A stored measurement time as the reused wording shows it: `14 Nov 08:12`.
 * SQLite writes `YYYY-MM-DD HH:MM:SS` in UTC; an already-ISO value is accepted. */
export function measuredAtLabel(value: string | null | undefined): string {
  if (!value) return 'unknown time'
  const iso = value.includes('T') ? value : `${value.replace(' ', 'T')}Z`
  const at = new Date(iso)
  if (Number.isNaN(at.getTime())) return value
  return at
    .toLocaleString('en-GB', {
      day: '2-digit',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    })
    .replace(',', '')
}

const REASON_WORDS: Record<string, string> = {
  'hdr not supported': 'HDR — not supported yet',
  'too short': 'Too short to be worth it',
  'resolution too low': 'Resolution below 1080p class',
  'below min size': 'Below the size floor',
  'already AV1 (the output format)': 'Already AV1 — the output format',
  'source codec not a candidate': 'Source codec not a candidate',
  'no size gain': 'No size gain',
  'target unreachable': 'Quality target unreachable',
  'saving below minimum': 'Predicted saving below the minimum',
  'size unmeasured': 'Size unmeasured',
  'output not smaller': 'Output not smaller',
  'operator kept original': 'You kept the original',
  'kept-original check failed': 'Could not check the kept original',
}

/** The screen wording for an engine skip/outcome reason. The completeness
 * witness's reasons (watch.py's "not complete: …" / "appears incomplete: …")
 * are already operator sentences, and an unknown reason keeps its own wording
 * — visible, never blank. */
export function reasonText(reason: string): string {
  return REASON_WORDS[reason] ?? reason
}

/** A per-file stage row is the running folder job's own work, not a job of
 * its own (issue #602): the folder job stays the runner and writes these rows
 * so the page can follow each stage. */
export function isStageRow(job: { payload?: unknown }): boolean {
  const p = job.payload as { pipeline?: unknown } | null
  return typeof p?.pipeline === 'string'
}

/** A job outcome that is work lost, not work done: a failed movie (an
 * encode outcome's `failed`, a plan entry's `error`), or a swap the operator
 * declined — which the server reports as `skipped` plus a decline error
 * (`src/shrinkray/server/jobs.py`). A busy or HDR skip is neither. One
 * definition, so no surface can disagree with another. */
export function isFailedOutcome(o: JobOutcome): boolean {
  return (
    o.state === 'failed' ||
    o.state === 'error' ||
    (o.state === 'skipped' && (o.error ?? '').includes('declined'))
  )
}

/** A stored timestamp in milliseconds; NaN when there is none, so that no
 * comparison with it holds. */
function storedMs(at: string | null | undefined): number {
  return (at ? parseStored(at)?.getTime() : undefined) ?? Number.NaN
}

/** Whether the last encode record says more about the file than its stored
 * plan. A plan stays stored after what was done with it, and a later run can
 * store it again without adding a record (issue #780). */
export function recordStands(movie: Movie, plan: LibraryPlan): boolean {
  const encode = movie.encode
  if (!encode) return false
  if (encode.outcome === 'skipped' || (encode.preset ?? '').startsWith('skipped')) {
    if (!(storedMs(plan.created_at) > storedMs(encode.encoded_at))) return true
    // a skip older than the reasons has none, as a plan to convert has none
    if (plan.skipped_reason != null && plan.skipped_reason === encode.outcome_reason) return true
    return encode.outcome_reason === 'output not smaller' && plan.crf === encode.crf
  }
  // a finished encode stands while the file is what it read or wrote
  return encode.input_size === movie.size || encode.output_size === movie.size
}
