import { afterEach, describe, expect, it, vi } from "vitest"

import { fetchLiveTools } from "@/lib/live-tools"

function stubFetch(impl: (input: RequestInfo | URL) => Promise<Response>) {
  const fetchMock = vi.fn(impl)
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

describe("fetchLiveTools", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it("reads the editing modes and the extraction tools from the API", async () => {
    const fetchMock = stubFetch(async () =>
      Response.json({ modes: ["cover", "extend"], extraction: ["stems"] })
    )
    expect(await fetchLiveTools()).toEqual(
      new Set(["cover", "extend", "stems"])
    )
    expect(String(fetchMock.mock.calls[0][0])).toMatch(
      /\/api\/v1\/editing\/modes$/
    )
  })

  it("lists nothing when the API answers with an error", async () => {
    stubFetch(async () => Response.json({ detail: "down" }, { status: 503 }))
    expect(await fetchLiveTools()).toEqual(new Set())
  })

  it("lists nothing when the API can't be reached", async () => {
    stubFetch(async () => {
      throw new TypeError("fetch failed")
    })
    expect(await fetchLiveTools()).toEqual(new Set())
  })

  it("keeps only names from a malformed list", async () => {
    stubFetch(async () =>
      Response.json({ modes: ["remix", 3, null], extraction: "stems" })
    )
    expect(await fetchLiveTools()).toEqual(new Set(["remix"]))
  })
})
