"use client"

import { useEffect, useState } from "react"

import { Button } from "@/components/ui/button"

export type SourceRow = {
  source: string
  medium: string | null
  campaign: string | null
  signups: number
  made_a_song: number
  paid: number
}

const WINDOWS = [7, 30, 90] as const

export async function fetchSignupSources(
  days: number,
  token: string
): Promise<SourceRow[]> {
  const res = await fetch(`/api/admin/reports/signup-sources?days=${days}`, {
    headers: { authorization: `Bearer ${token}`, accept: "application/json" },
  })
  if (!res.ok) throw new Error(`Request failed (${res.status})`)
  return ((await res.json()) as { rows: SourceRow[] }).rows
}

function share(part: number, whole: number) {
  return whole ? `${Math.round((part / whole) * 100)}%` : "–"
}

/** Accounts opened lately, by the link that brought them: how many made a song and how many paid. */
export function SignupSourcesReport({ token }: { token: string }) {
  const [days, setDays] = useState<number>(30)
  // Kept with the period it was loaded for, so a new period reads as loading until its rows come.
  const [loaded, setLoaded] = useState<{
    days: number
    rows: SourceRow[] | "failed"
  } | null>(null)
  const rows = loaded?.days === days ? loaded.rows : null

  useEffect(() => {
    let active = true
    fetchSignupSources(days, token).then(
      (r) => active && setLoaded({ days, rows: r }),
      () => active && setLoaded({ days, rows: "failed" })
    )
    return () => {
      active = false
    }
  }, [days, token])

  return (
    <div className="flex flex-col gap-4">
      <div role="group" aria-label="Period" className="flex gap-2">
        {WINDOWS.map((w) => (
          <Button
            key={w}
            type="button"
            size="sm"
            variant={w === days ? "default" : "outline"}
            aria-pressed={w === days}
            onClick={() => setDays(w)}
          >
            {w} days
          </Button>
        ))}
      </div>
      {rows === null && (
        <p className="text-sm text-muted-foreground">Loading...</p>
      )}
      {rows === "failed" && (
        <p role="alert" className="text-sm text-destructive">
          Couldn&apos;t load the report.
        </p>
      )}
      {Array.isArray(rows) && rows.length === 0 && (
        <p className="text-sm text-muted-foreground">
          No accounts were opened in this period.
        </p>
      )}
      {Array.isArray(rows) && rows.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-border">
                <th scope="col" className="py-2 pr-3 font-medium">
                  Source
                </th>
                <th scope="col" className="py-2 pr-3 font-medium">
                  Medium
                </th>
                <th scope="col" className="py-2 pr-3 font-medium">
                  Campaign
                </th>
                <th scope="col" className="py-2 pr-3 text-right font-medium">
                  Sign-ups
                </th>
                <th scope="col" className="py-2 pr-3 text-right font-medium">
                  Made a song
                </th>
                <th scope="col" className="py-2 text-right font-medium">
                  Paid
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr
                  key={`${r.source}|${r.medium}|${r.campaign}`}
                  className="border-b border-border"
                >
                  <td className="py-2 pr-3">{r.source}</td>
                  <td className="py-2 pr-3">{r.medium ?? "–"}</td>
                  <td className="py-2 pr-3">{r.campaign ?? "–"}</td>
                  <td className="py-2 pr-3 text-right tabular-nums">
                    {r.signups}
                  </td>
                  <td className="py-2 pr-3 text-right tabular-nums">
                    {r.made_a_song} ({share(r.made_a_song, r.signups)})
                  </td>
                  <td className="py-2 text-right tabular-nums">
                    {r.paid} ({share(r.paid, r.signups)})
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
