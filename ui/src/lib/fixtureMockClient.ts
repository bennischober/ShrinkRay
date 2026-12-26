import type { ViteDevServer } from 'vite'
import { fixtureMock } from '../../fixtureMock.js'

type MiddlewareHandler = (req: unknown, res: unknown, next: () => void) => void

export interface MockResponse {
  statusCode: number
  headers: Record<string, string>
  body: string | undefined
}

/** Test helper: a client of the fixture mock's own middleware, so a test sees
 * what the page would get and not only the fixture's file. `?fixture=<name>`
 * selects the scenario and sticks, as in the browser. */
export function fixtureMockClient(): (url: string, headers?: Record<string, string>) => MockResponse {
  let handler: MiddlewareHandler | undefined
  const hook = fixtureMock().configureServer
  // Vite's Plugin hooks are ObjectHooks: the function itself, or {handler}.
  // The mock's configureServer uses no `this`, so the hook is called as a
  // plain function here.
  const register = (typeof hook === 'function' ? hook : hook?.handler) as (
    server: ViteDevServer,
  ) => void
  register({
    middlewares: {
      use: (h: MiddlewareHandler) => {
        handler = h
      },
    },
  } as unknown as ViteDevServer)
  if (!handler) throw new Error('the mock never registered its middleware')
  const handle = handler
  return (url, headers = {}) => request(handle, url, headers)
}

function request(
  handler: MiddlewareHandler,
  url: string,
  headers: Record<string, string>,
): MockResponse {
  const response: MockResponse = { statusCode: 200, headers: {}, body: undefined }
  const res = {
    set statusCode(code: number) {
      response.statusCode = code
    },
    setHeader: (name: string, value: string) => {
      response.headers[name.toLowerCase()] = value
    },
    end: (body?: string) => {
      response.body = body
    },
    // the event stream: written to and left open
    write: (chunk: string) => {
      response.body = (response.body ?? '') + chunk
    },
  }
  handler({ url, headers, on: () => {} }, res, () => {
    if (url.startsWith('/api/')) throw new Error(`next() called for ${url}`)
  })
  return response
}
