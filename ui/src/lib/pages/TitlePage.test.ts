import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/svelte'
import TitlePage from './TitlePage.svelte'
import { api, type Job, type Movie, type EncodeRecord, type MoviePlan, type RetainedFile } from '../api'
import type { FileProgressView } from '../progress.svelte'

/** Issue #635's component tests: the timeline renders each event from the
 * server fields the PR names — eligible+encoded, the skips, a discarded
 * verification, a failed attempt, and the live in-progress surface — and
 * the VMAF-vs-CRF chart carries its text alternative (the probe table). */

vi.mock('../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api')>()
  return { ...actual, api: { ...actual.api, movie: vi.fn() } }
})

const GIB = 1024 ** 3

function movie(overrides: Partial<Movie> = {}): Movie {
  return {
    path: '/m/a.mkv',
    name: 'a.mkv',
    category: 'C',
    size: 3 * GIB,
    duration: '01:00:00',
    codec: 'h264',
    resolution: [1920, 1080],
    hdr: false,
    encode: null,
    ...overrides,
  } as Movie
}

function encodeRec(overrides: Partial<EncodeRecord> = {}): EncodeRecord {
  return {
    id: 1,
    preset: 'VMAF>96',
    encoded_at: '2026-11-27T10:00:00Z',
    input_size: 3 * GIB,
    output_size: GIB,
    saved_percent: 66.7,
    crf: 22,
    vmaf: 96.03,
    encode_seconds: 3600,
    outcome: 'applied',
    outcome_reason: null,
    output_file: '/m/a.mkv',
    generation: 1,
    file_path: '/m/a.mkv',
    file_name: 'a.mkv',
    ...overrides,
  } as EncodeRecord
}

function plan(overrides: Partial<MoviePlan> = {}): MoviePlan {
  return {
    crf: 22,
    achieved_vmaf: 96.03,
    skipped_reason: null,
    estimated_size: GIB,
    created_at: '2026-11-27T09:00:00Z',
    encoder: 'svt_av1',
    encoder_preset: '5',
    target_vmaf: 96,
    stale: false,
    probes: [],
    ...overrides,
  }
}

function job(overrides: Partial<Job> = {}): Job {
  return {
    id: 1,
    kind: 'encode',
    payload: { path: '/m/a.mkv' },
    state: 'done',
    result: null,
    error: null,
    created_at: '2026-11-27T09:00:00Z',
    started_at: '2026-11-27T09:00:01Z',
    finished_at: '2026-11-27T10:00:00Z',
    ...overrides,
  }
}

function progress(overrides: Partial<FileProgressView> = {}): FileProgressView {
  return {
    jobId: 7,
    stage: 'crf-search',
    movie: 'a.mkv',
    path: '/m/a.mkv',
    step: 4,
    steps: 7,
    run: { done: 2, total: 5 },
    probe: { index: 3, count: 6, crf: 26, vmaf: 95.5, predicted_bytes: null, passed: false },
    probes: [],
    targetVmaf: 96,
    chosen: null,
    encode: null,
    sample: null,
    detail: null,
    source: null,
    measuredAt: null,
    etaSmoothed: null,
    encodeTicks: [],
    probeTicks: [],
    ...overrides,
  }
}

function renderPage(props: Record<string, unknown> = {}) {
  return render(TitlePage, {
    movie: movie(),
    targetVmaf: 96,
    allJobs: [],
    onback: () => {},
    ...props,
  })
}

function timelineSection(container: HTMLElement): HTMLElement {
  return screen.getByText('WHAT HAPPENED — NEWEST FIRST').closest('section')!
}

