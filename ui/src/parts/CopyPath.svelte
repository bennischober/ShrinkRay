<script lang="ts">
  /** "Copy path". Over plain http on a LAN address there is no clipboard: the
   * path is then shown and selected for the operator. */
  import { tick } from 'svelte'
  import Bidi from './Bidi.svelte'

  let { path, name }: { path: string; name: string } = $props()

  let outcome = $state<'idle' | 'copied' | 'shown'>('idle')
  let code = $state<HTMLElement>()

  async function copy() {
    try {
      await navigator.clipboard.writeText(path)
      outcome = 'copied'
    } catch {
      outcome = 'shown'
      await tick()
      if (code) getSelection()?.selectAllChildren(code)
    }
  }
</script>

<button
  type="button"
  class="button"
  aria-label={outcome === 'copied' ? undefined : `Copy path of the original of ${name}`}
  onclick={copy}>{outcome === 'copied' ? 'Copied' : 'Copy path'}</button>
{#if outcome === 'shown'}
  <div class="command"><code bind:this={code}><Bidi text={path} /></code></div>
{/if}

<style>
  .button { border: 1px solid var(--copy-edge); }
  .command {
    order: 1; /* under the buttons, also under one that follows it */
    flex-basis: 100%;
    min-width: 0;
    padding: 8px 14px;
    border-radius: 4px;
    background: var(--soft);
  }
  code {
    font-size: 15px;
    overflow-wrap: anywhere;
    white-space: pre-wrap; /* a selection keeps the name's every space */
  }
</style>
