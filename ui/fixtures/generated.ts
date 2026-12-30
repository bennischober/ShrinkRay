import type { FileFailure, Job, JobKind, JobState, Movie, MoviePlan } from '../src/lib/api.js'

/** A library row without its plan: the mock puts the stored plan into it. */
type Row = Omit<Movie, 'plan'>
import type { Fixture } from '../src/lib/fixtures.js'
import crfSearches from './crf-searches.json' with { type: 'json' }
import serverShape from './server-shape.json' with { type: 'json' }

/** Scale scenarios are generated, not committed (issue #628): 20 000 titles of
 * invented JSON is megabytes of repository for no extra coverage, and a generator
 * keeps the shape in one place. Everything is invented — no personal data.
 *
 * One workload, told once (issue #767): a title's state (`stateOf`) decides its
 * library row, the finished job that brought it there with its stage rows, its
 * stored plan and its failure, so no page can contradict another. The fields are
 * the server's (`server-shape.json`), and so are the CRF searches
 * (`crf-searches.json`). */

/** The instant every fixture is written at. `fixtureMock.ts` moves it to the
 * moment the page loads, so a fixture says the same on every run ("3 min ago")
 * and its times still agree with the page's clock. */
export const FIXTURE_NOW = Date.parse('2026-11-14T12:00:00Z')

/** An instant as the server writes it: UTC, to the second, without a zone. */
export function stamp(ms: number): string {
  return new Date(ms).toISOString().slice(0, 19).replace('T', ' ')
}

const minutesAgo = (minutes: number): string => stamp(FIXTURE_NOW - minutes * 60_000)

const GENRES = ['Filme', 'Serien', 'Dokumentationen']
/** The codecs ShrinkRay takes as a source; its own output is AV1. */
const SOURCE_CODECS = ['h264', 'hevc', 'vp9']

/** How long the running file has been in work; the history ends before that. */
const RUN_MINUTES = 30
/** How long ago its CRF search ended and its encode began. */
const SEARCHED_MINUTES = 10
/** How many titles wait in the queue: the ones after title 0, which runs. */
const QUEUED = 40

/** What a finished job took, and the last part of it that was the encode. The
 * decision ends after two seconds, the search with the encode's begin. */
const JOB_SECONDS = 120
const ENCODE_SECONDS = 60
const DECISION_SECONDS = 2

const TRACK_LOST = 'output lost 1 audio track(s)'
/** HandBrake's own last words: a non-zero exit is a `failed` outcome of a job
 * that ends `done`. */
const HANDBRAKE_FAILED = 'Encode failed (error 3).\nHandBrake has exited.'
/** What ends the job itself: an error the engine does not expect, here from
 * writing the encode's record. */
const CRASH = { type: 'OperationalError', message: 'database is locked' }

interface Search {
  crf: number
  vmaf: number
  probes: { crf: number; vmaf: number }[]
}

/** The CRF search that ends on a CRF: the server's own probes, in its order. */
function searchFor(chosen: keyof typeof crfSearches): Search {
  const probes = crfSearches[chosen].map(([crf, vmaf]) => ({ crf, vmaf }))
  return { ...probes.find((probe) => probe.crf === Number(chosen))!, probes }
}
const SEARCH = searchFor('24')
const NO_GAIN = searchFor('18')
const DECLINED = searchFor('31')
const ENCODED = [searchFor('28'), searchFor('32')]

/** What has happened to a title, in the order the titles were taken up. */
type TitleState =
  | 'running'
  | 'untouched'
  | 'planned'
  | 'planned-hdr'
  | 'encoded'
  | 'hdr'
  | 'no-gain'
  | 'declined'
  | 'failed'
  | 'crashed'

function stateOf(index: number, finished: number): TitleState {
  if (index === 0) return 'running'
  if (index <= QUEUED || index > QUEUED + finished) return 'untouched'
  if (index % 4 === 1) return index % 6 === 1 ? 'planned-hdr' : 'planned'
  if (index % 9 === 0) return 'crashed'
  const states = ['encoded', 'hdr', 'no-gain', 'declined', 'encoded', 'failed'] as const
  return states[index % 6]
}

/** The folder job took the finished titles in order: how long ago this one's
 * job ended. */
