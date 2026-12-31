<script lang="ts">
  /** The original on a film's page: whether it is there, where, and how to
   * bring it back. It never advises deleting one that may be the only copy. */
  import type { RetainedFile } from '../../lib/api'
  import { fileSize, quoted } from '../words'
  import Command from './Command.svelte'

  let {
    original,
    size,
    loaded,
    failed,
    container,
    hint,
  }: {
    original: RetainedFile | undefined
    /** the film's size at the last scan */
    size: number | null | undefined
    loaded: boolean
    failed: boolean
    container: boolean
    /** its command is the first of the page */
    hint: boolean
  } = $props()

  const only = $derived(!!original && original.new_version !== 'there')
  const other = $derived(original?.new_version === 'other')
  const restored = $derived(original?.restored === true)
  const recorded = $derived(original?.kept === true)
  const command = $derived.by(() => {
    if (!container || !original || other) return null
    const source = quoted(original.source_path)
    return source ? `docker exec shrinkray shrinkray retained restore ${source}` : null
  })
  const KEPT = 'ShrinkRay leaves the film alone until its bytes change.'
  const restoredText = $derived.by(() => {
    if (!original) return ''
    const aside = original.aside_path
      ? `the smaller version is kept as ${original.aside_path} (${fileSize(original.aside_size ?? original.size_after)})`
      : 'no smaller version is kept aside'
    if (recorded) return `You restored the original; ${aside}. ${KEPT}`
    return `The original is back in place; no active kept-original record matches it, so ShrinkRay decides the film again and may replace it. ${aside.charAt(0).toUpperCase()}${aside.slice(1)}.`
  })

  const text = $derived.by(() => {
    const row = original
    if (!row || other) {
      return row
        ? `It takes up ${fileSize(row.size_before)}. ShrinkRay does not know the file in the film’s place as the smaller version it made from it, so this may be the only copy of the earlier version. Do not delete it before you have compared the two.`
        : ''
    }
    const before = fileSize(row.size_before)
    if (!only) {
      return command
        ? `It takes up ${before} beside the new version. To bring it back, paste this in a terminal on your server. It puts the original back in the film’s place and keeps the smaller version beside it as .shrinkray-previous. ${KEPT}`
        : `It takes up ${before} beside the new version. To bring it back, on the server, run shrinkray retained restore with the film’s path. It puts the original back in the film’s place and keeps the smaller version beside it as .shrinkray-previous. ${KEPT}`
    }
    const warning =
      row.new_version === 'gone'
        ? `It takes up ${before}. The smaller version was not found, so this may be the only copy of the film. Do not delete it.`
        : `It takes up ${before}. ShrinkRay could not check the smaller version, so do not delete it before you have.`
    const keptAside = `It puts the original back in the film’s place and keeps any file there as .shrinkray-previous (it refuses if that name is taken). ${KEPT}`
    return command
      ? `${warning} To bring it back, paste this in a terminal on your server. ${keptAside}`
      : `${warning} To bring it back, on the server, run shrinkray retained restore with the film’s path. ${keptAside}`
  })
</script>

<section>
  {#if !loaded}
    {#if failed}<p class="note">The list of originals could not be loaded.</p>{/if}
  {:else if !original}
    <p>ShrinkRay has no record of the original of this film. If it was kept, it is beside the film and has <strong>.shrinkray-original</strong> at the end of its name.</p>
  {:else if original.present === null}
    <p>ShrinkRay could not check whether your original is still there.</p>
  {:else if restored}
    <h2>{recorded ? 'You restored the original' : 'The original is back in the film’s place'}</h2>
    <p class="prose">{restoredText}</p>
    {#if original.aside_path}
      <p>Where the smaller version is</p>
      <Command text={original.aside_path} />
    {/if}
  {:else if !original.present && other}
    <!-- `mv` back leaves the record behind: the file there may be the original -->
    <h2>The original is no longer beside the film</h2>
    <p>
      {size === original.size_before
        ? 'The film has the original’s size again, so the original was probably brought back.'
        : 'ShrinkRay does not know the file in the film’s place as the smaller version it made. It may be the original, brought back.'}
    </p>
  {:else if !original.present}
    <h2>The original is no longer there</h2>
    <p>It was deleted or moved on the server. Unless you have a copy elsewhere, it can’t be brought back.</p>
  {:else}
    <h2>Your original is still there</h2>
    <p class="prose">{text}</p>
    <p>Where it is</p>
    <Command text={original.retained_path} />
    {#if command}
      <p>Bring it back</p>
      <Command text={command} />
      {#if hint}
        <p class="note">If your container has another name, use that in place of the first “shrinkray”.</p>
      {/if}
    {/if}
    {#if !only}
      <button type="button" class="button" aria-disabled="true" aria-describedby="delete-why">
        Delete original ({fileSize(original.size_before)})
      </button>
      <p id="delete-why" class="note">Deleting from the dashboard isn’t available yet. Until then, delete originals in your file manager.</p>
    {/if}
  {/if}
</section>

<style>
  section {
    display: flex;
    flex-direction: column;
    gap: 10px;
    margin-top: 22px;
  }
  section:empty { display: none; }
  p { overflow-wrap: anywhere; }
  .prose { max-width: 62ch; }
  .button { align-self: flex-start; }
</style>
