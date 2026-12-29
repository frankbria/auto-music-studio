"use client"

import { useEffect, useSyncExternalStore } from "react"

import {
  getEditingModes,
  getServerEditingModes,
  loadEditingModes,
  subscribeToEditingModes,
} from "@/lib/coming-soon"

/**
 * The editing modes switched on, re-rendering the caller when the list arrives. Components that ask
 * `isSongActionComingSoon` about an editing tool call this first. Kept apart from `lib/coming-soon`, which Server
 * Components import for its plain constants and can't take React's client hooks.
 */
export function useEditingModes(): ReadonlySet<string> {
  useEffect(loadEditingModes, [])
  return useSyncExternalStore(
    subscribeToEditingModes,
    getEditingModes,
    getServerEditingModes
  )
}
