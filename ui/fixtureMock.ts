import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import type { Plugin } from 'vite'
import { busy, busyCached, busyHistory, FIXTURE_NOW, huge, stamp } from './fixtures/generated.js'
import crfSearches from './fixtures/crf-searches.json' with { type: 'json' }
import serverShape from './fixtures/server-shape.json' with { type: 'json' }
import { OVERVIEW } from './fixtures/overview.js'
import { FIXTURES, type Fixture } from './src/lib/fixtures.js'
import { isStageRow } from './src/lib/format.js'

/** The server's stage-row age window (issue #799): a terminated per-file
 * stage row is served for this many hours, then it is gone — the same
 * boundary `STAGE_RETENTION_HOURS` draws in `src/shrinkray/server/jobs.py`.
 * A literal here, because the mock cannot import the Python constant. */
const STAGE_RETENTION_HOURS = 24

/** The server's SERVED_RESULT_BYTES, a literal for the same reason. */
const SERVED_RESULT_BYTES = 512 * 1024

/** The server's `all_jobs` window rule (issue #799), mirrored for the dev
 * fixtures: finished runs, the watcher's finished one-file jobs and the
 * finished stage rows inside the age window each get the limit for themselves,
 * and every running or queued row comes on top — so the running folder job can
 * never drop out of a page the way it dropped out of the resident app's 100-row
 * window. A naive first-N slice would reproduce
 * exactly that crowd-out inside the fixture. An older run comes without its
 * results once the newer ones of its kind and state hold enough of them. The input is
 * the fixture's jobs array in any order; the output is newest-id first, every
 * row once. */
export function jobsWindow<
  T extends {
    id: number | null
    kind: string
    state: string
    payload: Record<string, unknown>
    finished_at?: string | null
    result?: unknown
  },
>(jobs: readonly T[], limit: number, now: Date = new Date()): (T & { result_omitted: boolean })[] {
  /** The server writes UTC without a zone (`YYYY-MM-DD HH:MM:SS`); the
   * fixtures carry ISO. Both are the same instant once the T/Z form parses. */
  const finishedMs = (job: T): number | null => {
    const raw = job.finished_at
    if (!raw) return null
    const iso = raw.includes('T') ? raw : `${raw.replace(' ', 'T')}Z`
    const parsed = Date.parse(iso)
    return Number.isNaN(parsed) ? null : parsed
  }
  const cutoff = now.getTime() - STAGE_RETENTION_HOURS * 3600 * 1000
  const live = (job: T) => job.state === 'running' || job.state === 'queued'
  const youngStage = (job: T) => {
    const finished = finishedMs(job)
    return isStageRow(job) && finished !== null && finished >= cutoff
  }
  const fromWatcher = (job: T) => job.payload.watcher != null
  // the newest `limit` rows of a kind, ranked by id like the server's
  // ORDER BY id DESC; a non-positive limit is an empty window
  const newest = (rows: T[]) =>
    limit > 0 ? rows.sort((a, b) => (a.id ?? 0) - (b.id ?? 0)).slice(-limit) : []
  const windowIds = new Set(
    [
      ...newest(jobs.filter((job) => !live(job) && !isStageRow(job) && !fromWatcher(job))),
      ...newest(jobs.filter((job) => !live(job) && !isStageRow(job) && fromWatcher(job))),
      ...newest(jobs.filter((job) => !live(job) && youngStage(job))),
    ].map((job) => job.id),
  )
  const kept = new Map<number, T>()
  for (const job of jobs) {
    const inWindow = job.id !== null && windowIds.has(job.id)
    if (!live(job) && !inWindow) continue
    if (job.id !== null) kept.set(job.id, job)
  }
  const newerBytes = new Map<string, number>()
  return [...kept.values()]
    .sort((a, b) => (b.id ?? 0) - (a.id ?? 0))
    .map((job) => {
      const like = `${job.kind} ${job.state} ${isStageRow(job)} ${fromWatcher(job)}`
      const newer = newerBytes.get(like) ?? 0
      const size = job.result ? JSON.stringify(job.result).length : 0
      newerBytes.set(like, newer + size)
      const omitted = size > 0 && newer >= SERVED_RESULT_BYTES
      return { ...job, result: omitted ? null : job.result, result_omitted: omitted }
    })
}

/** Which fixture key answers which GET route. */
const ROUTES: Record<string, keyof Fixture> = {
  '/api/status': 'status',
  '/api/library': 'library',
  '/api/jobs': 'jobs',
  '/api/retained': 'retained',
}

