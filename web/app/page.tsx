import Link from "next/link"
import { HugeiconsIcon } from "@hugeicons/react"
import { MusicNote01Icon } from "@hugeicons/core-free-icons"

import { FeaturedSongs } from "@/components/explore/FeaturedSongs"
import { SignInLink } from "@/components/layout/SignInLink"
import { SiteFooter } from "@/components/layout/SiteFooter"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { COMING_SOON_LABEL, EDITING_TOOLS_COMING_SOON } from "@/lib/coming-soon"

const features: {
  title: string
  description: string
  pro?: boolean
  comingSoon?: boolean
}[] = [
  {
    title: "Make a song from a sentence",
    description:
      "Describe a style and a mood, add lyrics if you have them, and get full tracks back in minutes.",
  },
  {
    title: "Rework it until it's right",
    comingSoon: EDITING_TOOLS_COMING_SOON,
    description:
      "Extend a song, cover it in another style, repaint a section, add vocals or mash two songs together.",
  },
  {
    title: "Mix it in the Studio",
    pro: true,
    description: "Arrange songs on tracks and export the mix.",
  },
  {
    title: "Master it",
    pro: true,
    description:
      "Remaster a song to a professional loudness target in one click, from its page.",
  },
]

export default function HomePage() {
  return (
    <div className="flex min-h-full justify-center p-6">
      <div className="my-auto flex max-w-2xl flex-col gap-8">
        <div className="flex flex-col gap-4">
          <div className="flex items-center gap-3">
            <span className="flex size-10 items-center justify-center rounded-lg bg-primary text-primary-foreground">
              <HugeiconsIcon icon={MusicNote01Icon} size={22} />
            </span>
            <h1 className="text-2xl font-bold tracking-tight">
              Auto Music Studio
            </h1>
            <SignInLink />
          </div>
          <p className="text-lg leading-relaxed text-muted-foreground">
            Write, produce and release original music with AI. Start from a
            prompt, refine every section, and take the finished song all the way
            to listeners.
          </p>
        </div>

        <ul className="grid gap-4 sm:grid-cols-2">
          {features.map((feature) => (
            <li key={feature.title} className="flex flex-col gap-1">
              <h2 className="flex items-center gap-2 font-semibold">
                {feature.title}
                {feature.pro && <Badge variant="secondary">Pro</Badge>}
                {feature.comingSoon && (
                  <Badge variant="outline">{COMING_SOON_LABEL}</Badge>
                )}
              </h2>
              <p className="text-sm leading-relaxed text-muted-foreground">
                {feature.description}
              </p>
            </li>
          ))}
        </ul>

        <p className="text-sm leading-relaxed text-muted-foreground">
          The Free plan covers making songs and downloading them as MP3, with no
          card needed. Pro adds the features marked Pro.
        </p>

        <div className="flex flex-wrap gap-3">
          <Button asChild size="lg">
            <Link href="/create">Get started</Link>
          </Button>
          <Button asChild size="lg" variant="outline">
            <Link href="/explore">Explore music</Link>
          </Button>
          <Button asChild size="lg" variant="ghost">
            <Link href="/pricing">Pricing</Link>
          </Button>
        </div>

        <FeaturedSongs />

        <SiteFooter />
      </div>
    </div>
  )
}
