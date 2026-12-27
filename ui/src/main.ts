import { isNextHash } from './next/route'

// Two dashboards until the switch (issue #906): the current one, and the new
// one at #/next. Each is loaded on its own, so neither's global styles reach
// the other, and crossing between them reloads the page: the data layer keeps
// ETags and the event stream in module state that the other side never got.
const next = isNextHash(location.hash)
window.addEventListener('hashchange', () => {
  if (isNextHash(location.hash) !== next) location.reload()
})
void (next ? import('./next/mount') : import('./dashboard'))