const endedMinutesAgo = (index: number, finished: number): number =>
  RUN_MINUTES + 1 + ((QUEUED + finished - index) * JOB_SECONDS) / 60

/** How long ago the finished jobs were queued, all at once. */
const queuedMinutesAgo = (finished: number): number =>
  RUN_MINUTES + (finished * JOB_SECONDS) / 60 + 10

/** Every other encoded title was swapped in by an earlier run; its job here
 * found it already encoded. */
const encodedEarlier = (index: number): boolean => index % 6 === 4

/** How long ago the encode or skip of a title was recorded: at the end of its
 * job, or in the earlier run, which was over before that job was queued. */
const recordedMinutesAgo = (index: number, finished: number): number =>
  endedMinutesAgo(index, finished) +
  (stateOf(index, finished) === 'encoded' && encodedEarlier(index) ? queuedMinutesAgo(finished) : 0)

/** The CRF search of a title. */
function searchResult(index: number, state: TitleState): Search {
  if (state === 'no-gain') return NO_GAIN
  if (state === 'declined') return DECLINED
  if (state === 'encoded') return ENCODED[encodedEarlier(index) ? 1 : 0]
  return SEARCH
}

function sizes(index: number): { input_size: number; output_size: number } {
  const input_size = 800_000_000 + index * 1_000_000
  return { input_size, output_size: Math.round(input_size * (0.4 + (index % 5) / 20)) }
}

/** The length of a title, as its library row has it. */
const lengthOf = (index: number): string =>
  `0${1 + (index % 2)}:${String(index % 60).padStart(2, '0')}:00`

/** A length in seconds, as the decision reports it. */
function seconds(length: string): number {
  const [h, m, s] = length.split(':').map(Number)
  return h * 3600 + m * 60 + s
}

/** The server rounds the numbers it stores with an encode to two decimals. */
const rounded = (value: number): number => Math.round(value * 100) / 100

/** The last encode record of a title, as the snapshot's library row has it. */
function encodeRecord(index: number, finished: number): Movie['encode'] {
  const state = stateOf(index, finished)
  const encoded_at = minutesAgo(recordedMinutesAgo(index, finished))
  const { crf, vmaf, probes } = searchResult(index, state)
  if (state === 'hdr' || state === 'no-gain') {
    // a skip marker: `db.add_skip` writes zero sizes and no measurements of an
    // encode that never ran
    const reason = state === 'hdr' ? 'hdr not supported' : 'no size gain'
    return {
      preset: `skipped (${reason})`,
      crf: state === 'hdr' ? null : crf,
      vmaf: state === 'hdr' ? null : vmaf,
      input_size: 0,
      output_size: 0,
      saved_percent: 0,
      encoder_preset: null,
      encode_seconds: null,
      probe_count: null,
      probe_seconds: null,
      tool_versions: null,
      generation: 1,
      input_bitrate: null,
      output_bitrate: null,
      outcome: 'skipped',
      outcome_reason: reason,
      encoded_at,
      output_elsewhere: null,
    }
  }
  if (state !== 'encoded' && state !== 'declined') return null
  const { input_size, output_size } = sizes(index)
  const mbits = (size: number): number => rounded((size * 8) / seconds(lengthOf(index)) / 1_000_000)
  return {
    ...serverShape.encode_texts,
    crf,
    vmaf,
    input_size,
    output_size,
    saved_percent: rounded((1 - output_size / input_size) * 100),
    encoder_preset: '5',
    encode_seconds: ENCODE_SECONDS,
    // the encode took the CRF from the stored plan of its job's own search
    // (issue #602): the plan's probes, and no time spent on probing again
    probe_count: probes.length,
    probe_seconds: 0,
    generation: 1,
    input_bitrate: mbits(input_size),
    output_bitrate: mbits(output_size),
    outcome: state === 'encoded' ? 'applied' : 'discarded',
    outcome_reason: state === 'encoded' ? null : TRACK_LOST,
    encoded_at,
    output_elsewhere: null,
  }
}

