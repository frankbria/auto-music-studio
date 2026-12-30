import { afterEach, describe, expect, it, vi } from "vitest"

import { fetchStems, submitStems } from "@/lib/stems"

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const BODY = {
  stem_clip_ids: ["b", "d", "o", "v"],
  labels: ["bass", "drums", "other", "vocals"],
  parent_clip_id: "song",
}

describe("fetchStems", () => {
  it("returns a song's stems, vocals first", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response(JSON.stringify(BODY)))
    vi.stubGlobal("fetch", fetchMock)

    const result = await fetchStems("song", "tok")

    expect(result).toEqual({
      status: "found",
      stems: [
        { id: "v", label: "vocals" },
        { id: "d", label: "drums" },
        { id: "b", label: "bass" },
        { id: "o", label: "other" },
      ],
    })
    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toBe("/api/clips/song/stems")
    expect(opts.headers.authorization).toBe("Bearer tok")
  })

  it("reads a 404 as no stems yet", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("{}", { status: 404 }))
    )
    expect(await fetchStems("song", "tok")).toEqual({ status: "none" })
  })

  it("reads a failed request as an error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")))
    expect(await fetchStems("song", "tok")).toEqual({ status: "error" })
  })
})

describe("submitStems", () => {
  it("POSTs to the song's stems route and returns the job", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ job_id: "j1", status: "queued" }), {
        status: 202,
      })
    )
    vi.stubGlobal("fetch", fetchMock)

    const result = await submitStems("song", "tok")

    expect(result).toEqual({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 0,
    })
    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toBe("/api/clips/song/stems")
    expect(opts.method).toBe("POST")
  })

  it("returns stems made meanwhile as done, with no job", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(JSON.stringify(BODY)))
    )
    expect(await submitStems("song", "tok")).toEqual({
      status: "done",
      clipIds: ["v", "d", "b", "o"],
    })
  })

  it("passes on a refusal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "Stems is coming soon." }), {
          status: 503,
        })
      )
    )
    expect(await submitStems("song", "tok")).toEqual({
      status: "error",
      detail: "Stems is coming soon.",
    })
  })

  it("passes on the server's sentence for a song it can't read", async () => {
    const detail =
      "Stems can be made from WAV, MP3 or FLAC songs only. You haven't been charged."
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ detail }), { status: 422 })
        )
    )
    expect(await submitStems("song", "tok")).toEqual({
      status: "invalid",
      detail,
    })
  })

  it("passes on the upgrade sentence for a plan without stems", async () => {
    const detail = {
      error: "upgrade_required",
      message: "Stems is a Pro feature — upgrade to split songs.",
    }
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response(JSON.stringify({ detail }), { status: 403 })
        )
    )
    expect(await submitStems("song", "tok")).toEqual({
      status: "error",
      detail: "Stems is a Pro feature — upgrade to split songs.",
    })
  })

  it("says plainly when the song is gone", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "Clip not found." }), {
          status: 404,
        })
      )
    )
    expect(await submitStems("song", "tok")).toEqual({
      status: "error",
      detail: "This song couldn't be found. It may have been deleted.",
    })
  })

  it("never shows a server error's own words", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({ detail: "Editing service is unavailable." }),
          {
            status: 502,
          }
        )
      )
    )
    expect(await submitStems("song", "tok")).toEqual({
      status: "error",
      detail:
        "Something went wrong starting this. Please try again — you won't be charged twice for the same stems.",
    })
  })

  it("says plainly when the request can't be sent", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")))
    expect(await submitStems("song", "tok")).toEqual({
      status: "error",
      detail:
        "Something went wrong starting this. Please try again — you won't be charged twice for the same stems.",
    })
  })
})
