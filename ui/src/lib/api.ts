/** Typed client for the resident app's API. */

import { serverTime } from '../words'
import { isFailedOutcome, isStageRow } from './format'

export type JobState = 'queued' | 'running' | 'done' | 'failed' | 'cancelled' | 'interrupted'
export type JobKind = 'scan' | 'plan' | 'decision' | 'crf-search' | 'encode' | 'legacy'

export interface Job {
  id: number | null
  kind: JobKind
  payload: Record<string, unknown>
  state: JobState
  result: Record<string, unknown> | null
  error: string | null
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  /** the job list left `result` out of an older run (issue #799); the server
   * still sends the flag, while no page loads the omitted result */
  result_omitted?: boolean
}

/** One spelling per path of a library: two on Linux may differ in case only, a
 * drive's or a share's do not, and the root of either ends in a slash. */
export function pathKey(path: string): string {
  const key = path.replace(/[\\/]+/g, '/').replace(/\/$/, '')
  return /^([a-z]:|[\\/]{2})/i.test(path) ? key.toLowerCase() : key
}

/** Extract the movie targets a job operated on (multi-directory aware).
 * The payload form the UI submits is `path` = first target plus `paths`
 * = the remaining targets, so both keys union — preferring `paths` dropped
 * the first target of every multi-target batch (issue #100: the per-movie
 * history filter showed that movie "no jobs"). */
export function jobPaths(job: Job): string[] {
  const payload = job.payload as { paths?: string[]; path?: string }
  const resolved: string[] = []
  const seen = new Set<string>()
  for (const value of [payload.path, ...(payload.paths ?? [])]) {
    if (!value) continue
    const key = pathKey(value)
    if (seen.has(key)) continue
    seen.add(key)
    resolved.push(value)
  }
  return resolved
}

/** One per-movie entry inside a job's result payload (encode `outcomes`,
 * plan `plans`). */
export interface JobOutcome {
  /** the file name, for display. The entries of a job refused for a stale
   * output folder have the payload's target (a file or a folder) in full */
  movie: string
  /** the file's path, spelled as its library row's (issue #801). A result
   * stored before the server sent it has none; neither has the entry of a run
   * that names no file, or of a job refused for a stale output folder */
  path?: string
  state: string
  error?: string
  /** the server recorded a failure for the file: in deciding about it, in
   * encoding it, or a version that was not used */
  failure?: 'decision' | 'encode' | 'not_used'
  /** nothing was decided about the file, so its earlier failure stands */
  undecided?: boolean
  crf?: number | null
  vmaf?: number | null
  /** the sizes the server writes on an encode outcome (`jobs.py`); a
   * plan entry carries an estimate for an encoding plan and null for a skip,
   * and the measured tested size of a search skip in `tested_size` (issue
   * #946) */
  input_size?: number | null
  output_size?: number | null
  estimated_size?: number | null
  tested_size?: number | null
  saved_percent?: number | null
  reason?: string
}

/** Whether a path or a folder above it is in the set (both as `pathKey`). */
function isCovered(path: string, folders: ReadonlySet<string>): boolean {
  let folder = path
  while (folder !== '' && !folders.has(folder)) {
    folder = folder.slice(0, Math.max(folder.lastIndexOf('/'), 0))
  }
  return folders.has(folder)
}

/** The runs that failed as a whole and still need attention (issue #799): a
 * newer run of the same kind that finished or failed settles every folder it
 * covers (one that was stopped does not), and a folder the server does not watch
 * any more needs nobody. A stage row and a watcher's job name one file, whose
 * failure the server lists itself (`Snapshot.failures`). The jobs are newest
 * first. */
export function failedRuns(jobs: readonly Job[], roots: readonly string[]): Job[] {
  const watched = new Set(roots.map(pathKey))
  const settled = new Map<JobKind, Set<string>>()
  return jobs.filter((job) => {
    if (isStageRow(job) || job.payload.watcher != null) return false
    if (job.state !== 'failed' && job.state !== 'done') return false
    const newer = settled.get(job.kind) ?? new Set<string>()
    const folders = jobPaths(job).map(pathKey)
    const open = folders.some((folder) => isCovered(folder, watched) && !isCovered(folder, newer))
    for (const folder of folders) newer.add(folder)
    settled.set(job.kind, newer)
    return job.state === 'failed' && open
  })
}

/** A film's file name is the last part of its path, never the server's `name`
 * (DESIGN.md, "On every page"). */
export function fileName(path: string): string {
  const parts = path.includes('/') ? path.split('/') : path.split('\\')
  return parts[parts.length - 1] ?? ''
}

/** One item a finished scan, plan or encode run reported as failed, and that
 * no `failures` row or library row names (issue #966): a file, or a folder a
 * scan could not list (issue #1040). */
export interface JobFileFailure {
  /** stable within the run that reported it: job id and item */
  key: string
  /** the kind of run that reported it */
  kind: 'scan' | 'plan' | 'encode'
  /** the file's path, or the folder's path for a folder entry, as the run
   * reported it */
  path: string
  /** the file's name, or the folder's last part for a folder entry */
  movie: string
  /** the run's text for the file, as the server wrote it */
  error: string
  /** the run's text is the server's `db.unstorable_message` for the file */
  unstorable: boolean
  /** the run's text names a folder the walk could not list, not a file
   * (issue #1040) */
  folder: boolean
}

