import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { act, useRef } from "react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { MasterBusPanel } from "./MasterBusPanel"
import { AuthContext } from "@/contexts/auth-context"
import { StudioProvider, useStudio } from "@/contexts/studio-context"
import type { StudioExportState } from "@/hooks/use-studio-export"
import { DEFAULT_MASTER_BUS } from "@/lib/master-bus"
import { stubRaf } from "@/test/raf-stub"

const push = vi.fn()
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }))

// --- Mock the export hook + workspace resolution so Send to Mastering can be
// exercised without the network; the submit→poll lifecycle has its own tests. ---
const exportMixdown = vi.fn()
let hookState: StudioExportState = { phase: "idle" }
let capturedOnComplete: ((clipId: string | null) => void) | undefined

vi.mock("@/hooks/use-studio-export", () => ({
  useStudioExport: (opts?: {
    onMixdownComplete?: (clipId: string | null) => void
  }) => {
    capturedOnComplete = opts?.onMixdownComplete
    return {
      state: hookState,
      exportMixdown,
      exportDaw: vi.fn(),
      reset: vi.fn(),
    }
  },
}))

let isFreeTier = false
vi.mock("@/hooks/use-subscription-tier", () => ({
  useSubscriptionTier: () => ({ isFreeTier, isLoading: false }),
}))

vi.mock("@/hooks/use-workspaces", () => ({
  useWorkspaces: () => ({
    defaultWorkspace: { id: "w1", is_default: true },
    workspaces: [],
    loading: false,
    error: false,
  }),
}))

const auth = {
  user: { id: "u1" },
  accessToken: "tok",
  isAuthenticated: true,
  isLoading: false,
  login: vi.fn(),
  completeLogin: vi.fn(),
  logout: vi.fn(),
} as never

