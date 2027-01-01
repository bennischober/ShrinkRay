/** The errors of the specification: per film what happened, what it means for
 * the file and what to do (issues #764, #808). The server's own text is never
 * in these sentences; it stands under Technical details. */
import {
  failedJobFiles,
  failedRuns,
  type FileFailure,
  type Job,
  type JobFileFailure,
  jobPaths,
  type Movie,
  type RetainedFile,
  type Status,
} from './lib/api'
import { fileName, folderName, splitName } from './names'
import { clockTime, counted, fileSize, listed, quoted, serverTime } from './words'

/** What follows the three answers, in order. */
export type Extra =
  | { type: 'text'; text: string }
  | { type: 'command'; text: string }
  | { type: 'path'; path: string }
  | { type: 'originals' }

export interface ErrorEntry {
  key: string
  title: string
  /** the title without the film's name, for the film's own page */
  heading: string
  /** the film's name, the rest of the title; a failed run has none */
  name?: string
  answers: { label: string; text: string }[]
  extras: Extra[]
  /** the film "Show details" opens; null where there is no film page */
  path: string | null
  /** the server's text, under Technical details */
  details: string | null
}

export interface ErrorInput {
  status: Status
  failures: { ids: number[]; newest: FileFailure[] }
  library: Movie[]
  jobs: Job[]
  /** null while the list of originals is not loaded */
  originals: RetainedFile[] | null
}

const titled = (heading: string, name: string) => ({ heading, name, title: `${heading}: ${name}` })

const RESTART = 'docker restart shrinkray'
const AFTER_SPACE = 'Then restart ShrinkRay. It tries the film again; a film being converted starts over.'

const RUNS: Partial<Record<Job['kind'], { title: (folder: string) => string; error: string }>> = {
  scan: {
    title: (folder) => `Looking through ${folder} failed`,
    error: 'ShrinkRay could not finish looking through the folder. New films may be missing here.',
  },
  plan: {
    title: (folder) => `Testing the films in ${folder} failed`,
    error: 'The run ended before every film was tested.',
  },
  encode: {
    title: (folder) => `Converting the films in ${folder} failed`,
    error: 'The run ended before every film had its turn.',
  },
}

function answers(error: string, status: string, action: string) {
  return [
    { label: 'Error', text: error },
    { label: 'File status', text: status },
    { label: 'Action', text: action },
  ]
}

function runEntry(run: Job, container: boolean, folders: string): ErrorEntry {
  const title = RUNS[run.kind]?.title(listed(jobPaths(run)) || folders) ?? 'A run failed'
  return {
    key: `run ${run.id}`,
    title,
    heading: title,
    answers: answers(
      RUNS[run.kind]?.error ?? 'The run failed.',
      'Films it did not reach are unchanged.',
      'Look at the cause under Technical details, for example a folder that ShrinkRay may not write to. Once it is fixed, restart ShrinkRay; a film being converted starts over. If Settings says “After a restart: every unfinished film”, ShrinkRay then takes these films up again. If not, the run does not start again by itself.',
    ),
    extras: container ? [{ type: 'command', text: RESTART }] : [],
    path: null,
    details: run.error,
  }
}

/** "Free up disk space. 182 originals use 4.6 TB. …", without those that may
 * be the only copy. */
export function freeSpaceExtras(originals: RetainedFile[] | null): { action: string; extras: Extra[] } {
  const deletable = (originals ?? []).filter((o) => o.present === true && o.new_version === 'there')
  const total = fileSize(deletable.reduce((sum, o) => sum + o.size_before, 0))
  const list = deletable.length
    ? ` ${counted(deletable.length, 'original')} ${deletable.length === 1 ? 'uses' : 'use'} ${total}. The Originals page lists them, and you can delete them in your file manager.`
    : ''
  return { action: `Free up disk space.${list}`, extras: [{ type: 'originals' }] }
}

function spaceExtras(input: ErrorInput, container: boolean): { action: string; extras: Extra[] } {
  const { action, extras } = freeSpaceExtras(input.originals)
  extras.push({ type: 'text', text: AFTER_SPACE })
  if (container) extras.push({ type: 'command', text: RESTART })
  return { action, extras }
}

