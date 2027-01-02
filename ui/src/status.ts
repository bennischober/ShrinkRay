/** What a film's row says about it (DESIGN.md,
 * "Films" and "Errors"): one place, so that a list and an error block cannot
 * tell two stories about one film. */
import type { Config, CopyingFile, FileFailure, Movie, MoviePlan } from './lib/api'
import { recordStands } from './lib/format'
import type { Work } from './state'
import { dayAndTime, fileSize, onDay, serverTime } from './words'

export interface Verdict {
  result: 'smaller' | 'left' | 'waiting'
  /** why a film was left alone */
  reason?: string | null
  /** when that was decided, as the server wrote it */
  at?: string | null
}

/** What was decided about a film: its last encode record, or the current plan
 * where that says more about the file (the specification's "Films"). While the
 * watcher is waiting for the film's file to finish being copied, the film is
 * waiting: an earlier result belongs to the file that is being replaced
 * (issue #945). */
export function verdict(movie: Movie, copying?: CopyingFile | null): Verdict {
  if (copying) return { result: 'waiting' }
  const { encode, plan } = movie
  if (encode?.outcome === 'discarded') return { result: 'waiting' }
  if (plan && !plan.stale && !recordStands(movie, plan))
    return plan.skipped_reason
      ? { result: 'left', reason: plan.skipped_reason, at: plan.created_at }
      : { result: 'waiting' }
  if (encode?.outcome === 'applied') return { result: 'smaller', at: encode.encoded_at }
  if (encode?.outcome === 'skipped')
    return { result: 'left', reason: encode.outcome_reason, at: encode.encoded_at }
  return { result: 'waiting' }
}

/** A film made smaller or left alone. */
export function finished(movie: Movie, copying?: CopyingFile | null): boolean {
  return verdict(movie, copying).result !== 'waiting'
}

/** The refusal floor below which no lower-target suggestion is offered (issue #820).
 * Mirrors `MIN_TARGET_VMAF` in src/shrinkray/config.py (#785); change both
 * together. */
const UNREACHABLE_SUGGESTION_FLOOR = 80

/** The largest one-decimal required quality strictly below `best`, or null
 * when the suggestion must be omitted (issue #820: only when the displayed
 * two-decimal score is above the floor). Clamped to the floor, like
 * `unreachable_example_target` in src/shrinkray/engine/search.py. */
export function lowerTargetExample(best: number): number | null {
  if (!(Math.round(best * 100) / 100 > UNREACHABLE_SUGGESTION_FLOOR)) return null
  return Math.max(
    UNREACHABLE_SUGGESTION_FLOOR,
    Math.floor((Math.round(best * 100) - 1) / 10) / 10,
  )
}

export interface ReasonWords {
  line: string
  sentence: string
  /** the lower-quality suggestion with the next step, only on an unstale
   * `target unreachable` skip above the floor (issue #820) */
  suggestion?: string
}

/** Why a film was left alone: the line of the lists and the sentence its page
 * adds (the specification's "Films"). Null for a reason this page does not
 * know: the server's text then stands under Technical details. `decidedSaving`
 * is the saving limit the plan was decided under, from the stored plan; without
 * one the configured limit stands in (issue #946). On an unstale
 * `target unreachable` skip the sentence adds the best test's measured quality
 * and, above the 80 floor, the lower required quality and next step that
 * would let ShrinkRay test whether the film can get smaller (issue #820). */
