/// <reference types="node" />
import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

/** The contrast audit as a test (issue #636, WCAG 2.2 AA SC 1.4.3 / 1.4.11):
 * every audited pair's ratio is computed from the token values in
 * `tokens.css` — the same hex values the browser ships — so a token change
 * that drops a pair below its floor fails here before it ships. The
 * measurement method is the WCAG relative-luminance formula on the hex
 * values (no screenshots, no browser). */

// vitest's css pipeline turns a `?raw` import of a stylesheet into an empty
// string (measured), so the file is read from disk; vitest runs from the
// ui/ root (the `test` npm script), so the path is stable
const css = readFileSync(resolve(process.cwd(), 'src/tokens.css'), 'utf8')

/** A theme block's hex token values, parsed from the source of truth. */
function themeVars(selector: string): Record<string, string> {
  const start = css.indexOf(selector)
  if (start === -1) throw new Error(`theme block ${selector} not found`)
  const open = css.indexOf('{', start)
  const body = css.slice(open + 1, css.indexOf('}', open))
  const vars: Record<string, string> = {}
  for (const m of body.matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6})\b/g)) vars[m[1]] = m[2]
  return vars
}

const DARK = themeVars(":root,\n:root[data-theme='dark']")
const LIGHT = themeVars(":root[data-theme='light']")

function luminance(hex: string): number {
  const h = hex.replace('#', '')
  if (h.length !== 6) throw new Error(`not a hex colour: ${hex}`)
  const [r, g, b] = [0, 2, 4]
    .map((i) => parseInt(h.slice(i, i + 2), 16) / 255)
    .map((c) => (c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

/** The WCAG contrast ratio of two hex colours. */
function ratio(a: string, b: string): number {
  const [l1, l2] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (l1 + 0.05) / (l2 + 0.05)
}

/** An rgba() value composited over a hex ground — the effective ground a
 * text on a hatched row sits on. */
function composite(rgba: string, ground: string): string {
  const m = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+))?\s*\)/.exec(rgba)
  if (!m) throw new Error(`not an rgba colour: ${rgba}`)
  const [r, g, b] = [1, 2, 3].map((i) => parseInt(m[i], 10))
  const alpha = m[4] === undefined ? 1 : Number(m[4])
  const base = ground.replace('#', '')
  const channels = [r, g, b]
  const out = [0, 1, 2].map((k) =>
    Math.round(alpha * channels[k] + (1 - alpha) * parseInt(base.slice(k * 2, k * 2 + 2), 16)),
  )
  return '#' + out.map((v) => v.toString(16).padStart(2, '0')).join('')
}

const GROUNDS = ['ground', 'panel', 'panel-raised', 'panel-active', 'rail']
const TEXT_INKS = ['ink', 'ink-dim', 'ink-faint', 'teal-ink', 'amber', 'red', 'ok']

describe('token contrast, both themes (issue #636)', () => {
  it('every text token clears 4.5:1 on every ground of its theme (SC 1.4.3)', () => {
    for (const [name, vars] of [
      ['dark', DARK],
      ['light', LIGHT],
    ] as const) {
      for (const ink of TEXT_INKS) {
        for (const ground of GROUNDS) {
          const r = ratio(vars[ink], vars[ground])
          expect(r, `${name} --${ink} on --${ground} (${vars[ink]} / ${vars[ground]})`).toBeGreaterThanOrEqual(4.5)
        }
      }
    }
  })

  it('the focus ring and state borders clear 3:1 on every ground (SC 1.4.11)', () => {
    for (const [name, vars] of [
      ['dark', DARK],
      ['light', LIGHT],
    ] as const) {
      for (const ground of GROUNDS) {
        const r = ratio(vars['teal'], vars[ground])
        expect(r, `${name} --teal on --${ground}`).toBeGreaterThanOrEqual(3)
      }
    }
  })

  it('the control boundary clears 3:1 on every ground a control sits on (SC 1.4.11)', () => {
    // controls sit on panel, panel-raised and the page ground; the light
    // theme's also on the rail (the theme toggle)
    for (const [name, vars, grounds] of [
      ['dark', DARK, ['ground', 'panel', 'panel-raised']],
      ['light', LIGHT, ['ground', 'panel', 'panel-raised', 'rail']],
    ] as const) {
      for (const ground of grounds) {
        const r = ratio(vars['control-border'], vars[ground])
        expect(r, `${name} --control-border on --${ground}`).toBeGreaterThanOrEqual(3)
      }
    }
  })

  it('the primary action keeps its ground-on-teal text readable (SC 1.4.3)', () => {
    expect(ratio(DARK['ground'], DARK['teal'])).toBeGreaterThanOrEqual(4.5)
    expect(ratio(LIGHT['ground'], LIGHT['teal'])).toBeGreaterThanOrEqual(4.5)
  })

  it('text on a running row keeps 4.5:1 on the amber hatch composite (SC 1.4.3)', () => {
    // the hatch token's rgba, composited over the panel it stripes: the
    // effective ground under the row's ink-dim text
    // the COLON anchors the search at the declaration: a bare name match
    // lands in the token's own explanatory comment first and measured
    // --hatch-work's grey rgba instead of the amber hatch (issue #754
    // round 2, finding 1)
    const hatchAt = css.indexOf('--hatch-progress:')
    if (hatchAt === -1) throw new Error('--hatch-progress not found')
    const rgba = /rgba\([^)]*\)/.exec(css.slice(hatchAt))
    if (rgba == null) throw new Error('--hatch-progress carries no rgba to audit')
    for (const [name, vars] of [
      ['dark', DARK],
      ['light', LIGHT],
    ] as const) {
      const ground = composite(rgba[0], vars['panel'])
      expect(
        ratio(vars['ink-dim'], ground),
        `${name} --ink-dim on the --hatch-progress composite (${ground})`,
      ).toBeGreaterThanOrEqual(4.5)
    }
  })
})
