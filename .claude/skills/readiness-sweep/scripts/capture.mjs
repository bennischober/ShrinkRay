#!/usr/bin/env node
// Captures the dashboard as an operator sees it, together with what the server
// said at the same moment, so that every number and word on screen can be
// compared with the API response behind it (and, through truth.py, with the
// disk and the database).
//
// For every page x width x colour scheme it saves a full-page screenshot, the
// first screen ("fold"), the visible text, and - into summary.json - what a
// person cannot see at a glance: horizontal overflow, console errors, failed
// requests, undersized touch targets and the axe accessibility violations.
//
//   node capture.mjs --base http://127.0.0.1:8431 --token-file <instance>/data/token \
//        --out <sweep>/evidence/dashboard/<label> [--title "<library path>"]
//        [--pages overview,library] [--widths 1440,1024,390] [--schemes dark,light]
//        [--settle 2000] [--no-axe]
//
// The page list is read from the dashboard's own navigation, so a page added
// later is captured without editing this file. Playwright and axe are resolved
// from ui/node_modules - nothing is installed here.
import { createRequire } from 'node:module'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'

const here = dirname(fileURLToPath(import.meta.url))
const repo = execFileSync('git', ['-C', here, 'rev-parse', '--show-toplevel'], { encoding: 'utf8' }).trim()
const require = createRequire(join(repo, 'ui', 'package.json'))
const { chromium } = require('@playwright/test')

const args = new Map()
for (let i = 2; i < process.argv.length; i++) {
  const key = process.argv[i]
  if (!key.startsWith('--')) throw new Error(`unexpected argument ${key}`)
  const next = process.argv[i + 1]
  if (next === undefined || next.startsWith('--')) args.set(key.slice(2), true)
  else args.set(key.slice(2), process.argv[++i])
}
if (args.get('help') || process.argv.length <= 2) {
  const lines = readFileSync(fileURLToPath(import.meta.url), 'utf8').split('\n').slice(1)
  const header = lines.slice(0, lines.findIndex((l) => !l.startsWith('//')))
  console.log(header.map((l) => l.replace(/^\/\/ ?/, '')).join('\n'))
  process.exit(0)
}
const base = String(args.get('base') ?? '').replace(/\/$/, '')
const out = args.get('out') && resolve(String(args.get('out')))
if (!base || !out) throw new Error('--base and --out are required')
// No token at all (no --token-file, no TOKEN) captures the first visit of an
// operator who has not entered one: nothing is put in localStorage, because a
// stored empty string is a refused token to the app, a different state.
const token = args.get('token-file') ? readFileSync(String(args.get('token-file')), 'utf8').trim() : (process.env.TOKEN ?? '')
const seed = async (context) => {
  if (token) await context.addInitScript(([key, value]) => localStorage.setItem(key, value), [TOKEN_KEY, token])
}
const widths = String(args.get('widths') ?? '1440,1024,390').split(',').map(Number)
const schemes = String(args.get('schemes') ?? 'dark,light').split(',')
const settle = Number(args.get('settle') ?? 2000)
const title = args.get('title')
// The key the dashboard keeps its token under (TOKEN_KEY in ui/src/lib/api.ts).
// If it is renamed, every capture shows the token prompt and the check at the
// end of this file says so.
const TOKEN_KEY = 'shrinkray.token'
const API = ['status', 'snapshot', 'jobs', 'library', 'retained', 'config']

let AxeBuilder = null
if (!args.get('no-axe')) {
  try {
    AxeBuilder = require('@axe-core/playwright').default
  } catch {
    console.error('axe is not installed in ui/node_modules: capturing without the accessibility scan')
  }
}

mkdirSync(join(out, 'api'), { recursive: true })
const summary = { base, taken: new Date().toISOString(), api: {}, pages: [] }

// What the server says right now, with the same token the browser will use.
for (const name of API) {
  try {
    const response = await fetch(`${base}/api/${name}`, { headers: { Authorization: `Bearer ${token}` } })
    const body = await response.text()
    writeFileSync(join(out, 'api', `${name}.json`), body)
    summary.api[name] = { status: response.status, bytes: body.length }
  } catch (error) {
    summary.api[name] = { error: String(error) }
  }
}
if (title) {
  const response = await fetch(`${base}/api/movie?path=${encodeURIComponent(String(title))}`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  writeFileSync(join(out, 'api', 'movie.json'), await response.text())
  summary.api.movie = { status: response.status }
}

const browser = await chromium.launch()

// The pages the dashboard itself links to, unioned with the ones asked for.
const routes = new Set(String(args.get('pages') ?? 'overview,films,originals,settings').split(','))
if (!args.get('pages')) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } })
  await seed(context)
  const page = await context.newPage()
  await page.goto(`${base}/`)
  await page.waitForTimeout(settle)
  const linked = await page.$$eval('a[href^="#/"]', (links) => links.map((link) => link.getAttribute('href')))
  for (const href of linked) {
    const route = href.slice(2).split('?')[0].split('/')[0]
    if (route && route !== 'film') routes.add(route)
  }
  await context.close()
}
const targets = [...routes].map((route) => ({ name: route, hash: route === 'overview' ? '#/' : `#/${route}` }))
if (title) targets.push({ name: 'film', hash: `#/film/${encodeURIComponent(String(title))}` })