const AGAIN = 'ShrinkRay tries again when the file changes or after a restart.'
const FAILED_ACTION =
  'Look at the cause under Technical details first. If it is about the film itself, check that the film plays to the end, and replace it if it is damaged. ShrinkRay tries again when the file changes or after a restart.'
const JOB_NO_CHANGE = 'ShrinkRay did not change the file.'
const BACKLOG_RESTART =
  'If Settings says “After a restart: every unfinished film”, restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones. If it says “After a restart: only new and changed films”, open shrinkray setup in a terminal, turn on “Work the backlog on start”, save, then restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones.'
const JOB_FAILED_ACTION =
  `Look at the cause under Technical details first. If it is about the film itself, check that the film plays to the end, and replace it if it is damaged. ShrinkRay tries it again when the file changes. ${BACKLOG_RESTART} The error clears when a scan finishes without reporting the file.`
const UNSTORABLE_ERROR =
  'The file’s name or one of its folders is not valid UTF-8, so ShrinkRay cannot handle it.'
const UNSTORABLE_ACTION =
  `Rename the file or its folder to a valid UTF-8 name. ${BACKLOG_RESTART} The error clears when a scan finishes without reporting the file.`

const JOB_FAILURES: Record<
  'scan' | 'plan' | 'encode',
  { heading: string; error: string }
> = {
  scan: {
    heading: 'Could not read',
    error: 'ShrinkRay could not read the file, so it is not in your list.',
  },
  plan: { heading: 'Could not test', error: 'The file could not be tested.' },
  encode: { heading: 'Conversion failed', error: 'The file could not be converted.' },
}

const ODD_ESCAPE = /^\\ud[89a-f][0-9a-f]{2}/i
const ODD_ANYWHERE = /\\ud[89a-f][0-9a-f]{2}/i

/** The last part of an escaped path. A backslash that starts a `\udcXX`
 * escape of a lone surrogate is part of the name, not a separator. */
function lastSegment(path: string): string {
  let at = -1
  for (let i = 0; i < path.length; i += 1) {
    if (path[i] !== '/' && path[i] !== '\\') continue
    if (path[i] === '\\' && ODD_ESCAPE.test(path.slice(i))) continue
    at = i
  }
  return path.slice(at + 1)
}

function jobFailureEntry(failure: JobFileFailure, container: boolean): ErrorEntry {
  if (failure.folder) return unreadableEntry(failure.path, { container })
  const name = failure.movie ? splitName(failure.movie).head : ''
  const unstorable = failure.unstorable
  const said = JOB_FAILURES[failure.kind]
  let heading = said.heading
  if (unstorable) {
    heading = ODD_ANYWHERE.test(lastSegment(failure.path))
      ? 'File name not valid'
      : 'Folder name not valid'
  }
  const title = name ? `${heading}: ${name}` : heading
  return {
    key: `job ${failure.key}`,
    heading,
    ...(name ? { name } : {}),
    title,
    answers: unstorable
      ? answers(UNSTORABLE_ERROR, JOB_NO_CHANGE, UNSTORABLE_ACTION)
      : answers(said.error, JOB_NO_CHANGE, JOB_FAILED_ACTION),
    extras: container ? [{ type: 'command', text: RESTART }] : [],
    path: null,
    details: failure.error || null,
  }
}

/** Why a new version was not used, read from the server's text. */
export function notUsedReason(error: string): string {
  if (error.includes('the source changed during the encode'))
    return ' The film’s file changed while it was being converted.'
  if (subtitleFlags(error))
    return ' ShrinkRay could not keep the source’s subtitle default or forced flags.'
  if (error.includes('the encode failed verification'))
    return ' The new version did not pass the final check, for example because a sound or subtitle track is missing.'
  if (error.includes('the output is not smaller')) return ' The new version was not smaller.'
  if (noRoom(error))
    return ' There was not enough free space to put it in the film’s place. If ShrinkRay had to copy the new version beside the film, it needed room for the new version twice.'
  if (olderOriginal(error))
    return ' An older original is still beside the film, and ShrinkRay never overwrites an original.'
  return ''
}

