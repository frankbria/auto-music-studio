"use client"

import { useState } from "react"
import { HugeiconsIcon } from "@hugeicons/react"
import { ArrowDown01Icon, LockIcon } from "@hugeicons/core-free-icons"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { UpgradeModal } from "@/components/upgrade/UpgradeModal"
import { useModelSelection } from "@/contexts/model-selection-context"
import { COMING_SOON_LABEL } from "@/lib/coming-soon"
import { groupByCategory, isModelAvailable } from "@/lib/models"
import { hasTier, lockedFeature, toTier } from "@/lib/tiers"

/**
 * Model/version selector (US-16.4). A badge-style dropdown showing the current
 * model, with options grouped by category. Pro-only models display a Pro badge
 * and, for free-tier users, a lock: choosing one opens the upgrade prompt and
 * keeps the current model (#807; the API refuses them too). A model the engine can't run yet (the API's
 * `available`) shows "Coming soon" and can't be picked. Rendered once above the creation tabs so the
 * choice persists as the user switches between Simple, Advanced, and Sounds.
 */
export function ModelSelector() {
  const {
    models,
    selectedModel,
    setSelectedModel,
    subscriptionTier,
    isLoading,
  } = useModelSelection()
  // Until the profile loads the tier reads "free", so a paying user must not be told to upgrade yet.
  const isFreeTier = !isLoading && !hasTier(toTier(subscriptionTier), "pro")

  // The capability of the locked model last chosen, so the upgrade prompt names it (XL or ACE Music).
  const [upgradeFor, setUpgradeFor] = useState<string | null>(null)

  const current = models.find((m) => m.key === selectedModel)
  const triggerLabel = current?.display_name ?? "Select model"

  return (
    <>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            aria-label={`Select model: ${triggerLabel}`}
            data-testid="model-selector-trigger"
          >
            {triggerLabel}
            <HugeiconsIcon icon={ArrowDown01Icon} data-icon="inline-end" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-72">
          {models.length === 0 ? (
            <DropdownMenuItem disabled>No models available</DropdownMenuItem>
          ) : (
            groupByCategory(models).map(([category, group], groupIndex) => (
              <div key={category}>
                {groupIndex > 0 && <DropdownMenuSeparator />}
                <DropdownMenuLabel>{category}</DropdownMenuLabel>
                {group.map((model) => {
                  const comingSoon = !isModelAvailable(model)
                  const locked = model.pro_only && isFreeTier
                  return (
                    <DropdownMenuItem
                      key={model.key}
                      disabled={comingSoon}
                      onSelect={() =>
                        locked
                          ? setUpgradeFor(model.capability ?? "xl_models")
                          : setSelectedModel(model.key)
                      }
                      className="flex flex-col items-start gap-0.5"
                      data-testid={`model-option-${model.key}`}
                      data-selected={model.key === selectedModel}
                    >
                      <div className="flex w-full items-center gap-2">
                        <span className="font-medium">
                          {model.display_name}
                        </span>
                        {comingSoon ? (
                          <Badge variant="outline" className="ml-auto">
                            {COMING_SOON_LABEL}
                          </Badge>
                        ) : model.pro_only && (
                          <Badge variant="secondary" className="ml-auto">
                            {locked && (
                              <HugeiconsIcon
                                icon={LockIcon}
                                data-icon="inline-start"
                              />
                            )}
                            Pro
                          </Badge>
                        )}
                      </div>
                      <span className="line-clamp-1 text-xs text-muted-foreground">
                        {model.description}
                      </span>
                    </DropdownMenuItem>
                  )
                })}
              </div>
            ))
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      <UpgradeModal
        feature={lockedFeature(upgradeFor ?? "xl_models")}
        open={upgradeFor !== null}
        onOpenChange={(open) => {
          if (!open) setUpgradeFor(null)
        }}
      />
    </>
  )
}
