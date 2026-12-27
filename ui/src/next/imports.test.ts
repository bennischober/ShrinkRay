/// <reference types="node" />
import { describe, expect, it } from 'vitest'
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'

/** The new dashboard must not lean on the old one, or the old one cannot be
 * deleted (issue #901). So its files may import each other, the shared layer,
 * the fonts and packages, and nothing else of `src/`: not an old page, not an
 * old component, not the old shell or its styles. */

const src = resolve(process.cwd(), 'src')
const next = resolve(src, 'next')
const SHARED = ['lib/api', 'lib/progress.svelte', 'lib/connection', 'lib/format'].map((m) =>
  resolve(src, m),
)

/** `from '…'`, `import '…'`, `import('…')`, `@import '…'` and `url('…')` */
const SPECIFIER = /(?:\bfrom\s*|\bimport\s*\(?\s*|@import\s+|\burl\(\s*)['"]([^'"]+)['"]/g

function forbidden(file: string, source: string): string[] {
  return [...source.matchAll(SPECIFIER)]
    .map((m) => m[1])
    .filter((specifier) => specifier.startsWith('.') || specifier.startsWith('/'))
    .filter((specifier) => {
      const target = resolve(dirname(file), specifier).replace(/\.ts$/, '')
      return !(
        target.startsWith(`${next}/`) ||
        target.startsWith(`${src}/fonts/`) ||
        SHARED.includes(target)
      )
    })
}

describe('the new dashboard is independent of the old one', () => {
  const files = readdirSync(next, { recursive: true, encoding: 'utf8' })
    .filter((name) => /\.(ts|svelte|css)$/.test(name) && !name.endsWith('.test.ts'))
    .map((name) => resolve(next, name))

  it('finds its files', () => {
    expect(files).toContain(resolve(next, 'App.svelte'))
    expect(files).toContain(resolve(next, 'pages/Films.svelte'))
  })

  it('imports no old page, component, shell or style', () => {
    const found = files.flatMap((file) =>
      forbidden(file, readFileSync(file, 'utf8')).map((specifier) => `${file}: ${specifier}`),
    )
    expect(found).toEqual([])
  })

  it('would report one', () => {
    const file = resolve(next, 'pages/Films.svelte')
    for (const line of [
      "import LibraryPage from '../../lib/pages/LibraryPage.svelte'",
      "import App from '../../App.svelte'",
      "const x = await import('../../lib/components/Panel.svelte')",
      "@import '../../tokens.css';",
      "import '../../app.css'",
    ])
      expect(forbidden(file, line), line).toHaveLength(1)
  })
})
