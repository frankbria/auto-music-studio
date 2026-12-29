/**
 * Which link brought a new account, for the owner's own report. Nothing is stored in the browser for it: the link's
 * `utm_source`, `utm_medium` and `utm_campaign` ride in the URL and in the return path sign-in already carries, and
 * the sign-in request sends them as `source` (`source|medium|campaign`). Nothing is sent to an advertiser.
 */
const UTM_KEYS = ["utm_source", "utm_medium", "utm_campaign"] as const
const VALUE = /^[a-z0-9._-]{1,64}$/

function clean(value: string | null): string | null {
  const v = value?.trim().toLowerCase().replace(/\s+/g, "-") ?? ""
  return VALUE.test(v) ? v : null
}

/** The source a query string names, or null when it names no usable one. */
export function sourceFromQuery(search: string): string | null {
  const params = new URLSearchParams(search)
  const source = clean(params.get("utm_source"))
  if (!source) return null
  const medium = clean(params.get("utm_medium")) ?? ""
  const campaign = clean(params.get("utm_campaign")) ?? ""
  return [source, medium, campaign].join("|").replace(/\|+$/, "")
}

/** The source named in a return path's query (`/create?prompt=…&utm_source=…`), or null. */
export function sourceFromPath(path: string | null | undefined): string | null {
  if (!path) return null
  const q = path.indexOf("?")
  return q === -1 ? null : sourceFromQuery(path.slice(q).split("#")[0])
}

/** Just the ad tags of a query string, to carry on to the next page. */
export function utmParams(search: string): [string, string][] {
  const params = new URLSearchParams(search)
  return UTM_KEYS.flatMap((key) => {
    const value = params.get(key)
    return value ? [[key, value] as [string, string]] : []
  })
}

/** `href` with the ad tags of `search` added, so they reach sign-in. */
export function withUtm(href: string, search: string): string {
  const tags = utmParams(search)
  if (tags.length === 0) return href
  const query = new URLSearchParams(tags).toString()
  return `${href}${href.includes("?") ? "&" : "?"}${query}`
}

/** A value as the API accepts it, so only a well-formed one is sent on. */
export function isSourceValue(value: unknown): value is string {
  if (typeof value !== "string" || value.length > 200) return false
  const parts = value.split("|")
  return (
    parts.length <= 3 &&
    VALUE.test(parts[0]) &&
    parts.slice(1).every((p) => p === "" || VALUE.test(p))
  )
}
