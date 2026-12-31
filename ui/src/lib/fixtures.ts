import emptyJson from '../../fixtures/empty.json' with { type: 'json' }
import startingJson from '../../fixtures/starting.json' with { type: 'json' }
import nastyNamesJson from '../../fixtures/nasty-names.json' with { type: 'json' }
import failuresJson from '../../fixtures/failures.json' with { type: 'json' }
import overlapProbeJson from '../../fixtures/overlap-probe.json' with { type: 'json' }
import unreachableJson from '../../fixtures/unreachable.json' with { type: 'json' }
import type { Config, FileFailures, Job, Movie, MoviePlan, RetainedFile, Status } from './api.js'

/** A scenario a page can be rendered against with no resident process
 * (issue #628): what the GET routes answer, plus the events the SSE stream
 * would have sent. `config` holds only what differs from an unconfigured
 * installation, and `plans` the stored plans by path; the mock builds
 * `/api/config` and `/api/movie` from them and the library, and puts each
 * plan into its library row.
 *
 * Times are UTC in the server's format and written as if the page loaded at
 * `FIXTURE_NOW` (`fixtures/generated.ts`); the mock moves them to the page's
 * clock. `fixtures.test.ts` checks what the mock serves against the server's
 * own field lists (issue #767).
 *
 * JSON cannot carry a tuple or a literal union, so some fields are
 * widened here (`resolution` arrives as `number[]`, `watcher`/`worker`/
 * `kind`/`state`, a failure's `kind` and an original's `new_version` as
 * `string`). Everything else is the API's own type: a field added to `Movie`,
 * `Job` or `Status` without a matching fixture value fails `npm run check`,
 * which is how a fixture cannot drift from the contract. */
export type Fixture = Omit<FixtureBody, 'status' | 'library' | 'jobs' | 'failures' | 'retained'> & {
  status: Omit<Status, 'watcher' | 'worker'> & {
    watcher: string
    worker?: string
  }
  library: (Omit<Movie, 'resolution' | 'plan'> & { resolution: number[] | null })[]
  jobs: (Omit<Job, 'kind' | 'state'> & { kind: string; state: string })[]
  failures: Omit<FileFailures, 'newest'> & {
    newest: (Omit<FileFailures['newest'][number], 'kind'> & { kind: string | null })[]
  }
  retained: (Omit<RetainedFile, 'new_version'> & { new_version?: string | null })[]
}

type FixtureBody = {
  status: Status
  library: Movie[]
  jobs: Job[]
  failures: FileFailures
  retained: RetainedFile[]
  config: Config
  plans: Record<string, MoviePlan>
  events: unknown[]
}

// The hand-written fixtures, checked against the contract above. Type-only:
// the dev mock reads the JSON files itself, so these statements are the
// drift check the DoD asks for, not a runtime map.
emptyJson satisfies Fixture
startingJson satisfies Fixture
nastyNamesJson satisfies Fixture
failuresJson satisfies Fixture
overlapProbeJson satisfies Fixture
unreachableJson satisfies Fixture

/** The scenarios `?fixture=<name>` knows — the one list the dev mock
 * validates the query parameter against before it touches the filesystem
 * (invariant 3: the name is untrusted input). Adding a scenario is adding
 * its JSON (or generator, or status mapping) plus its name here. */
export const FIXTURES = [
  'empty',
  // the boot window: the recovery walk runs, nothing has started (issue #840)
  'starting',
  'nasty-names',
  'failures',
  'busy',
  // the #661 discrimination scenario: the busy workload whose library
  // payload changes on every poll, so the ETag path cannot mask the cost
  'busy-changing',
  'busy-history',
  'busy-cached',
  'huge',
  'offline',
  'locked',
  // the synthetic overlap probe (issue #628, review round 5 B3): its page is
  // the ONLY one the dev mock defaces — see fixtureMock.ts's overlay script
  'overlap-probe',
  // target-unreachable skips with best-probe facts above and below the floor
  // (issue #820)
  'unreachable',
  // no answer at all, not even an error (the browser only)
  'lost',
  // the states of the new dashboard's Overview (`fixtures/overview.ts`)
  'overview',
  'overview-errors',
  'overview-testing',
  'overview-first-day',
  'overview-finishing',
  'overview-pausing',
  'overview-paused',
  'overview-manual',
  'overview-window',
  'overview-disk-full',
  'overview-scanning',
  'overview-preparing',
  'overview-not-working',
  'overview-waiting',
  'overview-copying',
  'overview-done',
  'overview-idle-errors',
  // polls are answered, the live events are not
  'overview-interrupted',
] as const

export type FixtureName = (typeof FIXTURES)[number]
