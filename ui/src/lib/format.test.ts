import { describe, expect, it } from 'vitest'
import { bitrate, bytes, crf, duration, durationFromClock, finishesAt, fps, isFailedOutcome, isStageRow, measuredAtLabel, percent, reasonText, recordStands, vmaf } from './format'
import type { LibraryPlan, Movie } from './api'

describe('duration', () => {
  it('renders the unit boundaries', () => {
    expect(duration(0)).toBe('0 s')
    expect(duration(59)).toBe('59 s')
    expect(duration(60)).toBe('1 min')
    expect(duration(3599)).toBe('59 min')
    expect(duration(3600)).toBe('1 h')
    expect(duration(86399)).toBe('23 h 59 min')
    expect(duration(86400)).toBe('1 d')
    expect(duration(86400 + 4 * 3600)).toBe('1 d 4 h')
  })

  it('drops the empty trailing unit', () => {
    expect(duration(7200)).toBe('2 h')
    expect(duration(2 * 86400)).toBe('2 d')
  })

  it('is an em dash for missing or negative input', () => {
    expect(duration(null)).toBe('—')
    expect(duration(undefined)).toBe('—')
    expect(duration(-1)).toBe('—')
    expect(duration(Number.NaN)).toBe('—')
  })
})

describe('durationFromClock', () => {
  it('reads the engine clock format in seconds', () => {
    expect(durationFromClock('01:02:03')).toBe(3723)
    expect(durationFromClock(null)).toBeNull()
    expect(durationFromClock('abc')).toBeNull()
  })
})

describe('bytes', () => {
  it('labels the 1024 divisor honestly', () => {
    expect(bytes(0)).toBe('—')
    expect(bytes(512)).toBe('512 B')
    expect(bytes(1024)).toBe('1.00 KiB')
    expect(bytes(1024 ** 2)).toBe('1.00 MiB')
    expect(bytes(1024 ** 3 * 1.24)).toBe('1.24 GiB')
    expect(bytes(1024 ** 4)).toBe('1.00 TiB')
  })

  it('is an em dash for missing input', () => {
    expect(bytes(null)).toBe('—')
    expect(bytes(-5)).toBe('—')
  })
})

describe('percent, vmaf, crf, bitrate', () => {
  it('renders percentages with one decimal', () => {
    expect(percent(42.53)).toBe('42.5%')
    expect(percent(null)).toBe('—')
  })

  it('keeps the printed VMAF on its side of the target (issue #599)', () => {
    expect(vmaf(95.96, 96)).toBe('95.9')
    expect(vmaf(96.01, 96)).toBe('96.1')
    expect(vmaf(96.04)).toBe('96.0')
    expect(vmaf(null, 96)).toBe('—')
  })

  it('renders CRF values and an em dash', () => {
    expect(crf(21)).toBe('21')
    expect(crf(null)).toBe('—')
  })

  it('renders bitrates in the larger unit when it helps', () => {
    expect(bitrate(4200)).toBe('4.2 Mbps')
    expect(bitrate(640)).toBe('640 kb/s')
    expect(bitrate(null)).toBe('—')
  })
})

describe('finishesAt (issue #631)', () => {
  it('shows the wall time only beyond 10 min', () => {
    const now = Date.UTC(2026, 10, 14, 19, 50)
    expect(finishesAt(600, now)).toBe('')
    expect(finishesAt(601, now)).toMatch(/^finishes ≈ \d{2}:\d{2}$/)
  })
})

describe('fps (issue #631)', () => {
  it('labels the frame rate', () => {
    expect(fps(12.34)).toBe('12.3 fps')
    expect(fps(null)).toBe('—')
  })
})

describe('measuredAtLabel', () => {
  it('shows a stored measurement time in local time', () => {
    const expected = new Date('2026-11-14T08:12:00Z')
      .toLocaleString('en-GB', {
        day: '2-digit',
        month: 'short',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      })
      .replace(',', '')
    expect(measuredAtLabel('2026-11-14 08:12:00')).toBe(expected)
    expect(measuredAtLabel(null)).toBe('unknown time')
  })
})

describe('reasonText', () => {
  it('translates the engine reasons and keeps an unknown one visible', () => {
    expect(reasonText('hdr not supported')).toBe('HDR — not supported yet')
    expect(reasonText('something new')).toBe('something new')
  })
})

describe('isStageRow', () => {
  it('recognises a per-file stage row by its pipeline payload', () => {
    expect(isStageRow({ payload: { pipeline: 'encode' } })).toBe(true)
    expect(isStageRow({ payload: {} })).toBe(false)
    expect(isStageRow({})).toBe(false)
  })
})

describe('isFailedOutcome', () => {
  it('counts a failed movie or plan entry and a declined swap, never a busy or HDR skip', () => {
    expect(isFailedOutcome({ movie: 'a', state: 'failed' })).toBe(true)
    expect(
      isFailedOutcome({ movie: 'b', state: 'skipped', error: 'the swap was declined: subtitles' }),
    ).toBe(true)
    expect(isFailedOutcome({ movie: 'c', state: 'skipped', error: 'hdr not supported' })).toBe(false)
    expect(isFailedOutcome({ movie: 'd', state: 'skipped', error: 'the file was busy' })).toBe(false)
    expect(isFailedOutcome({ movie: 'e', state: 'encoded' })).toBe(false)
    expect(isFailedOutcome({ movie: 'f', state: 'skip' })).toBe(false)
    expect(isFailedOutcome({ movie: 'g', state: 'error' })).toBe(true)
  })
})

describe('recordStands', () => {
  const movie = (encode: Movie['encode']): Movie =>
    ({
      path: '/m/a.mkv',
      name: 'a.mkv',
      category: 'C',
      duration: '01:00:00',
      codec: 'h264',
      resolution: [1920, 1080],
      size: 400,
      reclaimed_bytes: 600,
      hdr: false,
      encode,
      plan: null,
    }) as Movie
  const plan = (more: Partial<LibraryPlan> = {}): LibraryPlan => ({
    crf: 20,
    achieved_vmaf: 96,
    skipped_reason: null,
    estimated_size: null,
    tested_size: null,
    tested_black_bars: null,
    created_at: '2026-11-01 10:00:00',
    encoder: null,
    encoder_preset: null,
    target_vmaf: 96,
    min_saving_percent: 15,
    stale: false,
    ...more,
  })
  const encode = (more: Partial<NonNullable<Movie['encode']>> = {}): NonNullable<Movie['encode']> =>
    ({
      preset: 'VMAF>96',
      crf: 20,
      vmaf: 96,
      input_size: 1000,
      output_size: 400,
      saved_percent: 60,
      outcome: 'applied',
      ...more,
    }) as NonNullable<Movie['encode']>

  it('lets an applied record stand while the file is its input or output', () => {
    expect(recordStands(movie(encode()), plan())).toBe(true)
    expect(recordStands(movie(encode({ output_size: 300 })), plan())).toBe(false)
    expect(recordStands(movie(null), plan())).toBe(false)
  })

  it('counts a newer skip with the same reason over an older plan', () => {
    const skipped = encode({
      outcome: 'skipped',
      outcome_reason: 'no size gain',
      encoded_at: '2026-11-02 10:00:00',
    })
    expect(recordStands(movie(skipped), plan({ skipped_reason: 'no size gain' }))).toBe(true)
    expect(recordStands(movie(skipped), plan({ created_at: '2026-11-03 10:00:00' }))).toBe(false)
  })
})
