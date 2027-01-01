<script lang="ts">
  import { onMount } from 'svelte'
  import { DashboardData } from './data.svelte'
  import { fileName } from './names'
  import { Navigation, PAGE_SIZE } from './navigation.svelte'
  import { Originals as OriginalsList } from './originals.svelte'
  import { PAGES } from './route'
  import AccessKey from './pages/AccessKey.svelte'
  import Film from './pages/Film.svelte'
  import Films from './pages/Films.svelte'
  import InvalidLink from './pages/InvalidLink.svelte'
  import Originals from './pages/Originals.svelte'
  import Overview from './pages/Overview.svelte'
  import Settings from './pages/Settings.svelte'
  import Unknown from './pages/Unknown.svelte'
  import { dayAndTime } from './words'

  const data = new DashboardData()
  const nav = new Navigation()
  const originals = new OriginalsList()

  onMount(() => {
    const stopNav = nav.start()
    const stopData = data.start()
    return () => {
      stopNav()
      stopData()
    }
  })

  $effect(() => {
    if (data.library !== null) nav.listArrived('films')
  })
  $effect(() => {
    if (originals.list !== null) nav.listArrived('originals')
    else nav.listGone('originals')
  })
  // what was listed before contact was lost may be gone since
  $effect(() => {
    if (data.stateLine !== '') originals.forget()
  })

  const route = $derived(nav.route)
  /** the Overview says the state in its heading, so the shell does not repeat it */
  const shellState = $derived(
    route.page === 'overview' ? '' : data.trouble !== null ? data.stateLine : data.state.short,
  )
  const lastContact = $derived(
    route.page === 'overview' &&
      (data.trouble === 'lost' || data.trouble === 'answer') &&
      data.lastOkAt !== null
      ? dayAndTime(data.lastOkAt)
      : null,
  )
  /** the navigation entry the page belongs to */
  const current = $derived(
    route.page === 'film' || route.page === 'invalid-link' ? 'films' : route.page,
  )
  const filmFound = $derived(
    route.page !== 'film' || data.library === null ? null : data.films.has(route.path),
  )
  // the first page, the key's page and "Film not found" / "Film not listed"
  // bring a new heading without a navigation
  const missing = $derived(filmFound === false)
  const notListed = $derived(
    missing && route.page === 'film' && data.notListedFor(route.path) !== null,
  )
  $effect(() => {
    void data.locked
    void missing
    nav.focusHeading()
  })

  const title = $derived.by(() => {
    if (data.locked) return 'Access key'
    if (route.page === 'film')
      return filmFound === false
        ? notListed
          ? 'Film not listed'
          : 'Film not found'
        : fileName(route.path)
    if (route.page === 'invalid-link') return 'Invalid link'
    return PAGES.find((p) => p.page === route.page)?.label ?? 'Page not found'
  })
  $effect(() => {
    document.title = `${title} · ShrinkRay`
  })
</script>

