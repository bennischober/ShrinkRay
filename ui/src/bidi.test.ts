import { describe, expect, it } from 'vitest'
import { runs } from './bidi'

/** the isolated runs of a text */
const isolated = (text: string) => runs(text).filter((_, i) => i % 2)

describe('right-to-left runs of a name', () => {
  it.each([
    ['מלחמה 1948 ושלום (2001).mkv', ['מלחמה 1948 ושלום']],
    ['הלב (חלק ב) (2001).mkv', ['הלב (חלק ב)']],
    ['הלב [חלק 2] (2001).mkv', ['הלב [חלק 2]']],
    ['(חלק א) הלב (2001).mkv', ['(חלק א) הלב']],
    ['12 קופים (1995).mkv', ['12 קופים']],
    ['/media/Filme/12 קופים/12 קופים.mkv', ['12 קופים', '12 קופים']],
    ['רוקי 2 (1979).mkv', ['רוקי 2']],
    ['רוקי 2.mkv', ['רוקי 2']],
    ['/media/רוקי 2/a.mkv', ['רוקי 2']],
    ['רוקי 2 2160p.mkv', ['רוקי 2']],
    ['רוקי.2.1979.mkv', ['רוקי.2']],
    // a number that belongs to what follows it stays behind the run
    ['שלום 5.1.mkv', ['שלום']],
    ['שלום 26.12.2001.mkv', ['שלום']],
    ['שלום 12 Angry Men (1957).mkv', ['שלום']],
    ['שלום 2.35 1080p.mkv', ['שלום']],
    ['שלום חברים (2001) 1080p.mkv', ['שלום חברים']],
    ['שלום 2001 1080p.mkv', ['שלום']],
    ['The Band (להקה) Part 1.mkv', ['להקה']],
    ['Part 12 להקה.mkv', ['להקה']],
    ['/media/סרטים/שלום.mkv', ['סרטים', 'שלום']],
    ['A film (2001).mkv', []],
  ])('%s', (text, expected) => {
    expect(isolated(text)).toEqual(expected)
    expect(runs(text).join('')).toBe(text)
  })
})
