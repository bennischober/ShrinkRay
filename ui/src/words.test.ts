import { describe, expect, it } from 'vitest'
import { dayAndTime, fileSize, spaceLeft } from './words'

describe('the shared words', () => {
  it('shows a size below 1 GB in MB and never rounds a non-zero size to zero', () => {
    expect(fileSize(1_946_826)).toBe('1.9\u00a0MB')
    expect(fileSize(1_000)).toBe('<\u00a00.1\u00a0MB')
    expect(fileSize(42e9)).toBe('42\u00a0GB')
  })

  it('shows free space in MB below 1 GB, rounded down and never zero for a non-zero amount', () => {
    expect(spaceLeft(0)).toBe('0.0\u00a0MB')
    expect(spaceLeft(1)).toBe('<\u00a00.1\u00a0MB')
    expect(spaceLeft(50_000_000)).toBe('50.0\u00a0MB')
    expect(spaceLeft(99_999_999)).toBe('99.9\u00a0MB')
    expect(spaceLeft(600_000_000)).toBe('600.0\u00a0MB')
    expect(spaceLeft(1_060_000_000)).toBe('1\u00a0GB')
  })

  it('shows the year when a date is not in this year', () => {
    const now = new Date(2026, 11, 28, 12, 0).getTime()
    expect(dayAndTime(new Date(2026, 11, 19, 10, 25).getTime(), now).day).toBe('19 Dec')
    expect(dayAndTime(new Date(2025, 11, 19, 10, 25).getTime(), now).day).toBe('19 Dec 2025')
  })
})
