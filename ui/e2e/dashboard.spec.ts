import AxeBuilder from '@axe-core/playwright'
import { expect, test, type Page } from '@playwright/test'

/** The dashboard at `#/` (issues #901-#906): every page at the four widths in
 * both themes, the promises of its frame about place, Back, unknown links,
 * titles, the phone bar and the keyboard, and the saved addresses of the
 * dashboard it replaced. */

const FILM = '/media/Filme/Titel 0 (2000).mkv'
const filmHash = (path: string) => `#/film/${encodeURIComponent(path)}`

const PAGES = [
  // the state of the `busy` scenario, which most checks open
  { hash: '#/', heading: /^Converting, \d+ errors$/ },
  { hash: '#/films', heading: 'Films' },
  // says what the originals take up (issue #904)
  { hash: '#/originals', heading: /^(No originals|[\d,]+ originals? takes? up \d[\d,.]*\s[GT]B)$/ },
  { hash: '#/settings', heading: 'Settings' },
  { hash: '#/nowhere', heading: 'Page not found' },
  { hash: '#/film/%E0%A4%A', heading: 'Invalid link' },
  { hash: filmHash('/media/not there.mkv'), heading: 'Film not found' },
]

const SCENARIOS = [
  { name: 'busy', film: FILM },
  { name: 'empty', film: null, overview: 'No films listed' },
  {
    name: 'nasty-names',
    overview: /^Idle, /,
    film: '/media/Filme/Lang/Ein sehr langer Filmtitel mit Untertitel und Jahreszahl (2019) [EN+FR+DE+ES+IT+JA+KO+ZH] 2160p UHD BluRay x265 10bit HDR DTS-HD MA 7.1-GRP.mkv',
  },
  {
    name: 'unreachable',
    overview: /^Idle, /,
    film: '/media/Filme/Grainy Film (2015) 1080p WEB-DL.mkv',
  },
  { name: 'locked', film: null },
]

const phone = (page: Page) => (page.viewportSize()?.width ?? 0) < 760

/** Collects console errors; the 401 of the locked scenario is the scenario. */
function watchErrors(page: Page, expected?: string): string[] {
  const errors: string[] = []
  page.on('console', (message) => {
    if (message.type() !== 'error') return
    if (expected && message.text().includes(`status of ${expected}`)) return
    errors.push(message.text())
  })
  page.on('pageerror', (error) => errors.push(String(error)))
  return errors
}

async function expectSoundLayout(page: Page): Promise<void> {
  const problems = await page.evaluate(() => {
    const out: string[] = []
    const width = document.documentElement.clientWidth
    if (document.documentElement.scrollWidth > width + 1) out.push('scrolls sideways')
    for (const el of document.querySelectorAll('main *, nav a, header *')) {
      const rect = el.getBoundingClientRect()
      // the text for screen readers is clipped to a pixel on purpose
      if (rect.width <= 1 || rect.height === 0) continue
      if (rect.right > width + 1) out.push(`${el.tagName} ${el.className} ends at ${rect.right}`)
    }
    // the children of a row, of the navigation and of the header never overlap
    for (const row of document.querySelectorAll('nav, nav a, header, main a, main li, .command')) {
      const rects = [...row.children]
        .map((el) => el.getBoundingClientRect())
        .filter((r) => r.width > 1 && r.height > 0)
      rects.forEach((a, i) => {
        for (const b of rects.slice(i + 1)) {
          if (
            Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 &&
            Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1
          )
            out.push(`overlap in ${row.tagName} ${row.className}`)
        }
      })
    }
    for (const el of document.querySelectorAll('[aria-labelledby]')) {
      for (const id of el.getAttribute('aria-labelledby')!.split(/\s+/))
        if (!document.getElementById(id)) out.push(`aria-labelledby names a missing #${id}`)
    }
    return out.slice(0, 5)
  })
  expect(problems).toEqual([])
}

async function expectAccessible(page: Page): Promise<void> {
  const axe = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
    .analyze()
  const serious = axe.violations.filter((v) => v.impact === 'serious' || v.impact === 'critical')
  expect(serious.map((v) => `${v.id}: ${v.nodes[0]?.target}`)).toEqual([])
}

for (const scenario of SCENARIOS) {
  for (const theme of ['light', 'dark'] as const) {
    test(`dashboard · ${scenario.name} · ${theme}`, async ({ page }, testInfo) => {
      test.setTimeout(120_000)
      await page.emulateMedia({ colorScheme: theme })
      const errors = watchErrors(page, scenario.name === 'locked' ? '401' : undefined)
      const pages = scenario.film
        ? [...PAGES, { hash: filmHash(scenario.film), heading: null }]
        : PAGES
      await page.goto(`/?fixture=${scenario.name}#/`)
      for (const { hash, heading } of pages) {
        await page.evaluate((h) => (location.hash = h), hash)
        await expect(page.locator('h1')).toHaveCount(1)
        const h1 =
          scenario.name === 'locked'
            ? 'Enter your access key'
            : hash === '#/' && scenario.overview
              ? scenario.overview
              : heading
        if (h1) await expect(page.locator('h1')).toHaveText(h1)
        await page.evaluate(() => document.fonts.ready)
        await expectSoundLayout(page)
        await expectAccessible(page)
      }
      await page.screenshot({
        path: `test-results/screenshots/dashboard-${scenario.name}-${theme}-${testInfo.project.name}.png`,
      })
      expect(errors).toEqual([])
    })
  }
}