export function reasonWords(
  reason: string | null | undefined,
  config: Config | null,
  target?: number | null,
  plan?: Pick<MoviePlan, 'skipped_reason' | 'best_probe_vmaf' | 'stale'> | null,
  decidedSaving?: number | null,
): ReasonWords | null {
  const eligibility = config?.eligibility
  const usualLimit =
    (eligibility?.min_source_width ?? 1920) === 1920 &&
    (eligibility?.min_source_height ?? 1080) === 1080
  // the limit the plan was decided under, when it carries one (a stored plan);
  // the configured limit stands in without a plan or record (issue #946)
  const saving =
    decidedSaving != null && decidedSaving > 0
      ? decidedSaving
      : (config?.quality?.min_saving_percent ?? 15)
  const quality = target ?? config?.quality?.target_vmaf ?? 96
  const smaller: [string, string] = [
    'It would not get smaller',
    'A new version would be at least as big as this one.',
  ]
  const words: Record<string, [string, string]> = {
    'saving below minimum': [
      'It would not get enough smaller',
      `ShrinkRay replaces a film only when that saves at least ${saving}%.`,
    ],
    'size unmeasured': [
      'ShrinkRay could not measure how much of it is audio and subtitles',
      'Without that it cannot tell how much space a conversion would save, so it leaves the film alone. If the file is missing per-stream size or bitrate information, or its stream statistics tags are stale or inconsistent, remuxing it with a tool that writes stream statistics tags (for example mkvmerge) can make it measurable.',
    ],
    'no size gain': smaller,
    'output not smaller': smaller,
    'target unreachable': [
      'It can’t get smaller without visibly losing quality',
      `No setting reached the required quality of ${quality}.`,
    ],
    'hdr not supported': [
      'It is an HDR film, which ShrinkRay can’t handle yet',
      'ShrinkRay can’t measure the quality of an HDR film yet, so it leaves it alone.',
    ],
    'resolution too low': usualLimit
      ? [
          'Its resolution is below Full HD, so there is too little to gain',
          'Films like this have few pixels to save on.',
        ]
      : [
          'Its resolution is below the limit in your settings',
          'ShrinkRay leaves films below that resolution alone.',
        ],
    'source codec not a candidate': [
      'It uses a video format that ShrinkRay doesn’t convert',
      'It stays exactly as it is.',
    ],
    'already AV1 (the output format)': [
      'It is already in the modern format that ShrinkRay produces',
      'Converting it again would gain nothing.',
    ],
    'too short': ['It is too short', 'It is shorter than a minute and a half.'],
    'below min size': [
      'It is smaller than the limit in your settings',
      'ShrinkRay leaves films below that size alone.',
    ],
    'operator kept original': [
      'You kept the original',
      'ShrinkRay leaves the film alone until its bytes change.',
    ],
    'kept-original check failed': [
      'ShrinkRay couldn’t check the kept-original record',
      'ShrinkRay tries again if the file changes, after a restart with “Work the backlog on start” on, or when a new plan or encode job covers the film.',
    ],
  }
  const found = words[reason ?? '']
  if (!found) return null
  let sentence = found[1]
  let suggestion: string | undefined
  if (
    reason === 'target unreachable' &&
    plan?.skipped_reason === 'target unreachable' &&
    !plan.stale &&
    typeof plan.best_probe_vmaf === 'number'
  ) {
    const score = plan.best_probe_vmaf.toFixed(2)
    sentence += ` The best test reached quality ${score} out of 100, and no size was measured for that test.`
    const example = lowerTargetExample(plan.best_probe_vmaf)
    if (example !== null)
      suggestion =
        `A required quality below ${score} (for example ${example.toFixed(1)}) would let ShrinkRay test whether the film can get smaller; ` +
        'you can change the required quality in the terminal with shrinkray setup, then restart ShrinkRay with “Work the backlog on start” on.'
  }
  return suggestion === undefined ? { line: found[0], sentence } : { line: found[0], sentence, suggestion }
}

/** The line of the reason a film was left alone. */
export function leftAlone(reason: string | null | undefined, config: Config | null): string {
  const words = reasonWords(reason, config)
  return words ? `Left alone. ${words.line}.` : 'Left alone.'
}

/** A smaller version went to another folder, and the file under the film's name
 * is not the one it was made from. */
export function replacedSince(movie: Movie): boolean {
  const { encode, size } = movie
  return (
    encode?.outcome === 'applied' &&
    !!encode.output_elsewhere &&
    !!encode.input_size &&
    !!size &&
    size !== encode.input_size
  )
}

