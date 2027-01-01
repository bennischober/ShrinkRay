<script lang="ts">
  /** The page of one film (DESIGN.md, "The page of one
   * film"): the result, the sizes, the measured quality, the original and the
   * way back to it, the history. It reports only: the delete button is disabled
   * and nothing stands behind it (invariants 1 and 10). */
  import { untrack } from 'svelte'
  import { api, type MovieDetail } from '../lib/api'
  import { POLL_IDLE } from '../lib/connection'
  import { encodeEta } from '../lib/progress.svelte'
  import type { DashboardData } from '../data.svelte'
  import { filmError, notUsed, notUsedReason, type ErrorEntry } from '../errors'
  import { appliedRecord, history, savedPercent, sizeBars, technical, testedSize } from '../film'
  import { fileName, splitName } from '../names'
  import { isPlainClick } from '../navigation.svelte'
  import type { Originals } from '../originals.svelte'
  import Bidi from '../parts/Bidi.svelte'
  import Bar from '../parts/Bar.svelte'
  import Command from '../parts/Command.svelte'
  import Original from '../parts/Original.svelte'
  import { reasonWords, replacedSince, verdict } from '../status'
  import { dayAndTime, fileSize, onDay, serverTime, timeLeft } from '../words'

  let {
    data,
    originals,
    path,
    onback,
  }: { data: DashboardData; originals: Originals; path: string; onback: () => void } = $props()

  const current = $derived(data.stateLine === '')
  const movie = $derived(data.films.get(path))
  const notListed = $derived(data.notListedFor(path))
  const inLibrary = $derived(data.libraryFilms.has(path))
  const copying = $derived(data.copyingOf.get(path))
  const parts = $derived(splitName(fileName(path)))
  const failure = $derived(data.failureOf.get(path))
  const work = $derived(data.state.work?.path === path ? data.state.work : null)

  let detail = $state.raw<MovieDetail | null>(null)
  let failed = $state(false)
  let latest = 0

  /** changes when the server would answer differently about this film */
  const changes = $derived(
    JSON.stringify([
      inLibrary,
      movie?.size,
      movie?.encode,
      movie?.plan,
      movie?.missing,
      movie?.first_seen,
      copying?.first_seen,
      copying !== undefined,
      failure?.id,
      work?.phase,
      data.jobs
        .filter((job) => (job.payload.paths as string[] | undefined)?.includes(path))
        .map((job) => [job.id, job.state]),
      data.reconnects,
    ]),
  )
  const listed = $derived(movie !== undefined)

  async function load() {
    const request = ++latest
    try {
      const answer = await api.movie(path)
      if (request !== latest) return
      detail = answer
      failed = false
    } catch (error) {
      if (request !== latest) return
      console.warn(error)
      detail = null
      failed = true
    }
  }

  $effect(() => {
    if (!current || !listed || !inLibrary) return
    void changes
    untrack(() => void load())
  })
  $effect(() => {
    if (!current || !failed) return
    const timer = setInterval(() => void load(), POLL_IDLE)
    return () => clearInterval(timer)
  })

  // the originals, as the Originals page loads them
  $effect(() => {
    if (!current) return
    void data.reconnects
    void data.conversions
    untrack(() => void originals.load())
  })
  $effect(() => {
    if (!current || !originals.failed) return
    const timer = setInterval(() => originals.retry(), POLL_IDLE)
    return () => clearInterval(timer)
  })

  /** ticks, for the time left and "today" */
  let now = $state(Date.now())
  $effect(() => {
    const timer = setInterval(() => (now = Date.now()), 1000)
    return () => clearInterval(timer)
  })

  const container = $derived(data.status?.in_container === true)
  const original = $derived(originals.list?.find((row) => row.source_path === path))
  const applied = $derived(appliedRecord(detail))
  const result = $derived(movie ? verdict(movie, copying) : null)
  const plan = $derived(detail?.plan ?? movie?.plan ?? null)
  const tested = $derived(movie ? testedSize(movie, plan) : null)
  // the plan behind a left-alone verdict: either the plan gave it, or the
  // resident encode job wrote a skipped encode row with the same reason right
  // after storing the plan (issue #946) - its stored settings still word the box
  const leftPlan = $derived(
    result?.result === 'left' &&
      plan &&
      !plan.stale &&
      plan.skipped_reason != null &&
      plan.skipped_reason === result.reason
      ? plan
      : null,
  )
  // the saving limit the plan was decided under; the configured one stands in
  // without a plan or an older record (issue #946)
  const decidedSaving = $derived(
    leftPlan?.min_saving_percent != null && leftPlan.min_saving_percent > 0
      ? leftPlan.min_saving_percent
      : null,
  )
  const minSaving = $derived(decidedSaving ?? data.config?.quality?.min_saving_percent ?? 15)
  // the tested saving, worded once for the box and the bars: only a saving
  // below the applicable limit has something to say, and the bars show only
  // then (issue #946)
  const saving = $derived(
    tested && tested.percent < minSaving
      ? tested.percent >= 1
        ? `about ${tested.percent}%`
        : 'less than 1%'
      : null,
  )
  const elsewhere = $derived(
    movie?.encode?.outcome === 'applied' && movie.encode.output_elsewhere ? movie.encode : null,
  )

  const errorInput = $derived(
    data.status
      ? {
          status: data.status,
          failures: data.failures,
          library: data.library ?? [],
          jobs: data.jobs,
          originals: originals.list,
        }
      : null,
  )

  interface Box {
    heading: string
    text: string[]
    warning?: boolean
    /** an error's File status, Action and what follows them */
    error?: ErrorEntry
    /** where a smaller version in another folder is */
    smaller?: { path: string; state: string | null }
  }

  const percentOf = (before?: number | null, after?: number | null) => {
    const saved = savedPercent(before, after)
    return saved === null ? 'Made smaller' : `${saved}% smaller`
  }
  const dayOf = (text: string | null | undefined) => {
    const at = serverTime(text)
    return at === null ? '' : ` ${onDay(at, now)}`
  }

  /** a conversion recorded by an old version: nothing says it replaced the film */
  const unsure = $derived(
    !!applied && originals.list !== null && !original && applied.output_file !== applied.source_file,
  )
  /** the film was replaced, and a section about its original belongs here */
  const replaced = $derived(!!applied && !applied.output_elsewhere && result?.result === 'smaller')

  function atWorkBox(): Box {
    if (work!.phase === 'testing')
      return {
        heading: 'Being tested',
        text: [
          'ShrinkRay is looking for the smallest size that still looks the same. It may still decide to leave the film alone.',
        ],
      }
    if (work!.phase === 'finishing')
      return { heading: 'Being converted', text: ['The conversion is finishing.'] }
    const percent = work!.view?.encode?.percent
    const left = percent == null ? null : encodeEta(work!.view)
    let end = ''
    if (left !== null) {
      const { day, time } = dayAndTime(now + left * 1000, now)
      end = `${timeLeft(left)}, until around ${day === 'today' ? time : `${day}, ${time}`}. `
    }
    return {
      heading: percent == null ? 'Being converted' : `Being converted, ${Math.floor(percent)}% done`,
      text: [`${end}The film stays as it is until the new version is finished and checked.`],
    }
  }

  function elsewhereBox(): Box {
    const encode = elsewhere!
    const smaller = { path: encode.output_elsewhere!, state: applied?.output_state ?? null }
    if (replacedSince(movie!))
      return {
        heading: 'Another file is here now',
        text: ['The file in the film’s place is not the one the smaller version was made from.'],
        smaller,
      }
    const comparable = !!movie!.size && !!encode.input_size
    return {
      heading: `${percentOf(encode.input_size, encode.output_size)}, finished${dayOf(encode.encoded_at)}`,
      // nothing more is said once it is gone from there (the line under its path)
      text: comparable && smaller.state !== 'gone' && smaller.state !== 'other'
        ? ['ShrinkRay put the smaller version in another folder. Your film is unchanged and in its place.']
        : [],
      smaller,
    }
  }

  const box = $derived.by((): Box | null => {
    if (!movie || !errorInput) return null
    if (work) return atWorkBox()
    if (failure?.path_empty || movie.missing) {
      const entry = filmError(path, errorInput)
      if (entry) return { heading: entry.heading, text: [entry.answers[0].text], warning: true, error: entry }
    }
    if (copying)
      return {
        heading: 'Still being copied',
        text: ['The file is still growing. ShrinkRay waits until the copy is complete.'],
      }
    if (failure) {
      const entry = filmError(path, errorInput)
      if (entry) return { heading: entry.heading, text: [entry.answers[0].text], warning: true, error: entry }
    }
    if (elsewhere) return elsewhereBox()
    if (result!.result === 'smaller') {
      if (!applied) return null // its sizes and day come with the film's record
      return {
        heading: `${percentOf(applied.input_size, applied.output_size)}, ${unsure ? 'finished' : 'replaced'}${dayOf(applied.encoded_at)}`,
        text: unsure ? [] : ['The smaller version has taken the original’s place under the same name.'],
      }
    }
    if (movie.encode?.outcome === 'discarded') {
      const { said, entry, again } = notUsed(path, movie.encode.outcome_reason ?? '', errorInput)
      const action = again
        ? 'It tries again when the file changes or after a restart.'
        : entry.answers[2].text
      return {
        heading: 'New version not used',
        text: [said, `ShrinkRay did not touch the film. ${action}`],
        error: { ...entry, answers: [] },
      }
    }
    if (result!.result === 'left') {
      const detailPlan = detail?.plan
      const words = reasonWords(
        result!.reason,
        data.config,
        leftPlan?.target_vmaf ?? detailPlan?.target_vmaf,
        detailPlan,
        decidedSaving,
      )
      const kept =
        result!.reason === 'operator kept original' ||
        result!.reason === 'kept-original check failed'
      const currentSaving = data.config?.quality?.min_saving_percent ?? null
      const changedLimit =
        result!.reason === 'saving below minimum' &&
        decidedSaving !== null &&
        currentSaving !== null &&
        decidedSaving !== currentSaving
      // a suggestion or the remux advice of `size unmeasured` is an action, so
      // the box must not also say there is nothing to do (issues #820, #778)
      const closing = words?.suggestion
        ? `The film is unchanged. ${words.suggestion}`
        : result!.reason === 'size unmeasured'
          ? 'The film is unchanged.'
          : 'The film is unchanged and there is nothing to do.'
      // a changed limit needs a new test, which a restart with the backlog on
      // start asks for; a film left alone under the old limit is not "nothing
      // to do" (issue #946)
      const changedClosing =
        'The film is unchanged. To have ShrinkRay test it under the new limit, restart ShrinkRay with “Work the backlog on start” on.'
      let text: string
      if (saving && changedLimit) {
        text = `Its last test found it would only get ${saving} smaller, and ShrinkRay left it alone because the limit was ${minSaving}% then. Your limit is now ${currentSaving}%, and the film has not been tested under it yet. ${changedClosing}`
      } else if (saving) {
        text = `It would only get ${saving} smaller, and ShrinkRay replaces a film only when that saves at least ${minSaving}%. The film is unchanged and there is nothing to do.`
      } else if (changedLimit) {
        text = `ShrinkRay left it alone because the limit was ${minSaving}% then. Your limit is now ${currentSaving}%, and the film has not been tested under it yet. ${changedClosing}`
      } else if (kept) {
        // kept originals and failed kept-original checks carry their own
        // sentence, not the generic "nothing to do" closing (issue #776)
        text = words ? words.sentence : ''
      } else {
        text = `${words ? `${words.sentence} ` : ''}${closing}`
      }
      return {
        heading: changedLimit
          ? `Left alone. It did not get enough smaller at the ${minSaving}% limit.`
          : words
            ? `Left alone. ${words.line}.`
            : 'Left alone.',
        text: [text],
      }
    }
    return {
      heading: 'Waiting to be tested',
      text: [
        movie.plan && !movie.plan.stale
          ? 'Its turn will come.'
          : 'Its turn will come. Whether it can get smaller is unknown until it has been tested.',
      ],
    }
  })

  const bars = $derived.by(() => {
    if (!movie) return []
    if (work?.phase === 'converting') {
      const after = work.view?.chosen?.predicted_bytes ?? detail?.plan?.estimated_size
      return movie.size && after
        ? sizeBars(['Now', movie.size], ['After conversion', after], true)
        : []
    }
    if (work || movie.missing) return []
    if (result?.result === 'left') {
      // the bars belong to the same tested saving the box words; without one
      // below the limit there is no tested size to show (issue #946)
      if (!(tested && movie.size && saving !== null)) return []
      // a difference below 1% can round to the same text as "Now": name it
      return sizeBars(
        ['Now', movie.size],
        ['Smallest size that still looked the same', tested.size],
        true,
        tested.percent === 0 ? 'about the same size, estimated' : undefined,
      )
    }
    if (result?.result !== 'smaller') return []
    if (!applied?.input_size || !applied.output_size) return []
    if (elsewhere) {
      return movie.size === applied.input_size
        ? sizeBars(['Original', applied.input_size], ['Smaller version', applied.output_size])
        : []
    }
    return sizeBars(['Original', applied.input_size], ['Now', applied.output_size])
  })

  /** the conversion's record, only while the film's file is that conversion */
  const converted = $derived(
    movie && result?.result === 'smaller' && !replacedSince(movie) ? applied : undefined,
  )
  const quality = $derived(
    converted?.vmaf != null
      ? { value: converted.vmaf, target: converted.target_vmaf ?? data.config?.quality?.target_vmaf }
      : null,
  )

  const lines = $derived(
    movie && errorInput
      ? history({
          movie,
          detail,
          jobs: data.jobs,
          failure,
          original,
          notUsedReason,
          autoBacklog: data.config?.app?.auto_backlog ?? false,
          now,
        })
      : [],
  )

  const details = $derived(
    movie
      ? technical(
          movie,
          detail,
          converted,
          result?.result === 'left' ? result.reason : null,
          failure?.error ?? null,
          now,
        )
      : [],
  )

  function back(e: MouseEvent) {
    if (!isPlainClick(e)) return
    e.preventDefault()
    onback()
  }
