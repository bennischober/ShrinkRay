<script lang="ts">
  /** The space the converted films took, take and will take (issue #803).
   * While originals of these films are on the disk, the page says so. */
  import type { SpaceStory } from '../library'
  import { counted, fileSize } from '../words'
  import Bar from './Bar.svelte'

  let { story, failed }: { story: SpaceStory; failed: boolean } = $props()

  const today = $derived(story.kept === null ? null : story.after + story.kept)
  const longest = $derived(Math.max(story.before, today ?? 0, story.after, 1))
  const rows = $derived(
    [
      { label: 'Before', bytes: story.before, smaller: 0 },
      today === null ? null : { label: 'On your disk today', bytes: today, smaller: story.after },
      { label: 'Once you delete the originals', bytes: story.after, smaller: story.after },
    ].filter((row) => row !== null),
  )
  const sentence = $derived.by(() => {
    if (story.kept === 0) return 'No originals of these films are left, so the space saved is free.'
    if (today === null) return ''
    const lead =
      today > story.before
        ? `Right now these films take up ${fileSize(today - story.before)} more than before, because ShrinkRay keeps the originals.`
        : 'ShrinkRay keeps the originals, so not all of the space is free yet.'
    return `${lead} The space becomes free only when you delete them.`
  })
</script>

<section>
  <h2>
    {counted(story.films, 'film')} now {story.films === 1 ? 'takes' : 'take'}
    {fileSize(story.after)} instead of {fileSize(story.before)}
  </h2>
  {#each rows as row (row.label)}
    <div>
      <p class="figures"><span>{row.label}</span><strong>{fileSize(row.bytes)}</strong></p>
      <div style:width="{(row.bytes / longest) * 100}%">
        <Bar fraction={row.bytes ? row.smaller / row.bytes : 0} label="{row.label}: {fileSize(row.bytes)}" height={30} />
      </div>
    </div>
  {/each}
  <p class="legend">
    <span><i class="smaller"></i>Smaller versions</span>
    <span><i></i>Originals</span>
  </p>
  {#if sentence}<p class="prose">{sentence}</p>{/if}
  {#if story.kept === null}
    <p class="note">
      {failed
        ? 'The list of originals could not be loaded.'
        : story.originals === null
          ? 'Loading the list of originals.'
          : 'ShrinkRay could not check every original, so what is on your disk today is not shown.'}
    </p>
  {/if}
  <a class="button" href="#/next/originals">
    {story.originals ? `See the ${counted(story.originals, 'original')}` : 'Originals'}
  </a>
</section>

<style>
  section {
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  .figures {
    display: flex;
    justify-content: space-between;
    gap: 16px;
    margin-bottom: 4px;
    font-size: 16px;
  }
  .legend {
    display: flex;
    flex-wrap: wrap;
    gap: 20px;
    font-size: 15px;
    color: var(--mut);
  }
  .legend span {
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }
  i {
    width: 16px;
    height: 12px;
    border: 1.5px solid var(--ink);
    background: var(--soft);
  }
  i.smaller { background: var(--fill); }
  .prose { max-width: 62ch; }
  .button {
    display: inline-flex;
    align-self: flex-start;
    align-items: center;
    text-decoration: none;
  }
</style>
