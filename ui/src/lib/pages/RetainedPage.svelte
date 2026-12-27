<script lang="ts">
  import { type RetainedFile } from '../api'
  import { bytes } from '../format'
  import EmptyState from '../components/EmptyState.svelte'
  import FileName from '../components/FileName.svelte'
  import PageHeader from '../components/PageHeader.svelte'
  import Time from '../components/Time.svelte'
  import HintButton from './HintButton.svelte'

  let { files, onrecover }: { files: RetainedFile[]; onrecover?: () => void } = $props()

  let total = $derived(files.reduce((sum, f) => sum + f.size_before, 0))
  let reclaimable = $derived(
    files.filter((f) => f.present).reduce((sum, f) => sum + f.size_before, 0),
  )
</script>

<section class="retained" aria-labelledby="retained-heading">
  <PageHeader title="Retained originals" description="Originals kept aside by an in-place encode.">
    <HintButton
      label="WHY KEEP THEM?"
      hint="ShrinkRay never deletes a source file. When an encode replaces one in place, the original is renamed aside and kept — it is listed here so you can reclaim the space yourself, in your own file manager, once you are satisfied with the result."
    />
    {#if onrecover}
      <button class="ghost mono" onclick={onrecover}>refresh</button>
    {/if}
  </PageHeader>

  {#if files.length === 0}
    <EmptyState
      title="No retained originals"
      hint="Nothing has been swapped in place yet — encodes written to an output directory never touch the source."
    />
  {:else}
    <p class="summary mono">
      {files.length} retained original{files.length === 1 ? '' : 's'} · {bytes(total)} swapped out ·
      {bytes(reclaimable)} reclaimable
    </p>
    <!-- One role-based structure at every width (the library's #698 pattern):
         the roles live on divs, so the accessibility tree does not depend on
         the display mode that turns rows into phone cards (issue #636).
         minmax(0, …) tracks clamp the paths' min-content — the old table's
         nowrap paths set the columns' width and scrolled the page sideways
         from 1024px down. -->
    <div class="retained-table" role="table" aria-label="Retained originals with the file they replaced, sizes and date">
      <div class="rt-head" role="rowgroup">
        <div class="rt-row" role="row">
          <span class="rt-cell legend" role="columnheader">retained original</span>
          <span class="rt-cell legend" role="columnheader">replaced</span>
          <span class="rt-cell legend num" role="columnheader">size before</span>
          <span class="rt-cell legend num" role="columnheader">size after</span>
          <span class="rt-cell legend" role="columnheader">when</span>
        </div>
      </div>
      <div class="rt-body" role="rowgroup">
        {#each files as file (file.retained_path)}
          <div class="rt-row" role="row" class:gone={file.present === false}>
            <div class="rt-cell c-path" role="cell" data-label="Retained original">
              <FileName path={file.retained_path} />
              {#if file.present === false}<span class="tag mono">already removed</span>{/if}
              {#if file.present === null}<span class="tag mono">cannot be checked</span>{/if}
            </div>
            <div class="rt-cell c-path" role="cell" data-label="Replaced">
              <FileName path={file.source_path} />
            </div>
            <div class="rt-cell mono num" role="cell" data-label="Size before">{bytes(file.size_before)}</div>
            <div class="rt-cell mono num" role="cell" data-label="Size after">{bytes(file.size_after)}</div>
            <div class="rt-cell mono" role="cell" data-label="When"><Time iso={file.created_at} /></div>
          </div>
        {/each}
      </div>
    </div>
    <p class="footnote">
      Delete these in your file manager when you are satisfied. ShrinkRay has no delete button: the
      library is yours.
    </p>
  {/if}
</section>

<style>
  .retained {
    padding: 1.5rem;
  }
  .ghost {
    margin-left: auto;
    background: transparent;
    border: 1px solid currentColor;
    border-radius: 3px;
    padding: 0.2rem 0.6rem;
    font-size: 0.75rem;
    cursor: pointer;
    opacity: 0.75;
    /* SC 2.5.8 pointer-target floor */
    min-height: 24px;
  }
  .ghost:hover {
    opacity: 1;
  }

  .retained-table {
    display: flex;
    flex-direction: column;
    width: 100%;
    border: 1px solid var(--seam);
    border-radius: var(--radius);
    background: var(--panel);
  }
  .rt-head .rt-row {
    border-bottom: 1px solid var(--seam);
  }
  .rt-row {
    display: grid;
    grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr) 92px 92px 112px;
    gap: 8px;
    align-items: baseline;
    padding: 7px 12px;
    border-bottom: 1px solid var(--row-line);
  }
  .rt-row:last-child {
    border-bottom: none;
  }
  .rt-cell {
    min-width: 0;
    font-size: var(--fs-data);
  }
  .rt-cell.num { text-align: right; }
  .rt-head .rt-cell {
    color: var(--ink-dim);
    font-weight: 500;
  }
  /* a removed original: its text dims to the secondary voice — opacity
     dimming dragged ink-dim text to 2.75:1 on light (axe serious, issue
     #636); a colour dim keeps the cue and clears 4.5:1 in both themes */
  .gone .rt-cell { color: var(--ink-dim); }
  .gone .rt-cell :global(.file-name) { color: var(--ink-dim); }
  .tag {
    margin-left: 0.4rem;
    font-size: 0.7rem;
    color: var(--ink-dim);
  }

  /* below 768px a row becomes a card, after the library's and jobs' pattern:
     both paths first, then the sizes and the date (issue #636). The column
     heads stay in the accessibility tree, clipped to a 1px box. */
  @media (max-width: 768px) {
    .rt-head {
      position: absolute;
      width: 1px;
      height: 1px;
      margin: -1px;
      padding: 0;
      overflow: hidden;
      clip: rect(0 0 0 0);
      white-space: nowrap;
      border: 0;
    }
    .retained-table {
      border: none;
      background: transparent;
    }
    .rt-row {
      grid-template-columns: 1fr 1fr;
      grid-template-areas:
        'path path'
        'source source'
        'before after'
        'when when';
      gap: 4px 12px;
      border: 1px solid var(--row-line);
      border-radius: var(--radius);
      background: var(--panel);
      padding: 10px 12px;
      margin-bottom: 8px;
    }
    .rt-cell {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 12px;
    }
    .rt-cell::before {
      content: attr(data-label);
      flex: 0 0 auto;
      font-size: 10px;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--ink-dim);
    }
    .c-path { grid-area: path; }
    .c-path:nth-child(2) { grid-area: source; }
    .rt-cell:nth-child(3) { grid-area: before; }
    .rt-cell:nth-child(4) { grid-area: after; }
    .rt-cell:nth-child(5) { grid-area: when; }
    .rt-cell.num { text-align: left; }
    .tag { margin-left: 0; }
  }
</style>
