import { describe, expect, it } from 'vitest'
import serverShape from '../../fixtures/server-shape.json' with { type: 'json' }
import type { Config, Job, JobOutcome, MovieDetail, RetainedFile, Snapshot } from './api'
import { jobPaths } from './api'
import { fixtureMockClient } from './fixtureMockClient'
import { FIXTURES } from './fixtures'
import { isStageRow } from './format'

/** The fixtures against the server (issue #767). A fixture that shows what the
 * server cannot send makes a UI defect and fixture noise look the same.
 * `server-shape.json` holds the server's own field lists; `tests/test_ui_fixtures.py`
 * compares it with what the routes and executors return, so a schema change
 * breaks that test first and these fixtures next. */

/** The scenarios that answer a status code and no data. */
const WITHOUT_DATA: readonly string[] = ['offline', 'locked']

/** A page that opened the scenario: every request answers from it. */
function open(name: string): <T>(route: string) => T {
  const request = client(name)
  return <T>(route: string): T => {
    const response = request(route)
    expect(response.statusCode, route).toBe(200)
    return JSON.parse(response.body!) as T
  }
}

/** The same for a request whose answer is no JSON: the event stream. */
function client(name: string): ReturnType<typeof fixtureMockClient> {
  const request = fixtureMockClient()
  request(`/?fixture=${name}`)
  return request
}

const fields = (value: object): string[] => Object.keys(value).sort()

/** Collects each distinct field list with the row that has it, so a scenario of
 * 20 000 rows costs a handful of assertions. */
function expectFields(rows: readonly object[], allowed: readonly (readonly string[])[], what: string) {
  const seen = new Map(rows.map((row) => [fields(row).join(), row]))
  for (const [found, row] of seen) {
    expect(allowed.map((list) => list.join()), `${what}: ${JSON.stringify(row)}`).toContain(found)
  }
}

const baseName = (path: string): string => path.split(/[\\/]/).pop()!
const time = (value: string): number => Date.parse(`${value.replace(' ', 'T')}Z`)
const entriesOf = (job: Job): JobOutcome[] => {
  const result = job.result as { outcomes?: JobOutcome[]; plans?: JobOutcome[] } | null
  return result?.outcomes ?? result?.plans ?? []
}

