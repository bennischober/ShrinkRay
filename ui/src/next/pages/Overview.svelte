<script lang="ts">
  import { failedRuns, jobPaths, type Job } from '../../lib/api'
  import type { DashboardData } from '../data.svelte'
  import Command from '../parts/Command.svelte'
  import ErrorBlock from '../parts/ErrorBlock.svelte'
  import { dayAndTime, listed, quoted } from '../words'

  /** The states that replace the Overview: connecting, no contact, an error
   * answer and no films. The rest of the page comes with issue #902. */
  let { data }: { data: DashboardData } = $props()

  const status = $derived(data.status)
  const container = $derived(status?.in_container === true)
  const folders = $derived(listed(status?.roots ?? []) || 'your folder')
  const firstFolder = $derived(status?.roots?.[0] ? quoted(status.roots[0]) : null)
  const runs = $derived(data.noFilms ? failedRuns(data.jobs, status?.roots ?? []) : [])
  const stopped = $derived(status?.watcher === 'stopped')
  // the error blocks that stand beside a state; only "No films" keeps them yet
  const notices = $derived(
    [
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
  const contact = $derived(data.lastOkAt === null ? null : dayAndTime(data.lastOkAt))

  const heading = $derived(data.stateLine || (data.noFilms ? 'No films listed' : 'Overview'))
  const unreachable = $derived(data.trouble === 'lost' || data.trouble === 'answer')

  const emptyLine = $derived.by(() => {
    if (runs.some((run) => run.kind === 'scan'))
      return `ShrinkRay could not finish looking through ${folders}.`
    if (!status?.first_scan_done) return `ShrinkRay has not finished looking through ${folders}.`
    return `ShrinkRay is running. It looked through ${folders} and has no film in its list.`
  })

  const RUNS: Partial<Record<Job['kind'], { title: (folder: string) => string; error: string }>> = {
    scan: {
      title: (folder) => `Looking through ${folder} failed`,
      error: 'ShrinkRay could not finish looking through the folder. New films may be missing here.',
    },
    plan: {
      title: (folder) => `Testing the films in ${folder} failed`,
      error: 'The run ended before every film was tested.',
    },
    encode: {
      title: (folder) => `Converting the films in ${folder} failed`,
      error: 'The run ended before every film had its turn.',
    },
  }

  function answers(run: Job) {
    return [
      { label: 'Error', text: RUNS[run.kind]?.error ?? 'The run failed.' },
      { label: 'File status', text: 'Films it did not reach are unchanged.' },
      {
        label: 'Action',
        text: 'Look at the cause under Technical details, for example a folder that ShrinkRay may not write to. Once it is fixed, restart ShrinkRay; a film being converted starts over. If Settings says “After a restart: every unfinished film”, ShrinkRay then takes these films up again. If not, the run does not start again by itself.',
      },
    ]
  }
</script>

{#snippet hint()}
  <p class="note">If your container has another name, use that in place of the first “shrinkray”.</p>
{/snippet}

{#snippet command(lead: string, text: string, first = true)}
  <section>
    <p class="lead">{lead}</p>
    <Command {text} />
    {#if first}{@render hint()}{/if}
  </section>
{/snippet}

<div>
  <h1 tabindex="-1">
    {#if data.trouble !== null || data.noFilms}
      <span class="dot" class:quiet={data.trouble === 'connecting'} aria-hidden="true"></span>
    {/if}
    {heading}
  </h1>
  {#if unreachable}
    <p class="note">
      {data.trouble === 'answer' ? `${data.answerError} ` : ''}Current status unknown.
      {#if contact}Last contact {contact.day} at {contact.time}.{/if}
    </p>
  {:else if data.noFilms}
    <p class="note">{emptyLine}</p>
  {/if}
</div>

{#if unreachable}
  {#if container}
    {#if data.trouble === 'lost'}
      {@render command('To start ShrinkRay again, type this on your server:', 'docker start shrinkray')}
    {:else}
      {@render command('To see what ShrinkRay reports, type this on your server:', 'docker logs --tail 50 shrinkray')}
    {/if}
  {/if}
  <section>
    <h2>What to check</h2>
    <ol>
      {#if data.trouble === 'lost'}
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
      {#if data.trouble === 'lost'}This page tries again by itself.{/if}
    </p>
  </section>
{:else if data.noFilms}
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
  {#if runs.length}
    <section>
      <h2>Errors ({runs.length})</h2>
      <div>
        {#each runs as run, i (run.id)}
          <ErrorBlock
            title={RUNS[run.kind]?.title(listed(jobPaths(run)) || folders) ?? 'A run failed'}
            answers={answers(run)}
          >
            <details>
              <summary>Technical details</summary>
              <p>{run.error}</p>
            </details>
            {#if container}
              <Command text="docker restart shrinkray" />
              {#if i === 0}{@render hint()}{/if}
            {/if}
          </ErrorBlock>
        {/each}
      </div>
    </section>
  {/if}
  {#if container && firstFolder}
    {@render command('To see what is in the folder, type this on your server:', `docker exec shrinkray ls ${firstFolder}`, runs.length === 0)}
  {/if}
  <section>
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
{:else if data.trouble === null}
  <p class="note">This page of the new dashboard is not built yet.</p>
{/if}

<style>
  .dot {
    display: inline-block;
    width: 12px;
    height: 12px;
    margin-right: 6px;
    border-radius: 50%;
    background: var(--err);
  }
  .quiet { background: var(--mut); }
  h1 { margin-bottom: 8px; }
  p, li { overflow-wrap: anywhere; }
  section {
    display: flex;
    flex-direction: column;
    gap: 14px;
    padding-top: 18px;
    border-top: 1px solid var(--line);
  }
  .lead { font-weight: 600; }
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