const subtitleFlags = (error: string) => error.includes('output changed subtitle flags')
const restoreNoRoom = (error: string) =>
  subtitleFlags(error) && error.includes('not enough disk space')
const noRoom = (error: string) =>
  error.includes('could not stage the output next to the source') &&
  error.includes('No space left on device')
const olderOriginal = (error: string) =>
  error.includes('already exists; move or delete the retained original')

function emptyPlace(failure: FileFailure, name: string, container: boolean): ErrorEntry {
  const entry = {
    key: failure.path,
    path: failure.path,
    details: failure.error,
    extras: [] as Extra[],
  }
  if (failure.empty_now === false)
    return {
      ...entry,
      ...titled('Replacing did not finish', name),
      answers: answers(
        'ShrinkRay could not finish replacing the film and left its place empty for a while.',
        'A file is in the film’s place again. ShrinkRay cannot say whether it is the film as it was before.',
        'Check that the film plays to the end. If Technical details name an original or a copy, do not delete it before you have compared it with the film.',
      ),
    }
  const error = 'ShrinkRay was interrupted while replacing the film, or could not finish.'
  const staging = failure.error.includes('only a staging copy remains')
  if (failure.empty_now === null)
    return {
      ...entry,
      ...titled('Film may not be in its place', name),
      answers: answers(
        error,
        'ShrinkRay left the film’s place empty. It cannot see now whether the film or its original is there.',
        `${staging ? 'Do not delete a copy ending in .shrinkray-staging. ' : ''}Check that the film’s folder is there, and look in it for the film. Technical details say what stopped ShrinkRay and where the original was.`,
      ),
    }
  const title = titled('Film not in its place', name)
  if (staging)
    return {
      ...entry,
      ...title,
      answers: answers(
        error,
        'The film’s place is empty. Beside it is one copy, ending in .shrinkray-staging, which may be the only one.',
        'Do not delete that copy. Technical details say how to check it and put it back.',
      ),
    }
  const folder = quoted(folderName(failure.path))
  const command = container && folder
  return {
    ...entry,
    ...title,
    answers: answers(
      error,
      'The film’s place is empty. Its original is kept beside it.',
      command
        ? 'To put the original back, type this on your server:'
        : 'To put the original back, on the server, take .shrinkray-original off the end of its name.',
    ),
    extras: [
      ...(command
        ? [{ type: 'command', text: `docker exec shrinkray shrinkray retained recover --dir ${folder}` } as const]
        : []),
      {
        type: 'text',
        text: command
          ? 'If that does not help, Technical details say what stopped it and where the original is.'
          : 'Technical details say what stopped it and where the original is.',
      },
    ],
  }
}