function movie(index: number, finished: number, nasty: boolean): Row {
  const genre = GENRES[index % GENRES.length]
  const name = nasty
    ? `Titel ${index} — 東京 · فيلم · 🎬 · ${'x'.repeat(index % 120)}`
    : `Titel ${index} (${2000 + (index % 25)})`
  const state = stateOf(index, finished)
  const { input_size, output_size } = sizes(index)
  // an encode in place: the file at this path IS the output now
  const encoded = state === 'encoded'
  return {
    path: `/media/${genre}/${name}.mkv`,
    name,
    category: genre,
    duration: lengthOf(index),
    codec: encoded ? 'av1' : SOURCE_CODECS[index % SOURCE_CODECS.length],
    resolution: index % 7 === 0 ? [3840, 2160] : [1920, 1080],
    size: encoded ? output_size : input_size,
    reclaimed_bytes: encoded ? input_size - output_size : 0,
    hdr: state === 'hdr' || state === 'planned-hdr',
    missing: false,
    missing_since: null,
    first_seen: minutesAgo(45 + index),
    encode: encodeRecord(index, finished),
  }
}

const fileName = (path: string): string => path.slice(path.lastIndexOf('/') + 1)

/** The result a plan job leaves for its one title. */
function planResult(index: number, file: Row, hdr: boolean): Record<string, unknown> {
  const { input_size, output_size } = sizes(index)
  const entry = hdr
    ? { state: 'skip', crf: null, vmaf: null, estimated_size: null, tested_size: null, saved_percent: 0, reason: 'hdr not supported' }
    : {
        state: 'encode',
        crf: SEARCH.crf,
        vmaf: SEARCH.vmaf,
        estimated_size: output_size,
        tested_size: null,
        saved_percent: (1 - output_size / input_size) * 100,
      }
  return { plans: [{ movie: fileName(file.path), path: file.path, ...entry }], cancelled: false }
}

/** The result an encode job leaves for its one title. */
function encodeResult(index: number, finished: number, file: Row): Record<string, unknown> {
  const { input_size, output_size } = sizes(index)
  const measured = { input_size, crf: file.encode?.crf ?? SEARCH.crf, vmaf: file.encode?.vmaf ?? SEARCH.vmaf }
  const entries: Partial<Record<TitleState, Record<string, unknown>>> = {
    encoded:
      encodedEarlier(index)
        ? { state: 'already_encoded' }
        : { state: 'encoded', ...measured, output_size, error: null },
    hdr: {
      state: 'skipped',
      error: 'HDR: not supported yet (no validated quality measurement); tracked in issue #519',
    },
    'no-gain': { state: 'skipped', error: 'skipped: re-encode would not shrink the file' },
    declined: {
      state: 'skipped',
      ...measured,
      output_size: null,
      error: `the swap was declined: ${TRACK_LOST} (the encode is discarded)`,
      failure: 'not_used',
    },
    failed: { state: 'failed', ...measured, output_size: 0, error: HANDBRAKE_FAILED, failure: 'encode' },
  }
  return {
    outcomes: [{ movie: fileName(file.path), path: file.path, ...entries[stateOf(index, finished)] }],
    cancelled: false,
  }
}

function job(id: number, kind: JobKind, state: JobState, payload: Job['payload'], times: Partial<Job>): Job {
  return {
    id,
    kind,
    state,
    payload,
    result: null,
    error: null,
    created_at: null,
    started_at: null,
    finished_at: null,
    result_omitted: false,
    ...times,
  }
}

/** The job that brought a finished title to its state: the watcher's, or a plan
 * someone asked for (the watcher submits encodes only). The job ids grow with
 * time, like the server's. */
function finishedJob(index: number, finished: number, file: Row): Job {
  const state = stateOf(index, finished)
  const planned = state === 'planned' || state === 'planned-hdr'
  const ended = endedMinutesAgo(index, finished)
  const crashed = state === 'crashed'
  return job(
    index - QUEUED,
    planned ? 'plan' : 'encode',
    crashed ? 'failed' : 'done',
    { paths: [file.path], quality: true, ...(planned ? {} : { watcher: true }) },
    {
      created_at: minutesAgo(queuedMinutesAgo(finished)),
      started_at: minutesAgo(ended + JOB_SECONDS / 60),
      finished_at: minutesAgo(ended),
      result: crashed
        ? null
        : planned
          ? planResult(index, file, state === 'planned-hdr')
          : encodeResult(index, finished, file),
      error: crashed ? `${CRASH.type}: ${CRASH.message}` : null,
    },
  )
}

/** The stage rows a finished job wrote for its title, one per stage it reached:
 * a gate ends the work after the decision, a plan or a search without a gain
 * before the encode. The last one ends with the job. */