let authenticated = false
for (const scheme of schemes) {
  for (const width of widths) {
    const context = await browser.newContext({
      viewport: { width, height: width < 600 ? 844 : 900 },
      colorScheme: scheme,
      hasTouch: width < 600,
    })
    await seed(context)
    const folder = join(out, `${width}-${scheme}`)
    mkdirSync(folder, { recursive: true })
    // the pages of one width load side by side: a state that lasts seconds
    // (a probe, a swap) is then on every page of the capture, not on the first
    await Promise.all(targets.map(async (target) => {
      const page = await context.newPage()
      const record = { page: target.name, width, scheme, consoleErrors: [], failedRequests: [] }
      page.on('console', (message) => {
        if (message.type() === 'error') record.consoleErrors.push(message.text().slice(0, 300))
      })
      page.on('pageerror', (error) => record.consoleErrors.push(String(error).slice(0, 300)))
      page.on('requestfailed', (request) => record.failedRequests.push(`${request.failure()?.errorText} ${request.url()}`))
      page.on('response', (response) => {
        if (response.url().includes('/api/') && response.status() === 200) authenticated = true
        if (response.status() >= 400) record.failedRequests.push(`${response.status()} ${response.url()}`)
      })
      await page.goto(`${base}/${target.hash}`)
      // A busy server answers slowly: a page still on its loading or connecting
      // placeholder is not the page. Wait for it to clear - and if it never
      // does, that is recorded, because an operator would be looking at it too.
      // (an empty body also has no placeholder text: wait for some content first)
      const settled = () => {
        const text = document.body.innerText
        return text.length > 80 && !/Loading\b|CONNECTING/i.test(text)
      }
      await page.waitForFunction(settled, undefined, { timeout: 20000 }).catch(() => {})
      await page.waitForTimeout(settle)
      if (!(await page.evaluate(settled))) record.stillLoadingAfter20s = true
      await page.screenshot({ path: join(folder, `${target.name}.png`), fullPage: true })
      await page.screenshot({ path: join(folder, `${target.name}-fold.png`) })
      writeFileSync(join(folder, `${target.name}.txt`), await page.innerText('body'))
      Object.assign(
        record,
        await page.evaluate(() => {
          const root = document.documentElement
          // controls a pointer acts on; focusable text (tabindex=0 spans that
          // only show a tooltip) is counted apart, it is not a pointer target
          const interactive = [...document.querySelectorAll('a[href], button, input, select, summary, [role="button"], [role="link"]')]
          const focusableText = document.querySelectorAll('[tabindex="0"]:not(a):not(button):not([role="button"]):not([role="link"])').length
          const small = interactive
            .map((element) => ({ element, box: element.getBoundingClientRect() }))
            .filter(({ box }) => box.width > 0 && box.height > 0 && Math.min(box.width, box.height) < 24)
            .map(({ element, box }) => `${Math.round(box.width)}x${Math.round(box.height)} <${element.tagName.toLowerCase()}> ${(element.textContent ?? '').trim().slice(0, 40)}`)
          return {
            overflowPx: root.scrollWidth - root.clientWidth,
            pageHeightPx: root.scrollHeight,
            targetsUnder24px: small.length,
            focusableTextElements: focusableText,
            targetsUnder24pxSample: small.slice(0, 8),
          }
        }),
      )
      if (AxeBuilder) {
        try {
          const result = await new AxeBuilder({ page })
            .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
            .analyze()
          record.axe = result.violations.map((violation) => ({
            id: violation.id,
            impact: violation.impact,
            nodes: violation.nodes.length,
            first: violation.nodes[0]?.target?.join(' '),
            help: violation.help,
          }))
        } catch (error) {
          record.axeError = String(error).slice(0, 200)
        }
      }
      summary.pages.push(record)
      await page.close()
    }))
    await context.close()
  }
}
await browser.close()

summary.authenticated = authenticated
writeFileSync(join(out, 'summary.json'), JSON.stringify(summary, null, 1))

console.log(`captured ${summary.pages.length} page views into ${out}`)
if (!authenticated) {
  console.log('WARNING: the browser never got a 200 from /api/ - these captures show the token prompt, not the pages.')
  console.log('         Check the token, and whether TOKEN_KEY in ui/src/lib/api.ts still matches this script.')
}
for (const [name, info] of Object.entries(summary.api)) {
  if (info.status !== 200) console.log(`api/${name}: ${info.status ?? info.error}`)
}
for (const record of summary.pages) {
  const notes = []
  if (record.stillLoadingAfter20s) notes.push('STILL LOADING after 20 s - the capture shows a placeholder')
  if (record.overflowPx > 0) notes.push(`overflows ${record.overflowPx}px sideways`)
  if (record.consoleErrors.length) notes.push(`${record.consoleErrors.length} console errors`)
  if (record.failedRequests.length) notes.push(`${record.failedRequests.length} failed requests`)
  if (record.width < 600 && record.targetsUnder24px) notes.push(`${record.targetsUnder24px} targets under 24px`)
  if (record.axe?.length) notes.push(`axe: ${record.axe.map((violation) => `${violation.id}x${violation.nodes}`).join(', ')}`)
  if (notes.length) console.log(`${record.page} @${record.width} ${record.scheme}: ${notes.join('; ')}`)
}
console.log('A clean line here is not a pass: read the screenshots and the text against api/*.json.')
