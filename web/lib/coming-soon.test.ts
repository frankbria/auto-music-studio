import { afterEach, describe, expect, it, vi } from "vitest"

import {
  isSongActionComingSoon,
  loadEditingModes,
  setComingSoonForTests,
  setEditingModesForTests,
} from "@/lib/coming-soon"

describe("editing tools follow the API's list", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.useRealTimers()
  })

  it("keeps every tool coming soon when the API lists none", () => {
    setComingSoonForTests(true)
    for (const id of [
      "extend",
      "cover",
      "remix",
      "repaint",
      "replace-section",
      "get-full-song",
      "sample",
    ] as const) {
      expect(isSongActionComingSoon(id)).toBe(true)
    }
  })

  it("offers a listed mode and only that one", () => {
    setComingSoonForTests(true)
    setEditingModesForTests(["cover"])
    expect(isSongActionComingSoon("cover")).toBe(false)
    expect(isSongActionComingSoon("extend")).toBe(true)
  })

  it("treats replace section as the repaint mode, and full song as full-song", () => {
    setComingSoonForTests(true)
    setEditingModesForTests(["repaint", "full-song"])
    expect(isSongActionComingSoon("repaint")).toBe(false)
    expect(isSongActionComingSoon("replace-section")).toBe(false)
    expect(isSongActionComingSoon("get-full-song")).toBe(false)
  })

  it("never offers add vocal or mashup, whatever the list says", () => {
    setComingSoonForTests(true)
    setEditingModesForTests(["add-vocal", "mashup"])
    expect(isSongActionComingSoon("add-vocal")).toBe(true)
    expect(isSongActionComingSoon("mashup")).toBe(true)
  })

  it("keeps Stems coming soon until the API lists stems", () => {
    setComingSoonForTests(true)
    setEditingModesForTests(["extend", "midi"])
    expect(isSongActionComingSoon("download-stems")).toBe(true)
  })

  it("follows the API's list for Stems even with the paid extras released", () => {
    setComingSoonForTests(false)
    setEditingModesForTests([])
    expect(isSongActionComingSoon("download-stems")).toBe(true)
    setEditingModesForTests(["stems"])
    expect(isSongActionComingSoon("download-stems")).toBe(false)
  })

  it("offers Stems once the API lists it under extraction, and nothing else with it", async () => {
    setComingSoonForTests(true)
    setEditingModesForTests([], false)
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ modes: [], extraction: ["stems"] }),
      })
    )
    loadEditingModes()
    await vi.waitFor(() =>
      expect(isSongActionComingSoon("download-stems")).toBe(false)
    )
    expect(isSongActionComingSoon("extend")).toBe(true)
    expect(isSongActionComingSoon("send-mastering")).toBe(true)
  })

  it("loads the list from the same-origin proxy", async () => {
    setComingSoonForTests(true)
    setEditingModesForTests([], false)
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ modes: ["extend"] }),
    })
    vi.stubGlobal("fetch", fetchMock)
    loadEditingModes()
    await vi.waitFor(() => expect(isSongActionComingSoon("extend")).toBe(false))
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/editing-modes",
      expect.anything()
    )
  })

  it("keeps the tools off when the list can't be read", async () => {
    setComingSoonForTests(true)
    setEditingModesForTests(["extend"], false)
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("down")))
    loadEditingModes()
    await vi.waitFor(() => expect(isSongActionComingSoon("extend")).toBe(true))
  })

  it("tries again after a failed read instead of keeping the tools off", async () => {
    vi.useFakeTimers({ toFake: ["Date"] })
    setComingSoonForTests(true)
    setEditingModesForTests([], false)
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new Error("restarting"))
      .mockResolvedValue({
        ok: true,
        json: async () => ({ modes: ["extend"] }),
      })
    vi.stubGlobal("fetch", fetchMock)
    loadEditingModes()
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    await new Promise((resolve) => setTimeout(resolve, 0)) // let the failed load finish
    loadEditingModes() // too soon: no second request
    expect(fetchMock).toHaveBeenCalledTimes(1)
    vi.advanceTimersByTime(10_000)
    loadEditingModes()
    await vi.waitFor(() => expect(isSongActionComingSoon("extend")).toBe(false))
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it("picks up a mode switched on once the list is a minute old", async () => {
    vi.useFakeTimers({ toFake: ["Date"] })
    setComingSoonForTests(true)
    setEditingModesForTests([], false)
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ modes: ["extend"] }),
      })
      .mockResolvedValue({
        ok: true,
        json: async () => ({ modes: ["extend", "cover"] }),
      })
    vi.stubGlobal("fetch", fetchMock)
    loadEditingModes()
    await vi.waitFor(() => expect(isSongActionComingSoon("extend")).toBe(false))
    loadEditingModes() // still fresh
    expect(fetchMock).toHaveBeenCalledTimes(1)
    vi.advanceTimersByTime(60_000)
    loadEditingModes()
    await vi.waitFor(() => expect(isSongActionComingSoon("cover")).toBe(false))
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })
})
