"use client"

import { useEffect } from "react"

import { captureSignupSource } from "@/lib/signup-source"

/** Keeps the source of the link a visitor arrived by (lib/signup-source). Renders nothing. */
export function SignupSourceCapture() {
  useEffect(() => captureSignupSource(), [])
  return null
}
