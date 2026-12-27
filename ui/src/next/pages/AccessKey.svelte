<script lang="ts">
  import { onMount, tick } from 'svelte'
  import Command from '../parts/Command.svelte'

  /** The form for the access key. `refused` is the server's verdict on the
   * last key, `unanswered` why it gave none. */
  let {
    refused,
    unanswered,
    onkey,
  }: { refused: boolean; unanswered: string; onkey: (key: string) => Promise<void> } = $props()

  let key = $state('')
  let field: HTMLInputElement

  const message = $derived(
    refused
      ? 'This key was not accepted. Check that you copied all of it.'
      : unanswered && `${unanswered}. Try again.`,
  )

  onMount(() => field.focus())

  async function submit(event: SubmitEvent) {
    event.preventDefault()
    await onkey(key)
    await tick()
    field?.focus()
  }
</script>

<form onsubmit={submit}>
  <h1 tabindex="-1">Enter your access key</h1>
  <p class="note">The key keeps other people on your network from seeing your films. This browser remembers it, so you only do this once.</p>
  <div class="field">
    <label for="access-key">Access key</label>
    <input
      bind:this={field}
      bind:value={key}
      id="access-key"
      type="password"
      autocomplete="current-password"
      autocapitalize="off"
      spellcheck="false"
      aria-describedby="access-key-message"
      aria-invalid={refused}
    />
    <p id="access-key-message" role="status">{message}</p>
  </div>
  <button type="submit" class="open">Open the dashboard</button>
  <div class="help">
    <h2>Don’t have the key?</h2>
    <p class="note">Type this in a terminal on your server. It prints the key. If you chose your own key when you set up ShrinkRay, use that one.</p>
    <Command text="docker exec shrinkray cat /data/token" />
    <p class="note">If your container has another name, use that in place of the first “shrinkray”.</p>
  </div>
</form>

<style>
  form {
    display: flex;
    flex-direction: column;
    gap: 18px;
    width: 100%;
    max-width: 480px;
    margin: auto;
  }
  .field {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  label { font-weight: 600; }
  input {
    width: 100%;
    height: 52px;
    padding: 0 14px;
    border: 0;
    border-radius: 4px;
    background: #FFFFFF;
    color: #141A20;
    font-size: 18px;
  }
  /* stays in the accessibility tree, so that a message put into it is read out */
  .field p:empty { margin-top: -8px; }
  .open {
    min-height: 52px;
    border: 0;
    border-radius: 4px;
    background: var(--fill);
    color: #141A20;
    font-weight: 700;
    cursor: pointer;
  }
  .help {
    display: flex;
    flex-direction: column;
    gap: 10px;
    padding-top: 18px;
    border-top: 1px solid var(--line);
  }
  h2 { font-size: 17px; font-weight: 600; }
</style>
