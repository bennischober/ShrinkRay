<script lang="ts">
  import Command from '../parts/Command.svelte'
</script>

<!-- The key's own form comes with issue #905; until then the current
  dashboard takes it, and both keep it in the same place. -->
<h1 tabindex="-1">Enter your access key</h1>
<p>The new dashboard cannot take the key yet. <a href="#/overview">Enter it on the current dashboard</a>, then open this address again.</p>
<p class="note">Type this in a terminal on your server. It prints the key. If you chose your own key when you set up ShrinkRay, use that one.</p>
<Command text="docker exec shrinkray cat /data/token" />
<p class="note">If your container has another name, use that in place of the first “shrinkray”.</p>
