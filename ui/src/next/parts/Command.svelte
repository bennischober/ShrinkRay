<script lang="ts">
  /** A command to type on the server, with its Copy button. It reads "Copied"
   * only when the browser did copy: over plain http on a LAN address there is
   * no clipboard, and the text is selected for the operator instead. */
  let { text }: { text: string } = $props()

  let copied = $state(false)
  let code: HTMLElement

  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      copied = true
    } catch {
      copied = false
      getSelection()?.selectAllChildren(code)
    }
  }
</script>

<div class="command">
  <code bind:this={code}>{text}</code>
  <button type="button" class="button" onclick={copy}>{copied ? 'Copied' : 'Copy'}</button>
</div>

<style>
  .command {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 6px 6px 6px 14px;
    border-radius: 4px;
    background: var(--soft);
  }
  code {
    flex: 1;
    min-width: 0;
    overflow-wrap: anywhere;
    white-space: pre-wrap; /* a selection keeps a name's every space */
    font-size: 15px;
  }
  .button {
    border: 1px solid var(--copy-edge);
  }
</style>
