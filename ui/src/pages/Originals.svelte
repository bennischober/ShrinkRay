<script lang="ts">
  import { tick, untrack } from 'svelte'
  import type { Movie, RetainedFile } from '../lib/api'
  import { POLL_IDLE } from '../lib/connection'
  import type { DashboardData } from '../data.svelte'
  import { fileName, folderName, splitName } from '../names'
  import { PAGE_SIZE } from '../navigation.svelte'
  import type { Order, Originals } from '../originals.svelte'
  import Bidi from '../parts/Bidi.svelte'
  import Command from '../parts/Command.svelte'
  import CopyPath from '../parts/CopyPath.svelte'
  import { dayAndTime, fileSize, quoted } from '../words'

  /** The originals that take up space (issue #904). It reports only: the
   * delete buttons are disabled and nothing stands behind them (invariants 1
   * and 10). */
  let {
    data,
    originals,
    shown,
    onmore,
  }: { data: DashboardData; originals: Originals; shown: number; onmore: () => void } = $props()

  const WHY =
    'Deleting from the dashboard isn’t available yet. Until then, delete originals in your file manager.'
  const ORDERS: { order: Order; label: string }[] = [
    { order: 'biggest', label: 'Biggest first' },
    { order: 'oldest', label: 'Oldest first' },
  ]

  /** how often the originals are asked for again while the page is open */
  const ORIGINALS_MS = 300_000

  const current = $derived(data.stateLine === '')

  // on opening, on contact, after a reconnect and after a new conversion
  $effect(() => {
    if (!current) return
    void data.reconnects
    void data.conversions
    untrack(() => void originals.load())
  })
  // the operator deletes originals outside the page, which nothing reports
  $effect(() => {
    if (!current) return
    const timer = setInterval(() => originals.retry(), ORIGINALS_MS)
    return () => clearInterval(timer)
  })
  function lookedAtAgain() {
    if (current && !document.hidden) void originals.load()
  }

  $effect(() => {
    if (!current || !originals.failed) return
    const timer = setInterval(() => originals.retry(), POLL_IDLE)
    return () => clearInterval(timer)
  })

  const list = $derived(current ? originals.list : null)
  const container = $derived(data.status?.in_container === true)

  /** A film's version is known to be in its place only when the server says so. */
  const onlyCopy = (row: RetainedFile) => row.new_version !== 'there'

  const kept = $derived((list ?? []).filter((row) => row.present === true))
  const restored = $derived((list ?? []).filter((row) => row.restored === true))
  const deletable = $derived(kept.filter((row) => !onlyCopy(row)))
  const risky = $derived(kept.length - deletable.length)
  /** A way back is offered for every original but one with another file in its place. */
  const restorable = $derived(kept.some((row) => row.new_version !== 'other'))
  const unchecked = $derived((list ?? []).some((row) => row.present === null))
  const total = (rows: RetainedFile[]) => fileSize(rows.reduce((sum, row) => sum + row.size_before, 0))

  const count = (n: number) => `${n.toLocaleString('en-US')} ${n === 1 ? 'original' : 'originals'}`
  const heading = $derived.by(() => {
    if (kept.length) return `${count(kept.length)} ${kept.length === 1 ? 'takes' : 'take'} up ${total(kept)}`
    if (restored.length)
      return restored.length === 1 ? '1 original was restored' : `${restored.length} originals were restored`
    return list === null || unchecked ? 'Originals' : 'No originals'
  })

  /** The rows that are listed: what may be the only copy first, then the rest,
   * both in the chosen order. */
  const rows = $derived.by(() => {
    const order =
      originals.order === 'biggest'
        ? (a: RetainedFile, b: RetainedFile) => b.size_before - a.size_before
        : (a: RetainedFile, b: RetainedFile) => a.created_at.localeCompare(b.created_at)
    const there = (list ?? []).filter((row) => row.present !== false).sort(order)
    return [...there.filter(onlyCopy), ...there.filter((row) => !onlyCopy(row))]
  })
  const firstRows = $derived(rows.slice(0, shown))

  /** The headings that more than one listed row has: a button of such a row
   * is read out with the whole name and the folder. */
  const shared = $derived.by(() => {
    const seen = new Set<string>()
    const twice = new Set<string>()
    for (const row of rows) {
      const { head } = splitName(fileName(row.source_path))
      ;(seen.has(head) ? twice : seen).add(head)
    }
    return twice
  })
  const groups = $derived.by(() => {
    const first = firstRows.filter(onlyCopy)
    const rest = firstRows.filter((row) => !onlyCopy(row))
    return [
      { title: first.length ? 'These may be the only copy' : '', rows: first },
      { title: first.length && rest.length ? 'The others' : '', rows: rest },
    ].filter((group) => group.rows.length)
  })

  const films = $derived(new Map<string, Movie>((data.library ?? []).map((m) => [m.path, m])))

  function newVersion(row: RetainedFile): string {
    const encode = films.get(row.source_path)?.encode
    const vmaf = encode?.outcome === 'applied' ? encode.vmaf : null
    const at = Date.parse(`${row.created_at.replace(' ', 'T')}Z`)
    const { day } = dayAndTime(at)
    const replaced = day === 'today' || day === 'yesterday' ? day : `on ${day}`
    return [
      `New version ${fileSize(row.size_after)}`,
      ...(vmaf == null ? [] : [`quality ${vmaf.toFixed(1)} of 100`]),
      `replaced ${replaced}`,
    ].join(', ')
  }

  function warning(row: RetainedFile): string {
    if (row.present === null) return 'ShrinkRay could not check this original.'
    if (row.new_version === 'gone')
      return 'The smaller version was not found. Do not delete this original.'
    if (row.new_version === 'other')
      return 'ShrinkRay does not know the file in the film’s place as the smaller version it made from this original. Do not delete the original before you have compared the two.'
    return 'ShrinkRay could not check the smaller version. Do not delete this original before you have.'
  }

  /** Restores the original and records that the operator kept it; the
   * smaller version is kept beside it, never deleted. Null where no command
   * can be written. */
  function restore(row: RetainedFile): string | null {
    const source = quoted(row.source_path)
    return container && source ? `docker exec shrinkray shrinkray retained restore ${source}` : null
  }

  let items = $state<HTMLElement>()

  /** The last press removes the button, and with it the focus: the first of
   * the new rows takes it (issue #816). */
  async function more() {
    const first = shown
    onmore()
    await tick()
    if (shown >= rows.length) items?.querySelectorAll('li')[first]?.querySelector('button')?.focus()
  }
