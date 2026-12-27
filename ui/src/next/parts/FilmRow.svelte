<script lang="ts">
  import { fileName, splitName } from '../names'
  import { filmHref } from '../route'

  /** A film in a list: one link, one tab stop, whose accessible name is its
   * text. `data-key` is how the list finds it again after Back. */
  let { path, size = '', status = '' }: { path: string; size?: string; status?: string } = $props()

  const name = $derived(fileName(path))
  const parts = $derived(splitName(name))

  /** How much of a long name's end stays in sight: names that differ only
   * there must read differently (issue #814). */
  const END = 20
  /** a right-to-left name keeps one run, or its order would break */
  const RTL = /[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]/
  function cut(text: string): [string, string] {
    const characters = [...text]
    if (characters.length <= 2 * END || RTL.test(text)) return [text, '']
    return [characters.slice(0, -END).join(''), characters.slice(-END).join('')]
  }
</script>

{#snippet line(kind: string, text: string)}
  {@const [start, end] = cut(text)}
  {#if end}
    <!-- a screen reader would hear a space where the two parts meet -->
    <span class="spoken">{text}</span>
    <span class={kind} dir="auto" aria-hidden="true"><span class="start">{start}</span><span class="end">{end}</span></span>
  {:else}
    <span class={kind} dir="auto"><span class="start">{text}</span></span>
  {/if}
{/snippet}

<a href={filmHref(path)} data-key={path} title={name}>
  <span class="top">
    {@render line('head', parts.head)}
    {#if size}<span class="size">{size}</span>{/if}
  </span>
  {#if parts.tail}{@render line('tail', parts.tail)}{/if}
  {#if status}<span class="status">{status}</span>{/if}
</a>

<style>
  a {
    position: relative;
    display: flex;
    flex-direction: column;
    justify-content: center;
    min-height: 44px;
    padding: 10px 0;
    border-top: 1px solid var(--line);
    text-decoration: none;
  }
  .top {
    display: flex;
    justify-content: space-between;
    gap: 16px;
  }
  .head, .tail {
    display: flex;
    min-width: 0;
    white-space: pre;
  }
  .start {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .end { flex: none; }
  .spoken {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
  .head { font-weight: 600; }
  .size { flex: none; }
  .tail { font-size: 15px; color: var(--mut); }
  .status { font-size: 16px; }
</style>
