<script lang="ts">
  /** The film at work: what is being done to it and how far it is. A value the
   * server has not sent is left out, never guessed (issues #805, #812). */
  import type { Config, Movie } from '../../lib/api'
  import { durationFromClock } from '../../lib/format'
  import { encodeEta } from '../../lib/progress.svelte'
  import { fileName, splitName } from '../names'
  import { filmHref } from '../route'
  import type { Work } from '../state'
  import { counted, dayAndTime, fileSize, length, timeLeft } from '../words'
  import Bidi from './Bidi.svelte'
  import Bar from './Bar.svelte'

  let {
    work,
    movie,
    interrupted,
    config,
    labelled,
    now,
  }: {
    work: Work
    movie: Movie | undefined
    /** the live events have been away for a while */
    interrupted: boolean
    config: Config | null
    /** the heading says something else than what is being done */
    labelled: boolean
    now: number
  } = $props()

  const name = $derived(fileName(work.path))
  const parts = $derived(splitName(name))
  const view = $derived(work.view)
  const label = $derived(
    { testing: 'Testing', converting: 'Converting', finishing: 'Finishing' }[work.phase],
  )

  const percent = $derived(work.phase === 'converting' ? (view?.encode?.percent ?? null) : null)
  const left = $derived(percent === null ? null : encodeEta(view))
  const end = $derived.by(() => {
    if (left === null) return ''
    const { day, time } = dayAndTime(now + left * 1000, now)
    return `${timeLeft(left)}, until around ${day === 'today' ? time : `${day}, ${time}`}`
  })
  const position = $derived.by(() => {
    const whole = durationFromClock(movie?.duration)
    if (percent === null || !whole) return ''
    return `${length((percent / 100) * whole)} of ${length(whole)} of film converted.`
  })
  const size = $derived.by(() => {
    if (work.phase === 'testing' || !movie?.size) return ''
    const predicted = view?.chosen?.predicted_bytes
    const after = predicted ? `, about ${fileSize(predicted)} after conversion (estimate)` : ''
    return `File size: ${fileSize(movie.size)} now${after}`
  })

  /** the test pieces of the CRF being tried */
  const piece = $derived.by(() => {
    const probe = view?.probe
    if (view?.stage !== 'crf-search' || !probe?.sample || !probe.samples || probe.index == null)
      return null
    return { test: probe.index, at: probe.sample, of: probe.samples }
  })
  const sign = $derived.by(() => {
    if (work.phase !== 'testing' || view?.at == null) return ''
    const seconds = Math.max(0, (now - view.at) / 1000)
    const ago =
      seconds < 60
        ? 'a few seconds'
        : seconds < 3600
          ? counted(Math.floor(seconds / 60), 'minute')
          : counted(Math.floor(seconds / 3600), 'hour')
    return `Last sign of progress ${ago} ago.`
  })
  const saving = $derived(config?.quality?.min_saving_percent)
</script>

<section>
  {#if labelled}<p class="label">{label}</p>{/if}
  <a href={filmHref(work.path)} data-key={work.path} title={name}>
    <span class="head"><Bidi text={parts.head} /></span>
    {#if parts.tail}<span class="tail"><Bidi text={parts.tail} /></span>{/if}
  </a>
  {#if interrupted}
    <p class="note">Live progress is interrupted. It comes back by itself.</p>
  {:else}
    {#if percent !== null}
      <Bar fraction={percent / 100} label="{Math.floor(percent)}% done" height={14} />
      <p class="figures">
        <span>{Math.floor(percent)}% done</span>
        {#if end}<span>{end}</span>{/if}
      </p>
    {/if}
    {#if position}<p class="small">{position}</p>{/if}
    {#if piece}
      <div class="pieces" aria-hidden="true">
        {#each { length: piece.of }, i (i)}<span class:full={i < piece.at - 1}></span>{/each}
      </div>
      <p class="figures"><span>Test {piece.test}, piece {piece.at} of {piece.of}</span></p>
    {/if}
    {#if sign}<p class="small">{sign}</p>{/if}
  {/if}
  {#if size}<p class="note">{size}</p>{/if}
  {#if work.phase === 'testing' && saving}
    <p class="note">If the test saves less than {saving}%, the film is left alone.</p>
  {/if}
</section>

<style>
  section {
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .label {
    font-weight: 600;
    color: var(--mut);
  }
  a {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    min-height: 44px;
    text-decoration: none;
    overflow-wrap: anywhere;
  }
  .head {
    font-size: 18px;
    font-weight: 700;
    text-decoration: underline;
  }
  .tail, .small {
    font-size: 15px;
    color: var(--mut);
  }
  .figures {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 4px 16px;
    font-weight: 600;
  }
  .pieces {
    display: flex;
    gap: 4px;
  }
  .pieces span {
    flex: 1;
    height: 16px;
    border: 1.5px solid var(--ink);
    background: var(--soft);
  }
  .pieces .full { background: var(--fill); }
</style>