function filmEntry(failure: FileFailure, input: ErrorInput): ErrorEntry {
  const container = input.status.in_container === true
  const name = splitName(fileName(failure.path)).head
  if (failure.path_empty) return emptyPlace(failure, name, container)
  const entry = { key: failure.path, path: failure.path, details: failure.error, extras: [] as Extra[] }
  switch (failure.kind) {
    case 'no_space': {
      const measured = failure.free_bytes !== null && failure.needed_bytes !== null
      const { action, extras } = spaceExtras(input, container)
      return {
        ...entry,
        ...titled('Not enough disk space', name),
        answers: answers(
          measured
            ? `${fileSize(failure.free_bytes!)} free, up to ${fileSize(failure.needed_bytes!)} needed.`
            : 'There is no free space left.',
          'Original unchanged.',
          action,
        ),
        extras,
      }
    }
    case 'folder_unusable':
      return {
        ...entry,
        ...titled('Folder not usable', name),
        answers: answers(
          'ShrinkRay could not use the folder it has to write to, so the conversion did not start.',
          'Original unchanged.',
          'Check that ShrinkRay may write to the folder named under Technical details. Then restart ShrinkRay. It tries the film again; a film being converted starts over.',
        ),
        extras: container ? [{ type: 'command', text: RESTART }] : [],
      }
    case 'not_used': {
      const said = `The conversion finished, but ShrinkRay did not use the new version.${notUsedReason(failure.error)}`
      const untouched = 'ShrinkRay did not touch the film and does not keep the new version.'
      const title = titled('New version not used', name)
      if (noRoom(failure.error) || restoreNoRoom(failure.error)) {
        const { action, extras } = spaceExtras(input, container)
        return { ...entry, ...title, answers: answers(said, untouched, action), extras }
      }
      if (subtitleFlags(failure.error)) {
        const extras: Extra[] = container ? [{ type: 'command', text: RESTART }] : []
        return {
          ...entry,
          ...title,
          answers: answers(
            said,
            untouched,
            'Look at the cause under Technical details. Until that cause is fixed, every try converts this film again without a result; after fixing it, restart ShrinkRay.',
          ),
          extras,
        }
      }
      if (olderOriginal(failure.error)) {
        const extras: Extra[] = [
          { type: 'path', path: `${failure.path}.shrinkray-original` },
          { type: 'text', text: 'Then restart ShrinkRay. It converts the film again; a film being converted starts over.' },
        ]
        if (container) extras.push({ type: 'command', text: RESTART })
        extras.push({ type: 'text', text: 'Until then, every restart converts this film again without a result.' })
        return {
          ...entry,
          ...title,
          answers: answers(
            said,
            untouched,
            'Move the older original to another folder. Do not delete it before you have compared it with the film: it may be the only copy of the earlier version.',
          ),
          extras,
        }
      }
      return { ...entry, ...title, answers: answers(said, untouched, AGAIN) }
    }
    case 'after_replace':
      return {
        ...entry,
        ...titled('Error after converting', name),
        answers: answers(
          'The conversion finished and the new version was saved. Then ShrinkRay reported an error.',
          'The film has been converted. If the new version took the original’s place, the original is kept beside it.',
          'Look at the cause under Technical details. Check that the film plays to the end, and do not delete its original before you have.',
        ),
      }
    default: {
      // only "failed" says that the file is as it was: an older record, or an
      // interrupted swap, proves nothing about it
      const all = answers('The file could not be converted.', 'Original unchanged.', FAILED_ACTION)
      return {
        ...entry,
        ...titled('Conversion failed', name),
        answers: failure.kind === 'failed' ? all : all.filter((a) => a.label !== 'File status'),
      }
    }
  }
}

const FOLDER_JOB_ACTION =
  "Check that the folder is there and that ShrinkRay may read it on the server. The error clears when ShrinkRay's next look through the folder can read it, or when a scan finishes without reporting the folder. If the watcher is stopped, restart ShrinkRay so it looks through the folder again. If Settings says “After a restart: every unfinished film”, a restart scans your folder again; if it says “After a restart: only new and changed films”, open shrinkray setup in a terminal, turn on “Work the backlog on start”, save, then restart ShrinkRay: it scans your folder again."

function unreadableEntry(folder: string, job: { container: boolean } | null = null): ErrorEntry {
  return {
    key: `folder ${folder}`,
    title: `Folder cannot be read: ${folder}`,
    heading: 'Folder cannot be read',
    name: folder,
    answers: answers(
      // prose, not a copied shell argument: quoted() returns null for the
      // server's escaped \udcXX bytes and shell-escapes an apostrophe; and a
      // path with its own apostrophe would end the prose quoting early
      folder.includes("'")
        ? `ShrinkRay cannot list the folder ${folder}.`
        : `ShrinkRay cannot list the folder '${folder}'.`,
      'What it holds is not in the list.',
      job
        ? FOLDER_JOB_ACTION
        : 'Check that the folder is there and that ShrinkRay may read it on the server.',
    ),
    extras: job?.container ? [{ type: 'command', text: RESTART }] : [],
    path: null,
    details: null,
  }
}

