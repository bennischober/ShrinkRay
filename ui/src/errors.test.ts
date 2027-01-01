/** The wording of an error follows what the server said about it, and never
 * says more (issues #764, #808). */
import { describe, expect, it } from 'vitest'
import type { FileFailure, Job, Movie, RetainedFile, Status } from './lib/api'
import { errorList } from './errors'

const path = '/media/A - 1080p.mkv'
const failure = (more: Partial<FileFailure> = {}): FileFailure => ({
  id: 1,
  path,
  error: 'raw text',
  failed_at: null,
  kind: 'failed',
  free_bytes: null,
  needed_bytes: null,
  path_empty: false,
  empty_now: null,
  ...more,
})
const movie = (more: Partial<Movie> = {}) => ({ path, missing: false, ...more }) as Movie

function list(
  newest: FileFailure[],
  {
    library = [movie()],
    originals = null as RetainedFile[] | null,
    container = true,
    jobs = [] as Job[],
  } = {},
) {
  const status = { roots: ['/media'], in_container: container ? true : null } as Status
  return errorList({ status, library, originals, jobs, failures: { ids: newest.map((f) => f.id), newest } })
}

const said = (entry: ReturnType<typeof list>['entries'][number]) =>
  [
    entry.title,
    ...entry.answers.map((a) => a.text),
    ...entry.extras.map((x) => ('text' in x ? x.text : 'path' in x ? x.path : x.type)),
  ].join(' | ')
const only = (more: Partial<FileFailure>, options = {}) => said(list([failure(more)], options).entries[0])

