import { readdirSync, readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

/** OFL 1.1, condition 2: every distributed copy of a font carries its licence.
 * The image holds `dist` only, so the text has to be where the build copies it
 * from. */
describe('the licence of the current dashboard typeface', () => {
  it('is in public/ for the IBM Plex files the current dashboard builds in', () => {
    expect(readdirSync('src/fonts').some((f) => f.startsWith('plex-'))).toBe(true)
    const licence = readFileSync('public/ibm-plex-OFL.txt', 'utf8')
    expect(licence).toContain('Copyright © 2017 IBM Corp. with Reserved Font Name "Plex"')
    expect(licence).toContain('SIL OPEN FONT LICENSE Version 1.1')
  })
})