/** The server's reason for a path sqlite cannot hold (`db.UNSTORABLE_REASON`). */
export const UNSTORABLE_REASON =
  'the path is not valid UTF-8, so ShrinkRay cannot handle it; rename the file or folder to a valid UTF-8 name and run again'

const UNSTORABLE_SUFFIX = `': ${UNSTORABLE_REASON}`

/** The path in a server unstorable-path message (`db.unstorable_message`), or
 * null when the text is not one. */
export function unstorablePath(message: string): string | null {
  if (!message.startsWith("'") || !message.endsWith(UNSTORABLE_SUFFIX)) return null
  return message.slice(1, message.length - UNSTORABLE_SUFFIX.length)
}

const READING_PREFIX = 'A reading error occured in '
const READING_END = "'. Exception: "
const READING_SEP = "' at '"

/** The path a scan read-error message names (`engine/scan.py`). The name and
 * path may hold quotes or newlines: cut at the message's own markers, and of
 * the possible splits take the one a watched folder covers. */
function readingErrorPath(message: string, watched: ReadonlySet<string>): string {
  if (!message.startsWith(READING_PREFIX)) return ''
  const end = message.lastIndexOf(READING_END)
  if (end < READING_PREFIX.length) return ''
  const text = message.slice(READING_PREFIX.length, end)
  let path = ''
  for (let at = text.indexOf(READING_SEP); at >= 0; at = text.indexOf(READING_SEP, at + 1)) {
    path = text.slice(at + READING_SEP.length)
    if (isCovered(pathKey(path), watched)) break
  }
  return path
}

/** The server's unreadable-folder message (`engine/scan.py`, issue #935): a
 * folder the walk could not list, not a file. It becomes the same folder entry
 * as `status.unreadable_folders` when that list lacks the folder (issue #1040),
 * and never a per-file failure with film advice. The name may hold quotes or
 * escaped bytes; the message's own prefix and suffix identify it. Returns the
 * folder path the message names, or null when the text is not that message. */
const FOLDER_UNREADABLE_PREFIX = "Cannot list the folder '"
const FOLDER_UNREADABLE_SUFFIX =
  "': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it."

function folderUnreadablePath(message: string): string | null {
  if (
    message.length < FOLDER_UNREADABLE_PREFIX.length + FOLDER_UNREADABLE_SUFFIX.length ||
    !message.startsWith(FOLDER_UNREADABLE_PREFIX) ||
    !message.endsWith(FOLDER_UNREADABLE_SUFFIX)
  ) {
    return null
  }
  return message.slice(FOLDER_UNREADABLE_PREFIX.length, message.length - FOLDER_UNREADABLE_SUFFIX.length)
}

/** The scan message escapes control characters and line separators the way
 * `db.escaped_text` does (`db.py`), while `status.unreadable_folders` arrives
 * through `servable` with only lone surrogates escaped; escape the status path
 * the same way to match a folder named by a scan job (issue #1040). */
function escapedText(value: string): string {
  let out = ''
  for (const char of value) {
    const code = char.codePointAt(0)!
    if (code < 0x20 || (code >= 0x7f && code <= 0x9f)) {
      out += `\\x${code.toString(16).padStart(2, '0')}`
    } else if (code === 0x2028 || code === 0x2029 || (code >= 0xd800 && code <= 0xdfff)) {
      out += `\\u${code.toString(16).padStart(4, '0')}`
    } else {
      out += char
    }
  }
  return out
}

/** The file a scan message names: the server writes two forms, a read error
 * (`A reading error occured in '<name>' at '<path>'. Exception: ...`) and a
 * path sqlite cannot hold (`'<escaped path>': the path is not valid UTF-8...`).
 * The odd bytes of a file name arrive escaped by the server's `servable`. */
function scanErrorFile(
  message: string,
  watched: ReadonlySet<string>,
): { path: string; movie: string; unstorable: boolean } {
  const bad = unstorablePath(message)
  if (bad !== null) return { path: bad, movie: fileName(bad), unstorable: true }
  const path = readingErrorPath(message, watched)
  return { path, movie: fileName(path), unstorable: false }
}

type JobFileFailureFields = Pick<
  JobFileFailure,
  'path' | 'movie' | 'error' | 'unstorable' | 'folder'
>

/** The items a finished run's result reports failed (issue #966): a scan
 * writes `errors` strings, a plan `plans` and an encode `outcomes`. A plan or
 * encode result entry without a path names no file whose other rows can be
 * checked and is left out. A scan's unreadable-folder message names a folder,
 * not a file: it is left out when `status.unreadable_folders` already shows
 * that folder or when a watcher walk after the job's `finished_at` published
 * the list without it (`walked`), and otherwise appears once as a folder
 * failure (issue #1040). */
