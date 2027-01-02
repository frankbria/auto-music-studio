import { readFile } from "node:fs/promises"
import path from "node:path"

// The one place for what the Terms and Privacy Policy say about who runs this site (#805). Set in the deployment's
// environment and read per request, so the owner can change a value without a rebuild.
const VALUES: Record<string, () => string | undefined> = {
  OPERATOR_LEGAL_NAME: () =>
    process.env.LEGAL_OPERATOR_NAME?.trim() || "Auto Music Studio",
  POSTAL_ADDRESS: () =>
    process.env.LEGAL_POSTAL_ADDRESS?.split(";")
      .map((line) => line.trim())
      .filter(Boolean)
      .join("\n"),
  CONTACT_EMAIL: () => process.env.LEGAL_CONTACT_EMAIL?.trim(),
  GOVERNING_LAW: () => process.env.LEGAL_GOVERNING_LAW?.trim(),
  EFFECTIVE_DATE: () => process.env.LEGAL_EFFECTIVE_DATE?.trim(),
}

/** Fills `{{NAME}}` placeholders. A value nobody has set shows as "[to be confirmed]", never as a gap. */
export function fillPlaceholders(text: string): string {
  return text.replace(
    /\{\{(\w+)\}\}/g,
    (_, name: string) => VALUES[name]?.() || "[to be confirmed]"
  )
}

export async function legalDocument(name: "terms" | "privacy") {
  const file = path.join(process.cwd(), "content", "legal", `${name}.md`)
  return fillPlaceholders(await readFile(file, "utf8"))
}