/** A time as the server writes it (`YYYY-MM-DD HH:MM:SS`, UTC), alone or in a
 * text: an event's `detail` names the time of the plan it uses. */
const TIMESTAMP = /\b\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\b/g

/** The fixture with every time moved from `FIXTURE_NOW` to `now`: a job that
 * started three minutes before the one started three minutes before the other
 * (issue #767: a fixed time beside a real clock ran for weeks). */
function onClock(fixture: Fixture, now: number): Fixture {
  return JSON.parse(JSON.stringify(fixture), (_key, value: unknown) =>
    typeof value === 'string'
      ? value.replace(TIMESTAMP, (time) =>
          stamp(Date.parse(`${time.replace(' ', 'T')}Z`) - FIXTURE_NOW + now),
        )
      : value,
  ) as Fixture
}

/** When a title was last scanned: an hour before the page loaded, or a minute
 * after its encode if that is later, because the row already shows the output. */
function scannedAt(encode: Fixture['library'][number]['encode'], loadedAt: number): string {
  const hourAgo = stamp(loadedAt - 3600_000)
  if (encode?.outcome !== 'applied' || !encode.encoded_at) return hourAgo
  const afterEncode = stamp(Date.parse(`${encode.encoded_at.replace(' ', 'T')}Z`) + 60_000)
  return afterEncode > hourAgo ? afterEncode : hourAgo
}

/** The plan of a file ShrinkRay made, as the server builds it from the encode's
 * record (issue #804): the search that led to it, without an estimate. */
function planOfEncode(encode: NonNullable<Fixture['library'][number]['encode']>) {
  const searches = crfSearches as unknown as Record<string, [number, number][][]>
  const searchedAt =
    encode.encoded_at && encode.encode_seconds != null
      ? stamp(Date.parse(`${encode.encoded_at.replace(' ', 'T')}Z`) - encode.encode_seconds * 1000)
      : null
  return {
    crf: encode.crf,
    achieved_vmaf: encode.vmaf,
    skipped_reason: null,
    estimated_size: null,
    created_at: searchedAt,
    encoder: 'svt_av1',
    encoder_preset: encode.encoder_preset ?? null,
    probe_encoder_preset: encode.encoder_preset ?? null,
    target_vmaf: 96,
    stale: false,
    estimate_note: null,
    probes: (searches[String(encode.crf)]?.[0] ?? []).map(([crf, vmaf]) => ({
      crf,
      vmaf,
      measured_at: null,
      cached: false,
    })),
    best_probe_crf: null,
    best_probe_vmaf: null,
  }
}

/** The probe with the highest recorded VMAF, the lower CRF on a tie, like the
 * server's `best_probe` (issue #820): `/api/movie`'s best-probe facts are
 * derived from the stored probes list, never served from the fixture's own
 * `best_probe_*` fields. */
function bestProbe(plan: Fixture['plans'][string]) {
  let best: { crf: number; vmaf: number } | null = null
  for (const probe of plan.probes ?? []) {
    if (
      best === null ||
      probe.vmaf > best.vmaf ||
      (probe.vmaf === best.vmaf && probe.crf < best.crf)
    )
      best = probe
  }
  return best
}

/** One title as `/api/movie` answers it, or null for a path the library does
 * not hold. Built from the library row, so the title page cannot tell another
 * story than the library (issue #767). */
function movieDetail(
  library: Fixture['library'],
  plans: Fixture['plans'],
  path: string | null,
  loadedAt: number,
) {
  const index = library.findIndex((movie) => movie.path === path)
  if (index < 0) return null
  const { encode: listed, reclaimed_bytes: _reclaimed, ...file } = library[index]
  const attempted = listed != null && listed.outcome !== 'skipped'
  const applied = listed?.outcome === 'applied'
  // the file at the path is the encode's output, not a source
  const made = applied && !listed.output_elsewhere
  const stored = made ? null : (plans[file.path] ?? null)
  const best =
    stored && stored.skipped_reason === 'target unreachable' ? bestProbe(stored) : null
  return {
    file: { ...file, scanned_at: scannedAt(listed, loadedAt), generation: made ? 1 : 0 },
    history: listed
      ? [
          {
            ...listed,
            id: index + 1,
            probe_encoder_preset: listed.encoder_preset,
            file_path: file.path,
            file_name: file.name,
            source_file: attempted ? file.path : null,
            output_file: applied ? file.path : null,
            output_elsewhere: listed.output_elsewhere ?? null,
            output_state: null,
            source_codec: attempted ? 'h264' : null,
            source_resolution: attempted ? (file.resolution ?? [1920, 1080]) : null,
            target_vmaf: attempted ? 96 : null,
            black_bars: attempted ? [0, 0, 0, 0] : null,
          },
        ]
      : [],
    plan: made
      ? planOfEncode(listed)
      : stored && {
          ...stored,
          best_probe_crf: best?.crf ?? null,
          best_probe_vmaf: best?.vmaf ?? null,
        },
  }
}

