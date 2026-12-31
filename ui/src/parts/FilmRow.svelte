<script lang="ts">
  import { cuttable } from '../bidi'
  import { fileName, splitName } from '../names'
  import Bidi from './Bidi.svelte'
  import { filmHref } from '../route'

  /** A film in a list: one link, one tab stop, whose accessible name is its
   * text. `data-key` is how the list finds it again after Back. */
  let { path, size = '', status = '' }: { path: string; size?: string; status?: string } = $props()

  const name = $derived(fileName(path))
  const parts = $derived(splitName(name))

  /** How much of a name's end stays in sight when the row has no room for all
   * of it: names that differ only there must read differently (issue #814).
   * Whether a name fits is the row's width, not a count, so every name but a
   * very short one is split; the two parts join where it fits. */
  const END = 12
  const SHORT = 8
  /** cuts fall between what reads as one character: an accent stays on its letter */
  const graphemes = new Intl.Segmenter()
  function cut(text: string): [string, string] {
    const characters = Array.from(graphemes.segment(text), (part) => part.segment)
    if (characters.length <= SHORT) return [text, '']
    const kept = Math.min(END, Math.floor(characters.length / 2))
    const start = characters.slice(0, -kept).join('')
    // right-to-left text keeps one run, or its order would break
    return cuttable(text, start.length) ? [start, characters.slice(-kept).join('')] : [text, '']
  }
</script>

{#snippet line(kind: string, text: string)}
  {@const [start, end] = cut(text)}
  {#if end}
    <!-- a screen reader would hear a space where the two parts meet -->
    <span class="spoken">{text}</span>
    <span class={kind} aria-hidden="true"><span class="start"><Bidi text={start} /></span><span class="end"><bdi dir="ltr">{end}</bdi></span></span>
  {:else}
    <span class={kind}><span class="start"><Bidi {text} /></span></span>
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
  .head { flex: 1; }
  .start {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  /* wide characters can make the end wider than the row: it then loses its own
   * beginning to an ellipsis (hence right to left around the isolated text)
   * and leaves the start a quarter of the row */
  .end {
    flex: none;
    max-width: 75%;
    overflow: hidden;
    direction: rtl;
    text-overflow: ellipsis;
  }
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
