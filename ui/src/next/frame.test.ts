import { flushSync, mount, unmount } from 'svelte'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { fileName, splitName } from './names'
import { filmHref, isNextHash, parseRoute } from './route'
import { DashboardData } from './data.svelte'
import { Originals } from './originals.svelte'
import Film from './pages/Film.svelte'
import Bar from './parts/Bar.svelte'
import Command from './parts/Command.svelte'
import ErrorBlock from './parts/ErrorBlock.svelte'
import FilmRow from './parts/FilmRow.svelte'

describe('addresses', () => {
  it('knows its own', () => {
    expect(isNextHash('#/next')).toBe(true)
    expect(isNextHash('#/next/films')).toBe(true)
    expect(isNextHash('#/nextfilms')).toBe(false)
    expect(isNextHash('#/library')).toBe(false)
  })

  it('reads the pages, and calls anything else unknown', () => {
    expect(parseRoute('#/next')).toEqual({ page: 'overview' })
    expect(parseRoute('#/next/')).toEqual({ page: 'overview' })
    expect(parseRoute('#/next/films')).toEqual({ page: 'films' })
    expect(parseRoute('#/next/originals')).toEqual({ page: 'originals' })
    expect(parseRoute('#/next/settings')).toEqual({ page: 'settings' })
    for (const hash of ['#/next/jobs/5', '#/next/film', '#/next/film/', '#/next/film/%E0%A4%A', '#/next/films/x'])
      expect(parseRoute(hash), hash).toEqual({ page: 'unknown' })
  })

  it('carries any path to a film and back', () => {
    for (const path of [
      '/media/Filme/Über uns - Teil 2 (100% #1?).mkv',
      'D:\\Movies\\A film.mkv',
      `/media/${'long/'.repeat(100)}film.mkv`,
      '/media/broken \udcff name.mkv',
    ])
      expect(parseRoute(filmHref(path))).toEqual({ page: 'film', path })
  })
})

describe('names', () => {
  it('takes the last part of a path of either kind', () => {
    expect(fileName('/media/a\\b.mkv')).toBe('a\\b.mkv')
    expect(fileName('D:\\Movies\\Film.mkv')).toBe('Film.mkv')
  })

  it('splits at the first " - " only', () => {
    expect(splitName('Show - S01E01 - Pilot.mkv')).toEqual({ head: 'Show', tail: 'S01E01 - Pilot.mkv' })
    expect(splitName('Spider-Man.mkv')).toEqual({ head: 'Spider-Man.mkv', tail: '' })
  })
})

describe('the shared parts', () => {
  let app: Record<string, unknown> | null = null
  const target = () => document.body.appendChild(document.createElement('div'))

  afterEach(() => {
    if (app) void unmount(app)
    app = null
    document.body.innerHTML = ''
    vi.unstubAllGlobals()
  })

  it.each([{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { altKey: true }, { button: 1 }])(
    '"All films" leaves a click with %o to the browser',
    (init) => {
      const onback = vi.fn()
      const data = new DashboardData()
      app = mount(Film, {
        target: target(),
        props: { data, originals: new Originals(), path: '/media/a.mkv', onback },
      })
      flushSync()
      const click = new MouseEvent('click', { bubbles: true, cancelable: true, ...init })
      // whether the component took the click, read before jsdom would follow it
      let taken: boolean | undefined
      const after = (e: Event) => {
        taken = e.defaultPrevented
        e.preventDefault()
      }
      window.addEventListener('click', after)
      document.querySelector('a')!.dispatchEvent(click)
      window.removeEventListener('click', after)
      expect(taken).toBe(false)
      expect(onback).not.toHaveBeenCalled()
    },
  )

  it('a film row is one link with the full name as title', () => {
    app = mount(FilmRow, { target: target(), props: { path: '/media/A film - Part 1.mkv' } })
    const link = document.querySelector('a')!
    expect(link.title).toBe('A film - Part 1.mkv')
    expect(link.dataset.key).toBe('/media/A film - Part 1.mkv')
    expect(link.querySelectorAll('[tabindex], a, button')).toHaveLength(0)
  })

  it('a film row shows its size and its status line', () => {
    app = mount(FilmRow, {
      target: target(),
      props: { path: '/media/a.mkv', size: '27 GB', status: 'Waiting to be tested' },
    })
    expect(document.querySelector('a')!.textContent).toContain('27 GB')
    expect(document.querySelector('.status')!.textContent).toBe('Waiting to be tested')
  })

  it('an error block labels each answer', () => {
    app = mount(ErrorBlock, {
      target: target(),
      props: { title: 'File missing', answers: [{ label: 'Action', text: 'Restore it.' }] },
    })
    expect(document.querySelector('h3')!.textContent).toContain('File missing')
    expect(document.querySelector('dt')!.textContent).toBe('Action')
    expect(document.querySelector('dd')!.textContent).toBe('Restore it.')
  })

  it.each([
    [0.25, '25%'],
    [2, '100%'],
    [NaN, '0%'],
  ])('a bar of %s is %s wide', (fraction, width) => {
    app = mount(Bar, { target: target(), props: { fraction, label: 'size', height: 26 } })
    expect(document.querySelector<HTMLElement>('.fill')!.style.width).toBe(width)
  })

  async function copy(writeText: () => Promise<void>) {
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    app = mount(Command, { target: target(), props: { text: 'docker start shrinkray' } })
    document.querySelector('button')!.click()
    await new Promise((done) => setTimeout(done))
    flushSync()
    return document.querySelector('button')!.textContent
  }

  it('says "Copied" when the browser did copy', async () => {
    expect(await copy(() => Promise.resolve())).toBe('Copied')
  })

  it('selects the command instead when the browser did not', async () => {
    expect(await copy(() => Promise.reject(new Error('not allowed')))).toBe('Copy')
    expect(getSelection()!.toString()).toBe('docker start shrinkray')
  })
})