/** The library rows as the server sends them: each with the part of the title's
 * stored plan the list routes carry (issue #802). */
function withPlans(library: Fixture['library'], plans: Fixture['plans']) {
  return library.map((movie) => {
    const plan = plans[movie.path]
    if (!plan) return { ...movie, plan: null }
    const {
      probe_encoder_preset: _preset,
      probes: _probes,
      estimate_note: _note,
      best_probe_crf: _best_crf,
      best_probe_vmaf: _best_vmaf,
      ...listed
    } = plan
    return { ...movie, plan: listed }
  })
}

/** Scenarios that answer a status code instead of fixture data (issue #628):
 * `offline` is the app still starting (503 on every route), `locked` the
 * missing or refused token (401). The status code IS the scenario; the app
 * renders its stale notice / token prompt against it. */
const STATUS_SCENARIOS: Record<string, number> = {
  offline: 503,
  locked: 401,
}

/** The synthetic overlap probe's overlay (issue #628, review round 5 B3).
 * The real Jobs row #4 overlap is not reproducible on any fixture — #632
 * fixed its cause (the narrow KIND column) before this harness existed — so
 * the overlap check's sensitivity is proven on a deliberately-defective page
 * instead: for THIS fixture name only, the mock's page carries a script that
 * draws two clearly-labeled, absolutely-positioned text boxes over a Jobs
 * row's cells. The e2e probe test expects the overlap check to report exactly
 * that pair, the way a real page's own overlap would be reported; the check
 * itself and the allowlist are untouched. The mock is `apply: 'serve'`, so a
 * production build never carries any of this. */
const OVERLAP_PROBE_FIXTURE = 'overlap-probe'

const OVERLAY_SCRIPT = `
// SYNTHETIC overlap probe (issue #628, review round 5 B3) — dev fixture only.
// Two labeled boxes over a Jobs row give the e2e overlap check a defect to
// catch on a page whose real layout has none. Not product UI, not in the
// known-failures allowlist.
;(function () {
  var tries = 0
  var timer = setInterval(function () {
    tries += 1
    // the Jobs page renders after the snapshot fetch; take the first VISIBLE
    // row (every page stays mounted, hidden ones measure zero)
    var rows = document.querySelectorAll('main .entry .row')
    var row = null
    for (var i = 0; i < rows.length; i += 1) {
      if (rows[i].getBoundingClientRect().width > 0) { row = rows[i]; break }
    }
    if (row === null) {
      if (tries > 100) clearInterval(timer)
      return
    }
    clearInterval(timer)
    row.style.position = 'relative'
    var boxes = [
      ['overlap-probe-a', 'SYNTHETIC OVERLAP PROBE A', '8px'],
      ['overlap-probe-b', 'SYNTHETIC OVERLAP PROBE B', '56px'],
    ]
    for (var j = 0; j < boxes.length; j += 1) {
      var el = document.createElement('span')
      el.className = 'synthetic-overlap-probe ' + boxes[j][0]
      el.textContent = boxes[j][1]
      // loud, hand-set styling on purpose: the overlay is test scaffolding
      // that must be unmistakable in a screenshot, never mistaken for the
      // page's design
      el.style.cssText =
        'position:absolute;top:0;left:' + boxes[j][2] +
        ';width:120px;height:22px;z-index:9;background:#f2c94c;color:#111;' +
        'font:600 9px/22px monospace;text-align:center;white-space:nowrap;overflow:hidden;'
      row.appendChild(el)
    }
  }, 50)
})()
`

/** Dev-only mock of the dashboard's API, so a page renders against a
 * fixture with no resident process (issue #628). `?fixture=<name>` on any
 * request selects the scenario and it rides a cookie, so it sticks for the
 * BROWSER SESSION: two sessions can look at two scenarios at once, and a
 * server-global answer mixed one session's scenario into another's
 * (measured: a nasty-names page logged the offline scenario's 503s). Every
 * route is then answered from `ui/fixtures/<name>.json`.
 *
 * `apply: 'serve'` keeps this out of a production build: `dist/` never
 * contains it. */
