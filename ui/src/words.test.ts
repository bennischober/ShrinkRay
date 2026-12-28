import { describe, expect, it } from 'vitest'
import { dayAndTime, fileSize } from './words'

describe('the shared words', () => {
  it('shows a size below 1 GB in MB and never rounds a non-zero size to zero', () => {
    expect(fileSize(1_946_826)).toBe('1.9\u00a0MB')
    expect(fileSize(1_000)).toBe('<\u00a00.1\u00a0MB')
    expect(fileSize(42e9)).toBe('42\u00a0GB')
  })

  it('shows the year when a date is not in this year', () => {
    const now = new Date(2026, 11, 28, 12, 0).getTime()
    expect(dayAndTime(new Date(2026, 11, 19, 10, 25).getTime(), now).day).toBe('19 Dec')
    expect(dayAndTime(new Date(2025, 11, 19, 10, 25).getTime(), now).day).toBe('19 Dec 2025')
  })
})
