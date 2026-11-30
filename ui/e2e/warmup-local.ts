/** LOCAL ONLY — never commit. warmup.ts with this machine's Chrome (see
 * local.config.ts); logic identical to e2e/warmup.ts. */
import { chromium, type FullConfig } from '@playwright/test'

export default async function globalSetup(config: FullConfig): Promise<void> {
  const baseURL = config.projects[0]?.use.baseURL ?? 'http://127.0.0.1:4173'
  const browser = await chromium.launch({ executablePath: process.env.PROBE_CHROME })
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } })
  const title = `#/title/${encodeURIComponent('/media/Filme/Titel 0 (2000).mkv')}`
  for (const route of ['', '#/library', '#/jobs', '#/retained', '#/config', title]) {
    await page.goto(`${baseURL}/?fixture=busy${route}`, { waitUntil: 'networkidle' })
    await page.evaluate(() => document.fonts.ready)
  }
  await browser.close()
}