function jobFileFailures(
  job: Job,
  watched: ReadonlySet<string>,
  unreadable: ReadonlySet<string>,
  walked: number | null,
): JobFileFailureFields[] {
  const result = job.result as {
    errors?: unknown
    plans?: JobOutcome[]
    outcomes?: JobOutcome[]
  } | null
  if (!result) return []
  if (job.kind === 'scan') {
    if (!Array.isArray(result.errors)) return []
    const finished = serverTime(job.finished_at)
    return result.errors
      .filter((error): error is string => typeof error === 'string')
      .flatMap((error): JobFileFailureFields[] => {
        const folder = folderUnreadablePath(error)
        if (folder !== null) {
          if (unreadable.has(pathKey(escapedText(folder)))) return []
          if (walked !== null && finished !== null && walked > finished) return []
          return [{ path: folder, movie: fileName(folder), error, unstorable: false, folder: true }]
        }
        return [{ ...scanErrorFile(error, watched), error, folder: false }]
      })
  }
  if (job.kind !== 'plan' && job.kind !== 'encode') return []
  const list = job.kind === 'plan' ? result.plans : result.outcomes
  if (!Array.isArray(list)) return []
  return list.filter(isFailedOutcome).flatMap((outcome) => {
    if (!outcome.path) return []
    const error = outcome.error ?? ''
    return [
      {
        path: outcome.path,
        movie: fileName(outcome.path),
        error,
        unstorable: unstorablePath(error) !== null,
        folder: false,
      },
    ]
  })
}

/** The files and folders the newest finished (`done`) scan, plan or encode run
 * of each kind over a folder reports failed, when no `failures` row or library
 * row names them (issues #966, #1040). The jobs are newest first, like
 * `failedRuns`: a newer finished run of the same kind settles every item its
 * folders cover, and a newer finished scan settles them too, because a scan
 * reports every file it cannot read or hold and catalogues the rest. A scan
 * folder message is also settled by a watcher walk after the job's
 * `finished_at` that published `status.unreadable_folders` without the folder
 * (`unreadableFoldersAt`), so the fallback covers a stopped watcher and the
 * lag before its next walk. A run that failed as a whole has no per-file result
 * and reports its own row (`failedRuns`), and a run that was stopped reports
 * nothing; neither settles an item. A stage row and a watcher's job name one
 * file whose failure is the server's `failures` list, and an item reported by
 * more than one kind appears once, from the newest run that reported it. */
export function failedJobFiles(
  jobs: readonly Job[],
  roots: readonly string[],
  named: {
    failures: readonly { path: string }[]
    library: readonly { path: string }[]
    unreadableFolders?: readonly string[]
    unreadableFoldersAt?: string | null
  },
): JobFileFailure[] {
  const watched = new Set(roots.map(pathKey))
  const unreadable = new Set((named.unreadableFolders ?? []).map((folder) => pathKey(escapedText(folder))))
  const walked = serverTime(named.unreadableFoldersAt)
  const known = new Set([
    ...named.failures.map((failure) => pathKey(failure.path)),
    ...named.library.map((movie) => pathKey(movie.path)),
  ])
  const newerFolders = new Map<JobKind, Set<string>>()
  const scanned = new Set<string>()
  const found: JobFileFailure[] = []
  const seen = new Set<string>()
  for (const job of jobs) {
    if (isStageRow(job) || job.payload.watcher != null) continue
    if (job.kind !== 'scan' && job.kind !== 'plan' && job.kind !== 'encode') continue
    if (job.state !== 'done') continue
    const newer = newerFolders.get(job.kind) ?? new Set<string>()
    const folders = jobPaths(job).map(pathKey)
    const open = folders.some((folder) => isCovered(folder, watched) && !isCovered(folder, newer))
    if (open) {
      for (const failure of jobFileFailures(job, watched, unreadable, walked)) {
        const key = failure.path ? pathKey(failure.path) : `error:${failure.error}`
        if (seen.has(key)) continue
        if (failure.path) {
          if (!isCovered(key, watched) || isCovered(key, newer) || isCovered(key, scanned)) continue
          if (known.has(key)) continue
        } else if (!failure.error) {
          continue
        }
        seen.add(key)
        found.push({
          key: `${job.id ?? '?'}:${failure.path || failure.error}`,
          kind: job.kind,
          path: failure.path,
          movie: failure.movie,
          error: failure.error,
          unstorable: failure.unstorable,
          folder: failure.folder,
        })
      }
    }
    for (const folder of folders) newer.add(folder)
    newerFolders.set(job.kind, newer)
    if (job.kind === 'scan') {
      for (const folder of folders) scanned.add(folder)
    }
  }
  return found
}
/** The stage enum of the structured progress event (issue #631): kept in
 * sync with the server's job kinds of #602 plus the pipeline's own stages and
 * the pause hold. Mirrored from `engine/progress.py`. */
/** Where a probe/decision came from (the maintainer's 2026-11-14 cache-provenance
 * requirement, issue #631): a live measurement, a probe-cache replay, or a stored
 * plan. */
export type ProgressSource = 'measured' | 'cache' | 'plan'