function missingEntry(movie: Movie, input: ErrorInput): ErrorEntry {
  const roots = input.status.roots ?? []
  const root = roots.find((r) => movie.path.startsWith(`${r.replace(/[\\/]$/, '')}/`)) ?? (listed(roots) || 'your folder')
  const since = serverTime(movie.missing_since)
  const extras: Extra[] = []
  const original = input.originals?.find((o) => o.source_path === movie.path && o.present === true)
  if (original) {
    // the film's page shows the way back, unless another file or the new
    // version is in the film's place
    const back = original.new_version !== 'other' && original.new_version !== 'there'
    extras.push({
      type: 'text',
      text: `Its original is still there and may be the only copy. Do not delete it. ${back ? 'The film’s page shows how to bring it back.' : 'The Originals page lists it.'}`,
    })
    if (!back) extras.push({ type: 'originals' })
  }
  return {
    key: movie.path,
    path: movie.path,
    details: null,
    ...titled('File missing', splitName(fileName(movie.path)).head),
    answers: answers(
      `File not found in ${root}${since === null ? '' : ` since ${clockTime(since)}`}.`,
      'Unknown. The file was moved, renamed or deleted outside ShrinkRay.',
      'If this was not intended, locate or restore the file on the server.',
    ),
    extras,
  }
}

/** The entry of one film's error, for its page. */
export function filmError(path: string, input: ErrorInput): ErrorEntry | undefined {
  return errorList({ ...input, jobs: [] }).entries.find((e) => e.key === path)
}

/** A version that was not used and left no open failure (a conversion started
 * by hand records none): the same words, from the record's reason. */
export function notUsed(path: string, reason: string, input: ErrorInput): { said: string; entry: ErrorEntry; again: boolean } {
  const entry = filmEntry(
    {
      id: 0,
      path,
      error: reason,
      failed_at: null,
      kind: 'not_used',
      free_bytes: null,
      needed_bytes: null,
      path_empty: false,
      empty_now: null,
    },
    input,
  )
  const [said, , action] = entry.answers.map((a) => a.text)
  return { said, entry, again: action === AGAIN }
}

/** The errors, a failed run first, and how many there are: only the newest
 * failures come with a path (issue #952), so the count can be the larger. */
export function errorList(input: ErrorInput): { entries: ErrorEntry[]; count: number; runs: number; unlisted: number } {
  const container = input.status.in_container === true
  const folders = listed(input.status.roots ?? []) || 'your folder'
  const runs = failedRuns(input.jobs, input.status.roots ?? [])
  const foldersUnreadable = input.status.unreadable_folders ?? []
  const films = new Map(input.library.map((m) => [m.path, m]))
  const failed = new Set(input.failures.newest.map((f) => f.path))
  const entries = runs.map((run) => runEntry(run, container, folders))
  for (const folder of foldersUnreadable) entries.push(unreadableEntry(folder))
  for (const failure of input.failures.newest) {
    const movie = films.get(failure.path)
    // one entry per film; an empty place was emptied by ShrinkRay, so it comes
    // before "File missing"
    const entry =
      movie?.missing && !failure.path_empty
        ? { ...missingEntry(movie, input), details: failure.error }
        : filmEntry(failure, input)
    // without a row there is no film page, so the server's text stays here
    entries.push(movie ? entry : { ...entry, path: null })
  }
  const jobFailures = failedJobFiles(input.jobs, input.status.roots ?? [], {
    failures: input.failures.newest,
    library: input.library,
    unreadableFolders: foldersUnreadable,
    unreadableFoldersAt: input.status.unreadable_folders_at ?? null,
  })
  for (const failure of jobFailures) entries.push(jobFailureEntry(failure, container))
  const unlisted = input.failures.ids.length - input.failures.newest.length
  let gone = 0
  for (const movie of input.library) {
    if (!movie.missing || failed.has(movie.path)) continue
    gone += 1
    entries.push(missingEntry(movie, input))
  }
  return {
    entries,
    runs: runs.length,
    unlisted: Math.max(0, unlisted),
    count:
      runs.length +
      foldersUnreadable.length +
      input.failures.ids.length +
      jobFailures.length +
      gone,
  }
}
