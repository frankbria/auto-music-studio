import type {
  Breadcrumb,
  ErrorEvent,
  ExhaustiveDataCollection,
} from "@sentry/nextjs"

// What an error report may carry, for both the browser and the web server (#342). Reports say which page and which
// line failed, not who was there or what they sent: no user details or IP address, cookies, headers, request or
// response bodies, query strings or local variables. `ExhaustiveDataCollection` makes the build fail when a Sentry
// update adds a new kind of data, so each new kind is decided here before any of it is sent.
export const dataCollection = {
  userInfo: false,
  cookies: false,
  httpHeaders: { request: false, response: false },
  httpBodies: [],
  urlQueryParams: false,
  graphQL: { document: false, variables: false },
  genAI: { inputs: false, outputs: false },
  mcp: { inputs: false, outputs: false },
  databaseQueryData: false,
  queues: false,
  stackFrameVariables: false,
  frameContextLines: 5,
} satisfies ExhaustiveDataCollection

// The source lines around an error are code, not visitor data, so they stay (`frameContextLines`).

/** A URL without its query string or fragment, which can carry a sign-in link's token or an email address. */
export function withoutQuery(url: string): string {
  const cut = url.search(/[?#]/)
  return cut === -1 ? url : url.slice(0, cut)
}

const BREADCRUMB_URL_KEYS = ["url", "from", "to"] as const

function scrubBreadcrumb(crumb: Breadcrumb): Breadcrumb {
  if (!crumb.data) return crumb
  const data = { ...crumb.data }
  for (const key of BREADCRUMB_URL_KEYS) {
    if (typeof data[key] === "string") data[key] = withoutQuery(data[key])
  }
  return { ...crumb, data }
}

/**
 * A second guard after `dataCollection`: whatever an integration added, the report leaves with only the request's
 * method and its URL without the query, no user, and breadcrumb URLs cut the same way.
 */
export function scrubEvent(event: ErrorEvent): ErrorEvent {
  const scrubbed: ErrorEvent = { ...event }
  if (event.request) {
    scrubbed.request = {
      ...(event.request.method ? { method: event.request.method } : {}),
      ...(event.request.url ? { url: withoutQuery(event.request.url) } : {}),
    }
  }
  delete scrubbed.user
  if (event.breadcrumbs)
    scrubbed.breadcrumbs = event.breadcrumbs.map(scrubBreadcrumb)
  return scrubbed
}