/** Every state of the Overview (issue #902), each with its scenario: laid out
 * soundly and accessible at every width in both themes. */
const STATES = [
  { name: 'overview', heading: 'Converting' },
  { name: 'overview-errors', heading: /^Converting, \d+ errors$/ },
  { name: 'overview-testing', heading: 'Testing' },
  { name: 'overview-first-day', heading: /^Testing film 1 of \d+$/ },
  { name: 'overview-finishing', heading: 'Finishing' },
  { name: 'overview-pausing', heading: 'Pausing after this film' },
  { name: 'overview-paused', heading: /^Paused since / },
  { name: 'overview-manual', heading: 'Waiting for a conversion you started yourself' },
  { name: 'overview-window', heading: 'Waiting until 22:00' },
  { name: 'overview-disk-full', heading: 'Stopped: disk almost full' },
  { name: 'overview-scanning', heading: 'Looking through your folder' },
  { name: 'overview-preparing', heading: 'Preparing' },
  { name: 'overview-not-working', heading: 'Stopped' },
  { name: 'overview-waiting', heading: /^Idle, \d+ of \d+ done$/ },
  { name: 'overview-copying', heading: 'Being copied' },
  { name: 'overview-done', heading: /^Idle, \d+ of \d+ done$/ },
  { name: 'overview-idle-errors', heading: 'Idle, 1 error' },
  { name: 'overview-interrupted', heading: 'Converting' },
  { name: 'starting', heading: 'Starting' },
  { name: 'failures', heading: /./ },
  { name: 'offline', heading: 'The server answers with an error' },
  { name: 'lost', heading: 'No connection to server' },
]

for (const state of STATES) {
  for (const theme of ['light', 'dark'] as const) {
    test(`Overview · ${state.name} · ${theme}`, async ({ page }, testInfo) => {
      test.setTimeout(120_000)
      await page.emulateMedia({ colorScheme: theme })
      await page.goto(`/?fixture=${state.name}#/`)
      await expect(page.locator('h1')).toHaveText(state.heading, { timeout: 20_000 })
      if (state.name === 'overview-interrupted')
        await expect(page.getByText('Live progress is interrupted.')).toBeVisible({ timeout: 20_000 })
      await page.evaluate(() => document.fonts.ready)
      await expectSoundLayout(page)
      await expectAccessible(page)
      await page.screenshot({
        fullPage: true,
        path: `test-results/screenshots/state-${state.name}-${theme}-${testInfo.project.name}.png`,
      })
    })
  }
}

/** A file the watcher is still copying, on its page and in the Films list
 * (issue #945): the box and the status line say why it waits. */
test('a film that is still being copied shows why it waits', async ({ page }) => {
  const copying = '/media/Filme/Being Copied (2026).mkv'
  for (const theme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: theme })
    await page.goto(`/?fixture=overview-copying${filmHash(copying)}`)
    await expect(page.locator('main h2').first()).toHaveText('Still being copied')
    await expect(
      page.getByText('The file is still growing. ShrinkRay waits until the copy is complete.'),
    ).toBeVisible()
    await expect(page.getByText('Noticed in the folder.')).toBeVisible()
    await page.evaluate(() => document.fonts.ready)
    await expectSoundLayout(page)
    await expectAccessible(page)
    await page.goto('/?fixture=overview-copying#/films')
    const row = page.locator('main li a[title="Being Copied (2026).mkv"]')
    await expect(row).toContainText(
      /still being copied\. Its turn comes once the copy is complete\./,
    )
    await expectSoundLayout(page)
    await expectAccessible(page)
  }
})

/** A film left alone after a test, with its tested size and bars (issue #946):
 * the box text, the long bar label and the estimate bar at all four widths
 * in both themes. */
for (const theme of ['light', 'dark'] as const) {
  test(`a film left alone after a test · ${theme}`, async ({ page }, testInfo) => {
    test.setTimeout(120_000)
    await page.emulateMedia({ colorScheme: theme })
    const errors = watchErrors(page)
    const left = '/media/Filme/Kurz/A B C (2016) 1080p.mkv'
    await page.goto(`/?fixture=nasty-names${filmHash(left)}`)
    await expect(page.locator('main h2').first()).toHaveText('Left alone. It would not get enough smaller.')
    await expect(
      page.getByText(
        'It would only get about 8% smaller, and ShrinkRay replaces a film only when that saves at least 15%. The film is unchanged and there is nothing to do.',
      ),
    ).toBeVisible()
    await expect(page.getByText('Smallest size that still looked the same')).toBeVisible()
    await expect(page.getByText('about 25 GB, estimated')).toBeVisible()
    await page.evaluate(() => document.fonts.ready)
    await expectSoundLayout(page)
    await expectAccessible(page)
    await page.screenshot({
      path: `test-results/screenshots/dashboard-film-left-alone-${theme}-${testInfo.project.name}.png`,
    })
    expect(errors).toEqual([])
  })
}

