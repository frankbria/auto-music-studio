import { FeaturedSongs } from "@/components/explore/FeaturedSongs"
import { AdTagFields, AdTagLink } from "@/components/home/AdTags"
import { SignInLink } from "@/components/layout/SignInLink"
import { SiteFooter } from "@/components/layout/SiteFooter"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { COMING_SOON_LABEL } from "@/lib/coming-soon"
import { fetchLiveTools } from "@/lib/live-tools"

/** The page is rebuilt at most once a minute, so a tool the API switches on or off reaches it as it reaches the menus. */
export const revalidate = 60

const steps = [
  {
    title: "Describe it",
    text: "Type a style and a mood, or paste your own lyrics.",
  },
  {
    title: "Hear two versions",
    text: "Each song comes back in two versions, usually in about a minute.",
  },
  {
    title: "Download it and use it",
    text: "MP3 on Free, WAV or FLAC on Pro. The song is yours.",
  },
]

/** `needs`: the API's names for what the card promises; it shows "Coming soon" until the API lists every one. */
type Tool = { title: string; text: string; pro?: boolean; needs?: string[] }

const tools: Tool[] = [
  {
    title: "Make a song from a sentence",
    text: "Describe a style and a mood, add lyrics if you have them, and get full songs back.",
  },
  {
    title: "Trim it and change its speed",
    text: "Cut a song to length or speed it up and slow it down, from its page.",
  },
  {
    title: "Download it",
    text: "MP3 on every plan, with no download limits. Lossless WAV and FLAC on Pro.",
  },
  {
    title: "Master it",
    pro: true,
    text: "Remaster a song to a professional loudness target in one click.",
  },
  {
    title: "Mix it in the Studio",
    pro: true,
    text: "Arrange songs on tracks and export the mix.",
  },
  {
    title: "Share it",
    text: "Publish a song for others to hear, and explore what everyone else made.",
  },
  {
    title: "Rework it",
    needs: ["extend", "cover", "remix", "repaint"],
    text: "Extend a song, cover it in another style, remix it or repaint a section.",
  },
  {
    title: "Stems",
    pro: true,
    needs: ["stems"],
    text: "Split a song into vocals, drums, bass and other for your own editor.",
  },
]

const yes = { mark: "✓", label: "Yes" }
const no = { mark: "✗", label: "No" }
const notCompared = { mark: "–", label: "Not compared" }

type Cell = { mark?: string; label?: string; text?: string }

const comparison: { row: string; ours: Cell; suno: Cell; mozart: Cell }[] = [
  {
    row: "Free plan",
    ours: { text: "10 songs a month, 2 versions each" },
    suno: { text: "50 credits a day" },
    mozart: { text: "60 credits a day" },
  },
  {
    row: "Download songs on the free plan",
    ours: { ...yes, text: "MP3" },
    suno: no,
    mozart: notCompared,
  },
  {
    row: "Commercial use on the free plan",
    ours: yes,
    suno: no,
    mozart: no,
  },
  {
    row: "No monthly download limit on paid plans",
    ours: yes,
    suno: { ...no, text: "20, 60 or 120 a month" },
    mozart: yes,
  },
  {
    row: "Buy extra credits without a subscription",
    ours: yes,
    suno: no,
    mozart: no,
  },
  {
    row: "Lowest paid plan",
    ours: { text: "24 USD a month" },
    suno: { text: "10 USD a month" },
    mozart: { text: "From 6 USD a month billed yearly (10 USD monthly)" },
  },
]

const faq = [
  {
    q: "Who owns the songs I make?",
    a: "You do, subject to our Terms and the rights of others (Terms, section 4).",
  },
  {
    q: "Can I use them commercially, on YouTube or in a game?",
    a: "Yes, on every plan, including Free (Terms, section 4).",
  },
  {
    q: "What does the Free plan include?",
    a: "10 songs a month, each in 2 versions, with MP3 download and no card. Your free credits start with your first creation and renew each month while you keep using your account.",
  },
  {
    q: "What makes the music?",
    a: "ACE-Step 1.5, an open-source music model published under the MIT licence (Terms, section 2).",
  },
  {
    q: "Can a song sound like an existing one?",
    a: "It may: AI output can resemble existing works (Terms, section 2). Using it to infringe anyone's rights isn't allowed (Terms, section 5).",
  },
  {
    q: "What happens if a song fails?",
    a: "A song that fails on our side gives its credits back automatically.",
  },
]

