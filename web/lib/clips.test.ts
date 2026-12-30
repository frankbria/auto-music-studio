import { afterEach, describe, expect, it, vi } from "vitest"

import {
  clipAudioUrl,
  clipArtworkUrl,
  downloadClipAudio,
  foldFullSongSteps,
  formatDuration,
  formatTime,
  trackFromClip,
  updateClipVisibility,
} from "@/lib/clips"

describe("clip url builders", () => {
  it("points audio at the same-origin stream proxy", () => {
    // Must be same-origin (/api/...), not a bare backend path: an <audio src>
    // resolves against this app, where /api/v1/* does not exist.
    expect(clipAudioUrl("abc")).toBe("/api/clips/abc/stream")
  })

  it("points artwork at the same-origin artwork proxy (#737)", () => {
    // An <img src> can't send a Bearer token and /api/v1/* doesn't exist here.
    expect(clipArtworkUrl("abc")).toBe("/api/clips/abc/artwork")
  })

  it("encodes ids with unsafe characters", () => {
    expect(clipAudioUrl("a/b?c")).toBe("/api/clips/a%2Fb%3Fc/stream")
  })
})

describe("formatTime", () => {
  it("formats minutes and zero-padded seconds", () => {
    expect(formatTime(0)).toBe("0:00")
    expect(formatTime(5)).toBe("0:05")
    expect(formatTime(65)).toBe("1:05")
    expect(formatTime(605)).toBe("10:05")
  })

  it("floors fractional seconds and clamps invalid input", () => {
    expect(formatTime(9.9)).toBe("0:09")
    expect(formatTime(-3)).toBe("0:00")
    expect(formatTime(NaN)).toBe("0:00")
  })
})

describe("formatDuration", () => {
  it("rounds a length to the nearest second", () => {
    expect(formatDuration(29.9)).toBe("0:30")
    expect(formatDuration(29.4)).toBe("0:29")
    expect(formatDuration(59.6)).toBe("1:00")
    expect(formatDuration(95)).toBe("1:35")
  })

  it("clamps invalid input", () => {
    expect(formatDuration(-3)).toBe("0:00")
    expect(formatDuration(NaN)).toBe("0:00")
  })
})

describe("foldFullSongSteps", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("POSTs the seed and the section ids to the song's fold route", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ clip_id: "song", folded: 2 }))
      )
    vi.stubGlobal("fetch", fetchMock)

    const result = await foldFullSongSteps("song", "seed", ["a", "b"], "tok")

    expect(result).toEqual({ ok: true })
    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toBe("/api/clips/song/full-song-steps")
    expect(opts.method).toBe("POST")
    expect(opts.headers.authorization).toBe("Bearer tok")
    expect(JSON.parse(opts.body)).toEqual({
      seed_id: "seed",
      clip_ids: ["a", "b"],
    })
  })

  it("passes on the server's reason when it refuses", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: "Only the sections…" }), {
          status: 422,
        })
      )
    )

    const result = await foldFullSongSteps("song", "seed", ["x"], "tok")

    expect(result).toEqual({
      ok: false,
      status: 422,
      message: "Only the sections…",
    })
  })
})

