// Model registry types + client for the creation-mode model selector (US-16.4).
// Mirrors the backend ModelInfo schema (src/acemusic/api/routers/models.py).
// The list is public, so fetchModels() goes through the unauthenticated BFF
// proxy at /api/models.

/** One selectable model variant, as returned by GET /api/v1/models. */
export type ModelInfo = {
  key: string
  display_name: string
  category: string
  description: string
  pro_only: boolean
  /** The plan capability a locked model needs (xl_models, ace_music), for the upgrade prompt. */
  capability?: string | null
  /** What one request with this model costs, when it differs from the standard song price (ACE Music). */
  credits?: number | null
  /**
   * Whether the engine can run it. Where RunPod is the preferred engine, only the models it has loaded are
   * (`ACEMUSIC_API_RUNPOD_MODELS`); the rest show as coming soon. Absent from an older API, which means yes.
   */
  available?: boolean
  vram: string
  steps: string
  dit_size: string
}

/** The fallback selection when a user has no saved default model preference. */
export const DEFAULT_MODEL_KEY = "base"

/** Whether the engine can run `model` now. */
export function isModelAvailable(model: ModelInfo): boolean {
  return model.available !== false
}

/**
 * The model to create with when `selected` can't be used: an engine that can't run it, or a Pro model on a free
 * account. Prefers the standard default, then the first model this account can use. `selected` itself when it can
 * be used, or when the list hasn't loaded yet.
 */
export function usableModelKey(
  models: ModelInfo[],
  selected: string,
  isPro: boolean
): string {
  const canUse = (m: ModelInfo) => isModelAvailable(m) && (isPro || !m.pro_only)
  const current = models.find((m) => m.key === selected)
  // Kept while the list hasn't loaded. A loaded list without the saved key (a model since hidden, such as ACE Music
  // while it is off) falls back like a model that can't be used, so forms never send a key the menu doesn't show.
  if (models.length === 0 || (current && canUse(current))) return selected
  const fallback =
    models.find((m) => m.key === DEFAULT_MODEL_KEY && canUse(m)) ??
    models.find(canUse)
  return fallback?.key ?? selected
}

/** Fetch the available models through the same-origin BFF proxy. */
export async function fetchModels(): Promise<ModelInfo[]> {
  const res = await fetch("/api/models", {
    headers: { accept: "application/json" },
  })
  if (!res.ok) throw new Error("Failed to load models")
  const body = (await res.json()) as { models?: ModelInfo[] }
  return body.models ?? []
}

/** Group models by category, preserving first-seen category order. */
export function groupByCategory(models: ModelInfo[]): [string, ModelInfo[]][] {
  const groups = new Map<string, ModelInfo[]>()
  for (const m of models) {
    const list = groups.get(m.category)
    if (list) list.push(m)
    else groups.set(m.category, [m])
  }
  return [...groups.entries()]
}
