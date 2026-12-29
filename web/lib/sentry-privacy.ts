import type {
  Breadcrumb,
  ErrorEvent,
  ExhaustiveDataCollection,
  getClient,
} from "@sentry/nextjs"

type Client = NonNullable<ReturnType<typeof getClient>>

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

/** The shape both of Sentry's session records share, as far as visitor data goes. */
type SessionLike = {
  did?: unknown
  ipAddress?: unknown
  userAgent?: unknown
  user?: unknown
  attrs?: { ip_address?: unknown; user_agent?: unknown }
}

/**
 * Session records (crash-free rates per release) skip `beforeSend`, and the server SDK copies the scope's user into
 * them: its email or id as `did`, and its IP. This strips both, and the user agent, before a session is sent. Wired
 * to the client's `beforeSendSession` hook by `guardSessions`.
 */
export function scrubSession(session: SessionLike): void {
  delete session.did
  delete session.ipAddress
  delete session.userAgent
  delete session.user
  if (session.attrs) {
    delete session.attrs.ip_address
    delete session.attrs.user_agent
  }
}

/** Attach `scrubSession` to the client `Sentry.init` just made. Call it right after `Sentry.init`. */
export function guardSessions(client: Client | undefined): void {
  client?.on("beforeSendSession", scrubSession)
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