describe("updateClipVisibility", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it("PATCHes the BFF route with the token and a visibility body", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ id: "c1", visibility: "public" }), {
          status: 200,
        })
      )
    vi.stubGlobal("fetch", fetchMock)

    const result = await updateClipVisibility("c1", "public", "tok")
    expect(result).toEqual({ ok: true, visibility: "public" })

    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toBe("/api/clips/c1")
    expect(opts.method).toBe("PATCH")
    expect(opts.headers.authorization).toBe("Bearer tok")
    expect(JSON.parse(opts.body)).toEqual({ visibility: "public" })
  })

  it("PATCHes with the unlisted visibility", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(JSON.stringify({ id: "c1", visibility: "unlisted" }), {
          status: 200,
        })
      )
    vi.stubGlobal("fetch", fetchMock)

    const result = await updateClipVisibility("c1", "unlisted", "tok")
    expect(result).toEqual({ ok: true, visibility: "unlisted" })
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      visibility: "unlisted",
    })
  })

  it("flags a 422 as a guard failure and carries the detail message", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({ detail: "Publishing requires a title." }),
          { status: 422 }
        )
      )
    )
    const result = await updateClipVisibility("c1", "public", "tok")
    expect(result).toEqual({
      ok: false,
      guardFailed: true,
      message: "Publishing requires a title.",
    })
  })

  it("returns a non-guard error on other failures", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response("{}", { status: 500 }))
    )
    const result = await updateClipVisibility("c1", "public", "tok")
    expect(result).toMatchObject({ ok: false, guardFailed: false })
  })

  it("returns a non-guard error when the request throws", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("net down")))
    const result = await updateClipVisibility("c1", "private", "tok")
    expect(result).toMatchObject({ ok: false, guardFailed: false })
  })
})

describe("downloadClipAudio", () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  function stubDownloadEnv(status = 200) {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response(new Uint8Array([1, 2]), { status }))
    vi.stubGlobal("fetch", fetchMock)
    // jsdom has no createObjectURL; give it one so the anchor gets a real href.
    const createUrl = vi.fn().mockReturnValue("blob:test")
    const revokeUrl = vi.fn()
    vi.stubGlobal("URL", Object.assign(URL, {}))
    URL.createObjectURL = createUrl
    URL.revokeObjectURL = revokeUrl
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {})
    return { fetchMock, createUrl, revokeUrl, click }
  }

  it("fetches the BFF audio route with the token and clicks a named anchor", async () => {
    const { fetchMock, click, revokeUrl } = stubDownloadEnv()
    const anchors: HTMLAnchorElement[] = []
    const origCreate = document.createElement.bind(document)
    vi.spyOn(document, "createElement").mockImplementation((tag) => {
      const el = origCreate(tag)
      if (tag === "a") anchors.push(el as HTMLAnchorElement)
      return el
    })

    const ok = await downloadClipAudio("c1", "mp3", "tok", "My Song")
    expect(ok).toBe(true)

    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toBe("/api/clips/c1/audio?format=mp3")
    expect(
      (opts.headers as Record<string, string>).authorization
    ).toBe("Bearer tok")

    expect(anchors).toHaveLength(1)
    expect(anchors[0].download).toBe("My Song.mp3")
    expect(click).toHaveBeenCalledOnce()
    expect(revokeUrl).toHaveBeenCalledWith("blob:test")
  })

  it("falls back to the clip id for an untitled clip", async () => {
    stubDownloadEnv()
    const anchors: HTMLAnchorElement[] = []
    const origCreate = document.createElement.bind(document)
    vi.spyOn(document, "createElement").mockImplementation((tag) => {
      const el = origCreate(tag)
      if (tag === "a") anchors.push(el as HTMLAnchorElement)
      return el
    })

    await downloadClipAudio("c1", "wav", "tok", null)
    expect(anchors[0].download).toBe("c1.wav")
  })

  it("returns false without downloading when the fetch fails", async () => {
    const { click } = stubDownloadEnv(404)
    const ok = await downloadClipAudio("c1", "mp3", "tok", "x")
    expect(ok).toBe(false)
    expect(click).not.toHaveBeenCalled()
  })

  it("returns false when the request throws", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("net down")))
    const ok = await downloadClipAudio("c1", "mp3", "tok", "x")
    expect(ok).toBe(false)
  })
})

describe("trackFromClip artist (#735)", () => {
  const base = { id: "c1", title: "Midnight", duration: 95 }

  it("names the clip owner as the track artist", () => {
    expect(trackFromClip({ ...base, artist: "Ivory Lanes" }).artist).toBe(
      "Ivory Lanes"
    )
  })

  it("falls back to a placeholder only when the owner has no public name", () => {
    expect(trackFromClip({ ...base, artist: null }).artist).toBe(
      "Unknown artist"
    )
    expect(trackFromClip(base).artist).toBe("Unknown artist")
  })
})
