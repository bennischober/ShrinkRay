<script lang="ts">
  import { runs } from '../bidi'

  /** A file's name or path, read from left to right, with each right-to-left
   * run isolated: the year, resolution and extension behind a title stay behind
   * it, and the folders of a path keep their order (issue #817). The text
   * itself is unchanged, so a copied selection is too. */
  let { text }: { text: string } = $props()

  /** every second part is a run */
  const parts = $derived(runs(text))
</script>

{#each parts as part, i (i)}{#if i % 2}<bdi>{part}</bdi>{:else}{part}{/if}{/each}

<style>
  /* where a row cuts a name, a run wider than it loses its own end, not its
   * beginning */
  :global(.start > bdi) {
    display: inline-block;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    vertical-align: bottom;
  }
</style>