function finishedStages(firstId: number, index: number, finished: number, file: Row): Job[] {
  const state = stateOf(index, finished)
  // recognized before the first stage
  if (state === 'encoded' && encodedEarlier(index)) return []
  const pipeline = state === 'planned' || state === 'planned-hdr' ? 'plan' : 'encode'
  const hdr = state === 'hdr' || state === 'planned-hdr'
  const { crf, vmaf } = searchResult(index, state)
  const stages: { kind: JobKind; result: Record<string, unknown> | null }[] = [
    {
      kind: 'decision',
      result: { eligible: !hdr, reason: hdr ? 'hdr not supported' : null, duration: seconds(lengthOf(index)) },
    },
  ]
  if (!hdr) {
    const reason = state === 'no-gain' ? 'no size gain' : null
    stages.push({ kind: 'crf-search', result: { crf, vmaf, reason, source: 'measured', measured_at: null } })
    if (pipeline === 'encode' && reason === null) {
      stages.push({
        kind: 'encode',
        result:
          state === 'crashed'
            ? null
            : {
                encoded: state !== 'failed',
                declined: state === 'declined',
                error: state === 'failed' ? HANDBRAKE_FAILED : null,
              },
      })
    }
  }
  const ended = endedMinutesAgo(index, finished) * 60
  const started = ended + JOB_SECONDS
  const begins = [started, started - DECISION_SECONDS, ended + ENCODE_SECONDS]
  const at = (secondsAgo: number): string => minutesAgo(secondsAgo / 60)
  return stages.map(({ kind, result }, i) =>
    job(firstId + i, kind, result ? 'done' : 'failed', { paths: [file.path], pipeline }, {
      created_at: at(begins[i]),
      started_at: at(begins[i]),
      finished_at: at(i === stages.length - 1 ? ended : begins[i + 1]),
      result,
      // the row of a stage has the message without the error's type
      error: result ? null : CRASH.message,
    }),
  )
}

/** The plan `/api/movie` serves for a title, or null where none was stored.
 * Every CRF search stores one and nothing removes it, so a title keeps it
 * whatever came after the search. A gate skip stores one only in a plan job. */
function storedPlan(index: number, finished: number): MoviePlan | null {
  const state = stateOf(index, finished)
  if (state === 'untouched' || state === 'hdr') return null
  const encodes = ['encoded', 'declined', 'failed', 'crashed'].includes(state)
  const created_at = minutesAgo(
    state === 'running'
      ? SEARCHED_MINUTES
      : // stored when the search ends: before the encode, or at the end of the job
        recordedMinutesAgo(index, finished) + (encodes ? ENCODE_SECONDS / 60 : 0),
  )
  if (state === 'encoded') {
    // the server predicts nothing for its own output format (issue #650)
    return {
      crf: null,
      achieved_vmaf: null,
      skipped_reason: 'already AV1 (the output format)',
      estimated_size: null,
      tested_size: null,
      tested_black_bars: null,
      created_at,
      encoder: null,
      encoder_preset: null,
      probe_encoder_preset: null,
      target_vmaf: null,
      min_saving_percent: null,
      stale: false,
      probes: [],
      estimate_note: null,
    }
  }
  const hdr = state === 'planned-hdr'
  const { crf, vmaf, probes } = searchResult(index, state)
  const skipped_reason = hdr ? 'hdr not supported' : state === 'no-gain' ? 'no size gain' : null
  return {
    crf: hdr ? null : crf,
    achieved_vmaf: hdr ? null : vmaf,
    skipped_reason,
    // only a predicted encode has a size; these states keep the unknown
    // tested size of an older record or a bound growth probe (issue #946)
    estimated_size: skipped_reason ? null : sizes(index).output_size,
    tested_size: null,
    tested_black_bars: null,
    created_at,
    encoder: 'svt_av1',
    encoder_preset: '5',
    probe_encoder_preset: '5',
    target_vmaf: 96,
    min_saving_percent: 15,
    stale: false,
    // measured by this search, so without the time of an earlier measurement
    probes: hdr ? [] : probes.map((probe) => ({ ...probe, measured_at: null, cached: false })),
    estimate_note: null,
  }
}

/** The live jobs in the order the server made them: the folder job, the queue
 * behind it, and the stage rows of the file it has in work (#602). */
