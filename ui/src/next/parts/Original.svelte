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
  const command = $derived.by(() => {
    if (!container || !original || other) return null
    const from = quoted(original.retained_path)
    const to = quoted(original.source_path)
    // `mv -n` overwrites nothing, should the smaller version be back
    return from && to ? `docker exec shrinkray mv ${only ? '-n ' : ''}${from} ${to}` : null
  })
  const AGAIN =
    'For now, ShrinkRay may convert the film again within a few minutes, at the latest after its next restart.'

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
        ? `It takes up ${before} beside the new version. To bring it back, paste this in a terminal on your server. It removes the smaller version and gives the original its old name. ${AGAIN}`
        : `It takes up ${before} beside the new version. To bring it back, on the server, give the original its old name in place of the smaller version. ${AGAIN}`
    }
    const warning =
      row.new_version === 'gone'
        ? `It takes up ${before}. The smaller version was not found, so this may be the only copy of the film. Do not delete it.`
        : `It takes up ${before}. ShrinkRay could not check the smaller version, so do not delete it before you have.`
    return command
      ? `${warning} To bring it back, paste this in a terminal on your server.`
      : `${warning} To bring it back, on the server, take .shrinkray-original off the end of its name. Do not replace a file that has that name.`
  })
</script>

<section>
  {#if !loaded}
    {#if failed}<p class="note">The list of originals could not be loaded.</p>{/if}
  {:else if !original}
    <p>ShrinkRay has no record of the original of this film. If it was kept, it is beside the film and has <strong>.shrinkray-original</strong> at the end of its name.</p>
  {:else if original.present === null}
    <p>ShrinkRay could not check whether your original is still there.</p>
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
