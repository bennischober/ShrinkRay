/** What a film's row says about it (docs/dashboard-redesign/README.md,
 * "Films" and "Errors"): one place, so that a list and an error block cannot
 * tell two stories about one film. */
import type { Config, FileFailure, Movie } from '../lib/api'
import { dayAndTime, fileSize, serverTime } from './words'

/** A film made smaller or left alone, by its newest record. */
export function finished(movie: Movie): boolean {
  return movie.encode?.outcome === 'applied' || movie.encode?.outcome === 'skipped'
}

/** The line of the reason a film was left alone. An unknown reason says no
 * more than "Left alone."; the film's page has the server's text. */
export function leftAlone(reason: string | null | undefined, config: Config | null): string {
  const eligibility = config?.eligibility
  const usualLimit =
    (eligibility?.min_source_width ?? 1920) === 1920 &&
    (eligibility?.min_source_height ?? 1080) === 1080
  const lines: Record<string, string> = {
    'saving below minimum': 'It would not get enough smaller',
    'no size gain': 'It would not get smaller',
    'output not smaller': 'It would not get smaller',
    'target unreachable': 'It can’t get smaller without visibly losing quality',
    'hdr not supported': 'It is an HDR film, which ShrinkRay can’t handle yet',
    'resolution too low': usualLimit
      ? 'Its resolution is below Full HD, so there is too little to gain'
      : 'Its resolution is below the limit in your settings',
    'source codec not a candidate': 'It uses a video format that ShrinkRay doesn’t convert',
    'already AV1 (the output format)': 'It is already in the modern format that ShrinkRay produces',
    'too short': 'It is too short',
    'below min size': 'It is smaller than the limit in your settings',
  }
  const line = lines[reason ?? '']
  return line ? `Left alone. ${line}.` : 'Left alone.'
}

/** "Made smaller yesterday, from 27 GB to 10 GB" or "Left alone. Reason." */
export function resultLine(movie: Movie, config: Config | null, now: number): string {
  const encode = movie.encode
  if (encode?.outcome === 'skipped') return leftAlone(encode.outcome_reason, config)
  if (encode?.outcome !== 'applied') return 'Waiting to be tested'
  const at = serverTime(encode.encoded_at)
  let when = ''
  if (at !== null) {
    const { day } = dayAndTime(at, now)
    when = day === 'today' || day === 'yesterday' ? ` ${day}` : ` on ${day}`
  }
  const sizes =
    encode.input_size && encode.output_size
      ? `, from ${fileSize(encode.input_size)} to ${fileSize(encode.output_size)}`
      : ''
  return `Made smaller${when}${sizes}`
}

/** The status of a film that waits for its turn: what is wrong with it comes
 * first. */
export function waitingLine(movie: Movie, failure: FileFailure | undefined): string {
  if (movie.missing) return 'File missing'
  if (failure) return 'Conversion failed'
  return 'Waiting to be tested'
}
