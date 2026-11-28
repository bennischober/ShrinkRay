<script lang="ts">
  let {
    path,
    clamp = 1,
    hero = false,
  }: {
    path: string
    clamp?: 1 | 2 | 'full'
    /** the title page's hero: the one place a file name renders at title
     * scale and wraps fully — the name is spoken, not measured (issue #635) */
    hero?: boolean
  } = $props()
  const name = $derived(path.split('/').pop() ?? path)
</script>

<!-- The keyboard reveal (issue #655): the full path lives in title=, which
     is mouse-only unless the host is focusable — a deliberately
     non-interactive focusable text host, outlined by the global
     :focus-visible rule. --><!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<span class="file-name" class:hero title={path} data-clamp={clamp === 'full' ? 'full' : clamp} tabindex="0">{name}</span>

<style>
  .file-name {
    display: block;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-family: var(--font-mono);
    font-size: var(--fs-data);
    color: var(--ink);
    overflow-wrap: normal;
  }
  .file-name[data-clamp='2'] {
    display: -webkit-box;
    line-clamp: 2;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    white-space: normal;
    overflow-wrap: anywhere;
  }
  .file-name[data-clamp='full'] {
    white-space: normal;
    overflow-wrap: anywhere;
    overflow: visible;
    text-overflow: clip;
  }
  /* the hero voice: the title page's h2-scale name — sans, not the mono
     data voice (the name is addressed to the human, DESIGN.md's Hero) */
  .file-name.hero {
    font-family: var(--font-ui);
    font-size: 22px;
    font-weight: 700;
    line-height: 1.2;
  }
  /* a phone card is ~344px wide: one nowrap line cannot fit a release-style name
     and the cell's own rules cannot beat this component's scoped rule, so the wrap
     has to live here (issue #636 review) */
  @media (max-width: 768px) {
    .file-name:not(.hero) {
      display: -webkit-box;
      line-clamp: 2;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      white-space: normal;
      overflow-wrap: anywhere;
    }
  }
</style>