test('the typeface is loaded and the theme follows the device', async ({ page }) => {
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto('/?fixture=busy#/')
  await expect(page.locator('h1')).toBeVisible()
  await page.evaluate(() => document.fonts.ready)
  expect(
    await page.evaluate(() => document.fonts.check("700 26px 'Atkinson Hyperlegible Next'")),
  ).toBe(true)
  const ground = () => page.evaluate(() => getComputedStyle(document.body).backgroundColor)
  expect(await ground()).toBe('rgb(20, 26, 32)')
  await page.emulateMedia({ colorScheme: 'light' })
  expect(await ground()).toBe('rgb(255, 255, 255)')
})

test('each page has its title, its entry and the focus on its heading', async ({ page }) => {
  await page.goto('/?fixture=failures#/')
  await expect(page).toHaveTitle('Overview · ShrinkRay')
  const nav = page.getByRole('navigation', { name: 'Main menu' })
  for (const name of ['Films', 'Originals', 'Settings', 'Overview']) {
    await nav.getByRole('link', { name }).click()
    await expect(page).toHaveTitle(`${name} · ShrinkRay`)
    await expect(page.locator('h1')).toBeFocused()
    await expect(nav.locator('[aria-current="page"]')).toContainText(name)
    await expect(nav.locator('[aria-current="page"]')).toHaveCount(1)
  }
  await nav.getByRole('link', { name: 'Films' }).click()
  const row = page.locator('main li a').first()
  const file = await row.getAttribute('title')
  await row.click()
  await expect(page).toHaveTitle(`${file} · ShrinkRay`)
  await expect(nav.locator('[aria-current="page"]')).toContainText('Films')
})

test('a page opened by its address, or reloaded, has the focus on its heading', async ({
  page,
}) => {
  for (const { hash, heading } of PAGES) {
    // from another document, so that each address is a first load
    await page.goto('about:blank')
    await page.goto(`/?fixture=busy${hash}`)
    await expect(page.locator('h1'), hash).toHaveText(heading)
    await expect(page.locator('h1'), hash).toBeFocused()
    await page.reload()
    await expect(page.locator('h1'), hash).toHaveText(heading)
    await expect(page.locator('h1'), hash).toBeFocused()
  }
  // the key's page replaces the first one when the server answers 401
  await page.goto('about:blank')
  await page.goto('/?fixture=locked#/')
  await expect(page.locator('h1')).toHaveText('Enter your access key')
  await expect(page.getByLabel('Access key')).toBeFocused()
})

test('"Film not found" takes the focus from the heading it replaces', async ({ page }) => {
  let release = () => {}
  const held = new Promise<void>((resolve) => (release = resolve))
  await page.route('**/api/snapshot*', async (route) => {
    await held
    await route.continue()
  })
  await page.goto(`/?fixture=busy${filmHash('/media/not there.mkv')}`)
  await expect(page.getByText('Waiting for the server.')).toBeVisible()
  await expect(page.locator('h1')).toBeFocused()
  release()
  await expect(page.locator('h1')).toHaveText('Film not found')
  await expect(page.locator('h1')).toBeFocused()
})

test('the phone bar is low, and the computer has a sidebar', async ({ page }) => {
  const narrow = phone(page)
  if (narrow) await page.setViewportSize({ width: 320, height: 568 })
  for (const theme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: theme })
    await page.goto('/?fixture=failures#/films')
    await expect(page.locator('main li a').first()).toBeVisible()
    const nav = page.getByRole('navigation', { name: 'Main menu' })
    const box = (await nav.boundingBox())!
    if (narrow) {
      // the whole fixed chrome at the bottom, its top line included
      const top = await nav.evaluate((el) => el.parentElement!.getBoundingClientRect().top)
      expect(568 - top).toBeLessThanOrEqual(57)
      await expect(nav.locator('svg').first()).toBeHidden()
      for (const link of await nav.getByRole('link').all()) {
        const target = (await link.boundingBox())!
        expect(target.height).toBeGreaterThanOrEqual(44)
      }
    } else {
      expect(box.width).toBe(220)
    }
  }
})

test('Back, "All films" and Escape restore the list and focus the row', async ({ page }) => {
  await page.goto('/?fixture=busy#/films')
  const rows = page.locator('main li a')
  await expect(rows).toHaveCount(30)
  await page.getByRole('button', { name: 'Show 30 more' }).click()
  await expect(rows).toHaveCount(60)
  const row = rows.nth(44)
  await row.scrollIntoViewIfNeeded()
  const before = await page.evaluate(() => scrollY)
  expect(before).toBeGreaterThan(500)

  const ways: [string, () => Promise<unknown>][] = [
    ['Back', () => page.goBack()],
    ['All films', () => page.getByRole('link', { name: 'All films' }).click()],
    ['Escape', () => page.keyboard.press('Escape')],
  ]
  for (const [way, back] of ways) {
    await row.click()
    // a page opens at its top
    await expect(page.getByRole('link', { name: 'All films' })).toBeVisible()
    expect(await page.evaluate(() => scrollY), way).toBe(0)
    await back()
    await expect(rows, way).toHaveCount(60)
    await expect(row, way).toBeFocused()
    await expect(row, way).toBeInViewport()
    await expect.poll(() => page.evaluate(() => scrollY), { message: way }).toBeCloseTo(before, -1)
  }
  // "All films" and Escape went back in history: the film is still ahead
  await page.goForward()
  await expect(page.getByRole('link', { name: 'All films' })).toBeVisible()
})