</script>

<svelte:document onvisibilitychange={lookedAtAgain} />

<h1 tabindex="-1">{heading}</h1>

{#if !current}
  <p class="note">The originals show once there is contact with the server.</p>
{:else if list === null}
  <p class="note">{originals.failed ? 'The list of originals could not be loaded.' : 'Loading the list.'}</p>
{:else if rows.length}
  <p class="prose">ShrinkRay kept each one when it put a smaller version in its place. Before you delete an original, open the new version and watch a few minutes: ShrinkRay may not have noticed if it is gone, and once you delete an original, you can’t go back to it.</p>
{/if}

{#if current && (list !== null || originals.failed) && (container || rows.length)}
  <div class="box">
    {#if deletable.length}
      {@const all = deletable.length === rows.length}
      <h2>Delete all originals</h2>
      <p>Would free {total(deletable)}. <span id="delete-why">{WHY}</span></p>
      <button type="button" class="button start" aria-disabled="true" aria-describedby="delete-why">
        {all ? 'Delete all originals' : `Delete ${count(deletable.length)}`} ({total(deletable)})
      </button>
    {/if}
    {#if risky}<p>Not counted: {count(risky)} that may be the only copy.</p>{/if}
    <p>
      {#if rows.length}Each original sits beside its film and has <strong>.shrinkray-original</strong> at the end of its name.{/if}
      {#if container}
        {#if risky}The list also contains originals that may be the only copy.{/if}
        This lists all of them in a terminal and deletes nothing:
      {/if}
    </p>
    {#if container}
      <Command text="docker exec shrinkray shrinkray retained list" />
      <p>If your container has another name, use that in place of the first “shrinkray”.</p>
    {/if}
    {#if restorable}
      <p>
        To bring one back, on the server, run <code>shrinkray retained restore</code> with the film’s path.
        It puts the original back and keeps the smaller version beside it as <strong>.shrinkray-previous</strong>; ShrinkRay leaves the film alone until its bytes change.
      </p>
    {/if}
  </div>
{/if}

{#if current && rows.length}
  <div class="order" role="group" aria-label="Order">
    {#each ORDERS as entry (entry.order)}
      <button
        type="button"
        class="button"
        aria-pressed={originals.order === entry.order}
        onclick={() => (originals.order = entry.order)}>{entry.label}</button>
    {/each}
  </div>
  <div class="list" bind:this={items}>
    {#each groups as group (group.title)}
      {#if group.title}<h2>{group.title}</h2>{/if}
      <ul>
        {#each group.rows as row (row.retained_path)}
          {@const name = fileName(row.source_path)}
          {@const parts = splitName(name)}
          {@const folder = folderName(row.source_path)}
          {@const spoken = shared.has(parts.head) ? `${name} in ${folder}` : parts.head}
          {@const command = onlyCopy(row) && row.present && row.new_version !== 'other' ? restore(row) : null}
          <li>
            <div class="text" title={name}>
              <span class="head"><Bidi text={parts.head} /></span>
              {#if parts.tail}<span class="tail"><Bidi text={parts.tail} /></span>{/if}
              <span class="folder">In <Bidi text={folder} /></span>
              <span class="info">{row.present && !onlyCopy(row) ? newVersion(row) : warning(row)}</span>
            </div>
            <span class="size">{fileSize(row.size_before)}</span>
            <div class="actions">
              <CopyPath path={row.retained_path} name={spoken} />
              {#if row.present && !onlyCopy(row)}
                <button
                  type="button"
                  class="button"
                  aria-disabled="true"
                  aria-label="Delete the original of {spoken}"
                  aria-describedby="delete-why">Delete</button>
              {/if}
            </div>
            {#if row.present && onlyCopy(row) && row.new_version !== 'other'}
              <div class="back">
                {#if command}
                  <p>To bring it back:</p>
                  <Command text={command} />
                {:else}
                  <p>To bring it back, on the server, run shrinkray retained restore with the film’s path. It puts the original back in the film’s place and keeps any file there as .shrinkray-previous (it refuses if that name is taken). ShrinkRay leaves the film alone until its bytes change.</p>
                {/if}
              </div>
            {/if}
          </li>
        {/each}
      </ul>
    {/each}
  </div>
  {#if rows.length > shown}
    <button type="button" class="button start" onclick={more}>Show {PAGE_SIZE} more</button>
  {/if}
{/if}

{#if current && restored.length}
  <section class="restored">
    <h2>Restored originals</h2>
    <p class="prose">
      {#if restored.some((row) => !!row.aside_path)}
        ShrinkRay put the original back at the film’s place and kept the smaller version as <strong>.shrinkray-previous</strong>. Delete it in your file manager once you are satisfied.
      {:else}
        ShrinkRay put the original back at the film’s place; no smaller version is kept beside it.
      {/if}
    </p>
    <ul>
      {#each restored as row (row.source_path)}
        {@const name = fileName(row.source_path)}
        {@const parts = splitName(name)}
        {@const folder = folderName(row.source_path)}
        <li>
          <div class="text" title={name}>
            <span class="head"><Bidi text={parts.head} /></span>
            {#if parts.tail}<span class="tail"><Bidi text={parts.tail} /></span>{/if}
            <span class="folder">In <Bidi text={folder} /></span>
            <span class="info"
              >{row.aside_path ? `Smaller version kept as ${row.aside_path}` : 'No smaller version is kept aside'}{#if row.kept !== true}
                · No active kept-original record; ShrinkRay decides it again.{/if}</span
            >
          </div>
          <span class="size">{row.aside_path ? fileSize(row.aside_size ?? row.size_after) : ''}</span>
          <div class="actions">
            {#if row.aside_path}
              <Command
                text={row.aside_path}
                label="Copy path"
                ariaLabel={`Copy path of the smaller version of ${name}`}
              />
            {/if}
          </div>
        </li>
      {/each}
    </ul>
  </section>
{/if}

<style>
  .prose, .box p { max-width: 62ch; }
  .box {
    display: flex;
    flex-direction: column;
    gap: 12px;
    padding: 20px;
    background: var(--soft);
  }
  .box :global(.command) { background: var(--bg); }
  .start { align-self: flex-start; }
  .order { display: flex; flex-wrap: wrap; gap: 8px; }
  .order .button { border: 1px solid var(--mut); }
  .order .button[aria-pressed='true'] {
    border-color: var(--ink);
    background: var(--ink);
    color: var(--bg);
  }
  .list h2 { margin-bottom: 12px; }
  ul { list-style: none; }
  li {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto auto;
    align-items: center;
    column-gap: 16px;
    padding: 10px 0;
    border-top: 1px solid var(--line);
  }
  .text {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  .head, .tail {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .head { font-weight: 600; }
  .tail { font-size: 15px; color: var(--mut); }
  .folder {
    font-size: 15px;
    color: var(--mut);
    overflow-wrap: anywhere; /* its end tells two folders apart: not cut off */
    white-space: pre-wrap;
  }
  .info { font-size: 16px; }
  .size { align-self: start; font-weight: 600; }
  .actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 16px;
  }
  /* a path shown for copying needs the row's width, not the buttons' column */
  .actions:has(:global(.command)) { grid-column: 1 / -1; }
  .restored { margin-top: 32px; }
  .restored .info { overflow-wrap: anywhere; }
  .back {
    grid-column: 1 / -1;
    display: flex;
    flex-direction: column;
    gap: 6px;
    margin-top: 8px;
    min-width: 0;
  }
  @media (max-width: 759.98px) {
    li { grid-template-columns: minmax(0, 1fr) auto; }
    .actions {
      grid-column: 1 / -1;
      justify-content: flex-start;
      margin-top: 8px;
    }
  }
</style>
