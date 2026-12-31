import { describe, expect, it, vi } from 'vitest'
import crfSearches from '../../fixtures/crf-searches.json' with { type: 'json' }
import serverShape from '../../fixtures/server-shape.json' with { type: 'json' }
import type { Config, Job, JobOutcome, MovieDetail, RetainedFile, Snapshot } from './api'
import { jobPaths } from './api'
import { fixtureMockClient } from './fixtureMockClient'
import { FIXTURES } from './fixtures'
import { durationFromClock, isStageRow } from './format'

/** The fixtures against the server (issue #767). A fixture that shows what the
 * server cannot send makes a UI defect and fixture noise look the same.
 * `server-shape.json` holds the server's own field lists; `tests/test_ui_fixtures.py`
 * compares it with what the routes and executors return, so a schema change
 * breaks that test first and these fixtures next. */

/** The scenarios that answer a status code and no data. */
const WITHOUT_DATA: readonly string[] = ['offline', 'locked', 'lost']

/** A page that opened the scenario: every request answers from it. */
function open(name: string, request = client(name)): <T>(route: string) => T {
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
/** The probes of every search that ends on a CRF, as the server's `bisect_crf`
 * takes them (`tests/test_ui_fixtures.py` replays each one). Several searches
 * can end on the same CRF: every target-unreachable search ends on the floor. */
const searchesOf = (crf: number): number[][][] => (crfSearches as Record<string, number[][][]>)[crf] ?? []
const entriesOf = (job: Job): JobOutcome[] => {
  const result = job.result as { outcomes?: JobOutcome[]; plans?: JobOutcome[] } | null
  return result?.outcomes ?? result?.plans ?? []
}

describe('the boot window', () => {
  it('is a scenario: the worker and the watcher wait, with no reason but `starting` (issue #840)', () => {
    expect(open('starting')<Snapshot>('/api/snapshot').status).toMatchObject({
      starting: true,
      first_scan_done: false,
      worker: 'stopped',
      worker_error: null,
      watcher: 'stopped',
      watcher_error: null,
    })
  })
})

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
    expectFields(jobs, [serverShape.job], 'job')
    expectFields(snapshot.failures!.newest, [serverShape.failure], 'failure')
    expectFields(library, [serverShape.library], 'library row')
    const plans = library.flatMap((movie) => (movie.plan ? [movie.plan] : []))
    expectFields(plans, [serverShape.library_plan], 'library plan')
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

  it('names the path of a file in a job result beside its name (issue #801)', () => {
    for (const job of jobs) {
      const paths = entriesOf(job).map((entry) => entry.path)
      if (paths.length > 0) expect(paths).toEqual(jobPaths(job))
    }
  })

  it('has no encode or plan without the quality flag: the server fails an encode without it', () => {
    const runs = jobs.filter((job) => !isStageRow(job) && ['encode', 'plan'].includes(job.kind))
    expect(runs.filter((job) => job.payload.quality !== true)).toEqual([])
  })

  it("lists the library in the server's order: category, then name", () => {
    const order = library.map((movie) => [movie.category ?? '', movie.name])
    const sorted = [...order].sort(([a, x], [b, y]) =>
      a === b ? (x < y ? -1 : x > y ? 1 : 0) : a < b ? -1 : 1,
    )
    expect(order).toEqual(sorted)
  })

  it("has the server's category and name for a path: the first folder below its root, and the file's stem", () => {
    // `get_category` and `get_name` in engine/scan.py
    const parts = (path: string) => path.replaceAll('\\', '/').split('/')
    for (const { path, category, name: title } of library) {
      const root = snapshot.status.roots
        .map(parts)
        .find((folders) => folders.every((folder, i) => folder === parts(path)[i]))
      expect(root, `${path} is below no root`).toBeDefined()
      const below = parts(path).slice(root!.length)
      expect(category, path).toBe(below.length > 1 ? below[0] : 'Uncategorized')
      const file = parts(path).at(-1)!
      expect(title, path).toBe(/title|_t0/.test(file) ? parts(path).at(-2) : file.replace(/\.[^.]+$/, ''))
    }
  })

  it("writes an encode's preset and tool versions like the server", () => {
    for (const { path, encode } of library) {
      if (!encode) continue
      const { preset, tool_versions } = encode
      expect({ preset, tool_versions }, path).toEqual(
        encode.outcome === 'skipped'
          ? { preset: `skipped (${encode.outcome_reason})`, tool_versions: null }
          : serverShape.encode_texts,
      )
    }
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

  it('tells the same story on the film page as in the films list', () => {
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
  // one page load for the events too: they are on its clock
  const page = client(name)
  const get = open(name, page)
  const loadedAt = Date.now()
  const snapshot = get<Snapshot>('/api/snapshot?jobs_limit=100000')
  const jobs = snapshot.jobs!
  const library = snapshot.library!
  const runs = jobs.filter((job) => !isStageRow(job))
  const stageRows = jobs.filter(isStageRow)
  // the scenario without live events answers the stream with an error; its
  // workload is `overview`'s
  const stream = name === 'overview-interrupted' ? client('overview') : page
  const events = (stream('/api/events').body ?? '')
    .split('\n\n')
    .flatMap((frame) => (frame ? [JSON.parse(frame.slice('data: '.length))] : []))
  const details = new Map<string, MovieDetail>()
  const detailOf = (path: string): MovieDetail => {
    const known = details.get(path)
    if (known) return known
    const detail = get<MovieDetail>(`/api/movie?path=${encodeURIComponent(path)}`)
    details.set(path, detail)
    return detail
  }
  const planOf = (path: string) => detailOf(path).plan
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
        // its own output: the search that led to it (issue #804), and never
        // a prediction (issue #650)
        expect(plan, path).toMatchObject({
          crf: encode.crf,
          estimated_size: null,
          tested_size: null,
          tested_black_bars: null,
          skipped_reason: null,
        })
      } else {
        const crf = encode?.crf ?? outcome?.crf ?? plan!.crf
        expect(plan!.crf, path).toBe(crf)
        expect(plan!.skipped_reason, path).toBe(encode?.outcome === 'skipped' ? 'no size gain' : null)
      }
      if (encode?.encoded_at) {
        expect(time(plan!.created_at!), path).toBeLessThanOrEqual(time(encode.encoded_at))
      }
    }
  })

  it('has a plan for every file a plan job decided, with a prediction only for an encode plan and a tested size only for a measured search skip', () => {
    const decided = runs.filter((job) => job.kind === 'plan' && job.state === 'done').flatMap(jobPaths)
    for (const path of decided) expect(planOf(path), path).toBeTruthy()
    const searched = [...jobOf.keys()].filter((path) => library.some((movie) => movie.path === path))
    for (const path of [...decided, ...searched]) {
      const plan = planOf(path)
      // the output of an applied encode has its real size, not an estimate
      const made = library.some((movie) => movie.path === path && movie.encode?.outcome === 'applied')
      if (plan && !made) {
        // estimated_size is the conversion prediction only; every skip is null
        expect(plan.estimated_size === null, path).toBe(plan.skipped_reason !== null)
        if (plan.skipped_reason === null) expect(plan.tested_size, path).toBeNull()
        else {
          // a skip may carry the tested size its search measured (issue #946);
          // gate skips and older records stay unknown
          const tested = ['saving below minimum', 'no size gain'].includes(plan.skipped_reason)
          if (!tested) expect(plan.tested_size, path).toBeNull()
          else if (plan.tested_size !== null) expect(plan.tested_size, path).toBeGreaterThan(0)
        }
        // a would-crop result or null, never a shorter shape
        expect(
          plan.tested_black_bars === null ||
            (Array.isArray(plan.tested_black_bars) && plan.tested_black_bars.length === 4),
          path,
        ).toBe(true)
      }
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

  it('has the encode numbers that follow from the sizes and the duration', () => {
    const rounded = (value: number) => Math.round(value * 100) / 100
    for (const { path, duration, encode } of library) {
      if (!encode || encode.outcome === 'skipped') continue
      const [h, m, s] = duration!.split(':').map(Number)
      const mbits = (size: number) => rounded((size * 8) / (h * 3600 + m * 60 + s) / 1_000_000)
      const { input_size, output_size } = encode as { input_size: number; output_size: number }
      expect(encode, path).toMatchObject({
        input_bitrate: mbits(input_size),
        output_bitrate: mbits(output_size),
        saved_percent: rounded((1 - output_size / input_size) * 100),
      })
    }
  })

  it('scanned a file after the encode whose result the scan shows', () => {
    for (const { path, encode } of library) {
      if (encode?.outcome !== 'applied') continue
      const scanned = time(detailOf(path).file.scanned_at!)
      // on a tie the film page lists the scan below the encode
      expect(scanned, path).toBeGreaterThan(time(encode.encoded_at!))
      expect(scanned, path).toBeLessThanOrEqual(Date.now())
    }
  })

  it('has the events of a running encode: it reuses the plan its search stored', () => {
    const encoding = stageRows.filter((job) => job.kind === 'encode' && job.state === 'running')
    for (const row of encoding) {
      const [path] = jobPaths(row)
      const plan = planOf(path)!
      const own = events.filter((event) => event.stage_job_id === row.id)
      // said once, before the first encode tick
      expect(own.map((event) => event.stage === 'crf-search'), path).toEqual(own.map((_, i) => i === 0))
      const probes = plan.probes!.map(({ crf, vmaf, measured_at }, i) => ({
        index: i + 1,
        count: plan.probes!.length,
        crf,
        vmaf,
        predicted_bytes: null,
        passed: vmaf! >= plan.target_vmaf!,
        cached: true,
        measured_at: measured_at ?? plan.created_at,
      }))
      expect(own[0], path).toMatchObject({
        target_vmaf: plan.target_vmaf,
        chosen: {
          crf: plan.crf,
          vmaf: plan.achieved_vmaf,
          predicted_bytes: plan.estimated_size,
          reason: null,
          source: 'plan',
        },
        probes,
        probe: probes.at(-1),
        source: 'plan',
        measured_at: plan.created_at,
      })
    }
  })

  it("has the server's detail text on every event", () => {
    // the texts of engine/plan.py, samples.py, search.py, pipeline.py and server/jobs.py
    for (const { stage, file, sample, probe, chosen, source, measured_at, detail } of events) {
      const expected: Record<string, unknown> = {
        decision: `deciding ${file.movie}`,
        bars: expect.stringMatching(/^(measuring black bars|no stable black bars|cropping top .+)$/),
        samples: `extracting sample ${sample?.index}/${sample?.count}`,
        'crf-search':
          source === 'plan'
            ? `using plan (probed ${measured_at}) · CRF ${chosen.crf}`
            : !probe
              ? undefined // the plan made from the search
              : chosen
                ? `search complete: ${probe.count} probes`
                : probe.vmaf === null
                  ? `sample ${probe.sample}/${probe.samples} (CRF ${probe.crf})`
                  : `CRF ${probe.crf}: VMAF ${probe.vmaf.toFixed(1)}`,
        encode: undefined,
        verify: 'checking the encoded artifact',
      }
      expect(Object.keys(expected)).toContain(stage)
      expect(detail, stage).toEqual(expected[stage])
    }
  })

  it('has a speed and a time left that follow from the percent, the start and the duration', () => {
    const encoding = stageRows.filter((job) => job.kind === 'encode' && job.state === 'running')
    for (const row of encoding) {
      const [path] = jobPaths(row)
      const last = events.filter((event) => event.stage_job_id === row.id).at(-1)
      const { percent, fps, avg_fps, eta_seconds } = last.encode
      const elapsed = (loadedAt - time(row.started_at!)) / 1000
      const left = (elapsed * (100 - percent)) / percent
      // the test's clock is a moment off the page's
      expect(Math.abs(eta_seconds - left) / left, `${eta_seconds} s left, not ${left}`).toBeLessThan(0.05)
      const seconds = durationFromClock(library.find((movie) => movie.path === path)!.duration)!
      const sourceFps = (avg_fps * elapsed) / ((percent / 100) * seconds)
      expect(sourceFps, `${path}: frames per second of the source`).toBeGreaterThan(23)
      expect(sourceFps, `${path}: frames per second of the source`).toBeLessThan(61)
      expect(Math.abs(fps / avg_fps - 1), path).toBeLessThan(0.1)
    }
  })

  it('takes as many samples as the duration and the config ask for', () => {
    const { quality } = get<Config>('/api/config')
    for (const row of stageRows.filter((job) => job.kind === 'crf-search')) {
      const own = events.filter((event) => event.stage_job_id === row.id)
      if (own.length === 0) continue
      const [path] = jobPaths(row)
      const seconds = durationFromClock(library.find((movie) => movie.path === path)!.duration)!
      // `sample_count_for` in engine/search.py
      const count = quality!.sample_count ?? Math.max(1, Math.ceil(seconds / quality!.sample_every!))
      expect(own.flatMap((event) => (event.sample ? [event.sample] : [])), path).toEqual(
        Array.from({ length: count }, (_, i) => ({ index: i + 1, count })),
      )
    }
  })

  it('names the test piece at work at every CRF, and its result keeps the last one', () => {
    const probed = events.filter((event) => event.probe && event.source !== 'plan')
    if (!events.some((event) => event.stage === 'samples')) return // no search in these events
    for (const { probe } of probed) expect(probe.samples).toBeGreaterThan(0)
    for (const { probe } of probed.filter((event) => event.probe.vmaf !== null)) {
      expect(probe.sample).toBe(probe.samples)
    }
    const atWork = probed.filter((event) => event.probe.vmaf === null)
    const [first] = atWork
    expect(atWork.slice(0, first.probe.samples).map((event) => event.probe.sample)).toEqual(
      Array.from({ length: first.probe.samples }, (_, i) => i + 1),
    )
  })

  it('says the same about a search in its stage row, its events and its plan', () => {
    const running = stageRows.filter((job) => job.state === 'running')
    for (const row of stageRows.filter((job) => job.kind === 'crf-search' && job.result)) {
      const [path] = jobPaths(row)
      const result = row.result as unknown as { source: string; measured_at: string | null }
      const plan = planOf(path)!
      if (result.source === 'plan') {
        expect(result.measured_at, path).toBe(plan.created_at)
        continue
      }
      const said = events.filter((event) => event.stage_job_id === row.id && event.chosen)
      // only the search of the run in work still has events: its encode follows
      const inWork = running.some((next) => next.id === row.id! + 1 && jobPaths(next)[0] === path)
      expect(said.length > 0, `job ${row.id}`).toBe(inWork)
      for (const event of said) {
        expect([event.source, event.chosen.source]).toEqual([result.source, result.source])
        expect(event.measured_at).toBe(result.measured_at)
      }
      // the search ends without a size, then the plan made from it says one
      if (inWork) {
        const sizes = said.map((event) => event.chosen.predicted_bytes)
        expect(sizes, path).toEqual([null, plan.estimated_size])
      }
      const cached = result.source === 'cache'
      for (const probe of plan.probes!) {
        // a probe measured in this search has no time of an earlier measurement
        expect([probe.cached, probe.measured_at], path).toEqual([cached, result.measured_at])
      }
    }
  })

  it('has only searches the server can make', () => {
    const settled = [
      ...library.flatMap(({ encode }) => (encode ? [encode] : [])),
      ...jobs.flatMap(entriesOf),
      ...stageRows.flatMap((row) => (row.kind === 'crf-search' && row.result ? [row.result] : [])),
    ] as { crf?: number | null; vmaf?: number | null; probe_count?: number | null }[]
    for (const { crf, vmaf, probe_count } of settled) {
      if (crf == null) continue
      expect(searchesOf(crf).flat(), `CRF ${crf}`).toContainEqual([crf, vmaf])
      if (probe_count != null)
        expect(searchesOf(crf).map((trail) => trail.length), `CRF ${crf}`).toContain(probe_count)
    }
    for (const { path } of library) {
      const plan = planOf(path)
      if (plan?.crf == null) continue
      expect(searchesOf(plan.crf), path).toContainEqual(
        plan.probes!.map((probe) => [probe.crf, probe.vmaf]),
      )
    }
    // the number of probes is unknown until the search has settled
    for (const event of events.filter((event) => event.probe)) {
      expect(event.probe.count).toBe(
        event.chosen ? searchesOf(event.chosen.crf)[0]?.length : null,
      )
    }
  })

  it('has a duration for every encode, and the pace that follows from them', () => {
    const encodes = library.flatMap(({ encode }) => (encode && encode.outcome !== 'skipped' ? [encode] : []))
    expect(encodes.filter((encode) => !encode.encode_seconds || encode.probe_seconds == null)).toEqual([])
    const newest = encodes
      .filter((encode) => encode.outcome === 'applied')
      .sort((a, b) => time(b.encoded_at!) - time(a.encoded_at!))
      .slice(0, 5)
    expect(snapshot.status.recent_encodes).toEqual(
      newest.map(({ encode_seconds, input_size }) => ({ encode_seconds, input_size })),
    )
    // an encode takes no longer than the stage that ran it
    const byPath = new Map(library.map((movie) => [movie.path, movie]))
    for (const row of stageRows.filter((job) => job.kind === 'encode' && job.state === 'done')) {
      const encode = byPath.get(jobPaths(row)[0])!.encode
      if (!encode) continue
      const seconds = (time(row.finished_at!) - time(row.started_at!)) / 1000
      expect(encode.encode_seconds, `job ${row.id}`).toBeLessThanOrEqual(seconds)
    }
  })

  it('marks only encode jobs as the watcher\'s: it submits no other kind', () => {
    expect(jobs.filter((job) => 'watcher' in job.payload && job.kind !== 'encode')).toEqual([])
    expect(stageRows.filter((job) => 'watcher' in job.payload)).toEqual([])
  })

  it('has the stage rows of every file a finished job worked on', () => {
    const rowsOf = new Map<string, Job[]>()
    for (const row of stageRows) {
      const [path] = jobPaths(row)
      rowsOf.set(path, [row, ...(rowsOf.get(path) ?? [])])
    }
    const dayAgo = Date.now() - 24 * 3600_000
    for (const run of runs) {
      if (!run.finished_at || run.kind === 'scan') continue
      // the server drops a stage row a day after it ended
      if (time(run.started_at!) < dayAgo + 60_000) continue
      const [path] = jobPaths(run)
      const rows = (rowsOf.get(path) ?? []).filter(
        (row) =>
          row.finished_at &&
          time(row.started_at!) >= time(run.started_at!) &&
          time(row.finished_at) <= time(run.finished_at!),
      )
      const kinds = rows.map((row) => row.kind)
      const what = `job ${run.id}`
      expect(rows.every((row) => row.payload.pipeline === run.kind), what).toBe(true)
      expect(rows.every((row) => row.id! > run.id!), what).toBe(true)
      const last = rows.at(-1)
      if (run.state === 'failed') {
        // what ended the job ended its last stage, there without the error's type
        expect(kinds, what).toEqual(['decision', 'crf-search', 'encode'])
        expect(last!.state, what).toBe('failed')
        expect(run.error, what).toMatch(/^\w+: /)
        expect(run.error!.replace(/^\w+: /, ''), what).toBe(last!.error)
        continue
      }
      expect(rows.every((row) => row.state === 'done'), what).toBe(true)
      const [entry] = entriesOf(run)
      if (entry.state === 'already_encoded') {
        expect(kinds, what).toEqual([])
        continue
      }
      const decision = rows[0].result as unknown as { eligible: boolean; reason: string | null }
      const search = rows[1]?.result as unknown as { reason: string | null } | undefined
      expect(decision.eligible, what).toBe(decision.reason === null)
      const encoded = run.kind === 'encode' && search?.reason === null
      expect(kinds, what).toEqual([
        'decision',
        ...(decision.eligible ? ['crf-search'] : []),
        ...(encoded ? ['encode'] : []),
      ])
      // an encode that ran has the measurements of its file in its outcome
      if (run.kind === 'encode') expect(entry.crf != null, what).toBe(encoded)
      if (encoded) {
        const result = last!.result as unknown as { encoded: boolean; declined: boolean; error: string | null }
        expect(result, what).toMatchObject({
          encoded: entry.state !== 'failed',
          declined: entry.state === 'skipped',
          // a declined swap has its reason in the run's outcome only
          error: entry.state === 'failed' ? entry.error : null,
        })
      }
    }
  })
})

describe('the fixture mock answers like the server (issue #767)', () => {
  it('sends the snapshot without an ETag header, so a reload gets the library again', () => {
    expect(fixtureMockClient()('/api/snapshot?fixture=busy').headers).not.toHaveProperty('etag')
  })

  it('keeps the scan time of a title while the page is open', () => {
    vi.useFakeTimers({ now: Date.parse('2026-12-01T10:00:00Z') })
    try {
      const get = open('busy')
      const [{ path }] = get<Snapshot>('/api/snapshot').library!
      const scannedAt = () =>
        get<MovieDetail>(`/api/movie?path=${encodeURIComponent(path)}`).file.scanned_at
      const first = scannedAt()
      vi.advanceTimersByTime(600_000)
      expect(scannedAt()).toBe(first)
    } finally {
      vi.useRealTimers()
    }
  })

  it('moves the times on every page load, also when only the cookie names the scenario', () => {
    vi.useFakeTimers({ now: Date.parse('2026-12-01T10:00:00Z') })
    try {
      const request = client('busy')
      const headers = { cookie: 'shrinkray-fixture=busy', accept: 'text/html,*/*;q=0.8' }
      const ranFor = () => {
        const { jobs } = JSON.parse(request('/api/snapshot', headers).body!) as Snapshot
        const running = jobs!.find((job) => job.state === 'running')!
        return Date.now() - time(running.started_at!)
      }
      const first = ranFor()
      vi.advanceTimersByTime(20 * 3600_000)
      // the page's own files are no page load
      request('/src/main.ts', { ...headers, accept: '*/*' })
      expect(ranFor()).toBe(first + 20 * 3600_000)
      // another session looks at another scenario, so only the cookie is right
      request('/?fixture=failures')
      request('/', headers)
      expect(ranFor()).toBe(first)
    } finally {
      vi.useRealTimers()
    }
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

  it('derives the best probe facts of a target-unreachable plan from its probes (issue #820)', () => {
    const get = open('unreachable')
    const library = get<Snapshot>('/api/snapshot?jobs_limit=100000').library!
    const plans = library.filter((movie) => movie.plan?.skipped_reason === 'target unreachable')
    expect(plans.length).toBeGreaterThanOrEqual(2)
    const best: number[] = []
    for (const movie of plans) {
      const plan = get<MovieDetail>(`/api/movie?path=${encodeURIComponent(movie.path)}`).plan!
      const probes = plan.probes!
      const top = [...probes].sort((a, b) => b.vmaf - a.vmaf || a.crf - b.crf)[0]
      expect(plan.best_probe_crf, movie.path).toBe(top.crf)
      expect(plan.best_probe_vmaf, movie.path).toBe(top.vmaf)
      best.push(plan.best_probe_vmaf!)
    }
    expect(best.some((vmaf) => vmaf > 80)).toBe(true)
    expect(best.some((vmaf) => vmaf <= 80)).toBe(true)
  })
})
