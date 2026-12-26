<script lang="ts">
  import { fileName, splitName } from '../names'
  import { filmHref } from '../route'

  /** A film in a list: one link, one tab stop, whose accessible name is its
   * text. `data-key` is how the list finds it again after Back. */
  let { path, size = '', status = '' }: { path: string; size?: string; status?: string } = $props()

  const name = $derived(fileName(path))
  const parts = $derived(splitName(name))
</script>

<a href={filmHref(path)} data-key={path} title={name}>
  <span class="top">
    <span class="head" dir="auto">{parts.head}</span>
    {#if size}<span class="size">{size}</span>{/if}
  </span>
  {#if parts.tail}<span class="tail" dir="auto">{parts.tail}</span>{/if}
  {#if status}<span class="status">{status}</span>{/if}
</a>

<style>
  a {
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
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .head { font-weight: 600; }
  .size { flex: none; }
  .tail { font-size: 15px; color: var(--mut); }
  .status { font-size: 16px; }
</style>
