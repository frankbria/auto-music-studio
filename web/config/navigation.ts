import type { IconSvgElement } from "@hugeicons/react"
import {
  Compass01Icon,
  HomeIcon,
  LibraryIcon,
  Login01Icon,
  MixerIcon,
  MusicNote01Icon,
  Notification01Icon,
  Playlist01Icon,
  Search01Icon,
  Tag01Icon,
  TestTube01Icon,
  TradeUpIcon,
  Upload01Icon,
  UserCircleIcon,
} from "@hugeicons/core-free-icons"

/** A sidebar destination: single source of truth for routes + icons (US-15.3, spec section 1.2). */
export type NavLinkItem = {
  id: string
  label: string
  href: string
  icon: IconSvgElement
  /** Works without an account; the rest are left out of a signed-out visitor's sidebar (#808). */
  public?: boolean
  /** Its main actions need a paid plan, so a free user's sidebar marks it (#809). */
  pro?: boolean
}

export const mainNav: NavLinkItem[] = [
  { id: "home", label: "Home", href: "/", icon: HomeIcon, public: true },
  {
    id: "explore",
    label: "Explore",
    href: "/explore",
    icon: Compass01Icon,
    public: true,
  },
  { id: "create", label: "Create", href: "/create", icon: MusicNote01Icon },
  {
    id: "studio",
    label: "Studio",
    href: "/studio",
    icon: MixerIcon,
    pro: true,
  },
  { id: "library", label: "Library", href: "/me", icon: LibraryIcon },
  {
    id: "playlists",
    label: "Playlists",
    href: "/playlists",
    icon: Playlist01Icon,
  },
  {
    id: "search",
    label: "Search",
    href: "/search",
    icon: Search01Icon,
    public: true,
  },
  { id: "feed", label: "Feed", href: "/feed", icon: TradeUpIcon, public: true },
  {
    id: "notifications",
    label: "Notifications",
    href: "/notifications",
    icon: Notification01Icon,
  },
  {
    id: "release",
    label: "Mastering & Distribution",
    href: "/release",
    icon: Upload01Icon,
    pro: true,
  },
]

/** The bottom of a signed-out visitor's sidebar (#804, #808). The sidebar adds the page to return to to Sign in. */
export const pricingNav: NavLinkItem = {
  id: "pricing",
  label: "Pricing",
  href: "/pricing",
  icon: Tag01Icon,
}
export const signInNav: NavLinkItem = {
  id: "sign-in",
  label: "Sign in",
  href: "/login",
  icon: Login01Icon,
}

export const bottomNav: NavLinkItem[] = [
  { id: "labs", label: "Labs", href: "/labs", icon: TestTube01Icon },
  { id: "account", label: "Account", href: "/settings", icon: UserCircleIcon },
]