afterEach(() => {
  isFreeTier = false
  hookState = { phase: "idle" }
  capturedOnComplete = undefined
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

/** A null-analyser / null-limiter panel is the common case in these tests —
 * the panel must render fine before playback ever starts (US-19.5). */
function Harness({
  limiter = { current: null },
  withTrack = false,
}: {
  limiter?: { current: DynamicsCompressorNode | null }
  withTrack?: boolean
}) {
  return (
    <AuthContext.Provider value={auth}>
      <StudioProvider>
        <Seed limiter={limiter} withTrack={withTrack} />
      </StudioProvider>
    </AuthContext.Provider>
  )
}

function Seed({
  limiter,
  withTrack = false,
}: {
  limiter: { current: DynamicsCompressorNode | null }
  withTrack?: boolean
}) {
  const { state, dispatch } = useStudio()
  // Seed one non-empty track so Send to Mastering has content to bounce.
  if (withTrack && state.tracks.length === 0) {
    dispatch({ type: "ADD_TRACK", id: "t1", trackType: "ai" })
    dispatch({
      type: "ADD_CLIP",
      id: "pl1",
      trackId: "t1",
      clipId: "c1",
      startSec: 0,
      title: "Clip",
      durationSec: 10,
      generationMode: null,
    })
  }
  const analyserLeft = useRef<AnalyserNode | null>(null)
  const analyserRight = useRef<AnalyserNode | null>(null)
  return (
    <>
      <MasterBusPanel
        analyserLeft={analyserLeft}
        analyserRight={analyserRight}
        limiter={limiter}
      />
      <div data-testid="master-bus-probe">
        {JSON.stringify(state.masterBus)}
      </div>
    </>
  )
}

function probe() {
  return JSON.parse(screen.getByTestId("master-bus-probe").textContent!)
}

describe("MasterBusPanel rendering", () => {
  it("renders the stereo meter", () => {
    stubRaf()
    render(<Harness />)
    expect(
      screen.getByRole("meter", { name: "L channel level" })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("meter", { name: "R channel level" })
    ).toBeInTheDocument()
  })

  it("renders every fader at its default value and range", () => {
    stubRaf()
    render(<Harness />)

    const volume = screen.getByRole("slider", { name: "Master volume" })
    expect(volume).toHaveAttribute("aria-valuenow", "0")
    expect(volume).toHaveAttribute("aria-valuemin", "-60")
    expect(volume).toHaveAttribute("aria-valuemax", "6")

    const lowFreq = screen.getByRole("slider", { name: "Low shelf frequency" })
    expect(lowFreq).toHaveAttribute(
      "aria-valuenow",
      String(DEFAULT_MASTER_BUS.eq.lowShelf.freqHz)
    )
    const midQ = screen.getByRole("slider", { name: "Mid Q" })
    expect(midQ).toHaveAttribute(
      "aria-valuenow",
      String(DEFAULT_MASTER_BUS.eq.midPeak.q)
    )
    const threshold = screen.getByRole("slider", { name: "Threshold" })
    expect(threshold).toHaveAttribute(
      "aria-valuenow",
      String(DEFAULT_MASTER_BUS.compressor.thresholdDb)
    )
    const ceiling = screen.getByRole("slider", { name: "Ceiling" })
    expect(ceiling).toHaveAttribute(
      "aria-valuenow",
      String(DEFAULT_MASTER_BUS.limiterCeilingDb)
    )
  })
})

describe("MasterBusPanel dispatch (US-19.5)", () => {
  it("changes master volume from the fader keyboard", async () => {
    stubRaf()
    const user = userEvent.setup()
    render(<Harness />)
    const fader = screen.getByRole("slider", { name: "Master volume" })
    fader.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().masterVolumeDb).toBe(1)
  })

  it("changes the low shelf frequency and gain independently", async () => {
    stubRaf()
    const user = userEvent.setup()
    render(<Harness />)

    const freq = screen.getByRole("slider", { name: "Low shelf frequency" })
    freq.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().eq.lowShelf.freqHz).toBe(
      DEFAULT_MASTER_BUS.eq.lowShelf.freqHz + 5
    )
    // Untouched sibling field on the same band stays at its default.
    expect(probe().eq.lowShelf.gainDb).toBe(
      DEFAULT_MASTER_BUS.eq.lowShelf.gainDb
    )

    const gain = screen.getByRole("slider", { name: "Low shelf gain" })
    gain.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().eq.lowShelf.gainDb).toBe(1)
  })

  it("changes the mid band's frequency, gain, and Q", async () => {
    stubRaf()
    const user = userEvent.setup()
    render(<Harness />)

    const freq = screen.getByRole("slider", { name: "Mid frequency" })
    freq.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().eq.midPeak.freqHz).toBe(
      DEFAULT_MASTER_BUS.eq.midPeak.freqHz + 10
    )

    const gain = screen.getByRole("slider", { name: "Mid gain" })
    gain.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().eq.midPeak.gainDb).toBe(1)

    const q = screen.getByRole("slider", { name: "Mid Q" })
    q.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().eq.midPeak.q).toBeCloseTo(
      DEFAULT_MASTER_BUS.eq.midPeak.q + 0.1
    )
  })

  it("changes the high shelf frequency and gain", async () => {
    stubRaf()
    const user = userEvent.setup()
    render(<Harness />)

    const freq = screen.getByRole("slider", { name: "High shelf frequency" })
    freq.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().eq.highShelf.freqHz).toBe(
      DEFAULT_MASTER_BUS.eq.highShelf.freqHz + 50
    )
  })

  it("changes compressor threshold, ratio, attack, and release", async () => {
    stubRaf()
    const user = userEvent.setup()
    render(<Harness />)

    const threshold = screen.getByRole("slider", { name: "Threshold" })
    threshold.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().compressor.thresholdDb).toBe(
      DEFAULT_MASTER_BUS.compressor.thresholdDb + 1
    )

    const ratio = screen.getByRole("slider", { name: "Ratio" })
    ratio.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().compressor.ratio).toBe(
      DEFAULT_MASTER_BUS.compressor.ratio + 1
    )

    const attack = screen.getByRole("slider", { name: "Attack" })
    attack.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().compressor.attackSec).toBeCloseTo(
      DEFAULT_MASTER_BUS.compressor.attackSec + 0.001
    )

    const release = screen.getByRole("slider", { name: "Release" })
    release.focus()
    await user.keyboard("{ArrowUp}")
    expect(probe().compressor.releaseSec).toBeCloseTo(
      DEFAULT_MASTER_BUS.compressor.releaseSec + 0.01
    )
  })

  it("changes the limiter ceiling", async () => {
    stubRaf()
    const user = userEvent.setup()
    render(<Harness />)

    const ceiling = screen.getByRole("slider", { name: "Ceiling" })
    ceiling.focus()
    await user.keyboard("{ArrowDown}")
    expect(probe().limiterCeilingDb).toBeCloseTo(
      DEFAULT_MASTER_BUS.limiterCeilingDb - 0.1
    )
  })
})

