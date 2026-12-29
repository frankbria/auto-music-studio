import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { ModelSelector } from "@/components/create/ModelSelector"
import type { ModelInfo } from "@/lib/models"

const setSelectedModel = vi.fn()
let ctx: {
  models: ModelInfo[]
  selectedModel: string
  setSelectedModel: typeof setSelectedModel
  subscriptionTier: string
  isLoading: boolean
}

vi.mock("@/contexts/model-selection-context", () => ({
  useModelSelection: () => ctx,
}))

const MODELS: ModelInfo[] = [
  {
    key: "base",
    display_name: "Standard Model",
    category: "Standard",
    description: "Balanced quality/speed",
    pro_only: false,
    vram: "~2.4GB",
    steps: "32-64",
    dit_size: "2B",
  },
  {
    key: "xl-base",
    display_name: "Latest Model (XL)",
    category: "XL",
    description: "Highest quality",
    pro_only: true,
    vram: "~8GB",
    steps: "32-64",
    dit_size: "4B",
  },
]

function setCtx(overrides: Partial<typeof ctx> = {}) {
  ctx = {
    models: MODELS,
    selectedModel: "base",
    setSelectedModel,
    subscriptionTier: "free",
    isLoading: false,
    ...overrides,
  }
}

afterEach(() => {
  vi.clearAllMocks()
})

describe("ModelSelector", () => {
  it("shows the selected model's display name on the trigger", () => {
    setCtx({ selectedModel: "xl-base" })
    render(<ModelSelector />)
    expect(screen.getByTestId("model-selector-trigger")).toHaveTextContent(
      "Latest Model (XL)"
    )
  })

  it("lists models with a Pro badge on pro-only options", async () => {
    setCtx()
    const user = userEvent.setup()
    render(<ModelSelector />)

    await user.click(screen.getByTestId("model-selector-trigger"))
    expect(screen.getByTestId("model-option-base")).toBeInTheDocument()
    const pro = screen.getByTestId("model-option-xl-base")
    expect(pro).toHaveTextContent("Pro")
  })

  it.each([
    ["free", true],
    ["pro", false],
    ["enterprise", false],
    ["platinum", true],
  ])("locks Pro models for a %s tier: %s (#695)", async (tier, locked) => {
    setCtx({ subscriptionTier: tier })
    const user = userEvent.setup()
    render(<ModelSelector />)

    await user.click(screen.getByTestId("model-selector-trigger"))
    const lockIcon = screen
      .getByTestId("model-option-xl-base")
      .querySelector('[data-icon="inline-start"]')
    expect(lockIcon !== null).toBe(locked)
  })

  it("offers a free user the upgrade instead of selecting a locked model (#807)", async () => {
    setCtx()
    const user = userEvent.setup()
    render(<ModelSelector />)

    await user.click(screen.getByTestId("model-selector-trigger"))
    await user.click(screen.getByTestId("model-option-xl-base"))

    expect(await screen.findByTestId("upgrade-modal")).toHaveTextContent(
      "The XL model family is a Pro feature"
    )
    expect(setSelectedModel).not.toHaveBeenCalled()
  })

  it("names ACE Music, not the XL models, when a free user picks it", async () => {
    setCtx({
      models: [
        ...MODELS,
        {
          key: "ace-music-v1.1",
          display_name: "ACE Music v1.1 Preview",
          category: "ACE Music",
          description: "ACE Music's hosted model",
          pro_only: true,
          capability: "ace_music",
          credits: 3,
          vram: "hosted",
          steps: "hosted",
          dit_size: "hosted",
        },
      ],
    })
    const user = userEvent.setup()
    render(<ModelSelector />)

    await user.click(screen.getByTestId("model-selector-trigger"))
    await user.click(screen.getByTestId("model-option-ace-music-v1.1"))

    const modal = await screen.findByTestId("upgrade-modal")
    expect(modal).toHaveTextContent("ACE Music is a Pro feature")
    expect(modal).toHaveTextContent(
      "Upgrade to a paid plan to create with ACE Music v1.1 Preview."
    )
    expect(setSelectedModel).not.toHaveBeenCalled()
  })

  it("selecting a model calls setSelectedModel with its key", async () => {
    setCtx({ subscriptionTier: "pro" })
    const user = userEvent.setup()
    render(<ModelSelector />)

    await user.click(screen.getByTestId("model-selector-trigger"))
    await user.click(screen.getByTestId("model-option-xl-base"))
    expect(setSelectedModel).toHaveBeenCalledWith("xl-base")
  })

  it("shows a model the engine can't run as coming soon and won't select it", async () => {
    const models = MODELS.map((m) =>
      m.key === "xl-base" ? { ...m, available: false } : m
    )
    setCtx({ models, subscriptionTier: "pro" })
    const user = userEvent.setup()
    render(<ModelSelector />)

    await user.click(screen.getByTestId("model-selector-trigger"))
    const option = screen.getByTestId("model-option-xl-base")
    expect(option).toHaveTextContent("Coming soon")
    expect(option).not.toHaveTextContent("Pro")
    expect(option).toHaveAttribute("aria-disabled", "true")
    await user.click(option)
    expect(setSelectedModel).not.toHaveBeenCalled()
    expect(screen.getByTestId("model-option-base")).not.toHaveTextContent(
      "Coming soon"
    )
  })

  it("renders an empty state when no models are available", async () => {
    setCtx({ models: [] })
    const user = userEvent.setup()
    render(<ModelSelector />)

    await user.click(screen.getByTestId("model-selector-trigger"))
    expect(screen.getByText(/no models available/i)).toBeInTheDocument()
  })
})
