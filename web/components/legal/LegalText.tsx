import { Fragment, type ReactNode } from "react"

/** Bold text and email addresses. */
function inline(text: string): ReactNode[] {
  return text
    .split(/(\*\*[^*]+\*\*|[\w.+-]+@[\w-]+(?:\.[\w-]+)+)/)
    .map((part, i) => {
      if (i % 2 === 0) return <Fragment key={i}>{part}</Fragment>
      if (part.startsWith("**"))
        return <strong key={i}>{part.slice(2, -2)}</strong>
      return (
        <a key={i} href={`mailto:${part}`} className="underline">
          {part}
        </a>
      )
    })
}

/**
 * Renders the Markdown the legal documents use: `#` and `##` headings, `-` lists, `**bold**`, one-line `_notes_` and
 * paragraphs written on one line each.
 */
export function LegalText({ source }: { source: string }) {
  const blocks: ReactNode[] = []
  let items: ReactNode[] = []
  const endList = () => {
    if (items.length)
      blocks.push(
        <ul key={blocks.length} className="flex list-disc flex-col gap-2 pl-5">
          {items}
        </ul>
      )
    items = []
  }

  for (const line of source.split("\n")) {
    if (line.startsWith("- ")) {
      items.push(<li key={items.length}>{inline(line.slice(2))}</li>)
      continue
    }
    endList()
    const key = blocks.length
    if (line.startsWith("## ")) {
      blocks.push(
        <h2 key={key} className="mt-4 text-lg font-medium">
          {line.slice(3)}
        </h2>
      )
    } else if (line.startsWith("# ")) {
      blocks.push(
        <h1 key={key} className="text-2xl font-semibold">
          {line.slice(2)}
        </h1>
      )
    } else if (/^_.+_$/.test(line)) {
      blocks.push(
        <p key={key} className="text-sm text-muted-foreground">
          {line.slice(1, -1)}
        </p>
      )
    } else if (line.trim()) {
      blocks.push(<p key={key}>{inline(line)}</p>)
    }
  }
  endList()
  return <>{blocks}</>
}