function CellView({ cell, inline = false }: { cell: Cell; inline?: boolean }) {
  return (
    <span
      className={inline ? "flex items-baseline gap-2" : "flex flex-col gap-0.5"}
    >
      {cell.mark && (
        <span aria-label={cell.label} className="text-base font-semibold">
          {cell.mark}
        </span>
      )}
      {cell.text && <span className="text-muted-foreground">{cell.text}</span>}
    </span>
  )
}

export default async function HomePage() {
  const live = await fetchLiveTools()
  return (
    <div className="flex min-h-full flex-col">
      <section
        aria-labelledby="hero-title"
        className="relative overflow-hidden bg-[#14121f] px-6 pt-6 pb-10 text-white md:pt-10 md:pb-16"
      >
        <div
          aria-hidden
          className="pointer-events-none absolute inset-0 bg-[radial-gradient(60%_80%_at_80%_0%,rgba(255,61,129,0.45),transparent_70%),radial-gradient(50%_60%_at_0%_100%,rgba(124,92,255,0.35),transparent_70%)]"
        />
        <div className="relative mx-auto flex max-w-3xl flex-col gap-6">
          {/* The outline button sets a light background but no text colour: give it the page's, not the hero's white. */}
          <div className="flex justify-end text-foreground">
            <SignInLink />
          </div>
          <h1
            id="hero-title"
            className="text-4xl leading-[1.05] font-bold tracking-tight md:text-6xl"
          >
            Original music you own. Make your first song free.
          </h1>
          <p className="text-lg leading-relaxed text-white/80 md:text-xl">
            Describe a song and get two versions in about a minute. Download it,
            use it in your videos, podcasts and games, and keep it.
          </p>
          <form
            action="/create"
            method="get"
            className="flex flex-col gap-3 rounded-xl border border-white/15 bg-white/10 p-3 backdrop-blur sm:flex-row"
          >
            <label htmlFor="hero-prompt" className="sr-only">
              Describe your song
            </label>
            <input
              id="hero-prompt"
              name="prompt"
              maxLength={1000}
              placeholder="A rainy-day lo-fi beat with soft piano"
              className="min-h-11 flex-1 rounded-md bg-transparent px-3 text-base text-white placeholder:text-white/50 focus:ring-[3px] focus:ring-white/40 focus:outline-none"
            />
            <AdTagFields />
            <Button type="submit" size="lg" className="min-h-11">
              Make a song free
            </Button>
          </form>
          <p className="text-sm text-white/70">
            Free to start, no card. 10 songs a month while you keep using it, 2
            versions each.
          </p>
        </div>
      </section>

      <div className="mx-auto flex w-full max-w-3xl flex-col gap-12 px-6 py-10">
        <FeaturedSongs />

        <section aria-labelledby="steps-title" className="flex flex-col gap-4">
          <h2 id="steps-title" className="text-2xl font-bold tracking-tight">
            How it works
          </h2>
          <ol className="grid gap-4 sm:grid-cols-3">
            {steps.map((step, i) => (
              <li key={step.title} className="flex flex-col gap-1">
                <span className="text-sm font-semibold text-primary">
                  {i + 1}
                </span>
                <h3 className="font-semibold">{step.title}</h3>
                <p className="text-sm leading-relaxed text-muted-foreground">
                  {step.text}
                </p>
              </li>
            ))}
          </ol>
        </section>

        <section aria-labelledby="tools-title" className="flex flex-col gap-4">
          <h2 id="tools-title" className="text-2xl font-bold tracking-tight">
            What you can do with a song
          </h2>
          <ul className="grid gap-4 sm:grid-cols-2">
            {tools.map((tool) => (
              <li key={tool.title} className="flex flex-col gap-1">
                <h3 className="flex flex-wrap items-center gap-2 font-semibold">
                  {tool.title}
                  {tool.pro && <Badge variant="secondary">Pro</Badge>}
                  {tool.needs?.some((name) => !live.has(name)) && (
                    <Badge variant="outline">{COMING_SOON_LABEL}</Badge>
                  )}
                </h3>
                <p className="text-sm leading-relaxed text-muted-foreground">
                  {tool.text}
                </p>
              </li>
            ))}
          </ul>
        </section>

        <section
          aria-labelledby="compare-title"
          className="flex flex-col gap-4"
        >
          <h2 id="compare-title" className="text-2xl font-bold tracking-tight">
            How we compare
          </h2>
          <ul aria-label="Comparison" className="flex flex-col gap-3 sm:hidden">
            {comparison.map((line) => (
              <li
                key={line.row}
                className="flex flex-col gap-2 rounded-lg border border-border p-3 text-sm"
              >
                <h3 className="font-semibold">{line.row}</h3>
                <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1.5">
                  {(
                    [
                      ["Auto Music Studio", line.ours],
                      ["Suno", line.suno],
                      ["Mozart AI", line.mozart],
                    ] as const
                  ).map(([product, cell]) => (
                    <div key={product} className="contents">
                      <dt className="text-muted-foreground">{product}</dt>
                      <dd>
                        <CellView cell={cell} inline />
                      </dd>
                    </div>
                  ))}
                </dl>
              </li>
            ))}
          </ul>
          <div className="hidden sm:block">
            <table className="w-full text-left text-sm">
              <thead>
                <tr className="border-b border-border">
                  <th scope="col" className="py-2 pr-3 font-medium">
                    <span className="sr-only">Feature</span>
                  </th>
                  <th scope="col" className="py-2 pr-3 font-semibold">
                    Auto Music Studio
                  </th>
                  <th scope="col" className="py-2 pr-3 font-medium">
                    Suno
                  </th>
                  <th scope="col" className="py-2 font-medium">
                    Mozart AI
                  </th>
                </tr>
              </thead>
              <tbody>
                {comparison.map((line) => (
                  <tr key={line.row} className="border-b border-border">
                    <th scope="row" className="py-3 pr-3 font-medium">
                      {line.row}
                    </th>
                    <td className="py-3 pr-3">
                      <CellView cell={line.ours} />
                    </td>
                    <td className="py-3 pr-3">
                      <CellView cell={line.suno} />
                    </td>
                    <td className="py-3">
                      <CellView cell={line.mozart} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="text-xs leading-relaxed text-muted-foreground">
            Compared on 29 Dec 2026 from each product&apos;s own pages:{" "}
            <a
              href="https://suno.com/pricing"
              className="underline"
              rel="noopener noreferrer"
            >
              suno.com/pricing
            </a>{" "}
            and{" "}
            <a
              href="https://mozartai.com/pricing"
              className="underline"
              rel="noopener noreferrer"
            >
              mozartai.com/pricing
            </a>
            . Mozart AI&apos;s free-plan commercial use, extra credits and
            download limits were also checked in the Mozart app on 30 Dec 2026.
            &ldquo;Not compared&rdquo; means we couldn&apos;t confirm it.
          </p>
        </section>

        <section aria-labelledby="plans-title" className="flex flex-col gap-3">
          <h2 id="plans-title" className="text-2xl font-bold tracking-tight">
            Plans
          </h2>
          <p className="leading-relaxed text-muted-foreground">
            Start free with 10 songs a month. Pro and Enterprise add more
            credits and the Pro tools, and credit packs are there for everyone,
            Free included.
          </p>
          <div className="flex flex-wrap gap-3">
            <Button asChild size="lg">
              <AdTagLink href="/create">Make a song free</AdTagLink>
            </Button>
            <Button asChild size="lg" variant="outline">
              <AdTagLink href="/pricing">See plans and prices</AdTagLink>
            </Button>
          </div>
        </section>

        <section aria-labelledby="faq-title" className="flex flex-col gap-3">
          <h2 id="faq-title" className="text-2xl font-bold tracking-tight">
            Questions
          </h2>
          <div className="flex flex-col divide-y divide-border">
            {faq.map((item) => (
              <details key={item.q} className="group py-3">
                <summary className="cursor-pointer font-medium">
                  {item.q}
                </summary>
                <p className="pt-2 text-sm leading-relaxed text-muted-foreground">
                  {item.a}
                </p>
              </details>
            ))}
          </div>
        </section>

        <p className="text-sm">
          <AdTagLink href="/explore" className="underline">
            Explore music
          </AdTagLink>
        </p>

        <SiteFooter />
      </div>
    </div>
  )
}