describe.each(FIXTURES.filter((name) => !WITHOUT_DATA.includes(name)))('fixture %s', (name) => {
  const get = open(name)
  const snapshot = get<Snapshot>('/api/snapshot?jobs_limit=100000')
  const jobs = snapshot.jobs!
  const library = snapshot.library!
  const byPath = new Map(library.map((movie) => [movie.path, movie]))
  const encodes = library.flatMap((movie) => (movie.encode ? [movie.encode] : []))

  it("has the server's fields", () => {
    expect(fields(snapshot)).toEqual(serverShape.snapshot)
    expect(fields(snapshot.status)).toEqual(serverShape.status)
    expect(fields(snapshot.failures!)).toEqual(serverShape.failures)
    expectFields([...jobs, ...snapshot.status.queue], [serverShape.job], 'job')
    expectFields(snapshot.failures!.newest, [serverShape.failure], 'failure')
    // no `plan` among them: the snapshot does not send it (issue #802)
    expectFields(library, [serverShape.library], 'library row')
    expectFields(encodes, [serverShape.encode], 'encode record')
    expectFields(get<RetainedFile[]>('/api/retained'), [serverShape.retained], 'retained')
    expect(fields(get<object>('/api/config'))).toEqual(fields(serverShape.config))
  })

  it("has the server's job results", () => {
    const results = jobs.filter((job) => job.result != null)
    const stages = serverShape.stage_results as Record<string, string[]>
    const runs = serverShape as unknown as Record<string, string[]>
    for (const job of results) {
      const expected = isStageRow(job) ? stages[job.kind] : runs[`${job.kind}_result`]
      expect(fields(job.result!), `job ${job.id}`).toEqual(expected)
    }
    const entries = (kind: string) =>
      results.filter((job) => job.kind === kind && !isStageRow(job)).flatMap(entriesOf)
    expectFields(entries('encode'), serverShape.encode_entries, 'encode outcome')
    expectFields(entries('plan'), serverShape.plan_entries, 'plan entry')
    // a finished job always has a result, one that failed has none
    expect(jobs.filter((job) => job.state === 'done' && job.result == null)).toEqual([])
    expect(jobs.filter((job) => job.state === 'failed' && job.result != null)).toEqual([])
  })

  it('names a file in a job result by its file name, extension included (issue #801)', () => {
    for (const job of jobs) {
      const names = entriesOf(job).map((entry) => entry.movie)
      if (names.length > 0) expect(names).toEqual(jobPaths(job).map(baseName))
    }
  })

  it('has no encode or plan without the quality flag: the server fails an encode without it', () => {
    const runs = jobs.filter((job) => !isStageRow(job) && ['encode', 'plan'].includes(job.kind))
    expect(runs.filter((job) => job.payload.quality !== true)).toEqual([])
  })

  it('works only on files it can encode', () => {
    const inWork = jobs.filter((job) => job.state === 'running').flatMap(jobPaths)
    for (const path of inWork) {
      const file = byPath.get(path)
      if (!file) continue // a folder job
      expect(file.hdr, path).toBe(false)
      expect(file.codec, path).not.toBe('av1')
      expect(file.encode?.outcome, path).not.toBe('applied')
    }
  })

  it('lists the same live jobs in the queue and in the history', () => {
    const live = jobs.filter((job) => job.state === 'running' || job.state === 'queued')
    expect(snapshot.status.queue.map((job) => job.id)).toEqual(live.map((job) => job.id).reverse())
  })

  it('has an applied encode only where the file is its output (issue #647)', () => {
    for (const movie of library) {
      if (movie.encode?.outcome !== 'applied') continue
      expect(movie.size, movie.path).toBe(movie.encode.output_size)
      expect(movie.codec, movie.path).toBe('av1')
    }
  })

  it("keeps its times on the page's clock", () => {
    const now = Date.now()
    for (const job of jobs) {
      const times = [job.created_at, job.started_at, job.finished_at].flatMap((t) => (t ? [time(t)] : []))
      expect([...times].sort((a, b) => a - b), `job ${job.id}`).toEqual(times)
      expect(times.every((t) => t <= now + 1000), `job ${job.id} is in the future`).toBe(true)
      if (job.state === 'running') expect(now - times[1], `job ${job.id}`).toBeLessThan(3600_000)
    }
    // the ids grow with time, as the server hands them out
    const created = jobs.map((job) => time(job.created_at!))
    expect([...created].sort((a, b) => b - a)).toEqual(created)
  })

  it('tells the same story on the title page as in the library', () => {
    const titles = [...library.slice(0, 50), ...library.filter((m) => m.encode).slice(0, 50)]
    for (const movie of titles) {
      const detail = get<MovieDetail>(`/api/movie?path=${encodeURIComponent(movie.path)}`)
      expect(fields(detail)).toEqual(serverShape.movie)
      expect(fields(detail.file)).toEqual(serverShape.movie_file)
      expect(detail.file.size).toBe(movie.size)
      expectFields(detail.history, [serverShape.movie_history], 'history record')
      expect(detail.history.at(-1)?.outcome).toBe(movie.encode?.outcome)
      if (detail.plan) expect(fields(detail.plan)).toEqual(serverShape.movie_plan)
    }
  })
})

