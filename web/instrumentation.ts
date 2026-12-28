import * as Sentry from "@sentry/nextjs"

import { dataCollection, guardSessions, scrubEvent } from "@/lib/sentry-privacy"

// Server-side error tracking for the web app (#342): Server Components, route handlers and the proxy. Off unless
// SENTRY_DSN is set at runtime, like the API's ACEMUSIC_API_SENTRY_DSN. What a report may carry is limited in
// lib/sentry-privacy.ts; tracing stays off.
export function register() {
  Sentry.init({
    dsn: process.env.SENTRY_DSN,
    environment: process.env.SENTRY_ENVIRONMENT,
    dataCollection,
    beforeSend: scrubEvent,
    // No tracesSampleRate: any value, even 0, turns span tracing on.
  })
  guardSessions(Sentry.getClient())
}

export const onRequestError = Sentry.captureRequestError
