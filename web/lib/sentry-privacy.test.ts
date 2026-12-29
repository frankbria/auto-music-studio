import * as Sentry from "@sentry/nextjs"
import type { ErrorEvent } from "@sentry/nextjs"
import { afterEach, describe, expect, it } from "vitest"

import {
  dataCollection,
  guardSessions,
  scrubEvent,
  scrubSession,
  withoutQuery,
} from "./sentry-privacy"

const DSN = "https://public@o1.ingest.sentry.io/1"

describe("what a Sentry report may carry", () => {
  it("turns every kind of visitor data off", () => {
    expect(dataCollection.userInfo).toBe(false)
    expect(dataCollection.cookies).toBe(false)
    expect(dataCollection.httpHeaders).toEqual({
      request: false,
      response: false,
    })
    expect(dataCollection.httpBodies).toEqual([])
    expect(dataCollection.urlQueryParams).toBe(false)
    expect(dataCollection.stackFrameVariables).toBe(false)
  })

  it("cuts the query string and fragment from a URL", () => {
    expect(withoutQuery("https://site.test/verify?token=abc#x")).toBe(
      "https://site.test/verify"
    )
    expect(withoutQuery("https://site.test/a#frag")).toBe("https://site.test/a")
    expect(withoutQuery("/plain/path")).toBe("/plain/path")
  })

  it("leaves a report with only the method, the path and the error", () => {
    const event: ErrorEvent = {
      type: undefined,
      exception: { values: [{ type: "Error", value: "boom" }] },
      request: {
        method: "POST",
        url: "https://site.test/sign-in?email=someone%40example.com",
        query_string: "email=someone%40example.com",
        cookies: { session: "cookie-value" },
        headers: {
          Cookie: "session=cookie-value",
          "X-Forwarded-For": "203.0.113.7",
        },
        data: { email: "someone@example.com" },
      },
      user: { ip_address: "203.0.113.7", email: "someone@example.com" },
      breadcrumbs: [
        {
          category: "navigation",
          data: { from: "/a?email=someone%40example.com", to: "/b#t=1" },
        },
        { category: "fetch", data: { url: "/api/x?token=tok", method: "GET" } },
      ],
    }

    const scrubbed = scrubEvent(event)
    const sent = JSON.stringify(scrubbed)

    for (const secret of [
      "someone",
      "cookie-value",
      "203.0.113.7",
      "tok",
      "t=1",
    ]) {
      expect(sent).not.toContain(secret)
    }
    expect(scrubbed.request).toEqual({
      method: "POST",
      url: "https://site.test/sign-in",
    })
    expect(scrubbed.user).toBeUndefined()
    expect(scrubbed.breadcrumbs?.[1].data).toEqual({
      url: "/api/x",
      method: "GET",
    })
    expect(scrubbed.exception?.values?.[0].value).toBe("boom")
    // The input is not changed in place.
    expect(event.user).toBeDefined()
  })
})

describe("a session record", () => {
  it("loses the visitor's id, IP address and browser", () => {
    const session = {
      did: "someone@example.com",
      ipAddress: "203.0.113.7",
      userAgent: "Mozilla/5.0",
      user: { email: "someone@example.com" },
      sid: "abc",
    }
    const aggregates = {
      attrs: {
        ip_address: "203.0.113.7",
        user_agent: "Mozilla/5.0",
        release: "r1",
      },
    }

    scrubSession(session)
    scrubSession(aggregates)

    expect(session).toEqual({ sid: "abc" })
    expect(aggregates).toEqual({ attrs: { release: "r1" } })
  })
})

// Made at run time: Sentry quotes the source lines around an error, so a literal here would show up as code.
const random = () => Math.random().toString(36).slice(2, 12)

describe("a real report from the web server's SDK", () => {
  // Under vitest, "@sentry/nextjs" resolves to its Node build: the one instrumentation.ts runs.
  afterEach(async () => {
    await Sentry.close()
  })

  it("carries no user, request data or local variables", async () => {
    const [person, cookie, local] = [random(), random(), random()]
    const ip = `198.51.${Math.floor(Math.random() * 250) + 1}.${Math.floor(Math.random() * 250) + 1}`
    // What would go over the wire: a transport that keeps each envelope instead of sending it.
    const wire: string[] = []
    const reports: ErrorEvent[] = []
    Sentry.init({
      dsn: DSN,
      // A release turns on session records (crash-free rates), as in a real build: they skip beforeSend.
      release: "test-release",
      dataCollection,
      beforeSend: (event) => {
        const scrubbed = scrubEvent(event)
        reports.push(scrubbed)
        return scrubbed
      },
      transport: () => ({
        send: async (envelope: unknown) => {
          wire.push(JSON.stringify(envelope))
          return {}
        },
        flush: async () => true,
      }),
    })
    guardSessions(Sentry.getClient())
    Sentry.setUser({ email: `${person}@example.com`, ip_address: ip })
    Sentry.getIsolationScope().setSDKProcessingMetadata({
      normalizedRequest: {
        method: "POST",
        url: `https://site.test/sign-in?email=${person}`,
        query_string: `email=${person}`,
        headers: { cookie: `session=${cookie}`, "x-forwarded-for": ip },
        cookies: { session: cookie },
        data: { email: `${person}@example.com` },
      },
      ipAddress: ip,
    })

    function fail(secretInALocal: string) {
      void secretInALocal
      throw new Error("boom")
    }
    try {
      fail(local)
    } catch (error) {
      Sentry.captureException(error)
    }
    await Sentry.flush(1000)

    expect(reports).toHaveLength(1)
    const text = wire.join("\n")
    for (const secret of [person, cookie, local, ip]) {
      expect(text).not.toContain(secret)
    }
    expect(reports[0].request).toEqual({
      method: "POST",
      url: "https://site.test/sign-in",
    })
    expect(text).toContain("boom")
  })
})

describe("the browser SDK's settings", () => {
  it("tell Sentry's servers not to fill in the visitor's IP", async () => {
    // The browser build is what instrumentation-client.ts runs in a page; "@sentry/nextjs" picks it by bundler.
    const { BrowserClient, defaultStackParser, makeFetchTransport } =
      await import("@sentry/browser")
    const client = new BrowserClient({
      dsn: DSN,
      dataCollection,
      integrations: [],
      stackParser: defaultStackParser,
      transport: makeFetchTransport,
      _metadata: { sdk: { name: "sentry.javascript.nextjs", version: "test" } },
    })

    expect(client.getOptions()._metadata?.sdk?.settings?.infer_ip).toBe("never")
  })
})