function liveJobs(firstId: number, files: readonly Row[]): Job[] {
  const stagePayload = { paths: [files[0].path], pipeline: 'encode' }
  const ends = [RUN_MINUTES - 1, SEARCHED_MINUTES]
  return [
    // the folder job names the folder, never a title: its single payload path is
    // a directory, so the row shows it unlinked (issue #703)
    job(firstId, 'encode', 'running', { paths: ['/media/Filme'], quality: true }, {
      created_at: minutesAgo(RUN_MINUTES),
      started_at: minutesAgo(RUN_MINUTES),
    }),
    ...files.slice(1, QUEUED + 1).map((file, i) =>
      job(firstId + 1 + i, 'encode', 'queued', { paths: [file.path], quality: true, watcher: true }, {
        created_at: minutesAgo(RUN_MINUTES),
      }),
    ),
    job(firstId + QUEUED + 1, 'decision', 'done', stagePayload, {
      created_at: minutesAgo(RUN_MINUTES),
      started_at: minutesAgo(RUN_MINUTES),
      finished_at: minutesAgo(ends[0]),
      result: { eligible: true, reason: null, duration: 3600 },
    }),
    job(firstId + QUEUED + 2, 'crf-search', 'done', stagePayload, {
      created_at: minutesAgo(ends[0]),
      started_at: minutesAgo(ends[0]),
      finished_at: minutesAgo(ends[1]),
      result: { crf: SEARCH.crf, vmaf: SEARCH.vmaf, reason: null, source: 'measured', measured_at: null },
    }),
    job(firstId + QUEUED + 3, 'encode', 'running', stagePayload, {
      created_at: minutesAgo(ends[1]),
      started_at: minutesAgo(ends[1]),
    }),
  ]
}

/** The frame rate of every title. */
const SOURCE_FPS = 25

/** HandBrake's progress line at a percent of the running encode. The speed and
 * the time left follow from how long it has run, so the line agrees with the
 * start time beside it. */
function encodeProgress(percent: number, length: string): Record<string, number> {
  const elapsed = SEARCHED_MINUTES * 60
  const avg_fps = rounded(((percent / 100) * seconds(length) * SOURCE_FPS) / elapsed)
  return {
    percent,
    // the current speed is a little above the average
    fps: rounded(avg_fps * 1.02),
    avg_fps,
    eta_seconds: Math.round((elapsed * (100 - percent)) / percent),
  }
}

/** The running file's progress events so far, as the server sends them (merged):
 * of a probe each piece at work and its result, of the encode only the newest. */
