<script lang="ts">
  import type { Snippet } from 'svelte'
  import Bidi from './Bidi.svelte'

  /** One error: the warning sign, a title and the labelled answers. Label and
   * text side by side on a computer, label above text on a phone. */
  let {
    title,
    name,
    answers,
    children,
  }: {
    title: string
    /** a film's name behind the title: isolated on its own, so that a number it
     * begins with stays with it as in the list (issue #817) */
    name?: string
    answers: { label: string; text: string }[]
    children?: Snippet
  } = $props()
</script>

<article>
  <h3>
    <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="var(--err)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 2 20h20zM12 10v4M12 17v.01" /></svg>
    <span><Bidi text={title} />{#if name}: <Bidi text={name} />{/if}</span>
  </h3>
  <dl>
    {#each answers as answer (answer.label)}
      <dt>{answer.label}</dt>
      <dd>{answer.text}</dd>
    {/each}
  </dl>
  {@render children?.()}
</article>

<style>
  article {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    gap: 10px;
    padding: 16px 0;
    border-top: 1px solid var(--line);
  }
  h3 {
    display: flex;
    gap: 10px;
    font-size: 17px;
    line-height: 1.3;
    overflow-wrap: anywhere;
  }
  svg { flex: none; }
  dl {
    display: grid;
    grid-template-columns: 132px minmax(0, 1fr);
    gap: 4px 16px;
    font-size: 16px;
  }
  dt { font-weight: 700; }
  dd { overflow-wrap: anywhere; }
  @media (max-width: 759.98px) {
    dl { grid-template-columns: minmax(0, 1fr); }
    dd { margin-bottom: 6px; }
  }
</style>