export function fixtureMock(dir = resolve(process.cwd(), 'fixtures')): Plugin {
  const cache = new Map<string, Fixture>()
  /** the fixtures on the page's clock; a page load starts its own */
  const served = new Map<string, { fixture: Fixture; loadedAt: number }>()
  /** fallback for cookieless clients (curl): the last `?fixture=` seen */
  let scenario: string | null = null
  /** `busy-changing` moves the library on every poll (issue #661) */
  let changingPoll = 0

  /** One collection's ETag, the way the resident app tags them: the client
   * sends its known tags as If-None-Match, and an unchanged collection comes
   * back as null instead of a full payload (the poll is nearly free). The
   * mock ignoring this was the artifact #661 measured: the real client keeps
   * its arrays, but the dev server replaced 2 000 titles every second. */
  function tag(prefix: string, value: string): string {
    return `"fixture-${prefix}-${value}"`
  }

  function sentTags(req: { headers: Record<string, string | string[] | undefined> }): Set<string> {
    const raw = req.headers['if-none-match']
    const value = Array.isArray(raw) ? raw.join(', ') : (raw ?? '')
    return new Set(
      value
        .split(',')
        .map((t) => t.trim())
        .filter((t) => t.length > 0),
    )
  }

  function load(name: string): Fixture {
    const cached = cache.get(name)
    if (cached) return cached
    // the scale scenarios are generated (20 000 titles is megabytes of
    // invented JSON for no extra coverage); the small ones are files.
    // `busy-changing` is the same workload with a payload that moves every
    // poll (issue #661): the discrimination scenario for a mock-only fix.
    const generated =
      name === 'busy' || name === 'busy-changing'
        ? busy
        : name === 'busy-history'
          ? busyHistory
          : name === 'busy-cached'
            ? busyCached
            : name === 'huge'
            ? huge
            : (OVERVIEW[name] ?? null)
    const fixture = generated
      ? generated()
      : (JSON.parse(readFileSync(resolve(dir, `${name}.json`), 'utf8')) as Fixture)
    cache.set(name, fixture)
    return fixture
  }

  function onPageClock(name: string): { fixture: Fixture; loadedAt: number } {
    const known = served.get(name)
    if (known) return known
    const loadedAt = Date.now()
    const current = { fixture: onClock(load(name), loadedAt), loadedAt }
    served.set(name, current)
    return current
  }

  return {
    name: 'shrinkray-fixture-mock',
    apply: 'serve',
    transformIndexHtml(html, ctx) {
      // the overlay rides the served page, so the probe's DOM is the mock's
      // work, not the test's; only the probe fixture's page carries it
      const fixture = new URL(ctx.originalUrl ?? '/', 'http://localhost').searchParams.get('fixture')
      if (fixture !== OVERLAP_PROBE_FIXTURE) return html
      return { html, tags: [{ tag: 'script', children: OVERLAY_SCRIPT, injectTo: 'head' }] }
    },
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const url = new URL(req.url ?? '/', 'http://localhost')
        const requested = url.searchParams.get('fixture')
        if (requested !== null) {
          // invariant 3: the name is untrusted input. Only a known scenario
          // name is accepted — anything else (a typo, a `../` traversal)
          // never reaches the filesystem.
          if (!(FIXTURES as readonly string[]).includes(requested)) {
            res.statusCode = 400
            res.end(`unknown fixture: ${requested}`)
            return
          }
          scenario = requested
          res.setHeader('Set-Cookie', `shrinkray-fixture=${requested}; Path=/; SameSite=Lax`)
        }
        // the browser's cookie wins (it is the session that asked); the
        // sticky variable is the fallback for clients that send no cookie.
        // A cookie value the server never set (hand-edited, stale) is
        // untrusted input like the query parameter: ignored, not read from
        // the filesystem.
        const cookie = /(?:^|;\s*)shrinkray-fixture=([^;\s]+)/.exec(req.headers.cookie ?? '')
        const active =
          cookie && (FIXTURES as readonly string[]).includes(cookie[1]) ? cookie[1] : scenario
        // a page load starts the scenario's clock again, whether the query or
        // the cookie names it; the page's own files are no page load
        const isApi = url.pathname.startsWith('/api/')
        const isPage = !isApi && req.headers.accept?.includes('text/html')
        const opened = requested ?? (isPage ? active : null)
        if (opened !== null) served.delete(opened)
        if (active == null || !isApi) return next()
        // no answer at all: the connection is cut
        if (active === 'lost') {
          req.socket.destroy()
          return
        }
        if (active === 'overview-interrupted' && url.pathname === '/api/events') {
          res.statusCode = 502
          res.end()
          return
        }

        const forced = STATUS_SCENARIOS[active]
        if (forced !== undefined) {
          res.statusCode = forced
          res.setHeader('Content-Type', 'application/json')
          res.end(JSON.stringify({
            detail: forced === 503 ? 'the app is still starting' : 'unauthorized',
          }))
          return
        }

        let fixture: Fixture
        let loadedAt: number
        try {
          ;({ fixture, loadedAt } = onPageClock(active))
        } catch (error) {
          res.statusCode = 500
          res.end(`fixture ${active} is unreadable: ${String(error)}`)
          return
        }

        res.setHeader('Content-Type', 'application/json')
        const changing = active === 'busy-changing'
        if (changing && ['/api/snapshot', '/api/library'].includes(url.pathname)) changingPoll += 1
        const libraryTag = tag('lib', changing ? String(changingPoll) : active)
        const jobsTag = tag('jobs', active)
        // `busy-changing` is the one scenario whose library really moves:
        // a title nothing was decided about grows by one byte per poll (a copy
        // still being written), so the client receives a full (different)
        // library every poll. Every other scenario
        // is static, so its second poll comes back with both collections
        // null — exactly what the resident app answers.
        const growing = fixture.library.findIndex((m) => m.encode == null)
        const library = changing
          ? fixture.library.map((m, i) =>
              i === growing ? { ...m, size: (m.size ?? 0) + changingPoll } : m,
            )
          : fixture.library
        if (url.pathname === '/api/snapshot') {
          // no ETag header, like the server: the tags are in the body. With one,
          // the browser revalidated by itself after a reload and the page got
          // `library: null` for a library it did not have (issue #767)
          const sent = sentTags(req)
          res.end(
            JSON.stringify({
              status: fixture.status,
              jobs: sent.has(jobsTag)
                ? null
                : jobsWindow(fixture.jobs, Number(url.searchParams.get('jobs_limit') ?? 100)),
              failures: sent.has(jobsTag) ? null : fixture.failures,
              jobs_etag: jobsTag,
              library: sent.has(libraryTag) ? null : withPlans(library, fixture.plans),
              library_etag: libraryTag,
            }),
          )
          return
        }
        if (url.pathname === '/api/events') {
          // An event stream stays open, like the real one: ending it makes the
          // client reconnect, and whether that reconnect logs an error depends
          // on timing — which made one case's verdict change between runs.
          res.setHeader('Content-Type', 'text/event-stream')
          res.setHeader('Cache-Control', 'no-store')
          res.setHeader('Connection', 'keep-alive')
          res.write(fixture.events.map((event: unknown) => `data: ${JSON.stringify(event)}\n\n`).join(''))
          req.on('close', () => res.end())
          return
        }
        const jobMatch = url.pathname.match(/^\/api\/jobs\/(\d+)$/)
        if (jobMatch) {
          // the real route is GET /api/jobs/{job_id} (app.py): one job, or 404
          const found = fixture.jobs.find((j) => String(j.id) === jobMatch[1])
          if (!found) {
            res.statusCode = 404
            res.end(JSON.stringify({ detail: 'job not found' }))
            return
          }
          res.end(JSON.stringify(found))
          return
        }
        if (url.pathname === '/api/config') {
          res.end(JSON.stringify({ ...serverShape.config, ...fixture.config }))
          return
        }
        if (url.pathname === '/api/movie') {
          const detail = movieDetail(library, fixture.plans, url.searchParams.get('path'), loadedAt)
          if (!detail) res.statusCode = 404
          res.end(JSON.stringify(detail ?? { detail: 'movie not found in the library' }))
          return
        }
        const key = ROUTES[url.pathname]
        if (!key) return next()
        // the library route is ETag-cached by api.libraryChanged, like the
        // resident app's /api/library (304 with no body when unchanged)
        if (url.pathname === '/api/library') {
          res.setHeader('ETag', libraryTag)
          if (sentTags(req).has(libraryTag)) {
            res.statusCode = 304
            res.end()
            return
          }
        }
        // the jobs route answers through the same window rule the resident
        // app's /api/jobs gets from all_jobs (issue #799)
        if (url.pathname === '/api/jobs') {
          res.end(JSON.stringify(jobsWindow(fixture.jobs, Number(url.searchParams.get('limit') ?? 50))))
          return
        }
        res.end(
          JSON.stringify(
            url.pathname === '/api/library' ? withPlans(library, fixture.plans) : fixture[key],
          ),
        )
      })
    },
  }
}