// with the list held back, going back happens before there is a row to restore
for (const list of ['there', 'still on its way'] as const) {
  test(`after a reload on a film, going back restores the place, the list ${list}`, async ({
    page,
  }) => {
    await page.goto('/?fixture=busy#/films')
    const rows = page.locator('main li a')
    await expect(rows).toHaveCount(30)
    await page.getByRole('button', { name: 'Show 30 more' }).click()
    const row = rows.nth(44)
    await row.scrollIntoViewIfNeeded()
    const before = await page.evaluate(() => scrollY)
    await row.click()
    let release = () => {}
    if (list === 'still on its way') {
      const held = new Promise<void>((resolve) => (release = resolve))
      await page.route('**/api/snapshot*', async (route) => {
        await held
        await route.continue()
      })
    }
    await page.reload()
    const all = page.getByRole('link', { name: 'All films' })
    if (list === 'there') await expect(page.locator('h1')).not.toHaveText('Films')
    await all.click()
    if (list === 'still on its way') {
      await expect(page.getByText('Waiting for the server.')).toBeVisible()
      release()
    }
    await expect(rows).toHaveCount(60)
    await expect(row).toBeFocused()
    await expect(row).toBeInViewport()
    await expect.poll(() => page.evaluate(() => scrollY)).toBeCloseTo(before, -1)
  })
}

// the list's entry already holds an older place: the newer one has to win
test('after browser Forward and a reload, going back restores the newer place', async ({
  page,
}) => {
  await page.goto('/?fixture=busy#/films')
  const rows = page.locator('main li a')
  await expect(rows).toHaveCount(30)
  await rows.nth(2).click()
  await page.goBack()
  await page.getByRole('button', { name: 'Show 30 more' }).click()
  const row = rows.nth(44)
  await row.scrollIntoViewIfNeeded()
  await row.focus()
  const before = await page.evaluate(() => scrollY)
  await page.goForward()
  await expect(page.getByRole('link', { name: 'All films' })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('link', { name: 'All films' })).toBeVisible()
  await page.getByRole('link', { name: 'All films' }).click()
  await expect(rows).toHaveCount(60)
  await expect(row).toBeFocused()
  await expect.poll(() => page.evaluate(() => scrollY)).toBeCloseTo(before, -1)
})

test('the last "Show 30 more" hands the focus to the first new row', async ({ page }) => {
  await page.goto('/?fixture=busy#/films')
  const rows = page.locator('main li a')
  await expect(rows).toHaveCount(30)
  const more = page.getByRole('button', { name: 'Show 30 more' })
  let before = 0
  while (await more.isVisible()) {
    before = await rows.count()
    await more.press('Enter')
    await expect.poll(() => rows.count()).toBeGreaterThan(before)
  }
  await expect(rows.nth(before)).toBeFocused()
})

test('the access-key page is dark in both themes and says what a container name changes', async ({
  page,
}) => {
  for (const theme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: theme })
    await page.goto('/?fixture=locked#/')
    await expect(page.locator('h1')).toHaveText('Enter your access key')
    await expect(
      page.getByText('If your container has another name, use that in place of the first “shrinkray”.'),
    ).toBeVisible()
    const ground = await page.evaluate(() => getComputedStyle(document.body).backgroundColor)
    expect(ground, theme).toBe('rgb(20, 26, 32)')
    await expect(page.locator('main .brand')).toHaveCSS('font-size', '22px')
    await expect(page.getByRole('button', { name: 'Copy' })).toHaveCSS(
      'border-top-color',
      'rgb(102, 113, 123)',
    )
  }
})

test('switching pages starts at the top', async ({ page }) => {
  await page.goto('/?fixture=busy#/films')
  await expect(page.locator('main li a')).toHaveCount(30)
  await page.evaluate(() => scrollTo(0, 600))
  await page.getByRole('link', { name: 'Settings' }).click()
  await page.getByRole('link', { name: 'Films' }).click()
  await expect(page.locator('main li a')).toHaveCount(30)
  expect(await page.evaluate(() => scrollY)).toBe(0)
})

test('an unknown link and an unknown film say so, with a way back', async ({ page }) => {
  await page.goto('/?fixture=busy#/nowhere/5')
  await expect(page.locator('h1')).toHaveText('Page not found')
  await expect(page).toHaveTitle('Page not found · ShrinkRay')
  await page.getByRole('link', { name: 'Go to the Overview' }).click()
  await expect(page.locator('h1')).toHaveText(PAGES[0].heading)

  await page.goto(`/?fixture=busy${filmHash('/media/not there.mkv')}`)
  await expect(page.locator('h1')).toHaveText('Film not found')
  await page.getByRole('link', { name: 'All films' }).click()
  await expect(page.locator('h1')).toHaveText('Films')
})

test('a row is one tab stop', async ({ page }) => {
  await page.goto('/?fixture=nasty-names#/films')
  const rows = page.locator('main li a')
  await rows.first().focus()
  const count = await rows.count()
  for (let i = 1; i < count; i += 1) {
    await page.keyboard.press('Tab')
    await expect(rows.nth(i)).toBeFocused()
  }
})