export type ProgressStage =
  | 'scan'
  | 'decision'
  | 'bars'
  | 'samples'
  | 'crf-search'
  | 'encode'
  | 'verify'
  | 'swap'
  | 'paused'

/** The folder job's file counter; it merges, so an encode tick never erases it. */
export interface ProgressRun {
  done: number
  total: number | null
}

/** The running file's identity and stepper position. */
export interface ProgressFile {
  movie?: string
  path?: string
  stage?: ProgressStage
  step?: number | null
  steps?: number | null
}

/** One CRF probe: numeric crf/vmaf, its position and the search's known
 * step count (null when the remaining range is not knowable). */
export interface ProgressProbe {
  index: number | null
  count: number | null
  crf: number | null
  vmaf: number | null
  predicted_bytes: number | null
  passed: boolean | null
  /** the test piece at work at this CRF, from 1, and how many there are; on
   * the events sent while a probe runs */
  sample?: number
  samples?: number
  /** true when every sample came from probe_cache instead of being encoded now */
  cached?: boolean
  /** the original measurement time of a cached probe */
  measured_at?: string | null
}

/** The search's completion line. */
export interface ProgressChosen {
  crf: number | null
  vmaf: number | null
  predicted_bytes: number | null
  reason: string | null
  source?: ProgressSource
  measured_at?: string | null
}

/** HandBrake's own progress line: null when the line does not print a field. */
export interface ProgressEncode {
  percent: number | null
  fps: number | null
  avg_fps: number | null
  eta_seconds: number | null
}

/** One extracted sample; never in `run.done`/`run.total`. */
export interface ProgressSample {
  index: number
  count: number
}

/** One versioned structured progress event (`server/AGENTS.md`). `run` and
 * `file` are MERGING fields: each event updates only the keys it carries.
 * `stage_job_id` names the per-file stage row when one exists; the stage row's
 * own events keep their own job_id (#639). */
export interface ProgressData {
  v?: number
  stage?: ProgressStage
  stage_job_id?: number
  run?: ProgressRun
  file?: ProgressFile
  probe?: ProgressProbe
  /** the merged seed carries the probes measured so far (hello rebuild) */
  probes?: ProgressProbe[]
  target_vmaf?: number | null
  chosen?: ProgressChosen
  /** the stage result's provenance (measured | cache | plan) and its original
   * measurement time, when reused */
  source?: ProgressSource
  measured_at?: string | null
  encode?: ProgressEncode
  sample?: ProgressSample
  detail?: string
}

export interface EncodeInfo {
  preset: string | null
  crf: number | null
  vmaf: number | null
  input_size: number | null
  output_size: number | null
  saved_percent: number | null
  /** schema v5 benchmark metrics */
  encoder_preset?: string | null
  /** schema v11: the PROBE's speed preset (measurement, issue #22) */
  probe_encoder_preset?: string | null
  encode_seconds?: number | null
  probe_count?: number | null
  probe_seconds?: number | null
  tool_versions?: string | null
  /** schema v7 drift fields (null for pre-v7 rows); present in the
   * library list, snapshot and /api/movie alike since 3f77d08 */
  generation?: number | null
  input_bitrate?: number | null
  output_bitrate?: number | null
  /** what the artifact became (issue #625): 'applied' | 'discarded' | 'skipped'.
   * A discarded attempt keeps its measurements but reclaimed nothing. */
  outcome?: string
  outcome_reason?: string | null
  /** when the record was written, in the clock and format of a job's
   * `finished_at` */
  encoded_at?: string | null
  /** where the applied encode put the smaller version when that is not the
   * film's place (issue #925); null when it replaced the film, nothing was
   * applied or the row is too old to say. */
  output_elsewhere?: string | null
}

/** What is at a recorded path: the recorded file ("there", judged by its
 * size), another one, nothing, or null when the server cannot read it. */
export type FileState = 'there' | 'other' | 'gone' | null

/** One historical encode of a movie (GET /api/movie history entry).
 * The schema-v7 fields (generation, bitrates, chain links) make the row
 * a provenance-chain entry; bitrates are None for pre-v7 rows. */
export interface EncodeRecord extends EncodeInfo {
  /** the encodes row's primary key — the only safe each-key (timestamps
   * collide when two runs finish in the same second) */
  id?: number
  encoded_at: string | null
  input_bitrate?: number | null
  output_bitrate?: number | null
  generation?: number
  source_file?: string | null
  output_file?: string | null
  /** `output_file` on the disk now, asked only where it is not the film's
   * place (issue #925); null otherwise, or when it cannot be read */
  output_state?: FileState
  /** what the encode was made from and with (issue #804); null on a skip
   * record and where an older record does not say */
  source_codec?: string | null
  source_resolution?: [number, number] | null
  /** the quality target the encode was decided against */
  target_vmaf?: number | null
  /** the black bars the encode removed, [top, bottom, left, right] in pixels,
   * all zero when it removed none; null: not recorded */
  black_bars?: [number, number, number, number] | null
  /** the library file this row belongs to — chain rows may belong to the
   * parent encode's file, not the viewed one (schema v7 chain) */
  file_path?: string | null
  file_name?: string | null
}