</script>

<a class="back" href="#/films" onclick={back}>All films</a>
{#if data.library !== null && !movie}
  {#if notListed}
    <h1 tabindex="-1">Film not listed</h1>
    <p class="note">{notListed}</p>
  {:else}
    <h1 tabindex="-1">Film not found</h1>
    <p class="note">There is no film at this address. It may have been moved, renamed or removed.</p>
  {/if}
{:else}
  <div>
    <h1 tabindex="-1"><Bidi text={parts.head} /></h1>
    {#if parts.tail}<p class="tail"><Bidi text={parts.tail} /></p>{/if}
  </div>
  {#if !movie}
    <p class="note">Waiting for the server.</p>
  {:else if !current}
    <p class="note">{data.unansweredFilm}</p>
  {:else}
    {#if box}
      <section class="box">
        <h2>
          {#if box.warning}
            <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="var(--err)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3 2 20h20zM12 10v4M12 17v.01" /></svg>
          {/if}
          <span>{box.heading}</span>
        </h2>
        {#each box.text as text (text)}<p>{text}</p>{/each}
        {#if box.smaller}
          <p>Smaller version:</p>
          <p class="path"><Bidi text={box.smaller.path} /></p>
          {#if box.smaller.state === 'gone'}
            <p>It is no longer there.</p>
          {:else if box.smaller.state === 'other'}
            <p>Another file is at that path now.</p>
          {:else}
            <Command text={box.smaller.path} label="Copy path" />
          {/if}
        {/if}
      </section>
    {/if}

    {#if box?.error}
      {#each box.error.answers.slice(1) as answer (answer.label)}
        <section class="answer">
          <h3>{answer.label}</h3>
          <p>{answer.text}</p>
        </section>
      {/each}
      <!-- the original has its own section below, and the list is one press away -->
      {#if box.error.heading !== 'File missing'}
        {#each box.error.extras as extra, i (i)}
          {#if extra.type === 'text'}
            <p>{extra.text}</p>
          {:else if extra.type === 'command'}
            <Command text={extra.text} />
            <p class="note">If your container has another name, use that in place of the first “shrinkray”.</p>
          {:else if extra.type === 'path'}
            <Command text={extra.path} label="Copy path" />
          {:else}
            <a class="button" href="#/originals">See the originals</a>
          {/if}
        {/each}
      {/if}
    {/if}

    {#if bars.length}
      <div class="bars">
        {#each bars as bar (bar.label)}
          <div>
            <p class="figure"><span>{bar.label}</span><strong>{bar.value}</strong></p>
            <div style:width="{bar.fraction * 100}%">
              <Bar fraction={bar.filled ? 1 : 0} label="{bar.label}: {bar.value}" height={26} estimate={bar.estimate} />
            </div>
          </div>
        {/each}
      </div>
    {/if}

    {#if quality}
      <section>
        <h2>Quality: {quality.value.toFixed(1)} out of 100</h2>
        <Bar fraction={quality.value / 100} label="Quality {quality.value.toFixed(1)} out of 100" height={16} />
        <p class="prose">
          ShrinkRay converted short pieces of this film as a test and compared them with the original. 100 is the highest score.
          {#if quality.target}It aims for at least {quality.target}, which is meant to look the same to you.{/if}
        </p>
      </section>
    {/if}

    {#if !elsewhere && (original || replaced)}
      <Original
        {original}
        size={movie.size}
        loaded={originals.list !== null}
        failed={originals.failed}
        {container}
        hint={!box?.error?.extras.some((extra) => extra.type === 'command')}
      />
    {/if}

    {#if failed}
      <p class="note">The film’s details could not be loaded.</p>
    {/if}

    {#if lines.length}
      <section>
        <h2>History</h2>
        <ol>
          {#each lines as line, i (i)}
            <li><span class="when">{line.when}</span><span>{line.text}</span></li>
          {/each}
        </ol>
      </section>
    {/if}

    {#if details.length}
      <details>
        <summary>Technical details</summary>
        <dl>
          {#each details as row (row.label)}
            <dt>{row.label}</dt>
            <dd><Bidi text={row.value} /></dd>
          {/each}
        </dl>
      </details>
    {/if}
  {/if}
{/if}

<style>
  .back {
    display: inline-flex;
    align-items: center;
    align-self: flex-start;
    min-height: 44px;
  }
  .tail { font-size: 15px; color: var(--mut); overflow-wrap: anywhere; }
  p, li, dd, h2 span { overflow-wrap: anywhere; }
  section {
    display: flex;
    flex-direction: column;
    gap: 10px;
    margin-top: 22px;
  }
  .box {
    margin-top: 0;
    padding: 20px;
    background: var(--soft);
  }
  .box :global(.command) { background: var(--bg); }
  .box h2 {
    display: flex;
    gap: 10px;
    font-size: 19px;
  }
  svg { flex: none; }
  .answer { margin-top: 0; }
  h3 { font-size: 17px; }
  .path { white-space: pre-wrap; }
  .prose { max-width: 62ch; }
  .button {
    display: inline-flex;
    align-self: flex-start;
    align-items: center;
    text-decoration: none;
  }
  .bars {
    display: flex;
    flex-direction: column;
    gap: 14px;
    margin-top: 12px;
  }
  .figure {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 4px 16px;
    margin-bottom: 4px;
  }
  .figure strong { white-space: nowrap; }
  ol { list-style: none; }
  li {
    display: grid;
    grid-template-columns: 118px minmax(0, 1fr);
    gap: 16px;
    padding: 10px 0;
    border-top: 1px solid var(--line);
  }
  .when { color: var(--mut); }
  details {
    margin-top: 22px;
    border-top: 1px solid var(--line);
  }
  summary {
    min-height: 44px;
    padding-top: 10px;
    font-weight: 600;
    cursor: pointer;
  }
  dl {
    display: grid;
    grid-template-columns: 132px minmax(0, 1fr);
    gap: 4px 16px;
    font-size: 16px;
  }
  dt { font-weight: 700; }
  @media (max-width: 759.98px) {
    dl { grid-template-columns: minmax(0, 1fr); }
    dd { margin-bottom: 6px; }
  }
</style>
