<script lang="ts">
  /** The Overview (docs/dashboard-redesign/README.md): the state in one
   * sentence, the film at work, the errors, what was gained, how far the
   * collection is and what comes next and came last. It reports only. */
  import { untrack } from 'svelte'
  import type { Movie } from '../../lib/api'
  import { POLL_IDLE } from '../../lib/connection'
  import type { DashboardData } from '../data.svelte'
  import { errorList, freeSpaceExtras } from '../errors'
  import { finishedLast, newestArrivals, spaceStory, upNext, waitingFilms } from '../library'
  import type { Originals } from '../originals.svelte'
  import Bar from '../parts/Bar.svelte'
  import Command from '../parts/Command.svelte'
  import ErrorBlock from '../parts/ErrorBlock.svelte'
  import Errors from '../parts/Errors.svelte'
  import FilmRow from '../parts/FilmRow.svelte'
  import RunningFilm from '../parts/RunningFilm.svelte'
  import SpaceStorySection from '../parts/SpaceStory.svelte'
  import { statusLine, verdict } from '../status'
  import { counted, dayAndTime, fileSize, listed, quoted } from '../words'

  let { data, originals }: { data: DashboardData; originals: Originals } = $props()

  const PHASES = { testing: 'Testing', converting: 'Converting', finishing: 'Finishing' }

  /** how often the originals are asked for again while the page is open */
  const ORIGINALS_MS = 300_000

  const current = $derived(data.trouble === null)
  /** changes while a full disk is being freed; derived, so that only a new
   * figure loads again and not every poll */
  const spaceWait = $derived(data.status?.space_wait_free_bytes ?? null)

  // on opening, on contact, after a reconnect, after a new conversion and
  // when the free space of a full disk changes
  $effect(() => {
    if (!current) return
    void data.reconnects
    void data.conversions
    void spaceWait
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

  const at = $derived(data.state)
  const kind = $derived(at.kind)
  const status = $derived(data.status)
  const library = $derived(data.library ?? [])
  const container = $derived(status?.in_container === true)
  const folders = $derived(listed(status?.roots ?? []) || 'your folder')
  const firstFolder = $derived(status?.roots?.[0] ? quoted(status.roots[0]) : null)
  const unreachable = $derived(kind === 'lost' || kind === 'answer')
  const contact = $derived(data.lastOkAt === null ? null : dayAndTime(data.lastOkAt))
  /** whether there is anything of the server's to show below the state */
  const reporting = $derived(current && status !== null && data.library !== null)
  const noFilms = $derived(data.noFilms)
  const firstDay = $derived(reporting && !noFilms && at.firstDay)

  const errors = $derived(
    reporting
      ? errorList({ status: status!, failures: data.failures, library, jobs: data.jobs, originals: originals.list })
      : null,
  )
  const stopped = $derived(status?.watcher === 'stopped' && !status.starting)
  // the error blocks that stand beside a state
  const notices = $derived(
    !reporting
      ? []
      : [
          stopped && {
            title: 'New films are not noticed',
            text: 'ShrinkRay stopped watching your folder. Restart it on the server.',
            reason: status?.watcher_error,
          },
          status?.config_error && {
            title: 'Settings not applied',
            text: 'ShrinkRay keeps using the previous settings.',
            reason: status.config_error,
          },
        ].filter((notice) => !!notice),
  )

  /** the entry that has the first command of the page, where the state has none */
  const stateCommand = $derived(container && (kind === 'paused' || unreachable))
  const hintAt = $derived(
    stateCommand
      ? null
      : (errors?.entries.find((e) => e.extras.some((x) => x.type === 'command'))?.key ?? null),
  )

  const atWork = $derived(at.work?.path ?? null)
  /** every film the pages show: the library and the files still being copied
   * without a row (issue #945), so the Overview and the Films page count alike */
  const shown = $derived(data.displayFilms)
  const films = $derived(new Map<string, Movie>(library.map((m) => [m.path, m])))
  const waiting = $derived(waitingFilms(shown, data.errorPaths, atWork, data.copyingOf))
  const done = $derived(shown.length - waiting.length)
  const story = $derived(
    reporting && !status?.output_folder
      ? spaceStory(library, originals.list, data.copyingOf)
      : null,
  )
  const smaller = $derived(
    shown.filter(
      (m) =>
        !data.errorPaths.has(m.path) &&
        m.path !== atWork &&
        verdict(m, data.copyingOf.get(m.path) ?? null).result === 'smaller',
    ).length,
  )
  const alone = $derived(
    shown.filter(
      (m) =>
        !data.errorPaths.has(m.path) &&
        m.path !== atWork &&
        verdict(m, data.copyingOf.get(m.path) ?? null).result === 'left',
    ).length,
  )
  const next = $derived(upNext(data.jobs, waiting, atWork).slice(0, 3))
  /** a film already shown in "Up next" is not repeated in "New in your folder";
   * the first day shows no "Up next", so nothing is left out there */
  const upNextPaths = $derived(firstDay ? new Set<string>() : new Set(next.map((m) => m.path)))
  const newest = $derived(
    newestArrivals(data.displayFilms, data.copyingOf, data.errorPaths, atWork, 3, upNextPaths),
  )
  const last = $derived(
    finishedLast(library, data.errorPaths, atWork, data.copyingOf).slice(0, 3),
  )
  /** ticks, for "a few seconds ago", the time left and "today" */
  let now = $state(Date.now())
  $effect(() => {
    const timer = setInterval(() => (now = Date.now()), 1000)
    return () => clearInterval(timer)
  })

  const total = $derived(fileSize(shown.reduce((sum, m) => sum + (m.size ?? 0), 0)))
  const estimate = $derived.by(() => {
    const work = at.work
    const size = work ? films.get(work.path)?.size : null
    const predicted = work?.view?.chosen?.predicted_bytes
    return size && predicted ? { size, predicted } : null
  })

  const emptyLine = $derived.by(() => {
    if (data.failedRuns.some((run) => run.kind === 'scan'))
      return `ShrinkRay could not finish looking through ${folders}.`
    if (!status?.first_scan_done) return `ShrinkRay has not finished looking through ${folders}.`
    return `ShrinkRay is running. It looked through ${folders} and has no film in its list.`
  })
  const line = $derived(noFilms ? emptyLine : at.line)
  const reason = $derived(kind === 'not-working' ? status?.worker_error : null)
  const space = $derived(kind === 'disk' ? freeSpaceExtras(originals.list) : null)
</script>

<svelte:document onvisibilitychange={lookedAtAgain} />

{#snippet newestSection()}
  {#if newest.length}
    <section>
      <h2>New in your folder</h2>
      <ul>
        {#each newest as { movie, copying } (movie.path)}
          <li><FilmRow path={movie.path} size={movie.size ? fileSize(movie.size) : ''} status={statusLine(movie, { failure: data.failureOf.get(movie.path), work: data.state.work, copying, arrival: true, config: data.config, now })} /></li>
        {/each}
      </ul>
    </section>
  {/if}
{/snippet}

{#snippet hint()}
  <p class="note">If your container has another name, use that in place of the first “shrinkray”.</p>
{/snippet}

{#snippet command(lead: string, text: string, first = true)}
  <section class="ruled">
    <p class="lead">{lead}</p>
    <Command {text} />
    {#if first}{@render hint()}{/if}
  </section>
{/snippet}

<div>
  <h1 tabindex="-1">
    <span class="dot {at.dot}" aria-hidden="true"></span>{at.sentence}
  </h1>
  {#if unreachable}
    <p class="note">
      {kind === 'answer' ? `${data.answerError} ` : ''}Current status unknown.
      {#if contact}Last contact {contact.day} at {contact.time}.{/if}
    </p>
  {:else if line}
    <p class="note">{line}</p>
  {/if}
  {#if reason}
    <details>
      <summary>Technical details</summary>
      <p>{reason}</p>
    </details>
  {/if}
</div>

{#if at.work && reporting}
  {@const labelled = at.sentence !== PHASES[at.work.phase]}
  <div class:ruled={labelled}>
    <RunningFilm
      work={at.work}
      movie={films.get(at.work.path)}
      interrupted={data.interrupted}
      config={data.config}
      {labelled}
      {now}
    />
  </div>
  <hr />
{/if}

{#if unreachable}
  {#if container}
    {#if kind === 'lost'}
      {@render command('To start ShrinkRay again, type this on your server:', 'docker start shrinkray')}
    {:else}
      {@render command('To see what ShrinkRay reports, type this on your server:', 'docker logs --tail 50 shrinkray')}
    {/if}
  {/if}
  <section class="ruled">
    <h2>What to check</h2>
    <ol>
      {#if kind === 'lost'}
        <li>Is your phone or computer on your home network?</li>
        <li>Is the server switched on? Your other services on it should open too.</li>
        <li>If both are fine, start ShrinkRay again in a terminal on the server.</li>
      {:else}
        <li>Did ShrinkRay just start? Wait a minute. This page tries again by itself.</li>
        <li>Do you open this page through a reverse proxy? Then the error can come from the proxy because ShrinkRay is not running.</li>
        <li>
          {container
            ? 'If it stays, look at what ShrinkRay reports, with the command on this page.'
            : 'If it stays, look at what ShrinkRay reports, on the server.'}
        </li>
      {/if}
    </ol>
    <p class="note">
      Your films don’t depend on this page. An unfinished conversion never replaces a film.
      {#if kind === 'lost'}This page tries again by itself.{/if}
    </p>
  </section>
{:else if reporting}
  {#if kind === 'paused' && container}
    {@render command('To resume, type this on your server and choose Resume:', 'docker exec -it shrinkray shrinkray setup')}
  {/if}

  {#if notices.length}
    <div>
      {#each notices as notice (notice.title)}
        <ErrorBlock title={notice.title} answers={[{ label: 'Error', text: notice.text }]}>
          {#if notice.reason}
            <details>
              <summary>Technical details</summary>
              <p>{notice.reason}</p>
            </details>
          {/if}
        </ErrorBlock>
      {/each}
    </div>
  {/if}

  {#if errors && errors.count > 0}
    <div class="errors">
      <Errors
        entries={errors.entries}
        count={errors.count}
        unlisted={errors.unlisted}
        originals={originals.list?.filter((o) => o.present === true).length ?? null}
        {hintAt}
      />
    </div>
  {/if}

  {#if space}
    <section class="ruled">
      <p>{space.action}</p>
      <a class="button" href="#/next/originals">See the originals</a>
    </section>
  {/if}

  {#if noFilms}
    {#if container && firstFolder}
      {@render command('To see what is in the folder, type this on your server:', `docker exec shrinkray ls ${firstFolder}`, hintAt === null)}
    {/if}
    <section class="ruled">
      <h2>What to check</h2>
      <ol>
        <li>Are your films really in <code>{folders}</code>? A different folder on the server may be connected under that name.</li>
        <li>Is the disk with your films switched on and connected?</li>
        <li>
          {container && firstFolder
            ? 'Can ShrinkRay read the folder? Look at it in a terminal on the server with the command on this page. It should list your films.'
            : 'Can ShrinkRay read the folder? Look at it in a terminal on the server. It should list your films.'}
        </li>
      </ol>
      {#if !stopped}
        <p class="note">
          {status?.encode_window === 'closed'
            ? 'ShrinkRay does not look for new films until its time window opens. Settings shows the hours under “Time of day”.'
            : 'ShrinkRay looks again every few minutes.'}
          Once a film is in its list, this message disappears.
        </p>
      {/if}
    </section>
  {:else if firstDay}
    {#if library.length}
      <section>
        <h2>No results yet</h2>
        <p class="prose">ShrinkRay found {counted(shown.length, 'film')}, {total} in all. It takes them one at a time.</p>
        {#if at.work}
          <dl class="steps">
            <dt>Now</dt>
            <!-- a film that failed had its turn without ending the first day -->
            <dd>{at.work.phase === 'testing' ? 'Testing' : 'Converting'} {status!.run?.done || data.errorPaths.size ? 'a film' : 'the first film'}</dd>
          </dl>
        {/if}
      </section>
      {#if estimate}
        <section>
          <h3>First estimate, for this one film</h3>
          <Bar fraction={estimate.predicted / estimate.size} label="Estimated size after conversion" height={26} estimate />
          <p class="prose">{fileSize(estimate.size)} now, estimated {fileSize(estimate.predicted)}. How much the whole collection can shrink is still unknown.</p>
        </section>
      {/if}
    {/if}
    {@render newestSection()}
  {:else}
    {#if story}
      <SpaceStorySection {story} failed={originals.failed} />
    {/if}

    {#if shown.length}
      <section>
        <h2>
          {#if waiting.length}
            {counted(done, 'film')} done, {waiting.length.toLocaleString('en-US')} still waiting
          {:else}
            {done.toLocaleString('en-US')} of {counted(shown.length, 'film')} done
          {/if}
        </h2>
        <Bar fraction={done / shown.length} label="{done} of {shown.length} films done" height={12} />
        {#if smaller || alone}
          <p class="prose">
            {#if waiting.length}
              {counted(smaller, 'film')} {smaller === 1 ? 'was' : 'were'} made smaller and {alone.toLocaleString('en-US')} {alone === 1 ? 'was' : 'were'} left alone.
            {:else}
              {smaller.toLocaleString('en-US')} {smaller === 1 ? 'was' : 'were'} made smaller. {alone.toLocaleString('en-US')} {alone === 1 ? 'was' : 'were'} left alone, because they would not have gained enough or can’t be converted, or because you kept the original, or because ShrinkRay couldn’t check the kept-original record.
            {/if}
          </p>
        {/if}
      </section>
    {/if}

    {@render newestSection()}

    {#if next.length && kind !== 'done'}
      <section>
        <h2>Up next</h2>
        <ul>
          {#each next as movie (movie.path)}
            <li><FilmRow path={movie.path} size={movie.size ? fileSize(movie.size) : ''} status={statusLine(movie, { failure: data.failureOf.get(movie.path), work: data.state.work, copying: data.copyingOf.get(movie.path), config: data.config, now })} /></li>
          {/each}
        </ul>
        {#if waiting.length >= 5}
          <a class="button" href="#/next/films" data-filter="waiting">See all {waiting.length.toLocaleString('en-US')} waiting films</a>
        {/if}
      </section>
    {/if}

    {#if last.length}
      <section>
        <h2>Finished last</h2>
        <ul>
          {#each last as movie (movie.path)}
            <li><FilmRow path={movie.path} size={movie.size ? fileSize(movie.size) : ''} status={statusLine(movie, { failure: data.failureOf.get(movie.path), work: data.state.work, copying: data.copyingOf.get(movie.path), config: data.config, now })} /></li>
          {/each}
        </ul>
        <a class="button" href="#/next/films">See all films</a>
      </section>
    {/if}
  {/if}
{/if}

<style>
  .dot {
    display: inline-block;
    width: 12px;
    height: 12px;
    margin-right: 6px;
    border-radius: 50%;
  }
  .ok { background: var(--ok); }
  .mut { background: var(--mut); }
  .err { background: var(--err); }
  h1 { margin-bottom: 8px; }
  hr {
    margin-top: 8px;
    border: 0;
    border-top: 1px solid var(--line);
  }
  .errors { margin-top: 22px; }
  h3 { font-size: 19px; }
  p, li, dd { overflow-wrap: anywhere; }
  ul { list-style: none; }
  section {
    display: flex;
    flex-direction: column;
    gap: 14px;
    margin-top: 22px;
  }
  .ruled {
    margin-top: 0;
    padding-top: 18px;
    border-top: 1px solid var(--line);
  }
  .prose { max-width: 62ch; }
  .lead { font-weight: 600; }
  .steps {
    display: grid;
    grid-template-columns: 132px minmax(0, 1fr);
    gap: 4px 16px;
    padding: 10px 0;
    border-top: 1px solid var(--line);
  }
  dt { font-weight: 700; }
  .button {
    display: inline-flex;
    align-self: flex-start;
    align-items: center;
    text-decoration: none;
  }
  ol {
    display: flex;
    flex-direction: column;
    gap: 10px;
    padding-left: 22px;
  }
  summary {
    display: flex;
    align-items: center;
    min-height: 44px;
    cursor: pointer;
  }
</style>