function progressEvents(jobId: number, file: Row, total: number, plan: MoviePlan): unknown[] {
  const steps = ['decision', 'bars', 'samples', 'crf-search', 'encode']
  const stageRows: Record<string, number> = { decision: 1, encode: 3 }
  const event = (stage: string, detail: Record<string, unknown> = {}, row = stageRows[stage] ?? 2) => ({
    job_id: jobId,
    stage_job_id: jobId + QUEUED + row,
    v: 1,
    stage,
    run: { done: 0, total },
    file: {
      movie: fileName(file.path),
      path: file.path,
      stage,
      step: steps.indexOf(stage) + 1,
      steps: 7,
    },
    ...detail,
  })
  const probes = SEARCH.probes.map(({ crf, vmaf }, i) => ({
    index: i + 1,
    // unknown while the search runs
    count: null,
    crf,
    vmaf,
    predicted_bytes: null,
    passed: vmaf >= 96,
    cached: false,
    measured_at: null,
  }))
  const chosen = {
    crf: SEARCH.crf,
    vmaf: SEARCH.vmaf,
    predicted_bytes: null as number | null,
    reason: null,
    source: 'measured',
  }
  const planned = { ...chosen, predicted_bytes: plan.estimated_size }
  // the encode takes the CRF from the plan the search has just stored
  const reused = probes.map((probe) => ({
    ...probe,
    count: probes.length,
    cached: true,
    measured_at: plan.created_at,
  }))
  // the server's `sample_count_for`, with the config the scenario serves
  const sampleCount = Math.ceil(seconds(file.duration!) / serverShape.config.quality.sample_every)
  return [
    event('decision', { detail: `deciding ${fileName(file.path)}` }),
    event('bars', { detail: 'measuring black bars' }),
    event('bars', { detail: 'no stable black bars' }),
    ...Array.from({ length: sampleCount }, (_, i) =>
      event('samples', {
        sample: { index: i + 1, count: sampleCount },
        detail: `extracting sample ${i + 1}/${sampleCount}`,
      }),
    ),
    ...probes.flatMap((probe) => [
      ...Array.from({ length: sampleCount }, (_, i) =>
        event('crf-search', {
          target_vmaf: 96,
          probe: { ...probe, vmaf: null, passed: null, sample: i + 1, samples: sampleCount },
          detail: `sample ${i + 1}/${sampleCount} (CRF ${probe.crf})`,
        }),
      ),
      // the result keeps the last piece: the server merges `probe` key by key
      event('crf-search', {
        target_vmaf: 96,
        probe: { ...probe, sample: sampleCount, samples: sampleCount },
        detail: `CRF ${probe.crf}: VMAF ${probe.vmaf.toFixed(1)}`,
      }),
    ]),
    // the last probe again, now with the count, beside the decision
    event('crf-search', {
      target_vmaf: 96,
      probe: { ...probes.at(-1), count: probes.length, sample: sampleCount, samples: sampleCount },
      chosen,
      source: 'measured',
      measured_at: null,
      detail: `search complete: ${probes.length} probes`,
    }),
    // the plan made from the search, with the size it predicts
    event('crf-search', { target_vmaf: 96, chosen: planned, source: 'measured', measured_at: null }),
    event(
      'crf-search',
      {
        target_vmaf: 96,
        chosen: { ...planned, source: 'plan' },
        probes: reused,
        probe: reused.at(-1),
        source: 'plan',
        measured_at: plan.created_at,
        detail: `using plan (probed ${plan.created_at}) · CRF ${SEARCH.crf}`,
      },
      stageRows.encode,
    ),
    event('encode', { encode: encodeProgress(88, file.duration!) }),
  ]
}

export interface Scale {
  titles: number
  finished: number
  nasty?: (index: number) => boolean
}

export function workload({ titles, finished, nasty = () => false }: Scale): Fixture {
  const files = Array.from({ length: titles }, (_, i) => movie(i, finished, nasty(i)))
  const done = files.slice(QUEUED + 1, QUEUED + 1 + finished)
  const history = done.map((file, i) => finishedJob(QUEUED + 1 + i, finished, file))
  // the runs were queued at once, so the rows of their stages come after them
  const stages: Job[] = []
  for (const [i, file] of done.entries()) {
    stages.push(...finishedStages(finished + 1 + stages.length, QUEUED + 1 + i, finished, file))
  }
  const folderId = finished + stages.length + 1
  const live = liveJobs(folderId, files)
  const jobs = [...history, ...stages, ...live].reverse()

  // the newest encode first
  const applied = done
    .filter((file) => file.encode?.outcome === 'applied')
    .sort((a, b) => (a.encode!.encoded_at! < b.encode!.encoded_at! ? 1 : -1))

  const failed: FileFailure[] = []
  const plans: Record<string, MoviePlan> = {}
  for (const [index, file] of files.entries()) {
    const plan = storedPlan(index, finished)
    if (plan) plans[file.path] = plan
  }
  for (const [i, file] of done.entries()) {
    const state = stateOf(QUEUED + 1 + i, finished)
    // a declined swap is lost work, so the server lists it with the failures
    const result = history[i].result as { outcomes?: { error?: string }[] } | null
    const error = history[i].error ?? result?.outcomes?.[0].error
    if (error && (state === 'crashed' || state === 'failed' || state === 'declined')) {
      failed.unshift({
        id: failed.length + 1,
        path: file.path,
        error,
        failed_at: history[i].finished_at ?? null,
        kind: state === 'declined' ? 'not_used' : 'failed',
        free_bytes: null,
        needed_bytes: null,
        path_empty: false,
        empty_now: null,
      })
    }
  }

  return {
    status: {
      copying: [],
      // the folder job's first title is the one at work
      run: { job_id: folderId, done: 0, total: files.filter((f) => f.category === 'Filme').length },
      first_scan_done: true,
      watcher_looked_at: null,
      watcher: 'running',
      watcher_error: null,
      worker: 'running',
      worker_error: null,
      starting: false,
      database: '/data/metadata.db',
      roots: ['/media'],
      rss_mib: 61.8,
      recent_encodes: applied.slice(0, 5).flatMap(({ encode }) =>
        encode?.encode_seconds != null && encode.input_size != null
          ? [{ encode_seconds: encode.encode_seconds, input_size: encode.input_size }]
          : [],
      ),
      config_error: null,
      paused: null,
      paused_by: null,
      paused_since: null,
      space_wait_free_bytes: null,
      in_container: true,
      encode_window: null,
      reveal_available: false,
      version: '0.8.0',
      data_folder: '/data',
      output_folder: null,
    },
    // the server's order: category, then name
    library: [...files].sort((a, b) =>
      a.category === b.category ? (a.name < b.name ? -1 : 1) : a.category < b.category ? -1 : 1,
    ),
    jobs,
    failures: { ids: failed.map((file) => file.id), newest: failed.slice(0, 100) },
    // every original an applied swap set aside, the newest first
    retained: applied.map((file) => ({
      source_path: file.path,
      retained_path: `${file.path}.shrinkray-original`,
      size_before: file.encode?.input_size ?? 0,
      size_after: file.encode?.output_size ?? 0,
      created_at: file.encode?.encoded_at ?? '',
      present: true,
      new_version: 'there' as const,
    })),
    config: {},
    plans,
    events: progressEvents(
      folderId,
      files[0],
      files.filter((f) => f.category === 'Filme').length,
      plans[files[0].path],
    ),
  }
}

