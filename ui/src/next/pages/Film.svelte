<script lang="ts">
  import { splitName } from '../names'
  import { isPlainClick } from '../navigation.svelte'

  /** The frame of a film's page; its content comes with issue #903. `found` is
   * null while the list of films has not arrived. */
  let { name, found, onback }: { name: string; found: boolean | null; onback: () => void } = $props()

  const parts = $derived(splitName(name))

  function back(e: MouseEvent) {
    if (!isPlainClick(e)) return
    e.preventDefault()
    onback()
  }
</script>

<a class="back" href="#/next/films" onclick={back}>All films</a>
{#if found === false}
  <h1 tabindex="-1">Film not found</h1>
  <p class="note">There is no film at this address. It may have been moved, renamed or removed.</p>
{:else}
  <div>
    <h1 tabindex="-1" dir="auto">{parts.head}</h1>
    {#if parts.tail}<p class="tail" dir="auto">{parts.tail}</p>{/if}
  </div>
  <p class="note">{found === null ? 'Waiting for the server.' : 'This page of the new dashboard is not built yet.'}</p>
{/if}

<style>
  .back {
    display: inline-flex;
    align-items: center;
    align-self: flex-start;
    min-height: 44px;
  }
  .tail { font-size: 15px; color: var(--mut); overflow-wrap: anywhere; }
</style>
