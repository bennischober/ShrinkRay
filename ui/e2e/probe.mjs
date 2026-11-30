/**
 * The overflow/zoom/text-spacing probe (issue #636's evidence gatherer).
 *
 * Renders every page against the fixture rig at the widths the issue names
 * (320 / 390 / 768 / 1024 / 1440 / 2560) and reports, per page per width:
 *   - the document's horizontal overflow (scrollWidth - clientWidth; the
 *     DoD gate is <= 1 px of subpixel slack)
 *   - how many of `main`'s first two levels draw past the right edge
 *   - console errors
 * plus three WCAG passes:
 *   - SC 1.4.12 text spacing: the recommended metrics injected, re-measured
 *   - SC 1.4.4 zoom: 200% zoom simulated by halving the layout viewport
 *   - axe-core serious violations on the pages the known-failures list named
 *
 * Usage: from ui/, `npm run dev` in one terminal, then
 *   `node e2e/probe.mjs [--base http://localhost:5173] [--shot-dir DIR]`
 * `PROBE_CHROME=/path/to/chrome` pins the browser binary (the local
 * playwright browser download refuses this Ubuntu; CI uses its own).
 */
import { chromium } from 'playwright'
import AxeBuilder from '@axe-core/playwright'

const BASE = process.argv.includes('--base')
  ? process.argv[process.argv.indexOf('--base') + 1]
  : 'http://localhost:5173'
const SHOT_DIR = process.argv.includes('--shot-dir')
  ? process.argv[process.argv.indexOf('--shot-dir') + 1]
  : null

const WIDTHS = [320, 390, 768, 1024, 1440, 2560]
const HEIGHT = 844

// [fixture, hash, label] — the title hash rides the fixture's own title
const TITLE = {
  busy: '/media/Filme/Titel 0 (2000).mkv',
  'nasty-names':
    '/media/Filme/Lang/Ein sehr langer Filmtitel mit Untertitel und Jahreszahl (2019) [EN+FR+DE+ES+IT+JA+KO+ZH] 2160p UHD BluRay x265 10bit HDR DTS-HD MA 7.1-GRP.mkv',
  failures: '/media/Filme/Da/Anderer Titel (2021) 2160p WEB-DL.mkv',
}
const CASES = []
for (const fixture of ['busy', 'nasty-names', 'failures']) {
  for (const [hash, name] of [
    ['', 'overview'],
    ['#/library', 'library'],
    ['#/jobs', 'jobs'],
    ['#/retained', 'retained'],
    ['#/config', 'config'],
    [`#/title/${encodeURIComponent(TITLE[fixture])}`, 'title'],
  ]) {
    CASES.push({ fixture, hash, name })
  }
}
// the shell's own states: loading (offline) and the token prompt (locked)
for (const fixture of ['offline', 'locked']) {
  CASES.push({ fixture, hash: '', name: fixture === 'locked' ? 'token-prompt' : 'loading' })
}

async function measure(page) {
  return page.evaluate(() => {
    const doc = document.documentElement
    const escaped = []
    for (const el of document.querySelectorAll('main > *, main > * > *')) {
      const r = el.getBoundingClientRect()
      if (r.width === 0 || r.height === 0) continue
      if (r.right > doc.clientWidth + 1) escaped.push(`${el.tagName.toLowerCase()}.${el.className}`)
    }
    return { overflow: doc.scrollWidth - doc.clientWidth, escaped: escaped.slice(0, 5) }
  })
}

const TEXT_SPACING = `
  *, ::before, ::after {
    line-height: 1.5 !important;
    letter-spacing: 0.12em !important;
    word-spacing: 0.16em !important;
  }
  p, h1, h2, h3, h4, h5, h6, li, figcaption { margin-bottom: 2em !important; }
`

const browser = await chromium.launch({
  executablePath: process.env.PROBE_CHROME || undefined,
})
// one context per theme, theme set once at context creation (the e2e
// matrix's shape): a shared page accumulated hundreds of init scripts and
// skewed the axe spot checks on the first probe run
const contexts = new Map()
const pages = new Map()
async function pageFor(theme) {
  if (!pages.has(theme)) {
    const context = await browser.newContext({ viewport: { width: 320, height: HEIGHT } })
    await context.addInitScript((t) => localStorage.setItem('ms.theme', t), theme)
    const page = await context.newPage()
    page.on('console', (m) => {
      if (m.type() !== 'error') return
      if (m.text().includes('status of 503') || m.text().includes('status of 401')) return
      consoleErrors.push(m.text())
    })
    page.on('pageerror', (e) => consoleErrors.push(String(e)))
    contexts.set(theme, context)
    pages.set(theme, page)
  }
  return pages.get(theme)
}
const consoleErrors = []

const rows = []
const axeFindings = []