{#snippet brand()}
  <span class="brand">
    <svg aria-hidden="true" width="30" height="30" viewBox="0 0 1024 1024"><rect width="1024" height="1024" rx="240" fill="#141A20" /><path d="M208 240 456 512 208 784zM816 240 568 512 816 784z" fill="#FFB347" /><path d="M512 144V880" stroke="#FFF1D9" stroke-width="32" stroke-linecap="round" /></svg>
    ShrinkRay
  </span>
{/snippet}

{#if data.locked}
  <main class="locked">
    {@render brand()}
    <AccessKey refused={data.refused} unanswered={data.keyUnanswered} onkey={(key) => data.unlock(key)} />
  </main>
{:else}
  <div class="shell" class:overview={route.page === 'overview'}>
    <header>
      {@render brand()}
      {#if shellState}<p class="state">{shellState}</p>{/if}
      {#if lastContact}
        <p class="contact">Last contact {lastContact.day === 'today' ? '' : `${lastContact.day} `}{lastContact.time}</p>
      {/if}
    </header>
    <div class="side">
      <div class="side-brand">{@render brand()}</div>
      <nav aria-label="Main menu">
        {#each PAGES as entry (entry.page)}
          <a href={entry.href} aria-current={current === entry.page ? 'page' : undefined}>
            <svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              {#if entry.page === 'overview'}
                <path d="M3 11 12 3l9 8M5 10v10h14V10" />
              {:else if entry.page === 'films'}
                <path d="M4 4h16v16H4zM8 4v16M16 4v16M4 12h16" />
              {:else if entry.page === 'originals'}
                <path d="M3 4h18v5H3zM5 9v11h14V9M10 13h4" />
              {:else}
                <path d="M4 7h16M4 17h16M9 4v6M15 14v6" />
              {/if}
            </svg>
            <span class="label">{entry.label}</span>
            {#if entry.page === 'films' && data.errorFilms > 0}
              <span class="badge" aria-hidden="true">{data.errorFilms}</span>
              <span class="visually-hidden">, {data.errorFilms} {data.errorFilms === 1 ? 'error' : 'errors'}</span>
            {/if}
          </a>
        {/each}
      </nav>
      {#if shellState}<p class="state">{shellState}</p>{/if}
    </div>
    <main>
      {#if route.page === 'overview'}
        <Overview {data} {originals} />
      {:else if route.page === 'films'}
        <Films {data} {nav} />
      {:else if route.page === 'film'}
        {#key route.path}
          <Film {data} {originals} path={route.path} onback={() => nav.allFilms()} />
        {/key}
      {:else if route.page === 'originals'}
        <Originals {data} {originals} shown={nav.shown} onmore={() => (nav.shown += PAGE_SIZE)} />
      {:else if route.page === 'settings'}
        <Settings {data} />
      {:else if route.page === 'invalid-link'}
        <InvalidLink />
      {:else}
        <Unknown />
      {/if}
    </main>
  </div>
{/if}

<style>
  .shell {
    display: flex;
    min-height: 100vh;
  }
  main {
    flex: 1;
    min-width: 0;
    max-width: 856px; /* 760 px of text and the page padding */
    display: flex;
    flex-direction: column;
    gap: 18px;
    padding: 40px 48px 56px;
  }
  main :global(.note) {
    max-width: 62ch;
    color: var(--mut);
  }
  .locked {
    min-height: 100vh;
    max-width: 560px;
    margin: 0 auto;
    padding: 28px 24px;
  }
  .locked > .brand { align-self: flex-start; }
  .brand {
    display: inline-flex;
    align-items: center;
    gap: 12px;
    font-size: 20px;
    font-weight: 700;
  }
  .locked .brand { font-size: 22px; }
  header { display: none; }

  .side {
    position: sticky;
    top: 0;
    height: 100vh;
    flex: none;
    width: 220px;
    display: flex;
    flex-direction: column;
    overflow: auto;
    background: var(--side);
    color: #FFFFFF;
  }
  .side-brand { padding: 20px 20px 18px; }
  nav a {
    display: flex;
    align-items: center;
    gap: 14px;
    min-height: 48px;
    padding: 0 20px;
    color: var(--side-ink);
    text-decoration: none;
  }
  nav a:focus-visible { outline-offset: -4px; }
  nav a[aria-current='page'] {
    background: var(--side-selected);
    color: var(--side-ink-selected);
    font-weight: 700;
  }
  nav a[aria-current='page'] svg { color: var(--fill); }
  .label { flex: 1; }
  .badge {
    min-width: 22px;
    padding: 1px 6px;
    border-radius: 4px;
    background: var(--badge);
    color: var(--badge-ink);
    font-size: 14px;
    font-weight: 700;
    text-align: center;
  }
  .visually-hidden {
    position: absolute;
    width: 1px;
    height: 1px;
    overflow: hidden;
    clip-path: inset(50%);
    white-space: nowrap;
  }
  .side .state {
    margin-top: auto;
    padding: 16px 20px 20px;
    font-size: 15px;
    line-height: 1.35;
    color: var(--side-ink);
  }

  @media (max-width: 759.98px) {
    .shell {
      flex-direction: column;
      padding-bottom: calc(54px + env(safe-area-inset-bottom));
    }
    header {
      display: flex;
      flex-direction: column;
      gap: 6px;
      position: sticky;
      top: 0;
      z-index: 1;
      padding: 12px 24px 14px;
      background: var(--bg);
      border-bottom: 1px solid var(--line);
    }
    /* the Overview's header scrolls away; the other pages' stays */
    .overview header {
      position: static;
      flex-direction: row;
      align-items: center;
      justify-content: space-between;
      padding: 16px 24px 0;
      border-bottom: 0;
    }
    .contact { font-size: 15px; color: var(--mut); }
    header .brand { font-size: 19px; }
    header .state {
      font-size: 18px;
      font-weight: 700;
      line-height: 1.15;
    }
    main { padding: 28px 24px 36px; }

    /* four words at the bottom, without icons */
    .side {
      position: fixed;
      top: auto;
      right: 0;
      bottom: 0;
      left: 0;
      z-index: 2;
      width: auto;
      height: auto;
      padding-bottom: env(safe-area-inset-bottom);
      overflow: visible;
      background: var(--bg);
      color: var(--ink);
      border-top: 1px solid var(--line);
    }
    .side-brand, .side .state, nav svg, .badge, nav .visually-hidden { display: none; }
    nav {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      height: 53px; /* 54 with the line above */
    }
    nav a {
      justify-content: center;
      padding: 0;
      border-top: 3px solid transparent;
      color: var(--ink);
      font-size: 15px;
    }
    nav a[aria-current='page'] {
      border-top-color: var(--bar-mark);
      background: none;
      color: var(--ink);
    }
    .label { flex: none; }

    /* what is tabbed to or restored never ends up behind a fixed bar */
    :global(html) {
      scroll-padding: 80px 0 64px;
    }
  }
</style>