/** "Seen today at 10:04, " when the first sighting is known; empty otherwise
 * (issue #945: a film catalogued before the column is unknown, never a guess). */
export function seenPrefix(firstSeen: string | null | undefined, now: number): string {
  const at = serverTime(firstSeen)
  if (at === null) return ''
  const { day, time } = dayAndTime(at, now)
  const when = day === 'today' || day === 'yesterday' ? day : `on ${day}`
  return `Seen ${when} at ${time}, `
}

/** When the copy at this film's path was first seen (issue #945): the copying
 * stamp speaks for the copy in progress, not an older film's first sighting. A
 * library row's explicit null is unknown and is not filled from it; null means
 * no date. */
export function copyingSeen(movie: Movie, copying: CopyingFile): string | null {
  return movie.first_seen === null ? null : copying.first_seen
}

/** The line of a film the watcher is waiting for to finish copying. */
function copyingLine(movie: Movie, copying: CopyingFile, now: number): string {
  const seen = seenPrefix(copyingSeen(movie, copying), now)
  const tail = 'still being copied. Its turn comes once the copy is complete.'
  return seen ? `${seen}${tail}` : `Still being copied. Its turn comes once the copy is complete.`
}

/** "Made smaller yesterday, from 27 GB to 10 GB" or "Left alone. Reason." */
function resultLine(movie: Movie, config: Config | null, now: number, arrival: boolean): string {
  if (replacedSince(movie)) return 'Another file is here now'
  const { result, reason } = verdict(movie)
  if (result === 'left') return leftAlone(reason, config)
  if (result === 'waiting') {
    if (movie.encode?.outcome === 'discarded') return 'Conversion finished, new version not used'
    if (arrival) {
      const seen = seenPrefix(movie.first_seen, now)
      if (seen) return `${seen}waiting to be tested`
    }
    return 'Waiting to be tested'
  }
  const encode = movie.encode!
  const at = serverTime(encode.encoded_at)
  const sizes =
    encode.input_size && encode.output_size
      ? `, from ${fileSize(encode.input_size)} to ${fileSize(encode.output_size)}`
      : ''
  return `Made smaller${at === null ? '' : ` ${onDay(at, now)}`}${sizes}`
}

/** A failure that emptied the film's place. */
function emptyPlaceLine(failure: FileFailure): string {
  if (failure.empty_now === false) return 'Replacing did not finish'
  if (failure.empty_now === null) return 'Film may not be in its place'
  return failure.error.includes('only a staging copy remains')
    ? 'Film not in its place, one copy kept'
    : 'Film not in its place, original kept'
}

const FAILURE_LINES: Partial<Record<string, string>> = {
  after_replace: 'Error after converting',
  not_used: 'Conversion finished, new version not used',
  no_space: 'Not converted: not enough disk space',
  folder_unusable: 'Not converted: folder not usable',
}

export interface StatusContext {
  /** the film's open failure */
  failure?: FileFailure
  /** the film at work, when it is this one */
  work?: Work | null
  /** the watcher is waiting for this file because it is still being copied */
  copying?: CopyingFile | null
  /** the row of the Overview's "New in your folder" list: a waiting film there
   * says when it was first seen */
  arrival?: boolean
  config: Config | null
  now: number
}

/** The one status line of a film, in the lists and behind its page's box: the
 * first that fits, in the specification's order. */
export function statusLine(
  movie: Movie,
  { failure, work, copying, arrival = false, config, now }: StatusContext,
): string {
  if (work && work.path === movie.path) {
    if (work.phase === 'testing') return 'Being tested'
    const percent = work.phase === 'converting' ? work.view?.encode?.percent : null
    return percent == null ? 'Being converted' : `Being converted, ${Math.floor(percent)}% done`
  }
  if (failure?.path_empty) return emptyPlaceLine(failure)
  if (movie.missing) return 'File missing'
  if (copying) return copyingLine(movie, copying, now)
  if (failure) return FAILURE_LINES[failure.kind ?? ''] ?? 'Conversion failed'
  return resultLine(movie, config, now, arrival)
}