export interface MovieDetail {
  file: Omit<Movie, 'encode' | 'reclaimed_bytes' | 'plan'> & {
    /** how many encodes made the file's content: 0 for a file ShrinkRay did
     * not make */
    generation?: number
    /** the file row's last scan timestamp (the film page's Technical details
     * and history); `first_seen` is when the film was first seen (when
     * catalogued, or earlier by the watcher while its copy was in progress,
     * issue #945) */
    scanned_at?: string | null
  }
  history: EncodeRecord[]
  /** the stored plan ("quicksave"): the prediction display's data —
   * what a future encode would do with this file. `stale` = the file's
   * mtime/size changed since the plan was probed. For a search that left the
   * film alone, `tested_size` is the tested output size it measured (or null
   * when unknown), never a prediction of a conversion (issue #946). For a
   * file ShrinkRay made, the search that led to it (issue #804): no estimate,
   * `stale` = the file on disk is no longer that conversion's output, and
   * `created_at` is the conversion record's time where the search kept none
   * of its own. */
  plan?: MoviePlan | null
}

/** One stored plan decision, as a library row carries it (GET /api/snapshot
 * and /api/library). */
export interface LibraryPlan {
  crf: number | null
  achieved_vmaf: number | null
  skipped_reason: string | null
  /** For a plan that encodes: the predicted output size. Null on every skip
   * (the tested size of a search skip is `tested_size`, issue #946). */
  estimated_size: number | null
  /** For a search skip that measured a size at a quality-passing CRF: the
   * tested output size in bytes; null on a plan that encodes and when unknown
   * (a gate skip, an unreachable search, an older record). */
  tested_size: number | null
  /** The black bars the test measured and would remove, [top, bottom, left,
   * right] in pixels; null when absent (no bars or not recorded). A
   * tested/would-crop result, never a record of what an encode did (that is
   * `movie.history[].black_bars`). */
  tested_black_bars: [number, number, number, number] | null
  created_at: string | null
  encoder: string | null
  encoder_preset: string | null
  target_vmaf: number | null
  /** the minimum-saving threshold the verdict was decided under
   * (`plans.min_saving_percent`, issue #316); null where the record does not
   * carry one (a file ShrinkRay made, the AV1 rule's plan) */
  min_saving_percent: number | null
  /** the scanned file is not the one the plan was probed on */
  stale: boolean
}

/** The plan of one title (GET /api/movie `plan` key): `stale` there is read
 * from the file on disk. */
export interface MoviePlan extends LibraryPlan {
  /** the plan was probed at this preset (a measurement setting, issue #22) */
  probe_encoder_preset?: string | null
  /** the persisted CRF -> VMAF trail (issue #631): one entry per probe the
   * search measured, in stored order. The search does not compute a predicted
   * size per probe, so the pairs carry only crf/vmaf (estimated_size is the
   * prediction of a plan that encodes; a skip's tested size is tested_size). */
  probes?: {
    crf: number
    vmaf: number
    measured_at?: string | null
    cached?: boolean
  }[]
  /** the target-unreachable skip's measured facts, built from `probes` (issue
   * #820): the probe with the highest recorded VMAF and its CRF; null for
   * every other plan */
  best_probe_vmaf?: number | null
  best_probe_crf?: number | null
  /** the HDR estimate bias note (issue #98): present only for HDR titles with
   * a live estimate — the prediction comes from easy-content probe windows */
  estimate_note?: string | null
}

export interface Movie {
  path: string
  name: string
  category: string
  duration: string | null
  codec: string | null
  resolution: [number, number] | null
  size: number | null
  /** The figure the dashboard's space story reads (issue #646): the true
   * per-title library delta for an in-place chain plus applied
   * output-directory/legacy rows' own savings, clamped at 0. The server applies
   * #625 (a discarded attempt reclaimed nothing) and #647 (a missing or restored
   * file reclaimed nothing); the dashboard never re-derives a single hop. */
  reclaimed_bytes: number
  hdr: boolean
  missing?: boolean
  missing_since?: string | null
  /** The last scan that saw this file (only `/api/movie`'s file payload
   * carries it today; the library list does not). The film page's Technical
   * details and history read it. */
  scanned_at?: string | null
  /** When the film was first seen (when catalogued, or earlier by the watcher
   * while its copy was in progress, issue #945), in UTC; null for a film
   * catalogued before the column existed (unknown, never a guess). */
  first_seen?: string | null
  encode: EncodeInfo | null
  /** The stored plan per title (issue #634), which a film's status reads.
   * Null when the title has no plan. */
  plan: LibraryPlan | null
}

export interface RetainedFile {
  source_path: string
  retained_path: string
  size_before: number
  size_after: number
  created_at: string
  /** false when the operator already deleted it: the row stays as the
   * record of what was swapped, the file itself is their business. null
   * when the server cannot read the path. */
  present: boolean | null
  /** the file at source_path: "there" has the size of the version made from
   * this original; "other" is another file, or one nothing ties to this
   * original (issue #925) */
  new_version?: FileState
  /** the original was put back at its source path (issue #776) */
  restored?: boolean
  /** an active kept-original record matches the restored bytes; false for a
   * hand restore or a record that no longer matches the file, so only `true`
   * may promise ShrinkRay leaves the film alone */
  kept?: boolean
  /** where the smaller version is kept aside as .shrinkray-previous, or null
   * when none is */
  aside_path?: string | null
  /** the bytes of the smaller version kept aside, or null when none is */
  aside_size?: number | null
}