test('saved addresses of the old dashboard lead to the page that took their place (issue #906)', async ({
  page,
}) => {
  const path = '/media/Filme/Titel 0 (2000).mkv'
  const cases: [string, string, string][] = [
    ['#/overview', '#/', 'Converting'],
    ['#/library', '#/films', 'Films'],
    ['#/library?status=skipped&sort=size', '#/films', 'Films'],
    ['#/jobs', '#/', 'Converting'],
    ['#/jobs/5', '#/', 'Converting'],
    ['#/retained', '#/originals', 'originals take up'],
    ['#/config', '#/settings', 'Settings'],
    ['#/title', '#/films', 'Films'],
    [`#/title/${encodeURIComponent(path)}`, `#/film/${encodeURIComponent(path)}`, 'Titel 0 (2000).mkv'],
    ['#/title/%E0%A4%A', '#/film/%E0%A4%A', 'Invalid link'],
  ]
  for (const [old, settled, heading] of cases) {
    await page.goto(`/?fixture=busy${old}`)
    await expect(page.locator('h1'), old).toContainText(heading)
    expect(await page.evaluate(() => location.hash), old).toBe(settled)
  }
})

test('the preview address `#/next` is gone and links to nothing (issue #906)', async ({ page }) => {
  for (const hash of ['#/next', '#/next/films']) {
    await page.goto(`/?fixture=busy${hash}`)
    await expect(page.locator('h1'), hash).toHaveText('Page not found')
    await expect(page.locator('a[href*="#/next"]')).toHaveCount(0)
  }
})

test('the live stream is opened again after a 502 (issue #811)', async ({ page }) => {
  let requests = 0
  await page.route('**/api/events*', (route) =>
    ++requests === 1 ? route.fulfill({ status: 502 }) : route.continue(),
  )
  await page.goto('/?fixture=busy#/')
  await expect.poll(() => requests).toBeGreaterThan(1)
  await expect(page.locator('h1')).toHaveText(/^Converting, \d+ errors$/)
  await expect(page.getByText('Live progress is interrupted.')).toHaveCount(0)
})

/** A decomposed accent stays on its letter, and a right-to-left name keeps its
 * year and extension behind its title (issue #817). */
test('a name is shown as written: decomposed accents and right-to-left', async ({ page }) => {
  const accented = 'La vie de Jose\u0301 (2001).mkv'
  const hebrew = '\u05e9\u05dc\u05d5\u05dd \u05d7\u05d1\u05e8\u05d9\u05dd (2001) 1080p.mkv'
  const long = `${'\u05d0\u05d1\u05d2\u05d3 '.repeat(14)}\u05ea (2001).mkv`
  await page.route('**/api/snapshot', async (route) => {
    const snapshot = await (await route.fetch()).json()
    ;[accented, hebrew, long].forEach((name, i) => (snapshot.library[i].path = `/media/Filme/${name}`))
    await route.fulfill({ json: snapshot })
  })
  await page.goto('/?fixture=busy#/films')
  await page.getByLabel('Part of the file name').fill('2001')

  const parts = await page.locator(`main li a[title="${accented}"] .head > span span`).count()
  expect(parts).toBe(0)
  const halves = await page.locator(`main li a[title="${accented}"] .head[aria-hidden] > span`).allTextContents()
  expect(halves.join('')).toBe(accented)
  for (const half of halves) expect(half).not.toMatch(/^\p{M}/u)

  // a title wider than the row loses its logical end, never its beginning
  const cutTitle = await page.locator(`main li a[title="${long}"] .head bdi`).first().evaluate((bdi) => {
    const text = document.createTreeWalker(bdi, NodeFilter.SHOW_TEXT).nextNode() as Text
    const range = document.createRange()
    range.setStart(text, 0)
    range.setEnd(text, 1)
    return { first: range.getBoundingClientRect(), box: bdi.getBoundingClientRect() }
  })
  expect(cutTitle.first.right).toBeLessThanOrEqual(cutTitle.box.right + 1)
  expect(cutTitle.first.left).toBeGreaterThanOrEqual(cutTitle.box.left - 1)

  /** where the first character of each word is painted */
  const places = (selector: string) =>
    page.locator(selector).evaluate((element) => {
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
      const texts: Text[] = []
      while (walker.nextNode()) texts.push(walker.currentNode as Text)
      return ['\u05e9', '2001', '1080p', '.mkv'].map((word) => {
        const text = texts.find((node) => node.data.includes(word))!
        const range = document.createRange()
        range.setStart(text, text.data.indexOf(word))
        range.setEnd(text, text.data.indexOf(word) + 1)
        const { top, left } = range.getBoundingClientRect()
        return { top, left }
      })
    })
  const inOrder = async (selector: string) => {
    const found = await places(selector)
    // each word on a later line than the one before it, or to its right
    for (const [i, at] of found.slice(1).entries()) {
      const before = found[i]
      expect(at.top > before.top + 8 || (Math.abs(at.top - before.top) <= 8 && at.left > before.left)).toBe(true)
    }
  }
  const link = `main li a[title="${hebrew}"]`
  await inOrder(`${link} .head[aria-hidden], ${link} .head:not([aria-hidden])`)
  await page.locator(link).click()
  await inOrder('main h1')
})

/** A number or a bracket inside a right-to-left title stays inside it: the
 * words are read from the right (issue #817). */