/** `busy`: one file mid-encode, 40 queued files, 300 finished jobs with mixed
 * outcomes and a 2 000-title library. The newest encodes took 60 s each, so the
 * queue outlook has a pace (issue #631). */
export function busy(): Fixture {
  return workload({ titles: 2_000, finished: 300 })
}

/** `busy-history`: the busy stream with the encode at 8 percent, so almost two
 * hours are left and the summary shows a `finishes ≈ HH:MM` line (issue #631). */
export function busyHistory(): Fixture {
  const fixture = busy()
  const running = fixture.jobs.find((row) => row.state === 'running' && row.payload.pipeline)!
  const [path] = running.payload.paths as string[]
  const encode = encodeProgress(8, fixture.library.find((file) => file.path === path)!.duration!)
  return {
    ...fixture,
    events: fixture.events.map((event) => {
      const frame = event as { stage?: string }
      return frame.stage === 'encode' ? { ...frame, encode } : event
    }),
  }
}

/** `busy-cached`: the busy stream with every probe reused from the probe cache
 * (cached=true, measured_at; maintainer 2026-11-14, issue #631). The events, the
 * search's stage row and the stored plan come from the same probes, so all three
 * say it. The encode's own reuse of the plan stays the last word, as in `busy`. */
export function busyCached(): Fixture {
  const fixture = busy()
  const measuredAt = minutesAgo(228)
  const search = fixture.jobs.find((row) => row.kind === 'crf-search')!
  const [path] = search.payload.paths as string[]
  const plan = fixture.plans[path]
  return {
    ...fixture,
    jobs: fixture.jobs.map((row) =>
      row === search
        ? { ...row, result: { ...row.result, source: 'cache', measured_at: measuredAt } }
        : row,
    ),
    plans: {
      ...fixture.plans,
      [path]: {
        ...plan,
        probes: plan.probes?.map((probe) => ({ ...probe, cached: true, measured_at: measuredAt })),
      },
    },
    events: fixture.events.map((event) => {
      const frame = event as {
        source?: string
        probe?: Record<string, unknown>
        probes?: Record<string, unknown>[]
        chosen?: Record<string, unknown>
      }
      const cached = { cached: true, measured_at: measuredAt }
      const next = { ...frame }
      if (frame.probe) next.probe = { ...frame.probe, ...cached }
      if (frame.probes) next.probes = frame.probes.map((probe) => ({ ...probe, ...cached }))
      if (frame.source !== 'measured') return next
      return { ...next, chosen: { ...frame.chosen, source: 'cache' }, source: 'cache', measured_at: measuredAt }
    }),
  }
}

/** `huge`: 20 000 titles and 1 500 finished jobs — scale and performance. */
export function huge(): Fixture {
  return workload({ titles: 20_000, finished: 1_500, nasty: (index) => index % 13 === 0 })
}