describe.each(FIXTURES.filter((name) => !WITHOUT_DATA.includes(name)))('the story of fixture %s', (name) => {
  const get = open(name)
  const snapshot = get<Snapshot>('/api/snapshot?jobs_limit=100000')
  const jobs = snapshot.jobs!
  const library = snapshot.library!
  const runs = jobs.filter((job) => !isStageRow(job))
  const planOf = (path: string) =>
    get<MovieDetail>(`/api/movie?path=${encodeURIComponent(path)}`).plan
  const jobOf = new Map(
    runs.filter((job) => job.kind === 'encode' && job.finished_at).map((job) => [jobPaths(job)[0], job]),
  )

  it('keeps the plan of every title whose CRF search ran, whatever came after it', () => {
    for (const movie of library) {
      const { encode, path } = movie
      const job = jobOf.get(path)
      const outcome = job && entriesOf(job)[0]
      // a gate skip of an encode job never searched, and stores no plan
      const searched =
        encode?.outcome === 'skipped'
          ? encode.outcome_reason === 'no size gain'
          : encode != null || job?.state === 'failed' || outcome?.state === 'failed'
      if (!searched) continue
      const plan = planOf(path)
      expect(plan, path).toBeTruthy()
      // a plan is stale once its file is gone
      expect(plan!.stale, path).toBe(movie.missing)
      if (encode?.outcome === 'applied') {
        // the server never predicts for its own output (issue #650)
        expect(plan, path).toMatchObject({
          crf: null,
          estimated_size: null,
          skipped_reason: 'already AV1 (the output format)',
          encoder: null,
          target_vmaf: null,
          probes: [],
        })
      } else {
        const crf = encode?.crf ?? outcome?.crf ?? plan!.crf
        expect(plan!.crf, path).toBe(crf)
        expect(plan!.skipped_reason, path).toBe(encode?.outcome === 'skipped' ? 'no size gain' : null)
        expect(plan!.probes!.map((probe) => probe.crf), path).toContain(crf)
        if (encode?.probe_count) expect(plan!.probes, path).toHaveLength(encode.probe_count)
      }
      if (encode?.encoded_at) {
        expect(time(plan!.created_at!), path).toBeLessThanOrEqual(time(encode.encoded_at))
      }
    }
  })

  it('has a plan for every file a plan job decided, with a size only for a predicted encode', () => {
    const decided = runs.filter((job) => job.kind === 'plan' && job.state === 'done').flatMap(jobPaths)
    for (const path of decided) expect(planOf(path), path).toBeTruthy()
    const searched = [...jobOf.keys()].filter((path) => library.some((movie) => movie.path === path))
    for (const path of [...decided, ...searched]) {
      const plan = planOf(path)
      if (plan) expect(plan.estimated_size === null, path).toBe(plan.skipped_reason !== null)
    }
  })

  it('has an encode window state only when a window is configured', () => {
    const { app } = get<Config>('/api/config') as { app: { encode_window_start: string } }
    expect(snapshot.status.encode_window === null).toBe(app.encode_window_start === '')
  })

  it('finds a title already encoded only when its encode is older than the job', () => {
    const byPath = new Map(library.map((movie) => [movie.path, movie]))
    const kept = new Map(get<RetainedFile[]>('/api/retained').map((file) => [file.source_path, file]))
    for (const [path, job] of jobOf) {
      if (entriesOf(job)[0]?.state !== 'already_encoded') continue
      expect(time(byPath.get(path)!.encode!.encoded_at!), path).toBeLessThan(time(job.created_at!))
      expect(time(kept.get(path)!.created_at), path).toBeLessThan(time(job.created_at!))
    }
    // the server lists the newest original first
    const created = [...kept.values()].map((file) => time(file.created_at))
    expect([...created].sort((a, b) => b - a)).toEqual(created)
  })

  it('says the same about a search in its stage row, its events and its plan', () => {
    const { body } = client(name)('/api/events')
    const events = (body ?? '')
      .split('\n\n')
      .flatMap((frame) => (frame ? [JSON.parse(frame.slice('data: '.length))] : []))
    for (const row of jobs.filter((job) => isStageRow(job) && job.kind === 'crf-search' && job.result)) {
      const result = row.result as unknown as { source: string; measured_at: string | null }
      const said = events.filter((event) => event.stage_job_id === row.id && event.chosen)
      expect(said.length).toBeGreaterThan(0)
      for (const event of said) {
        expect([event.source, event.chosen.source]).toEqual([result.source, result.source])
        expect(event.measured_at === null).toBe(result.measured_at === null)
      }
      const cached = result.source === 'cache'
      for (const probe of planOf(jobPaths(row)[0])!.probes!) {
        // a probe measured in this search has no time of an earlier measurement
        expect([probe.cached, probe.measured_at]).toEqual([cached, result.measured_at])
      }
    }
  })
})

describe('the fixture mock answers like the server (issue #767)', () => {
  it('sends the snapshot without an ETag header, so a reload gets the library again', () => {
    expect(fixtureMockClient()('/api/snapshot?fixture=busy').headers).not.toHaveProperty('etag')
  })

  it('answers 404 for a title the library does not hold', () => {
    expect(fixtureMockClient()('/api/movie?fixture=busy&path=%2Fmedia%2Fnone.mkv').statusCode).toBe(404)
  })

  it('shows every kind of outcome in the busy scenario', () => {
    const { jobs, library } = open('busy')<Snapshot>('/api/snapshot')
    const states = new Set(jobs!.flatMap(entriesOf).map((entry) => entry.state))
    expect([...states].sort()).toEqual(['already_encoded', 'encode', 'encoded', 'failed', 'skip', 'skipped'])
    const outcomes = new Set(library!.flatMap((movie) => (movie.encode ? [movie.encode.outcome] : [])))
    expect([...outcomes].sort()).toEqual(['applied', 'discarded', 'skipped'])
  })
})