test('a right-to-left title with a number or a bracket reads in its own order', async ({ page }) => {
  const titles = [
    { name: '\u05de\u05dc\u05d7\u05de\u05d4 1948 \u05d5\u05e9\u05dc\u05d5\u05dd (2001).mkv', words: ['\u05de', '1948', '\u05d5\u05e9'] },
    { name: '\u05d4\u05dc\u05d1 (\u05d7\u05dc\u05e7 \u05d1) (2001).mkv', words: ['\u05d4', '\u05d7', '\u05d1)'] },
  ]
  await page.route('**/api/snapshot', async (route) => {
    const snapshot = await (await route.fetch()).json()
    titles.forEach(({ name }, i) => (snapshot.library[i].path = `/media/Filme/${name}`))
    await route.fulfill({ json: snapshot })
  })
  await page.goto('/?fixture=busy#/films')
  await page.getByLabel('Part of the file name').fill('2001')
  for (const { name, words } of titles) {
    const lefts = await page.locator(`main li a[title="${name}"] .top > span:not(.spoken, .size)`).evaluate((head, words) => {
      const walker = document.createTreeWalker(head, NodeFilter.SHOW_TEXT)
      const texts: Text[] = []
      while (walker.nextNode()) texts.push(walker.currentNode as Text)
      return [...words, '2001'].map((word) => {
        const text = texts.find((node) => node.data.includes(word))!
        const range = document.createRange()
        range.setStart(text, text.data.indexOf(word))
        range.setEnd(text, text.data.indexOf(word) + 1)
        return range.getBoundingClientRect().left
      })
    }, words)
    const [first, second, third, year] = lefts
    expect(first, name).toBeGreaterThan(second)
    expect(second, name).toBeGreaterThan(third)
    expect(year, name).toBeGreaterThan(first)
  }
})

/** Names that differ only at their end, and names of wide characters, must
 * show that end and stay inside the row at every width (issues #814, #817). */
test('a list shows the end of a name that does not fit, inside its row', async ({ page }) => {
  const names = [
    'The Extraordinary Adventures Part 1.mkv',
    'The Extraordinary Adventures Part 2.mkv',
    `${'長い映画の題名'.repeat(7)}後編.mkv`,
    'WWWWMMMM WWWWMMMM WWWWMMMM WWWWMMMM WWWWMMMM.mkv',
    `${'漢'.repeat(17)}.mkv`,
    'The Extraordinary Adventures of the Band (\u05dc\u05d4\u05e7\u05d4) Part 1.mkv',
    'The Extraordinary Adventures of the Band (\u05dc\u05d4\u05e7\u05d4) Part 2.mkv',
  ]
  await page.route('**/api/snapshot', async (route) => {
    const snapshot = await (await route.fetch()).json()
    names.forEach((name, i) => (snapshot.library[i].path = `/media/Filme/${name}`))
    await route.fulfill({ json: snapshot })
  })
  await page.goto('/?fixture=busy#/films')
  await page.getByLabel('Part of the file name').fill('.mkv')
  for (const name of names) {
    await page.getByLabel('Part of the file name').fill(name)
    const link = page.locator(`main li a[title="${name}"]`)
    await expect(link).toHaveAccessibleName(new RegExp(name.replace(/[.()]/g, '\\$&')))
    const boxes = await link.evaluate((a) => {
      const head = a.querySelector('.head')!
      const end = head.querySelector('.end') ?? head.querySelector('.start')!
      // where the last character of the name is painted
      const text = document.createTreeWalker(end, NodeFilter.SHOW_TEXT).nextNode() as Text
      const range = document.createRange()
      range.setStart(text, text.length - 1)
      range.setEnd(text, text.length)
      return {
        last: range.getBoundingClientRect(),
        head: head.getBoundingClientRect(),
        sideways: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      }
    })
    expect(boxes.sideways, name).toBeLessThanOrEqual(0)
    expect(boxes.last.right, name).toBeLessThanOrEqual(boxes.head.right + 1)
    expect(boxes.last.left, name).toBeGreaterThanOrEqual(boxes.head.left - 1)
  }
})

/** The originals of the busy fixture, with each way the server can answer for
 * one of them mixed in, and a name too long for a line. */
async function mixedOriginals(page: Page): Promise<void> {
  await page.route('**/api/retained', async (route) => {
    const list = await (await route.fetch()).json()
    const longName = `/media/Filme/${'Ein sehr langer Filmtitel '.repeat(8)}(2019).mkv`
    const odd = [
      { new_version: 'gone' },
      { new_version: 'other' },
      { new_version: null },
      { present: null, new_version: null },
    ].map((more, i) => ({
      ...list[i],
      size_before: 90e9,
      source_path: i ? list[i].source_path : longName,
      retained_path: `${i ? list[i].source_path : longName}.shrinkray-original`,
      ...more,
    }))
    await route.fulfill({ json: [...odd, ...list.slice(odd.length)] })
  })
}

