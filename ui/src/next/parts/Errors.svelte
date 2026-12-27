<script lang="ts">
  import type { ErrorEntry } from '../errors'
  import { fileName } from '../names'
  import { PAGE_SIZE } from '../navigation.svelte'
  import { filmHref } from '../route'
  import { counted } from '../words'
  import Command from './Command.svelte'
  import CopyPath from './CopyPath.svelte'
  import ErrorBlock from './ErrorBlock.svelte'

  /** "Errors (2)" and one block each. Nothing here dismisses one: an error
   * leaves when the server says it is settled (issue #808). */
  let {
    entries,
    count,
    unlisted,
    originals,
    hintAt,
  }: {
    entries: ErrorEntry[]
    count: number
    unlisted: number
    /** how many originals there are, null while unknown */
    originals: number | null
    /** the entry whose command is the first of the page */
    hintAt: string | null
  } = $props()

  let shown = $state(PAGE_SIZE)
</script>

<section>
  <h2>Errors ({count.toLocaleString('en-US')})</h2>
  <div>
    {#each entries.slice(0, shown) as entry (entry.key)}
      <ErrorBlock title={entry.name ? entry.heading : entry.title} name={entry.name} answers={entry.answers}>
        {#each entry.extras as extra, i (i)}
          {#if extra.type === 'text'}
            <p>{extra.text}</p>
          {:else if extra.type === 'command'}
            <div class="wide"><Command text={extra.text} /></div>
            {#if hintAt === entry.key}
              <p class="note">If your container has another name, use that in place of the first “shrinkray”.</p>
            {/if}
          {:else if extra.type === 'path'}
            <div class="wide"><CopyPath path={extra.path} name={fileName(entry.path ?? extra.path)} /></div>
          {:else}
            <a class="button" href="#/next/originals">
              {originals ? `See the ${counted(originals, 'original')}` : 'See the originals'}
            </a>
          {/if}
        {/each}
        <!-- with a film page, the server's text stands there -->
        {#if entry.details !== null && entry.path === null}
          <details>
            <summary>Technical details</summary>
            <p>{entry.details}</p>
          </details>
        {/if}
        {#if entry.path !== null}
          <a class="button" href={filmHref(entry.path)} data-key={entry.path} aria-label="Show details: {entry.title}">Show details</a>
        {/if}
      </ErrorBlock>
    {/each}
  </div>
  {#if entries.length > shown}
    <button type="button" class="button" onclick={() => (shown += PAGE_SIZE)}>Show {PAGE_SIZE} more</button>
  {/if}
  {#if unlisted > 0}
    <p class="note">{counted(unlisted, 'older error')} {unlisted === 1 ? 'is' : 'are'} not listed here.</p>
  {/if}
</section>

<style>
  section {
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: 12px;
  }
  section > .button { align-self: flex-start; }
  .wide { align-self: stretch; }
  p { overflow-wrap: anywhere; }
  .button {
    display: inline-flex;
    align-items: center;
    text-decoration: none;
  }
  details { align-self: stretch; }
  summary {
    display: flex;
    align-items: center;
    min-height: 44px;
    cursor: pointer;
  }
</style>
