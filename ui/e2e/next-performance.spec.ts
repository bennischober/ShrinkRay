import { expect, test } from '@playwright/test'

/** Issue #819's acceptance on the new pages: 20,000 titles (the `huge`
 * fixture), a slow phone (the CPU throttled four times). A keystroke in the
 * search and a switch to another page are measured in the browser, from the
 * event to the frame that shows the result; both numbers are printed, so that a
 * regression is seen. A trace's snapshots of the page would be measured too. */
test.use({ trace: 'off' })

/** The issue's limits, held on a developer's machine. A CI runner is several
 * times slower before any throttling (issue #661), so there they only catch a
 * page that has stopped answering; the printed numbers are the record. */
const SLACK = process.env.CI ? 4 : 1
const KEY_MS = 100 * SLACK
const SWITCH_MS = 300 * SLACK

test('search and page switch at 20,000 films (issue #819)', async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== 'phone-390', 'measured once, on a phone')
  test.setTimeout(180_000)
  await page.goto('/?fixture=huge#/next/films')
  await expect(page.locator('main li a')).toHaveCount(30, { timeout: 120_000 })
  const client = await page.context().newCDPSession(page)
  await client.send('Emulation.setCPUThrottlingRate', { rate: 4 })

  /** Runs the act in the page and waits for the frame after it. */
  const timed = (act: { type?: string; hash?: string }) =>
    page.evaluate(async ({ type, hash }) => {
      const from = performance.now()
      if (hash) document.querySelector<HTMLAnchorElement>(`nav a[href="${hash}"]`)!.click()
      else {
        const input = document.querySelector('input')!
        input.value = type!
        input.dispatchEvent(new Event('input', { bubbles: true }))
      }
      await new Promise<void>((done) => requestAnimationFrame(() => setTimeout(done)))
      return performance.now() - from
    }, act)
  const median = (values: number[]) => [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)]

  const keys: number[] = []
  for (const text of ['t', 'ti', 'tit', 'tite', 'titel', 'titel ', 'titel 1', 'titel 12', 'titel 1', ''])
    keys.push(await timed({ type: text }))
  const switches: Record<string, number[]> = {}
  for (let round = 0; round < 3; round += 1)
    for (const hash of ['#/next', '#/next/settings', '#/next/films']) {
      ;(switches[hash] ??= []).push(await timed({ hash }))
      await page.waitForTimeout(500)
    }

  const numbers = {
    keystroke: Math.round(median(keys)),
    ...Object.fromEntries(Object.entries(switches).map(([to, all]) => [to, Math.round(median(all))])),
  }
  console.log('20,000 films, CPU throttled 4x, median ms:', JSON.stringify(numbers))
  expect(numbers.keystroke, 'one keystroke in the search').toBeLessThan(KEY_MS)
  for (const hash of Object.keys(switches))
    expect(median(switches[hash]), `switch to ${hash}`).toBeLessThan(SWITCH_MS)
})