// the Originals page, with each way the server can answer for one original
for (const theme of ['light', 'dark'] as const) {
  test(`the Originals page, with what may be the only copy · ${theme}`, async ({
    page,
  }, testInfo) => {
    test.setTimeout(120_000)
    await page.emulateMedia({ colorScheme: theme })
    const errors = watchErrors(page)
    const requests: string[] = []
    page.on('request', (r) => r.url().includes('/api/') && requests.push(`${r.method()} ${r.url()}`))
    const shot = (name: string) =>
      page.screenshot({
        path: `test-results/screenshots/904-${name}-${theme}-${testInfo.project.name}.png`,
      })
    await page.goto('/?fixture=busy#/originals')
    await expect(page.locator('h1')).toContainText('originals take up')
    await page.evaluate(() => document.fonts.ready)
    await expectSoundLayout(page)
    await expectAccessible(page)
    await shot('list')

    const all = page.getByRole('button', { name: /^Delete all originals/ })
    await expect(all).toBeDisabled()
    await expect(all).toHaveAccessibleDescription(/Deleting from the dashboard isn’t available yet/)
    const one = page.getByRole('button', { name: /^Delete the original of/ }).first()
    await expect(one).toBeDisabled()
    await expect(one).toHaveAccessibleDescription(/Deleting from the dashboard isn’t available yet/)
    // focusable, so that the keyboard reaches the reason; using it does nothing
    await one.focus()
    await expect(one).toBeFocused()
    const sent = () => requests.filter((r) => !/\/api\/(snapshot|events)/.test(r))
    const before = sent().length
    await page.keyboard.press('Enter')
    await page.keyboard.press('Space')
    await one.click({ force: true })
    await all.click({ force: true })
    expect(sent().length).toBe(before)
    expect(requests.filter((r) => !r.startsWith('GET '))).toEqual([])

    await mixedOriginals(page)
    await page.reload()
    await expect(page.getByRole('heading', { name: 'These may be the only copy' })).toBeVisible()
    await expectSoundLayout(page)
    await expectAccessible(page)
    await page.getByRole('heading', { name: 'These may be the only copy' }).scrollIntoViewIfNeeded()
    await shot('only-copy')
    expect(errors).toEqual([])
  })
}

// plain http on a LAN address has no clipboard: the text is shown and selected
test('without a clipboard, a shown path leaves its row readable and keeps every space', async ({
  page,
}) => {
  const path = '/media/A  double   space (2001).mkv'
  await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', { value: undefined }))
  await page.route('**/api/retained', async (route) => {
    const [first] = await (await route.fetch()).json()
    const row = {
      ...first,
      source_path: path,
      retained_path: `${path}.shrinkray-original`,
      present: true,
    }
    await route.fulfill({ json: [{ ...row, new_version: 'gone' }] })
  })
  await page.goto('/?fixture=busy#/originals')
  const row = page.locator('main li')
  const width = async () => (await row.locator('.text').boundingBox())!.width
  const before = await width()
  const selected = () => page.evaluate(() => getSelection()!.toString())
  await row.getByRole('button', { name: /^Copy path/ }).click()
  await expect.poll(selected).toBe(`${path}.shrinkray-original`)
  expect(await width()).toBeGreaterThanOrEqual(before - 1)
  await expectSoundLayout(page)
  await row.getByRole('button', { name: 'Copy', exact: true }).click()
  await expect.poll(selected).toContain(`shrinkray retained restore '${path}'`)
})

test('thousands of originals are listed 30 at a time, and Back finds the place', async ({ page }) => {
  await page.route('**/api/retained', async (route) => {
    const list = await (await route.fetch()).json()
    const many = Array.from({ length: 3000 }, (_, i) => ({
      ...list[i % list.length],
      source_path: `/media/Filme/Film ${i}.mkv`,
      retained_path: `/media/Filme/Film ${i}.mkv.shrinkray-original`,
    }))
    await route.fulfill({ json: many })
  })
  await page.goto('/?fixture=busy#/originals')
  await expect(page.locator('h1')).toContainText('3,000 originals take up')
  const rows = page.locator('main li')
  await expect(rows).toHaveCount(30)
  await page.getByRole('button', { name: 'Show 30 more' }).click()
  await expect(rows).toHaveCount(60)
  await rows.nth(44).scrollIntoViewIfNeeded()
  const before = await page.evaluate(() => scrollY)
  await page.getByRole('link', { name: 'Settings' }).click()
  await page.goBack()
  await expect(rows).toHaveCount(60)
  await expect.poll(() => page.evaluate(() => scrollY)).toBeCloseTo(before, -1)
})