describe('errors', () => {
  it('says that a declined conversion left the film alone, and why', () => {
    expect(only({ kind: 'not_used', error: 'the swap was declined: the output is not smaller' })).toBe(
      'New version not used: A | The conversion finished, but ShrinkRay did not use the new version. The new version was not smaller. | ShrinkRay did not touch the film and does not keep the new version. | ShrinkRay tries again when the file changes or after a restart.',
    )
  })

  it('says when the subtitle flags could not be kept, and offers space when that was the cause', () => {
    const finding =
      'the swap was declined: the encode failed verification: output changed subtitle flags: track 1 (eng): forced 0->1 (cause: ffmpeg failed: boom)'
    const flags = only({ kind: 'not_used', error: finding })
    expect(flags).toContain('ShrinkRay could not keep the source’s subtitle default or forced flags.')
    expect(flags).toContain('every try converts this film again without a result')
    expect(flags).not.toContain('sound or subtitle track is missing')
    expect(flags).not.toContain('tries again when the file changes')
    const space = only({
      kind: 'not_used',
      error: `${finding.slice(0, finding.indexOf(' (cause:'))} (cause: not enough disk space: 1.0 GB needed)`,
    })
    expect(space).toContain('ShrinkRay could not keep the source’s subtitle default or forced flags.')
    expect(space).toContain('Free up disk space.')
    expect(space).toContain('Then restart ShrinkRay.')
    expect(space).not.toContain('tries again when the file changes')
  })

  it('gives the sizes of a full disk only where they were measured', () => {
    expect(only({ kind: 'no_space', free_bytes: 38e9, needed_bytes: 42e9 })).toContain('38\u00a0GB free, up to 42\u00a0GB needed.')
    const unmeasured = only({ kind: 'no_space' })
    expect(unmeasured).toContain('There is no free space left.')
    expect(unmeasured).toContain('docker restart shrinkray')
  })

  it('counts only originals that are not the only copy as deletable', () => {
    const original = (new_version: RetainedFile['new_version']) =>
      ({ present: true, size_before: 1e9, new_version }) as RetainedFile
    expect(only({ kind: 'no_space' }, { originals: [original('there'), original('gone')] })).toContain(
      '1 original uses 1\u00a0GB.',
    )
  })

  it('names the older original that stands in the way', () => {
    const text = only({ kind: 'not_used', error: 'x.shrinkray-original already exists; move or delete the retained original' })
    expect(text).toContain(`${path}.shrinkray-original`)
    expect(text).toContain('ShrinkRay did not touch the film and does not keep the new version.')
    expect(text).not.toContain('.shrinkray-staging')
    expect(text).not.toContain('tries again when the file changes')
  })

  it('says ShrinkRay needed room for the new version twice when it had to copy it beside the film', () => {
    const text = only({
      kind: 'not_used',
      error: 'the swap was declined: could not stage the output next to the source: [Errno 28] No space left on device',
    })
    expect(text).toContain(
      'If ShrinkRay had to copy the new version beside the film, it needed room for the new version twice.',
    )
    expect(text).toContain('ShrinkRay did not touch the film and does not keep the new version.')
  })

  it('never calls a film unchanged without the server saying so', () => {
    expect(only({ kind: null })).not.toContain('Original unchanged.')
    expect(only({ kind: 'swap_interrupted' })).not.toContain('Original unchanged.')
    expect(only({ path_empty: true, empty_now: true })).not.toContain('Original unchanged.')
  })

  it('offers the way back for an empty place, also over "File missing"', () => {
    const text = only(
      { path_empty: true, empty_now: true, kind: 'swap_interrupted' },
      { library: [movie({ missing: true })] },
    )
    expect(text).toContain('Film not in its place: A')
    expect(text).toContain("docker exec shrinkray shrinkray retained recover --dir '/media'")
    expect(only({ path_empty: true, empty_now: true }, { container: false })).toContain(
      'take .shrinkray-original off the end of its name.',
    )
  })

  it.each([
    [true, 'only a staging copy remains', 'Do not delete that copy.'],
    [null, 'x', 'It cannot see now whether'],
    [false, 'x', 'A file is in the film’s place again.'],
  ])('words an empty place that is %s now', (empty_now, error, expected) => {
    const text = only({ path_empty: true, empty_now, error })
    expect(text).toContain(expected)
    expect(text).not.toContain('retained recover')
  })

  it('has one entry for a film that failed and is missing', () => {
    const result = list([failure()], { library: [movie({ missing: true })] })
    expect(result.count).toBe(1)
    expect(result.entries.map((e) => e.title)).toEqual(['File missing: A'])
    // the server's text stays with the entry
    expect(result.entries[0].details).toBe('raw text')
  })

  it('sends a missing film with an original to its page, or to the Originals page', () => {
    const entry = (new_version: RetainedFile['new_version']) =>
      list([], {
        library: [movie({ missing: true })],
        originals: [{ source_path: path, present: true, new_version } as RetainedFile],
      }).entries[0]
    expect(said(entry('gone'))).toContain(
      'Its original is still there and may be the only copy. Do not delete it. The film’s page shows how to bring it back.',
    )
    expect(said(entry('gone'))).not.toContain('originals')
    // no way back is shown with another file, or the new version, in the place
    for (const state of ['other', 'there'] as const) {
      expect(said(entry(state))).toContain('Do not delete it. The Originals page lists it. | originals')
      expect(said(entry(state))).not.toContain('bring it back')
    }
  })

  it('counts the older failures it cannot name', () => {
    const status = { roots: ['/media'] } as Status
    const result = errorList({ status, library: [movie()], originals: null, jobs: [], failures: { ids: [1, 2, 3], newest: [failure()] } })
    expect([result.count, result.unlisted]).toEqual([3, 2])
  })

  it('keeps the text where there is no film page', () => {
    expect(list([failure()], { library: [] }).entries[0]).toMatchObject({ path: null, details: 'raw text' })
    expect(list([failure()]).entries[0]).toMatchObject({ path, details: 'raw text' })
  })

  const job = (more: Partial<Job> = {}): Job => ({
    id: 1,
    kind: 'encode',
    payload: { paths: ['/media'] },
    state: 'done',
    result: null,
    error: null,
    ...more,
  })
  const odd = '/media/caf\\udce9.mkv'
  const oddMessage = `'${odd}': the path is not valid UTF-8, so ShrinkRay cannot handle it; rename the file or folder to a valid UTF-8 name and run again`

  it('shows a file a finished run reports failed when no failure or library row names it (issue #966)', () => {
    const result = list([], {
      library: [],
      jobs: [
        job({
          result: {
            outcomes: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'failed', error: oddMessage }],
          },
        }),
      ],
    })
    expect(result.count).toBe(1)
    expect(result.entries).toHaveLength(1)
    expect(result.entries[0]).toMatchObject({ path: null, details: oddMessage })
    expect(said(result.entries[0])).toContain('File name not valid: caf\\udce9')
    expect(said(result.entries[0])).toContain(
      'The file’s name or one of its folders is not valid UTF-8, so ShrinkRay cannot handle it.',
    )
    expect(said(result.entries[0])).toContain(
      'Rename the file or its folder to a valid UTF-8 name. If Settings says “After a restart: every unfinished film”, restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones. If it says “After a restart: only new and changed films”, open shrinkray setup in a terminal, turn on “Work the backlog on start”, save, then restart ShrinkRay: it scans your folder again, tests the films and converts the unfinished ones. The error clears when a scan finishes without reporting the file.',
    )
    expect(said(result.entries[0])).toContain('ShrinkRay did not change the file.')
    expect(said(result.entries[0])).not.toContain('It is still in your folder')
    expect(said(result.entries[0])).toContain('docker restart shrinkray')
  })

  it('offers docker restart shrinkray in a container for a failed file a run reports', () => {
    const outcome = { movie: 'A - 1080p.mkv', path, state: 'failed', error: 'boom' }
    const jobs = [job({ result: { outcomes: [outcome] } })]
    const inside = list([], { library: [], jobs }).entries[0]
    expect(inside.extras).toEqual([{ type: 'command', text: 'docker restart shrinkray' }])
    const outside = list([], { library: [], jobs, container: false }).entries[0]
    expect(outside.extras).toEqual([])
    const unstorableJob = job({
      result: { outcomes: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'failed', error: oddMessage }] },
    })
    const unstorableOutside = list([], { library: [], jobs: [unstorableJob], container: false }).entries[0]
    expect(unstorableOutside.extras).toEqual([])
  })

  it('keeps the error when the backlog is off and the renamed file has no newer run, and tells how to start a scan', () => {
    const oldJob = job({
      id: 1,
      result: {
        outcomes: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'failed', error: oddMessage }],
      },
    })
    // renamed and restarted with app.auto_backlog off: the library has the new
    // name, no newer job ran, so the old entry stays and the action says how to
    // make a scan run
    const kept = list([], { library: [movie({ path: '/media/cafe.mkv' })], jobs: [oldJob] })
    expect(kept.count).toBe(1)
    const action = kept.entries[0].answers.find((a) => a.label === 'Action')!.text
    expect(action).toContain('open shrinkray setup in a terminal')
    expect(action).toContain('“Work the backlog on start”')
    expect(action).toContain('save, then restart ShrinkRay')
    expect(action).toContain('“After a restart: every unfinished film”')
    expect(action).toContain('scans your folder again, tests the films and converts the unfinished ones')
    // a newer finished scan over the folder clears it
    const scan = job({ id: 2, kind: 'scan', payload: { paths: ['/media'] }, result: { errors: [] } })
    expect(list([], { library: [movie({ path: '/media/cafe.mkv' })], jobs: [scan, oldJob] })).toMatchObject({
      count: 0,
      entries: [],
    })
  })

  it('blames the folder when only a folder in the path is not valid UTF-8', () => {
    const folder = '/media/bad\\udce9 folder/Folder Film (2003).mkv'
    const message = `'${folder}': the path is not valid UTF-8, so ShrinkRay cannot handle it; rename the file or folder to a valid UTF-8 name and run again`
    const entry = list([], {
      library: [],
      jobs: [
        job({
          result: {
            outcomes: [{ movie: 'Folder Film (2003).mkv', path: folder, state: 'failed', error: message }],
          },
        }),
      ],
    }).entries[0]
    expect(entry.title).toBe('Folder name not valid: Folder Film (2003).mkv')
    expect(said(entry)).toContain(
      'The file’s name or one of its folders is not valid UTF-8, so ShrinkRay cannot handle it.',
    )
    expect(said(entry)).toContain('Rename the file or its folder to a valid UTF-8 name')
  })

  it('shows a scan error by its name and what to do', () => {
    const read = list([], {
      library: [],
      jobs: [
        job({
          kind: 'scan',
          result: {
            movies: 0,
            categories: 0,
            errors: ["A reading error occured in 'x' at '/media/x.mkv'. Exception: boom"],
            cancelled: false,
          },
        }),
      ],
    })
    expect(read.count).toBe(1)
    expect(said(read.entries[0])).toContain('Could not read: x.mkv')
    expect(said(read.entries[0])).toContain('ShrinkRay could not read the file, so it is not in your list.')
    expect(said(read.entries[0])).toContain('ShrinkRay did not change the file.')
    expect(said(read.entries[0])).toContain('open shrinkray setup in a terminal')
    expect(said(read.entries[0])).toContain('“Work the backlog on start”')
    expect(read.entries[0].details).toContain('boom')
    expect(
      list([], {
        library: [],
        jobs: [job({ kind: 'scan', result: { errors: [oddMessage] } })],
      }).entries[0].title,
    ).toBe('File name not valid: caf\\udce9.mkv')
  })

  it('does not call a read error of a valid name "File name not valid"', () => {
    const named = list([], {
      library: [],
      jobs: [
        job({
          kind: 'scan',
          result: {
            errors: [
              "A reading error occured in 'not valid UTF-8' at '/media/not valid UTF-8.mkv'. Exception: boom",
            ],
          },
        }),
      ],
    }).entries[0]
    expect(named.title).toBe('Could not read: not valid UTF-8.mkv')
    expect(said(named)).toContain('ShrinkRay could not read the file, so it is not in your list.')
    expect(named.details).toContain('boom')
  })

  it('does not double a file a failure or library row already names', () => {
    const outcome = { movie: 'A - 1080p.mkv', path, state: 'failed', error: 'boom' }
    const withJob = (library: Movie[], newest: FileFailure[]) =>
      list(newest, { library, jobs: [job({ result: { outcomes: [outcome] } })] })
    expect(withJob([movie()], [])).toMatchObject({ count: 0, entries: [] })
    const failureRow = withJob([], [failure({ path })])
    expect(failureRow.count).toBe(1)
    expect(failureRow.entries.map((e) => e.title)).toEqual(['Conversion failed: A'])
    expect(withJob([], [])).toMatchObject({ count: 1 })
  })

  it('settles a run-reported file when a newer run of its kind or a finished scan reports none', () => {
    const older = job({
      id: 1,
      result: {
        outcomes: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'failed', error: oddMessage }],
      },
    })
    const clean = job({
      id: 2,
      result: {
        outcomes: [{ movie: 'other.mkv', path: '/media/other.mkv', state: 'encoded' }],
      },
    })
    expect(list([], { library: [], jobs: [clean, older] })).toMatchObject({ count: 0, entries: [] })
    // a stopped newer run settles nothing
    const stopped = job({ id: 2, state: 'cancelled', result: { outcomes: [] } })
    expect(list([], { library: [], jobs: [stopped, older] }).count).toBe(1)
    // a newer finished scan settles the old file; a failed scan does not
    const scan = job({ id: 2, kind: 'scan', payload: { paths: ['/media'] }, result: { errors: [] } })
    expect(list([], { library: [], jobs: [scan, older] })).toMatchObject({ count: 0, entries: [] })
    const failedScan = { ...scan, state: 'failed' as const, result: null, error: 'mount gone' }
    const afterFailed = list([], { library: [], jobs: [failedScan, older] })
    expect(afterFailed.entries.map((e) => e.title)).toContain('File name not valid: caf\\udce9.mkv')
    // nor does a failed scan settle an older scan's file
    const olderScan = job({
      id: 3,
      kind: 'scan',
      payload: { paths: ['/media'] },
      result: { errors: [oddMessage] },
    })
    const afterFailedSameKind = list([], { library: [], jobs: [failedScan, olderScan] })
    expect(afterFailedSameKind.entries.map((e) => e.title)).toContain('File name not valid: caf\\udce9.mkv')
    expect(afterFailedSameKind.entries.map((e) => e.key)).toContain('run 2')
  })

  it('keeps failed runs first and counts run-reported files with the failures', () => {
    const run = job({ id: 3, kind: 'scan', state: 'failed', result: null, error: 'the mount went away' })
    const oddJob = job({
      id: 4,
      result: {
        outcomes: [{ movie: 'caf\\udce9.mkv', path: odd, state: 'failed', error: oddMessage }],
      },
    })
    const result = list([failure()], { library: [], jobs: [oddJob, run] })
    expect(result.count).toBe(3)
    expect(result.entries.map((e) => e.key)).toEqual(['run 3', path, `job 4:${odd}`])
  })

  it('names a folder the watcher could not list', () => {
    const status = { roots: ['/media'], unreadable_folders: ['/media/Movies'] } as Status
    const result = errorList({
      status,
      library: [],
      originals: null,
      jobs: [],
      failures: { ids: [], newest: [] },
    })
    expect(result.count).toBe(1)
    expect(said(result.entries[0])).toBe(
      "Folder cannot be read: /media/Movies | ShrinkRay cannot list the folder '/media/Movies'. | What it holds is not in the list. | Check that the folder is there and that ShrinkRay may read it on the server.",
    )
    expect(result.entries[0]).toMatchObject({ path: null, details: null })
  })

  it('names a folder with an apostrophe or escaped bytes as the server sent it', () => {
    const status = {
      roots: ['/media'],
      unreadable_folders: ["/media/Bob's Movies", '/media/Bad\\udcff'],
    } as Status
    const result = errorList({
      status,
      library: [],
      originals: null,
      jobs: [],
      failures: { ids: [], newest: [] },
    })
    expect(result.count).toBe(2)
    expect(said(result.entries.find((entry) => entry.name === "/media/Bob's Movies")!)).toBe(
      "Folder cannot be read: /media/Bob's Movies | ShrinkRay cannot list the folder /media/Bob's Movies. | What it holds is not in the list. | Check that the folder is there and that ShrinkRay may read it on the server.",
    )
    expect(said(result.entries.find((entry) => entry.name === '/media/Bad\\udcff')!)).toBe(
      "Folder cannot be read: /media/Bad\\udcff | ShrinkRay cannot list the folder '/media/Bad\\udcff'. | What it holds is not in the list. | Check that the folder is there and that ShrinkRay may read it on the server.",
    )
  })

  it('shows an unreadable folder once, not also as a scan job file failure', () => {
    const folder = '/media/Movies'
    const folderMessage = `Cannot list the folder '${folder}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`
    const status = { roots: ['/media'], unreadable_folders: [folder] } as Status
    const result = errorList({
      status,
      library: [],
      originals: null,
      jobs: [
        job({
          id: 4,
          kind: 'scan',
          payload: { paths: ['/media'] },
          result: { errors: [folderMessage] },
        }),
      ],
      failures: { ids: [], newest: [] },
    })
    expect(result.count).toBe(1)
    expect(result.entries).toHaveLength(1)
    expect(result.entries[0].title).toBe('Folder cannot be read: /media/Movies')
    expect(said(result.entries[0])).not.toContain('damaged')
    expect(result.entries.map((e) => e.title)).not.toContain('Could not read')
  })

  const folderAction =
    'Check that the folder is there and that ShrinkRay may read it on the server. The error clears when ShrinkRay’s next look through the folder can read it, or when a scan finishes without reporting the folder. If the watcher is stopped, restart ShrinkRay so it looks through the folder again.'
  const folderMessage = (folder: string) =>
    `Cannot list the folder '${folder}': what it holds is unknown => check that it is there and that ShrinkRay may enter and read it.`

  it('shows a scan job folder error when status does not list the folder, and says how it clears', () => {
    const folder = '/media/Movies'
    const status = { roots: ['/media'], unreadable_folders: [] as string[] } as Status
    const result = errorList({
      status,
      library: [],
      originals: null,
      jobs: [
        job({
          id: 4,
          kind: 'scan',
          payload: { paths: ['/media'] },
          result: { errors: [folderMessage(folder)] },
        }),
      ],
      failures: { ids: [], newest: [] },
    })
    expect(result.count).toBe(1)
    expect(result.entries).toHaveLength(1)
    expect(said(result.entries[0])).toBe(
      `Folder cannot be read: /media/Movies | ShrinkRay cannot list the folder '/media/Movies'. | What it holds is not in the list. | ${folderAction}`,
    )
    expect(result.entries[0]).toMatchObject({ path: null, details: null, extras: [] })
    expect(said(result.entries[0])).not.toContain('damaged')
    expect(result.entries.map((e) => e.title)).not.toContain('Could not read')
    const inside = errorList({
      status: { ...status, in_container: true } as Status,
      library: [],
      originals: null,
      jobs: [
        job({
          id: 4,
          kind: 'scan',
          payload: { paths: ['/media'] },
          result: { errors: [folderMessage(folder)] },
        }),
      ],
      failures: { ids: [], newest: [] },
    })
    expect(inside.entries[0].extras).toEqual([{ type: 'command', text: 'docker restart shrinkray' }])
  })

  it('clears a scan job folder error after a later watcher walk published the status list', () => {
    const folder = '/media/Movies'
    const scan = job({
      id: 4,
      kind: 'scan',
      payload: { paths: ['/media'] },
      finished_at: '2026-12-27 09:00:00',
      result: { errors: [folderMessage(folder)] },
    })
    const check = (
      unreadable_folders: string[],
      unreadable_folders_at: string | null,
      more: Partial<Status> = {},
    ) => {
      const status = {
        roots: ['/media'],
        unreadable_folders,
        unreadable_folders_at,
        ...more,
      } as Status
      return errorList({
        status,
        library: [],
        originals: null,
        jobs: [scan],
        failures: { ids: [], newest: [] },
      })
    }
    // the status list names the folder, then a walk after the scan clears it
    expect(check([folder], '2026-12-27 08:59:00').count).toBe(1)
    expect(check([], '2026-12-27 09:00:01')).toMatchObject({ count: 0, entries: [] })
    // the walk stamp settles it without a full pass: a held-back read-only walk
    // sets it while watcher_looked_at stays null
    expect(
      check([], '2026-12-27 09:00:01', { watcher: 'running', watcher_looked_at: null }),
    ).toMatchObject({ count: 0, entries: [] })
    // a continuous watcher that stopped after a clean walk keeps its stamp,
    // so the error stays settled while the watcher is stopped
    expect(
      check([], '2026-12-27 09:05:00', { watcher: 'stopped', watcher_looked_at: null }),
    ).toMatchObject({ count: 0, entries: [] })
    // the watcher is stopped without a clean walk's stamp, or its walk predates the scan
    const stopped = check([], null)
    expect(stopped.count).toBe(1)
    expect(stopped.entries[0].answers[2].text).toBe(folderAction)
    expect(check([], '2026-12-27 08:59:59').count).toBe(1)
  })
})
