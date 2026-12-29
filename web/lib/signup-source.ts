/**
 * Which link brought a visitor, kept first-party so the owner can see which links bring sign-ups. The first link
 * that names a source (`utm_source`, with `utm_medium` and `utm_campaign` if given) is kept for 30 days in the
 * cookie below; signing up records it on the new account. Nothing is sent to an advertiser.
 */
export const SIGNUP_SOURCE_COOKIE = "ams_src"

const MAX_AGE_SECONDS = 30 * 24 * 60 * 60
const VALUE = /^[a-z0-9._-]{1,64}$/

function clean(value: string | null): string | null {
  const v = value?.trim().toLowerCase().replace(/\s+/g, "-") ?? ""
  return VALUE.test(v) ? v : null
}

/** The cookie value for a page's query string (`source|medium|campaign`), or null when it names no usable source. */
export function sourceFromQuery(search: string): string | null {
  const params = new URLSearchParams(search)
  const source = clean(params.get("utm_source"))
  if (!source) return null
  const medium = clean(params.get("utm_medium")) ?? ""
  const campaign = clean(params.get("utm_campaign")) ?? ""
  return [source, medium, campaign].join("|").replace(/\|+$/, "")
}

/** A kept value as the API accepts it, so only a well-formed one is forwarded. */
export function isSourceValue(value: string | undefined): value is string {
  if (!value || value.length > 200) return false
  const parts = value.split("|")
  return (
    parts.length <= 3 &&
    VALUE.test(parts[0]) &&
    parts.slice(1).every((p) => p === "" || VALUE.test(p))
  )
}

/** In the browser: keep this page's source unless an earlier link's is already kept (the first link counts). */
export function captureSignupSource(): void {
  if (
    document.cookie
      .split("; ")
      .some((c) => c.startsWith(`${SIGNUP_SOURCE_COOKIE}=`))
  )
    return
  const value = sourceFromQuery(window.location.search)
  if (!value) return
  const secure = window.location.protocol === "https:" ? "; Secure" : ""
  document.cookie = `${SIGNUP_SOURCE_COOKIE}=${value}; Path=/; Max-Age=${MAX_AGE_SECONDS}; SameSite=Lax${secure}`
}
