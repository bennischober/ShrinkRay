/** LOCAL ONLY — never commit. Self-contained copy of playwright.config.ts
 * with this machine's Chrome (the playwright browser download refuses this
 * Ubuntu); CI runs playwright.config.ts unchanged. */
import { defineConfig, devices } from '@playwright/test'

export default defineConfig({
  // relative paths resolve from this file's directory (e2e/)
  testDir: '.',
  globalSetup: './warmup-local.ts',
  fullyParallel: false,
  workers: 1,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: 'list',
  use: {
    baseURL: "http://127.0.0.1:4175",
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    launchOptions: { executablePath: process.env.PROBE_CHROME },
  },
  projects: [
    { name: 'desktop-1440', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } },
    { name: 'desktop-1024', use: { ...devices['Desktop Chrome'], viewport: { width: 1024, height: 768 } } },
    { name: 'phone-390', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 } } },
    { name: 'phone-320', use: { ...devices['Pixel 7'], viewport: { width: 320, height: 700 } } },
  ],
  webServer: {
    command: 'npm run dev -- --port 4175 --host 127.0.0.1',
    url: 'http://127.0.0.1:4175',
    reuseExistingServer: false,
    timeout: 180_000,
    stdout: 'pipe',
    stderr: 'pipe',
  },
})