/** Where the running run stands, counted in files (issue #922). The watcher
 * queues one job per file, and its jobs count as one run, which grows as it
 * finds files and counts each file once, and once more when it was replaced after its turn
 * began. The files still waiting after the one at work are `total - done - 1`. */
export interface RunPosition {
  /** the job at work, a `running` row of `Snapshot.jobs` */
  job_id: number
  /** files of the run finished before the one at work */
  done: number
  total: number
}

/** A file the watcher is waiting for because it is still being copied
 * (issue #945): it may have no library row yet, a stat-only row from a scan
 * that caught it unfinished, or a full row whose file is being replaced. The
 * copying stamp dates this copy; a library row's `first_seen` of `null` stays
 * unknown and is not filled from it. */
export interface CopyingFile {
  path: string
  /** when the watcher first saw this copy, in UTC */
  first_seen: string
}

export interface Status {
  /** files the watcher is waiting for because they are still being copied
   * (issue #945); empty when none. As of the watcher's last look: a path leaves
   * when the watcher has handled the settled file (its row is written, or it
   * skips or stalls it); a stat-only row from a scan leaves it listed. */
  copying?: CopyingFile[]
  /** when the watcher last went through every candidate of a pass without
   * being held back (issue #945), in UTC; null until it has */
  watcher_looked_at?: string | null
  /** null while no plan or encode job has a file at work: nothing runs, the
   * folder is scanned, or the job is still listing its files */
  run?: RunPosition | null
  /** whether the watcher has looked through every watched folder once since
   * the start; until then an empty library may only be one not yet listed. A
   * folder that cannot be read keeps it false. A file the watcher skips is not
   * in the library, so an empty one does not mean an empty folder */
  first_scan_done?: boolean
  /** the library folders the watcher could not list in its last look (issue
   * #935), sorted; empty when it can read all. Updated on every walk, also
   * after the first scan; a folder that cannot be read keeps `first_scan_done`
   * false until a pass gets through every folder */
  unreadable_folders?: string[]
  /** when the watcher last published `unreadable_folders` (on a full pass or
   * the held-back read-only walk), in UTC; null until a walk has run and while
   * the watcher is stopped (issue #1040) */
  unreadable_folders_at?: string | null
  watcher: 'running' | 'stopped'
  /** why the watcher did not start (issue #648): the refusal reason, null
   * while it runs. Stopped with null also means not started yet: at every
   * start the watcher waits for the interrupted-swap recovery walk (issue
   * #774); `starting` tells that window apart */
  watcher_error?: string | null
  /** the job worker's liveness (issue #649): "running" while the worker
   * thread is alive, "stopped" once it gave up on repeated failures - or,
   * with a null worker_error, not started yet: at every start the worker
   * waits for the interrupted-swap recovery walk (issue #774); `starting`
   * tells that window apart */
  worker?: 'running' | 'stopped'
  /** why the job worker gave up (issue #649): the last fatal error, null
   * while it works — the dashboard's top-priority attention item */
  worker_error?: string | null
  /** true while the boot's interrupted-swap recovery walk holds the worker
   * and the watcher back; false once both have had their first start (issue
   * #773). The Overview says "Starting" until it is done */
  starting?: boolean
  database: string
  /** the folders the server was started with */
  roots: string[]
  /** the resident app's own memory (MiB), self-measured every 5 min —
   * staying lean is a measured fact (4534e07); null when unmeasurable */
  rss_mib?: number | null
  /** the last real encodes by RECENCY, newest first (issue #631): no dashboard
   * page reads it today */
  recent_encodes?: { encode_seconds: number; input_size: number }[]
  /** why the config.json on disk is NOT in effect (an edit that failed to
   * parse or validate; the app keeps its previous settings), null when it is
   * — issue #247. Clears itself once the file is fixed. */
  config_error?: string | null
  /** why the resident app starts no new file — the operator paused it, or a
   * manual encode is running (issue #250) — null while it works normally.
   * Pausing happens in the terminal, never here: the dashboard only reports. */
  paused?: string | null
  /** what holds new files back (issue #921), null while nothing does: the
   * operator's pause, or a manual encode */
  paused_by?: 'operator' | 'manual_encode' | null
  /** since when, in UTC: the operator's flag was written, or the oldest manual
   * encode running now started. null while nothing is paused, or unknown */
  paused_since?: string | null
  /** the free bytes on the disk the watcher checks, sent only while it waits
   * for space there (issue #921): as of its last look, null otherwise, also
   * during a pause or outside the time window */
  space_wait_free_bytes?: number | null
  /** true when the server runs in a Docker or Podman container; else null,
   * never false: a missing marker is no proof that it does not */
  in_container?: boolean | null
  /** the daily encode window's state (issue #434): "open" or "closed" when
   * a window is configured, null when none is — resident automation holds
   * back new files while closed; the dashboard only reports. */
  encode_window?: string | null
  /** the host can open a file-manager window (false in a container) */
  reveal_available?: boolean
  /** the running ShrinkRay version (issue #924) */
  version?: string
  /** the folder holding the database, as the server sees it */
  data_folder?: string
  /** the folder conversions are written to ($SHRINKRAY_WATCH_OUTPUT); null:
   * they replace the film in place */
  output_folder?: string | null
}

