<script lang="ts">
  /** Every film with its status in plain words, to search and to filter
   * (docs/dashboard-redesign/README.md, "Films"). */
  import { tick } from 'svelte'
  import type { DashboardData } from '../data.svelte'
  import { findFilms, type Filter } from '../films'
  import { PAGE_SIZE, type Navigation } from '../navigation.svelte'
  import FilmRow from '../parts/FilmRow.svelte'
  import { statusLine } from '../status'
  import { counted, fileSize } from '../words'

  let { data, nav }: { data: DashboardData; nav: Navigation } = $props()

  const FILTERS: { filter: Filter; label: string }[] = [
    { filter: 'all', label: 'All' },
    { filter: 'errors', label: 'Errors' },
    { filter: 'smaller', label: 'Made smaller' },
    { filter: 'left', label: 'Left alone' },
    { filter: 'waiting', label: 'Waiting' },
  ]

  const current = $derived(data.stateLine === '')
  const found = $derived(findFilms(data.filmIndex, nav.query, nav.filter, data.atWork))
  const total = $derived(data.filmIndex.length)
  const rows = $derived(found.rows.slice(0, nav.shown))
  const anyError = $derived(data.filmIndex.some((film) => film.group === 'errors'))

  const summary = $derived.by(() => {
    const query = nav.query.trim()
    if (query && found.counts.all === 0) return `No file name contains “${query}”. Try fewer letters.`
    const count = found.rows.length
    const films =
      !query && nav.filter === 'all'
        ? `${counted(count, 'film')}.`
        : `${counted(count, 'film')} of ${total.toLocaleString('en-US')}.`
    return count > nav.shown ? `${films} Showing the first ${nav.shown}.` : films
  })

  /** ticks, so that "today" turns into "yesterday" */
  let now = $state(Date.now())
  $effect(() => {
    const timer = setInterval(() => (now = Date.now()), 60_000)
    return () => clearInterval(timer)
  })

  let list = $state<HTMLUListElement>()

  /** The last press removes the button, and with it the focus: the first of
   * the new rows takes it (issue #816). */
  async function more() {
    const first = nav.shown
    nav.shown += PAGE_SIZE
    await tick()
    if (nav.shown >= found.rows.length) list?.querySelectorAll('a')[first]?.focus()
  }
</script>

<h1 tabindex="-1">Films</h1>
{#if data.library === null}
  <p class="note">Waiting for the server.</p>
{:else if !current}
  <p class="note">The films show once there is contact with the server.</p>
{:else if total === 0}
  <p class="note">No films listed</p>
{:else}
  <div class="search">
    <label for="film-search">Part of the file name</label>
    <input
      id="film-search"
      type="search"
      autocomplete="off"
      spellcheck="false"
      dir="auto"
      value={nav.query}
      oninput={(e) => nav.search(e.currentTarget.value, nav.filter)}
    />
  </div>
  <div class="filters" role="group" aria-label="Filter">
    {#each FILTERS as entry (entry.filter)}
      {#if entry.filter !== 'errors' || anyError || nav.filter === 'errors'}
        <button
          type="button"
          class="button"
          aria-pressed={nav.filter === entry.filter}
          onclick={() => nav.search(nav.query, entry.filter)}>
          {entry.label} {found.counts[entry.filter].toLocaleString('en-US')}
        </button>
      {/if}
    {/each}
  </div>
  <p class="note" aria-live="polite">{summary}</p>
  {#if rows.length}
    <ul bind:this={list}>
      {#each rows as movie (movie.path)}
        <li>
          <FilmRow
            path={movie.path}
            size={movie.size ? fileSize(movie.size) : ''}
            status={statusLine(movie, {
              failure: data.failureOf.get(movie.path),
              work: data.state.work,
              copying: data.copyingOf.get(movie.path),
              config: data.config,
              now,
            })}
          />
        </li>
      {/each}
    </ul>
  {/if}
  {#if found.rows.length > nav.shown}
    <button type="button" class="button more" onclick={more}>Show {PAGE_SIZE} more</button>
  {/if}
{/if}

<style>
  .search {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  label { font-weight: 600; }
  input {
    min-height: 52px;
    width: 100%;
    padding: 0 16px;
    border: 1.5px solid var(--ink);
    border-radius: 4px;
    background: var(--bg);
    font-size: 18px;
  }
  .filters { display: flex; flex-wrap: wrap; gap: 8px; }
  .filters .button { border: 1px solid var(--mut); }
  .filters .button[aria-pressed='true'] {
    border-color: var(--ink);
    background: var(--ink);
    color: var(--bg);
  }
  ul { list-style: none; }
  .more { align-self: flex-start; }
</style>
