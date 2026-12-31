<script lang="ts">
  /** A bar of the specification. The outline carries it: the fill alone is
   * 1.8:1 on the light ground. An estimate is hatched with a dashed edge, a
   * measured value is solid. */
  let {
    fraction,
    label,
    height,
    estimate = false,
  }: { fraction: number; label: string; height: number; estimate?: boolean } = $props()

  const width = $derived(Number.isFinite(fraction) ? Math.min(1, Math.max(0, fraction)) * 100 : 0)
</script>

<div
  class="bar"
  class:estimate
  style:height="{height}px"
  role="img"
  aria-label={label}
>
  <div class="fill" style:width="{width}%" style:border-right-width={width ? null : '0'}></div>
</div>

<style>
  .bar {
    border: 1.5px solid var(--ink);
    border-radius: 2px;
    background: var(--soft);
    overflow: hidden;
  }
  .fill {
    height: 100%;
    background: var(--fill);
    border-right: 1.5px solid var(--ink);
  }
  .estimate { border-style: dashed; }
  .estimate .fill { background: var(--hatch); }
</style>
