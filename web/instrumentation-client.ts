import * as Sentry from "@sentry/nextjs"

import { dataCollection, guardSessions, scrubEvent } from "@/lib/sentry-privacy"

// Browser error tracking (#342). Off unless the image was built with NEXT_PUBLIC_SENTRY_DSN. One image serves
// staging and production, so the environment comes from the host rather than the build. What a report may carry is
// limited in lib/sentry-privacy.ts; tracing and session replay stay off.
Sentry.init({
  dsn: process.env.NEXT_PUBLIC_SENTRY_DSN,
  environment:
    typeof window === "undefined" ? undefined : window.location.hostname,
  dataCollection,
  beforeSend: scrubEvent,
  // No tracesSampleRate: any value, even 0, turns span tracing on.
})
guardSessions(Sentry.getClient())

export const onRouterTransitionStart = Sentry.captureRouterTransitionStart
