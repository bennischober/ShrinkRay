<script lang="ts">
  import type { Movie } from '../../lib/api'
  import { PAGE_SIZE } from '../navigation.svelte'
  import FilmRow from '../parts/FilmRow.svelte'

  /** The bare list; search, filters and status lines come with issue #903. */
  let {
    library,
    shown,
    onmore,
  }: { library: Movie[] | null; shown: number; onmore: () => void } = $props()
</script>

<h1 tabindex="-1">Films</h1>
{#if library === null}
  <p class="note">Waiting for the server.</p>
{:else if library.length === 0}
  <p class="note">No films found</p>
{:else}
  <ul>
    {#each library.slice(0, shown) as movie (movie.path)}
      <li><FilmRow path={movie.path} /></li>
    {/each}
  </ul>
  {#if library.length > shown}
    <button type="button" class="button more" onclick={onmore}>Show {PAGE_SIZE} more</button>
  {/if}
{/if}

<style>
  ul { list-style: none; }
  .more { align-self: flex-start; }
</style>
