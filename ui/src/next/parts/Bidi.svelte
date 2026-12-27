<script lang="ts">
  /** A file's name or path, read from left to right, with each right-to-left
   * run isolated: the year, resolution and extension behind a title stay behind
   * it, and the folders of a path keep their order (issue #817). The text
   * itself is unchanged, so a copied selection is too. */
  let { text }: { text: string } = $props()

  const LETTER = String.raw`[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFC]`
  /** letters, and what joins two words of one run: no digit, no slash, no bracket */
  const RUN = new RegExp(String.raw`(${LETTER}+(?:[^\p{L}\p{N}\\/()\[\]{}]+${LETTER}+)*)`, 'u')
  /** every second part is a run */
  const parts = $derived(text.split(RUN))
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