describe('TitlePage timeline (issue #635)', () => {
  afterEach(() => cleanup())

  it('renders an eligible, encoded title from the history record and the plan', async () => {
    vi.mocked(api.movie).mockResolvedValue({
      file: movie({ encode: encodeRec() as never }),
      history: [encodeRec()],
      plan: plan(),
    })
    const { container } = renderPage({ movie: movie({ encode: encodeRec() as never }) })
    await waitFor(() => expect(timelineSection(container).querySelectorAll('.entry').length).toBeGreaterThan(0))
    const tl = timelineSection(container).textContent ?? ''
    // the encode entry: date, duration, CRF, VMAF vs target, sizes
    expect(tl).toContain('Encoded')
    expect(tl).toContain('CRF 22')
    // 96.03 rounds to the target's side of the boundary: vmaf() keeps the
    // rounded value from MASKING the target (96.03 reads as 96.1, not 96.0)
    expect(tl).toContain('96.1')
    expect(tl).toContain('of target 96')
    expect(tl).toContain('3.00 GiB → 1.00 GiB')
    // the decision entry
    expect(tl).toContain('Eligible')
    // the CRF search entry with the plan's numbers
    expect(tl).toContain('Found CRF 22')
    expect(tl).toContain('predicted 1.00 GiB')
    // the header's status badge
    expect(container.querySelector('.status-line')!.textContent).toContain('Encoded')
  })

  it('reads a discarded verification as lost work, never as a successful encode (issue #625)', async () => {
    vi.mocked(api.movie).mockResolvedValue({
      file: movie({ size: 3 * GIB, encode: encodeRec({ outcome: 'discarded', outcome_reason: 'output not smaller' }) as never }),
      history: [encodeRec({ outcome: 'discarded', outcome_reason: 'output not smaller' })],
      plan: null,
    })
    const { container } = renderPage({
      movie: movie({ size: 3 * GIB, encode: encodeRec({ outcome: 'discarded', outcome_reason: 'output not smaller' }) as never }),
    })
    await waitFor(() => expect(timelineSection(container).querySelectorAll('.entry').length).toBeGreaterThan(0))
    const tl = timelineSection(container).textContent ?? ''
    expect(tl).toContain('Discarded')
    expect(tl).toContain('Output not smaller')
    expect(tl).toContain('original untouched')
    // the #625 bug: a discarded attempt must never read as an encode that saved
    expect(tl).not.toContain('Encoded — saved')
    expect(container.querySelector('.status-line')!.textContent).toContain('Discarded')
  })

  it('renders a failed attempt from the job trail\u2019s per-movie outcome', async () => {
    vi.mocked(api.movie).mockResolvedValue({
      file: movie(),
      history: [],
      plan: null,
    })
    const failedJob = job({
      id: 9,
      state: 'done',
      result: { outcomes: [{ movie: 'a.mkv', state: 'failed', error: 'HandBrake exited with code 2' }] },
    })
    const { container } = renderPage({ allJobs: [failedJob] })
    await waitFor(() => expect(timelineSection(container).querySelectorAll('.entry').length).toBeGreaterThan(0))
    const tl = timelineSection(container).textContent ?? ''
    expect(tl).toContain('Failed')
    expect(tl).toContain('#9')
  })

  it('renders the live work surface while the file is in progress', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: null })
    const { container } = renderPage({ runningProgress: progress() })
    await waitFor(() => expect(container.querySelector('.timeline')).not.toBeNull())
    // the Now entry carries the shared running-work component (stepper + ETA)
    expect(timelineSection(container).textContent).toContain('Now')
    expect(container.querySelector('.stepper')).not.toBeNull()
    expect(container.querySelector('[data-work-summary]')!.textContent).toContain('CRF search')
    expect(container.querySelector('[data-work-summary]')!.textContent).toContain('probe 3 of 6')
    // the header badge reads in progress with the live summary line
    const status = container.querySelector('.status-line')!.textContent ?? ''
    expect(status).toContain('In progress')
    expect(status).toContain('probe 3 of 6')
  })

  it('names the retained original and whether it is still present', async () => {
    vi.mocked(api.movie).mockResolvedValue({
      file: movie({ encode: encodeRec() as never }),
      history: [encodeRec()],
      plan: null,
    })
    const retained: RetainedFile = {
      source_path: '/m/a.mkv',
      retained_path: '/m/a.shrinkray-original',
      size_before: 3 * GIB,
      size_after: GIB,
      created_at: '2026-11-27T10:00:00Z',
      present: true,
    }
    const { container } = renderPage({ retainedFiles: [retained] })
    await waitFor(() => expect(timelineSection(container).querySelectorAll('.entry').length).toBeGreaterThan(0))
    const tl = timelineSection(container).textContent ?? ''
    expect(tl).toContain('a.shrinkray-original')
    expect(tl).toContain('still present')
  })

  it('renders the Scanned entry from missing_since only', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: null })
    const { container } = renderPage({ movie: movie({ missing: true, missing_since: '2026-11-26 08:00:00' } as never) })
    await waitFor(() => expect(container.querySelector('.timeline')).not.toBeNull())
    const tl = timelineSection(container).textContent ?? ''
    expect(tl).toContain('Scanned')
    expect(tl).toContain('MISSING SINCE')
  })

  // the driver's scanned_at (server commit 50266a8) rides /api/movie: the
  // Scanned entry shows the last scan beside the missing date (issue #635)
  it('renders the last scan beside the missing date', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: null })
    const { container } = renderPage({
      movie: movie({ missing: true, missing_since: '2026-11-26 08:00:00', scanned_at: '2026-11-25 21:14:00' } as never),
    })
    await waitFor(() => expect(container.querySelector('.timeline')).not.toBeNull())
    const tl = timelineSection(container).textContent ?? ''
    expect(tl).toContain('LAST SCANNED')
    expect(tl).toContain('MISSING SINCE')
  })
})