export interface Config {
  /** app: how the resident app behaves on boot (issue #434): whether the
   * boot backlog scan runs, and the daily encode window (both keys set or
   * neither; empty strings = no window). The route serves the loader's
   * values, never schema defaults (issue #541). */
  app?: { auto_backlog?: boolean; encode_window_start?: string; encode_window_end?: string }
  /** why the config.json on disk is NOT in effect (issue #541): the loader
   * rejected the file and keeps the previous settings, which are the ones this
   * object carries. null when the file on disk IS what the engine runs. */
  config_error?: string | null
  codec?: { hdr?: { color_space?: string[]; color_transfer?: string[] } }
  /** file.output.separator is the canonical key ('seperator' was a deprecated
   * alias the server normalizes away — the dump never carries the typo) */
  file?: { extensions?: string[]; output?: { separator?: string } }
  ffmpeg?: { black_bars?: { MIN_WIDTH?: number; MIN_HEIGHT?: number }; crop_sample_count?: number }
  handbrake?: {
    preset?: string
    encoder?: string
    probe_encoder_preset?: string
    encoder_preset?: string
    max_threads?: number
    stall_minutes?: number
    audio_languages?: string[]
    subtitle_languages?: string[]
  }
  resources?: { idle_priority?: boolean }
  quality?: {
    target_vmaf?: number
    min_saving_percent?: number
    sample_every?: number
    sample_count?: number | null
    sample_seconds?: number
  }
  eligibility?: {
    min_source_height?: number
    min_source_width?: number
    min_source_size_gb?: number
    candidate_codecs?: string[]
  }
  language?: string
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...authHeaders(), ...(init?.headers ?? {}) },
  })
  if (!response.ok) {
    const detail = await response.text().catch(() => response.statusText)
    throw new Error(humanizeError(response.status, detail))
  }
  return response.json() as Promise<T>
}

/** The dashboard's bearer token (issue #36).
 *
 * Auth is opt-in on the server: with $SHRINKRAY_TOKEN set, every API route
 * requires the token. The dashboard document loads without it (issue #600),
 * and the operator pastes the token once — it is kept in localStorage so
 * the prompt appears once per browser, not per request.
 * With no token stored the header is omitted entirely, which is the
 * loopback development flow (the server does not ask for one). */
const TOKEN_KEY = 'shrinkray.token'
/** the token where the browser refused to store it */
let unstored: string | null = null

export function storedToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY) ?? unstored
  } catch {
    return unstored // private mode / storage disabled
  }
}

export function storeToken(token: string | null): void {
  unstored = null
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token)
    else localStorage.removeItem(TOKEN_KEY)
  } catch {
    // storage unavailable: the token lives for this page view only
    unstored = token
  }
}

function authHeaders(): Record<string, string> {
  const token = storedToken()
  return token ? { Authorization: `Bearer ${token}` } : {}
}

/** Raw error text → operator language. The audit trail keeps the raw
 * exception (diagnosis needs it); the surfaces that INTERRUPT (the red
 * strip) translate known cases into what happened and what to do.
 * Unknown text passes through untouched — never invented. */
const ERROR_TRANSLATIONS: [RegExp, (m: RegExpMatchArray) => string][] = [  [
    /API (\d+): [\s\S]*?"detail"\s*:\s*"((?:[^"\\]|\\.)*)"/,
    (m) => `${m[1]} — ${m[2].replace(/\\(.)/g, '$1')}`,
  ],
  [/API 503:/, () => 'the app is still starting — try again in a moment'],
  [
    /'(\w+)' object has no attribute '(\w+)'/,
    (m) => `a stored record is missing a field (${m[2]}) — likely a pre-v7 database row; rescan the title`,
  ],
  [
    /\[Errno 22\] Invalid argument/,
    () => 'a file could not be read (invalid path or unreadable source) — check the film page',
  ],
  [
    /\[Errno 2\] No such file or directory: '([^']+)'/,
    (m) => `file not found: ${m[1].split(/[\\/]/).pop()} — rescan the library`,
  ],
  [
    /\[WinError 32\] The process cannot access the file/,
    () => 'the file is locked by another program — close it and retry',
  ],
  [
    /HTTPConnectionPool|ReadTimeout|ConnectionError/,
    () => 'an external tool did not answer in time — retry; if it persists, check the tool install',
  ],
  [
    /interrupted by app restart/,
    () => 'the run was interrupted by an app restart',
  ],
]