describe("MasterBusPanel limiter-active indicator (US-19.5)", () => {
  it("reads inactive when the limiter node is absent (playback hasn't started)", () => {
    stubRaf()
    render(<Harness />)
    expect(screen.getByTestId("limiter-active-indicator")).toHaveAttribute(
      "data-active",
      "false"
    )
  })

  it("goes active once the live limiter node reports gain reduction", () => {
    const raf = stubRaf()
    const limiter = { current: { reduction: -6 } as DynamicsCompressorNode }
    render(<Harness limiter={limiter} />)
    expect(screen.getByTestId("limiter-active-indicator")).toHaveAttribute(
      "data-active",
      "false"
    )

    act(() => raf.tick(16))
    expect(screen.getByTestId("limiter-active-indicator")).toHaveAttribute(
      "data-active",
      "true"
    )
  })

  it("goes back to inactive once gain reduction returns to zero", () => {
    const raf = stubRaf()
    const limiter = { current: { reduction: -6 } as DynamicsCompressorNode }
    render(<Harness limiter={limiter} />)
    act(() => raf.tick(16))
    expect(screen.getByTestId("limiter-active-indicator")).toHaveAttribute(
      "data-active",
      "true"
    )

    limiter.current = { reduction: 0 } as DynamicsCompressorNode
    act(() => raf.tick(32))
    expect(screen.getByTestId("limiter-active-indicator")).toHaveAttribute(
      "data-active",
      "false"
    )
  })
})

describe("MasterBusPanel Send to Mastering (US-19.6)", () => {
  it("offers a free user the upgrade instead of bouncing the mix (#809)", async () => {
    isFreeTier = true
    stubRaf()
    render(<Harness withTrack />)

    await userEvent.click(
      screen.getByRole("button", { name: /send to mastering/i })
    )

    expect(await screen.findByTestId("upgrade-modal")).toHaveTextContent(
      "Studio editing is a Pro feature"
    )
    expect(exportMixdown).not.toHaveBeenCalled()
  })

  it("renders a Send to Mastering button", () => {
    stubRaf()
    render(<Harness withTrack />)
    expect(
      screen.getByRole("button", { name: /send to mastering/i })
    ).toBeInTheDocument()
  })

  it("runs a WAV mixdown of the arrangement on click", async () => {
    stubRaf()
    const user = userEvent.setup()
    render(<Harness withTrack />)
    await user.click(screen.getByRole("button", { name: /send to mastering/i }))
    expect(exportMixdown).toHaveBeenCalledOnce()
    const [body, token] = exportMixdown.mock.calls[0]
    expect(token).toBe("tok")
    expect(body.format).toBe("wav")
    expect(body.workspace_id).toBe("w1")
    expect(body.tracks).toHaveLength(1)
  })

  it("disables the button with no content to bounce", () => {
    stubRaf()
    render(<Harness />)
    expect(
      screen.getByRole("button", { name: /send to mastering/i })
    ).toBeDisabled()
  })

  it("navigates to the mastering page with the new clip once the mixdown completes", () => {
    stubRaf()
    render(<Harness withTrack />)
    act(() => capturedOnComplete?.("mix1"))
    expect(push).toHaveBeenCalledWith("/release?tab=mastering&clip=mix1")
  })

  it("shows inline progress while the mixdown runs", () => {
    hookState = { phase: "polling", progress: "Mixing" }
    stubRaf()
    render(<Harness withTrack />)
    expect(screen.getByRole("status")).toHaveTextContent("Mixing")
  })
})