async function render(fixture, hash, width, theme) {
  const page = await pageFor(theme)
  await page.setViewportSize({ width, height: HEIGHT })
  await page.goto(`${BASE}/?fixture=${fixture}${hash}`, { waitUntil: 'load' })
  await page.evaluate(() => document.fonts.ready)
  // the entrance animations (page-fade 200 ms) leave text mid-fade — axe's
  // color-contrast measured blended colours in the first run
  await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished)))
  return page
}

for (const theme of ['dark', 'light']) {
  for (const { fixture, hash, name } of CASES) {
    for (const width of WIDTHS) {
      const page = await render(fixture, hash, width, theme)
      const m = await measure(page)
      rows.push({ case: `${name} · ${fixture} · ${theme}`, width, ...m })
      if (SHOT_DIR && width === 390 && theme === 'dark') {
        await page.screenshot({ path: `${SHOT_DIR}/${name}-${fixture}-390-dark.png`, fullPage: false })
      }
      if (SHOT_DIR && width === 1440 && theme === 'dark' && fixture === 'busy') {
        await page.screenshot({ path: `${SHOT_DIR}/${name}-busy-1440-dark.png`, fullPage: false })
      }
    }
  }
}

// SC 1.4.12 text spacing at the two phone widths, every page (busy fixture)
for (const width of [320, 390]) {
  for (const { fixture, hash, name } of CASES.filter((c) => c.fixture === 'busy' || c.fixture === 'locked')) {
    const page = await render(fixture, hash, width, 'dark')
    await page.addStyleTag({ content: TEXT_SPACING })
    await page.waitForTimeout(100)
    const m = await measure(page)
    rows.push({ case: `${name} · text-spacing · dark`, width, ...m })
  }
}

// SC 1.4.4 zoom: 200% zoom on a 1440/390 screen = a 720/195 CSS px viewport
for (const width of [195, 320, 720]) {
  for (const { fixture, hash, name } of CASES.filter((c) => c.fixture === 'busy')) {
    const page = await render(fixture, hash, width, 'dark')
    const m = await measure(page)
    rows.push({ case: `${name} · zoom200 · dark`, width, ...m })
  }
}

// axe spot checks: the pages the known-failures list named, plus a general pass
for (const [fixture, hash, name, width, theme] of [
  ['failures', '#/retained', 'retained', 1024, 'light'],
  ['failures', '#/retained', 'retained', 1440, 'light'],
  ['failures', '#/retained', 'retained', 390, 'dark'],
  ['failures', '#/config', 'config', 320, 'light'],
  ['busy', '', 'overview', 1024, 'light'],
  ['busy', '#/library', 'library', 390, 'dark'],
  ['failures', '#/jobs', 'jobs', 390, 'dark'],
  ['failures', `#/title/${encodeURIComponent(TITLE.failures)}`, 'title', 390, 'dark'],
]) {
  const page = await render(fixture, hash, width, theme)
  const axe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
    .analyze()
  const serious = axe.violations.filter((v) => v.impact === 'serious' || v.impact === 'critical')
  if (serious.length > 0) {
    axeFindings.push(`${name} · ${fixture} · ${width} · ${theme}: ${serious.map((v) => `${v.id}(${v.nodes.length})`).join(', ')}`)
    for (const v of serious) {
      for (const n of v.nodes.slice(0, 4)) {
        axeFindings.push(
          `    ${n.target.join(' ')} :: ${(n.failureSummary.match(/foreground color: [^,]+, background color: [^,]+/) || [n.failureSummary.split('\n')[1] ?? ''])[0]} :: ${n.html.slice(0, 110)}`,
        )
      }
    }
  }
}

await browser.close()

// ── report ──
const BAD = rows.filter((r) => r.overflow > 1 || r.escaped.length > 0)
console.log(`\n=== probe: ${rows.length} renders, ${BAD.length} failing ===`)
if (BAD.length > 0) {
  for (const r of BAD) {
    console.log(`FAIL ${r.case} @${r.width}: overflow=${r.overflow}px escaped=[${r.escaped.join('; ')}]`)
  }
} else {
  console.log('all pages: scrollWidth - clientWidth <= 1 at every width, nothing escapes right')
}
if (axeFindings.length > 0) {
  console.log(`\n=== axe serious violations ===\n${axeFindings.join('\n')}`)
} else {
  console.log('\naxe: zero serious/critical violations on the spot-checked pages')
}
if (consoleErrors.length > 0) {
  console.log(`\nconsole errors (${consoleErrors.length}): ${consoleErrors.slice(0, 5).join(' | ')}`)
}
// the per-page-per-width table the PR body needs (dark theme, busy + fixtures)
console.log('\n=== per page · width (overflow px, dark) ===')
const byCase = new Map()
for (const r of rows) {
  if (!r.case.includes('· dark') || r.case.includes('text-spacing') || r.case.includes('zoom200')) continue
  if (!byCase.has(r.case)) byCase.set(r.case, {})
  byCase.get(r.case)[r.width] = r.overflow
}
for (const [c, widths] of byCase) {
  console.log(`${c}: ${WIDTHS.map((w) => `${w}=${widths[w] ?? '—'}`).join('  ')}`)
}