export function humanizeError(status: number | null, raw: string): string {
  const text = stripErrorTelemetry(raw)
  for (const [pattern, say] of ERROR_TRANSLATIONS) {
    const m = text.match(pattern)
    if (m) return say(m)
  }
  if (status != null) return `API ${status}: ${text}`
  return text
}

/** Strips the noise that is not a diagnosis: ffmpeg/HandBrake banner
 * telemetry ("[11:59:15] Compile-time hardening features are enabled")
 * used to pass through and print AS the diagnosis (round-6 P2). Leading
 * `[HH:MM:SS]` timestamps are removed; known banner lines dropped; when
 * several lines remain, the last one wins (exceptions print last). */
export function stripErrorTelemetry(raw: string): string {
  const lines = raw
    .split(/[\r\n]+/)
    .map((l) => l.replace(/^\[\d{1,2}:\d{2}:\d{2}(\.\d+)?\]\s*/, '').trim())
    .filter(
      (l) =>
        l.length > 0 &&
        !/compile-time hardening/i.test(l) &&
        !/^ffmpeg version /i.test(l) &&
        !/^built with /i.test(l) &&
        !/^configuration: /i.test(l) &&
        !/^libav|^\s+libav/i.test(l) &&
        !/^handbrake/i.test(l) &&
        !/^press \[q\]/i.test(l)
    )
  if (lines.length === 0) return raw.trim()
  return lines[lines.length - 1]
}

/** Known collection ETags: kept across polls, sent as If-None-Match (a
 * comma list — standard syntax); an unchanged collection comes back as
 * null and the client keeps its copy (the poll becomes nearly free). */
let libraryEtag: string | null = null
let jobsEtag: string | null = null

/** A file whose last failure nothing has settled (issue #799). A new failure of
 * the file gets a new id. */
export interface FileFailure {
  id: number
  path: string
  error: string
  /** UTC, "2026-12-27 09:20:00"; null for a failure recorded before the server kept it. */
  failed_at: string | null
  /** null as `failed_at`. */
  kind: FailureKind | null
  /** The two sizes of "no_space", when the check before the encode measured
   * them; null for every other failure, also other "no_space" ones. */
  free_bytes: number | null
  needed_bytes: number | null
  /** The failure left the film's place empty. */
  path_empty: boolean
  /** Whether that place is empty now; null when `path_empty` is false or the
   * server cannot tell. */
  empty_now: boolean | null
}

export type FailureKind = 'failed' | 'no_space' | 'folder_unusable' | 'not_used' | 'swap_interrupted' | 'after_replace'

/** The files with an open failure: the ids of all of them, the newest first,
 * and the newest ones by name. */
export interface FileFailures {
  ids: number[]
  newest: FileFailure[]
}

export interface Snapshot {
  status: Status
  /** every running and queued job, and the recent finished ones: the only
   * place a poll lists the queue (issue #870). null when unchanged since the
   * last poll (client keeps its copy). */
  jobs: Job[] | null
  /** null together with `jobs`. */
  failures: FileFailures | null
  jobs_etag: string
  /** null when the library is unchanged (client keeps its copy). */
  library: Movie[] | null
  library_etag: string
}

export const api = {
  /** One round-trip for the whole poll: status + jobs + library, both
   * collections ETag-cached. */
  snapshot: async (): Promise<Snapshot> => {
    const tags = [libraryEtag, jobsEtag].filter((t) => t != null).join(', ')
    const response = await fetch('/api/snapshot', {
      headers: { ...authHeaders(), ...(tags ? { 'If-None-Match': tags } : {}) },
    })
    if (!response.ok) throw new Error(`API ${response.status}: snapshot`)
    const snap = (await response.json()) as Snapshot
    libraryEtag = snap.library_etag
    jobsEtag = snap.jobs_etag
    return snap
  },
  status: () => request<Status>('/api/status'),
  /** Fetches the library with ETag caching: returns null on 304 (unchanged). */
  libraryChanged: async (): Promise<Movie[] | null> => {
    const response = await fetch('/api/library', {
      headers: { ...authHeaders(), ...(libraryEtag ? { 'If-None-Match': libraryEtag } : {}) },
    })
    if (response.status === 304) return null
    if (!response.ok) throw new Error(`API ${response.status}: library`)
    libraryEtag = response.headers.get('ETag')
    return (await response.json()) as Movie[]
  },
  library: () => request<Movie[]>('/api/library'),
  /** The originals a swap retained (issue #35): what the operator may
   * delete themselves, in their own file manager. */
  retained: () => request<RetainedFile[]>('/api/retained'),
  jobs: (limit = 50) => request<Job[]>(`/api/jobs?limit=${limit}`),
  job: (id: number) => request<Job>(`/api/jobs/${id}`),
  /** One movie's full record: file facts + the encode history, complete
   * except that a file ShrinkRay made has no skips from after its conversion. */
  movie: (path: string) => {
    const params = new URLSearchParams({ path })
    return request<MovieDetail>(`/api/movie?${params}`)
  },
  config: () => request<Config>('/api/config'),
  reveal: (path: string) =>
    request<{ revealed: string }>('/api/reveal', { method: 'POST', body: JSON.stringify({ path }) }),
}
