<script lang="ts">
  import { onMount } from 'svelte'
  import { api, type Config } from '../../lib/api'
  import { POLL_HIDDEN, POLL_IDLE } from '../../lib/connection'
  import type { DashboardData } from '../data.svelte'
  import Command from '../parts/Command.svelte'
  import ErrorBlock from '../parts/ErrorBlock.svelte'
  import { listed } from '../words'

  /** The settings in effect, read-only (issue #810): they are changed in the
   * terminal, never here (invariant 10). */
  let { data }: { data: DashboardData } = $props()

  /** null while not loaded */
  let config = $state.raw<Config | null>(null)
  let failed = $state(false)

  /** A saved change applies while the server runs, so the page asks again. */
  onMount(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    let stopped = false
    const load = async () => {
      try {
        config = await api.config()
        failed = false
      } catch (error) {
        console.warn(error)
        config = null
        failed = true
      }
      if (!stopped) timer = setTimeout(load, document.hidden ? POLL_HIDDEN : POLL_IDLE)
    }
    void load()
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  })

  const status = $derived(data.status)
  const container = $derived(status?.in_container === true)

  interface Section {
    title: string
    text: string
    command?: string
  }

  const sections = $derived.by((): Section[] => {
    if (status === null || config === null) return []
    const { quality = {}, eligibility = {}, app = {} } = config
    const saving = quality.min_saving_percent
    const size = eligibility.min_source_size_gb ?? 0
    const from = app.encode_window_start
    const to = app.encode_window_end
    const out: Section[] = [
      {
        title: 'Pause',
        text: 'You pause and resume in the same place. The film being converted is finished first, then ShrinkRay waits until you resume.',
      },
    ]
    if (quality.target_vmaf !== undefined)
      out.push({
        title: `Quality: at least ${quality.target_vmaf} out of 100`,
        text: 'This is meant to look the same as the original. A lower number gives smaller films that may look worse.',
      })
    if (saving !== undefined)
      out.push({
        title: `Smallest saving worth it: ${saving > 0 ? `${saving}%` : 'any'}`,
        text:
          saving > 0
            ? 'If a film would save less than this, ShrinkRay leaves it alone.'
            : 'No film is left alone because the saving is too small, as long as it gets smaller.',
      })
    out.push(
      {
        title: `Smallest file size: ${size > 0 ? `${size} GB` : 'no limit'}`,
        text:
          size > 0
            ? 'ShrinkRay leaves a smaller file alone.'
            : 'No film is left alone only because its file is small.',
      },
      {
        title: `Your films are in ${listed(status.roots) || 'the folder it was started with'}`,
        text: container
          ? 'ShrinkRay looks here and in every folder inside it. This is the folder you connected when you set up the container. To use another one, change it there.'
          : 'ShrinkRay looks here and in every folder inside it. This is the folder it was started with. To use another one, start it with that folder.',
      },
      status.output_folder
        ? {
            title: `Smaller versions go to ${status.output_folder}`,
            text: 'Your films stay as they are. This folder is set with SHRINKRAY_WATCH_OUTPUT where ShrinkRay is started.',
          }
        : {
            title: 'Films are replaced in place',
            text: 'A smaller version takes its film’s place under the same name. The original is kept beside it.',
          },
      from && to
        ? {
            title: `Time of day: work starts from ${from} to ${to}`,
            text: 'New work begins only in these hours. A run that has already started goes on, also over further films. The settings screen does not change these hours; they are in the file config.json.',
          }
        : {
            title: 'Time of day: any time',
            text: 'No hours are set. The settings screen does not set them; that is done in the file config.json.',
          },
      app.auto_backlog
        ? {
            title: 'After a restart: every unfinished film',
            text: 'ShrinkRay takes up every film in the folder that has no finished conversion.',
          }
        : {
            title: 'After a restart: only new and changed films',
            text: 'ShrinkRay does not start over on the films it already knows. A conversion the restart interrupted is taken up again.',
          },
      {
        title: 'Originals are kept until you delete them',
        text: `ShrinkRay never deletes an original by itself. You delete them in your file manager.${container ? ' This command lists them.' : ''}`,
        command: container ? 'docker exec shrinkray shrinkray retained list' : undefined,
      },
    )
    if (status.version) out.push({ title: `ShrinkRay ${status.version}`, text: 'The version that is running.' })
    if (status.data_folder)
      out.push({
        title: `Data folder: ${status.data_folder}`,
        text: `Reports of failed jobs, conversions and quality measurements are in logs/ inside it. The running log is not written there${container ? '; this command prints it.' : '; it goes to the terminal ShrinkRay runs in.'}`,
        command: container ? 'docker logs shrinkray' : undefined,
      })
    return out
  })
</script>

<h1 tabindex="-1">Settings</h1>
{#if container}
  <p class="intro">Settings are read-only here. To change one, open a terminal on your server, paste this command and press Enter. It opens the settings there. If your container has another name, use that in place of the first “shrinkray”.</p>
  <Command text="docker exec -it shrinkray shrinkray setup" />
{:else}
  <p class="intro">Settings are read-only here. To change one, open <code>shrinkray setup</code> in a terminal on your server.</p>
{/if}
<p class="intro">A change you save there applies from the next film, without a restart. “Work the backlog on start”, “Below-normal priority” and “File extensions” wait for the next start of ShrinkRay.</p>

{#if data.trouble !== null || status === null}
  <p class="note">The settings show once there is contact with the server.</p>
{:else if failed}
  <p class="note">The settings could not be loaded.</p>
{:else if config === null}
  <p class="note">Loading the settings.</p>
{:else}
  {#if status.config_error}
    <ErrorBlock title="Settings not applied" answers={[{ label: 'Error', text: 'ShrinkRay keeps using the previous settings.' }]}>
      <details>
        <summary>Technical details</summary>
        <p>{status.config_error}</p>
      </details>
    </ErrorBlock>
  {/if}
  <div>
    {#each sections as section, i (i)}
      <section>
        <h2>{section.title}</h2>
        <p>{section.text}</p>
        {#if section.command}<Command text={section.command} />{/if}
      </section>
    {/each}
  </div>
{/if}

<style>
  .intro, p { max-width: 62ch; }
  h2, p { overflow-wrap: anywhere; }
  section {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 18px 0;
    border-top: 1px solid var(--line);
  }
  summary {
    display: flex;
    align-items: center;
    min-height: 44px;
    cursor: pointer;
  }
</style>