test('a wrong key is refused, and the right one opens the dashboard (issue #818)', async ({
  page,
}) => {
  await page.route('**/api/{snapshot,events}*', (route) => {
    const request = route.request()
    const sent =
      request.headers().authorization?.replace('Bearer ', '') ??
      new URL(request.url()).searchParams.get('token')
    return sent === 'right' ? route.continue() : route.fulfill({ status: 401 })
  })
  await page.goto('/?fixture=busy#/films')
  const field = page.getByLabel('Access key')
  await expect(field).toBeFocused()
  expect(await field.evaluate((el) => parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(16)
  await field.fill('wrong')
  await field.press('Enter')
  await expect(page.getByRole('status')).toHaveText(
    'This key was not accepted. Check that you copied all of it.',
  )
  await expect(field).toHaveValue('wrong')
  await expect(field).toBeFocused()
  expect(await page.evaluate(() => localStorage.getItem('shrinkray.token'))).toBeNull()
  await expectAccessible(page)
  await field.fill('right')
  await page.getByRole('button', { name: 'Open the dashboard' }).click()
  await expect(page.locator('main li a')).toHaveCount(30)
  await expect(page.locator('h1')).toBeFocused()
})

for (const [way, answer, heading] of [
  ['an error answer', 502, 'The server answers with an error'],
  ['no answer', 0, 'No connection to server'],
] as const) {
  test(`a first load that fails with ${way} says so, then recovers (issue #811)`, async ({
    page,
  }) => {
    let up = false
    await page.route('**/api/snapshot*', (route) =>
      up
        ? route.continue()
        : answer
          ? route.fulfill({ status: answer })
          : route.abort('connectionrefused'),
    )
    await page.goto('/?fixture=empty#/')
    await expect(page.locator('h1')).toHaveText(heading)
    await expect(page.getByText('Current status unknown.')).toBeVisible()
    await expect(page.getByText('This page tries again by itself.')).toBeVisible()
    await expect(page.getByText('What to check')).toBeVisible()
    await expectSoundLayout(page)
    await expectAccessible(page)
    up = true
    await expect(page.locator('h1')).toHaveText('No films listed')
  })
}

test('pictures of the Settings, key, lost and empty pages', async ({ page }, testInfo) => {
  test.setTimeout(120_000)
  const shot = (name: string) =>
    page.screenshot({
      path: `test-results/screenshots/905-${name}-${testInfo.project.name}.png`,
      fullPage: true,
    })
  await page.clock.install()
  for (const theme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: theme })
    await page.goto('about:blank')
    await page.goto('/?fixture=empty#/settings')
    await expect(page.getByRole('heading', { name: /^Quality/ })).toBeVisible()
    await expectSoundLayout(page)
    await expectAccessible(page)
    await shot(`settings-${theme}`)
    await page.evaluate(() => (location.hash = '#/'))
    await expect(page.locator('h1')).toHaveText('No films listed')
    await shot(`nofilms-${theme}`)
    // a server that goes away after it answered: the page still knows it runs
    // in a container, and names the command
    await page.route('**/api/snapshot*', (route) => route.abort('connectionrefused'))
    await page.clock.fastForward(30_000)
    await expect(page.locator('h1')).toHaveText('No connection to server')
    await expect(page.getByText('docker start shrinkray')).toBeVisible()
    await expectSoundLayout(page)
    await shot(`lost-${theme}`)
    await page.unroute('**/api/snapshot*')
    await page.goto('about:blank')
    await page.goto('/?fixture=locked#/')
    await expect(page.getByLabel('Access key')).toBeVisible()
    await shot(`key-${theme}`)
  }
})

/** The Films list and the page of one film (issue #903) in each of the states
 * it asks for, found through the filters as an operator finds them. */
for (const theme of ['light', 'dark'] as const) {
  test(`Films and one film of each kind · ${theme}`, async ({ page }, testInfo) => {
    test.setTimeout(180_000)
    await page.emulateMedia({ colorScheme: theme })
    const errors = watchErrors(page)
    const shot = (name: string) =>
      page.screenshot({
        path: `test-results/screenshots/903-${name}-${theme}-${testInfo.project.name}.png`,
        fullPage: true,
      })
    const sound = async (name: string) => {
      await page.evaluate(() => document.fonts.ready)
      await expectSoundLayout(page)
      await expectAccessible(page)
      await shot(name)
    }
    await page.goto('/?fixture=busy#/films')
    const rows = page.locator('main li a')
    await expect(rows).toHaveCount(30)
    await sound('films')
    const kinds: [string, RegExp, RegExp][] = [
      ['smaller', /^Made smaller /, /% smaller, replaced/],
      ['left', /^Left alone /, /Left alone\./],
      ['errors', /^Errors /, /Conversion failed|New version not used/],
      ['waiting', /^Waiting /, /Waiting to be tested|Being |Left alone|New version/],
    ]
    for (const [kind, filter, heading] of kinds) {
      await page.getByRole('button', { name: filter }).click()
      // the film at work leads "Waiting"; the next one waits
      await rows.nth(kind === 'waiting' ? 1 : 0).click()
      await expect(page.locator('main h2').first()).toHaveText(heading)
      await sound(`film-${kind}`)
      await page.getByRole('link', { name: 'All films' }).click()
      await expect(page.getByRole('button', { name: filter })).toHaveAttribute('aria-pressed', 'true')
    }
    await page.getByRole('button', { name: /^All / }).click()
    await page.getByLabel('Part of the file name').fill('titel 1')
    await expect(page.getByText(/films? of 2,000\./)).toBeVisible()
    await sound('search')
    await page.goto(
      `/?fixture=nasty-names${filmHash('/media/Filme/Lang/Ein sehr langer Filmtitel mit Untertitel und Jahreszahl (2019) [EN+FR+DE+ES+IT+JA+KO+ZH] 2160p UHD BluRay x265 10bit HDR DTS-HD MA 7.1-GRP.mkv')}`,
    )
    await expect(page.locator('main h2').first()).toBeVisible()
    await sound('film-long-name')
    // in the list a long name keeps its end in sight and reads as one name
    // (issues #814 and #817)
    await page.getByRole('link', { name: 'All films' }).click()
    const long = page.locator('main li a[title*="10bit HDR DTS-HD MA 7.1-GRP"]')
    await long.scrollIntoViewIfNeeded()
    await expect(long.locator('.end').last()).toBeInViewport({ ratio: 1 })
    await expect(long).toHaveAccessibleName(/10bit HDR DTS-HD MA 7\.1-GRP\.mkv/)
    await expect(long).toHaveAccessibleName(/^Ein sehr langer Filmtitel mit Untertitel und Jahreszahl \(2019\) \[EN\+FR\+DE\+ES\+IT\+JA\+KO\+ZH\] 2160p UHD BluRay x265 10bit/)
    expect(errors).toEqual([])
  })
}