describe('TitlePage decision gates (issue #635)', () => {
  afterEach(() => cleanup())

  it('explains an HDR skip in plain words', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: plan({ crf: null, achieved_vmaf: null, skipped_reason: 'hdr not supported' }) })
    const { container } = renderPage()
    await waitFor(() => expect(timelineSection(container).querySelectorAll('.entry').length).toBeGreaterThan(0))
    const tl = timelineSection(container).textContent ?? ''
    expect(tl).toContain('Skipped — HDR — not supported yet')
    expect(tl).toContain('HDR sources are not supported yet')
  })

  it('explains a below-1080p skip with the resolution floor', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: plan({ crf: null, achieved_vmaf: null, skipped_reason: 'resolution too low' }) })
    const { container } = renderPage()
    await waitFor(() => expect(timelineSection(container).querySelectorAll('.entry').length).toBeGreaterThan(0))
    const tl = timelineSection(container).textContent ?? ''
    expect(tl).toContain('Resolution below 1080p class')
    expect(tl).toContain('Below the 1080p class')
  })

  it('says when no CRF saves space at this quality', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: plan({ crf: null, achieved_vmaf: null, skipped_reason: 'no size gain' }) })
    const { container } = renderPage()
    await waitFor(() => expect(timelineSection(container).querySelectorAll('.entry').length).toBeGreaterThan(0))
    expect(timelineSection(container).textContent).toContain('No CRF saves space at this quality')
  })
})

describe('TitlePage VMAF-vs-CRF chart (issue #635)', () => {
  afterEach(() => cleanup())

  it('renders the chart with the target line and the probe table as its text alternative', async () => {
    vi.mocked(api.movie).mockResolvedValue({
      file: movie(),
      history: [],
      plan: plan({
        probes: [
          { crf: 30, vmaf: 94.8 },
          { crf: 24, vmaf: 96.6 },
        ],
      }),
    })
    const { container } = renderPage()
    await waitFor(() => expect(container.querySelector('.chart')).not.toBeNull())
    const chart = container.querySelector('.chart')!
    const label = chart.getAttribute('aria-label') ?? ''
    expect(label).toContain('2 probes')
    expect(label).toContain('target VMAF 96')
    // the text alternative: the probe table carries the same numbers
    const table = container.querySelector('.probes')!
    const rows = [...table.querySelectorAll('tbody tr')]
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('CRF 30')
    expect(rows[0].textContent).toContain('94.8')
    expect(rows[0].textContent).toContain('✗ below target')
    expect(rows[1].textContent).toContain('CRF 24')
    expect(rows[1].textContent).toContain('✓')
    // the target line is drawn
    expect(chart.querySelector('.target-rule')).not.toBeNull()
  })
})

describe('TitlePage related jobs (issue #635)', () => {
  afterEach(() => cleanup())

  it('shows only this file\u2019s rows and collapses the library runs it was part of', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: null })
    const exact = job({ id: 5, kind: 'encode', payload: { path: '/m/a.mkv' } })
    const folderRun = job({ id: 9, kind: 'scan', payload: { paths: ['/m'] }, started_at: '2026-11-26T08:00:00Z' })
    const { container } = renderPage({ allJobs: [folderRun, exact] })
    await waitFor(() => expect(container.querySelectorAll('.job-row').length).toBeGreaterThan(0))
    // the exact row is visible and linked to the job
    const rows = [...container.querySelectorAll('.job-list > .job-row')]
    expect(rows).toHaveLength(1)
    expect(rows[0].getAttribute('href')).toBe('#/jobs/5')
    // the folder-level run is collapsed behind the count
    const details = container.querySelector('.runs')!
    expect(details.querySelector('summary')!.textContent).toContain('part of 1 library run')
    expect(details.textContent).toContain('#9')
  })

  it('does not count a library run as one of the file\u2019s own rows', async () => {
    vi.mocked(api.movie).mockResolvedValue({ file: movie(), history: [], plan: null })
    const { container } = renderPage({
      allJobs: [job({ id: 9, kind: 'scan', payload: { paths: ['/m'] } })],
    })
    await waitFor(() => expect(container.querySelector('.runs')).not.toBeNull())
    expect(container.querySelectorAll('.job-list > .job-row')).toHaveLength(0)
  })
})
