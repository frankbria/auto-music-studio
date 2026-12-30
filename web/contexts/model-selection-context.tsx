"use client"

import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react"

import { useAuth } from "@/hooks/use-auth"
import {
  DEFAULT_MODEL_KEY,
  fetchModels,
  soundModelKey,
  usableModelKey,
  type ModelInfo,
} from "@/lib/models"
import { fetchCurrentProfile } from "@/lib/profile-request"
import { hasTier, toTier } from "@/lib/tiers"

// Session-scoped model selection (US-16.4). Mounted at the Create page so the
// chosen model persists across the Simple/Advanced/Sounds tabs (the selector
// lives outside the Tabs, so its state survives tab switches). Deliberately NOT
// persisted to localStorage — the requirement is "within the same session".

type ModelSelectionValue = {
  models: ModelInfo[]
  selectedModel: string
  /** The model a sound is made with: the selected one, unless that makes songs only (ACE Music). */
  soundModel: string
  setSelectedModel: (key: string) => void
  /** Subscription tier of the current user ("free" until the profile loads). */
  subscriptionTier: string
  isLoading: boolean
}

const ModelSelectionContext = createContext<ModelSelectionValue | null>(null)

export function ModelSelectionProvider({ children }: { children: ReactNode }) {
  const { accessToken, isLoading: authLoading } = useAuth()
  const [models, setModels] = useState<ModelInfo[]>([])
  const [selectedModel, setSelectedModelState] =
    useState<string>(DEFAULT_MODEL_KEY)
  const [subscriptionTier, setSubscriptionTier] = useState("free")
  // Two independent fetches gate readiness: the public models list and the
  // profile (which seeds the saved default). isLoading stays true until BOTH
  // settle so a user with a saved default can't submit "base" in the window
  // before the profile arrives — consumers disable submission while loading.
  const [modelsLoading, setModelsLoading] = useState(true)
  const [seedResolved, setSeedResolved] = useState(false)
  // Once the user picks a model, a late-arriving profile default must not clobber
  // their choice — this guards the default-seeding effect.
  const userTouched = useRef(false)

  const setSelectedModel = (key: string) => {
    userTouched.current = true
    setSelectedModelState(key)
  }

  // Fetch the public models list once on mount.
  useEffect(() => {
    let active = true
    fetchModels()
      .then((list) => {
        if (active) setModels(list)
      })
      .catch(() => {
        // Leave models empty; the selector renders a graceful empty state.
      })
      .finally(() => {
        if (active) setModelsLoading(false)
      })
    return () => {
      active = false
    }
  }, [])

  // Seed the initial selection from the user's saved default_model (and read
  // their tier for Pro-lock display). Skipped if the user already picked one.
  // The no-token case is handled in the isLoading derivation below (no seeding
  // to wait for), so this effect only runs the authenticated fetch.
  //
  // Keyed on token *presence*, not identity: the access token now rotates
  // mid-session (auth refresh-ahead, #285), and this seed only needs to run once
  // per session — re-fetching /me on every rotation is wasted work. The current
  // token is read from a ref so a rotation doesn't retrigger, while the initial
  // null→token transition still seeds. seedResolved/userTouched are deliberately
  // never reset, so a rotation can't reopen the window that clobbers a user pick.
  const hasToken = accessToken !== null
  // Latest token in a ref (updated in an effect, not during render) so the seed
  // effect reads it without a `accessToken` dep — a rotation updates the ref but
  // doesn't retrigger the /me fetch.
  const tokenRef = useRef(accessToken)
  useEffect(() => {
    tokenRef.current = accessToken
  }, [accessToken])
  useEffect(() => {
    if (authLoading || !tokenRef.current) return
    let active = true
    // The shared request is bounded (see profile-request): isLoading is gated on
    // seedResolved (set in .finally), so a hung profile request would otherwise
    // leave the Create buttons permanently disabled. On abort or a non-OK
    // status, .catch keeps the default model/free tier and .finally still
    // resolves the seed. Shared with useSubscriptionTier (#402), so the
    // workspace panel on the same page does not fetch the profile a second time.
    fetchCurrentProfile(tokenRef.current)
      .then((profile) => {
        if (!active) return
        setSubscriptionTier(profile.subscription_tier)
        if (!userTouched.current && profile.default_model) {
          setSelectedModelState(profile.default_model)
        }
      })
      .catch(() => {
        // No profile → keep the fallback default and "free" tier.
      })
      .finally(() => {
        if (active) setSeedResolved(true)
      })
    return () => {
      active = false
    }
  }, [hasToken, authLoading])

  // Loading until the models list settles and — when there's a user whose saved
  // default could still arrive — the profile seed resolves. With no token (auth
  // settled) there's no default to wait for, so only the models gate applies.
  const isLoading =
    authLoading || modelsLoading || (!!accessToken && !seedResolved)

  // The API refuses a Pro model on a free account (#807), and, where RunPod runs the songs, a model it hasn't
  // loaded. A saved default or the standard default can be either, so create with a model this account can use.
  const isPro = hasTier(toTier(subscriptionTier), "pro")
  const usableModel = usableModelKey(models, selectedModel, isPro)
  const soundModel = soundModelKey(models, usableModel, isPro)

  return (
    <ModelSelectionContext.Provider
      value={{
        models,
        selectedModel: usableModel,
        soundModel,
        setSelectedModel,
        subscriptionTier,
        isLoading,
      }}
    >
      {children}
    </ModelSelectionContext.Provider>
  )
}

/** Access the model selection context. Throws if used outside the provider. */
/**
 * What one creation with the selected model costs, when the model has its own price (ACE Music); null otherwise, or
 * outside a provider, where the standard price applies.
 */
export function useSelectedModelCredits(): number | null {
  const ctx = useContext(ModelSelectionContext)
  const model = ctx?.models.find((m) => m.key === ctx.selectedModel)
  return model?.credits ?? null
}

export function useModelSelection(): ModelSelectionValue {
  const ctx = useContext(ModelSelectionContext)
  if (!ctx)
    throw new Error(
      "useModelSelection must be used within a ModelSelectionProvider"
    )
  return ctx
}
