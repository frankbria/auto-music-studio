"use client"

import { Suspense, useContext } from "react"
import Link from "next/link"
import { usePathname, useSearchParams } from "next/navigation"
import { HugeiconsIcon } from "@hugeicons/react"
import {
  Coins01Icon,
  Menu01Icon,
  UserCircleIcon,
} from "@hugeicons/core-free-icons"

import {
  bottomNav,
  mainNav,
  pricingNav,
  signInNav,
  type NavLinkItem,
} from "@/config/navigation"
import { AdTagLink } from "@/components/home/AdTags"
import { AuthContext } from "@/contexts/auth-context"
import { useCredits } from "@/contexts/credits-context"
import { useUnreadCount } from "@/contexts/notifications-context"
import { useSubscriptionTier } from "@/hooks/use-subscription-tier"
import { signInHref } from "@/lib/auth"
import { formatCredits } from "@/lib/credits"
import { cn } from "@/lib/utils"
import { Badge } from "@/components/ui/badge"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"

import { AccountMenuItems, isActive } from "./Sidebar"

const TAB_IDS = ["home", "explore", "create", "library"]

const tabBase =
  "flex min-w-0 flex-1 flex-col items-center justify-center gap-0.5 text-xs text-sidebar-foreground/70 outline-none focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:ring-inset"
const tabActive =
  "font-medium text-sidebar-foreground [&_svg]:text-sidebar-primary"

/** `tagged` carries this page's ad tags, for a signed-out visitor (lib/signup-source). */
function Tab({
  item,
  pathname,
  tagged,
}: {
  item: NavLinkItem
  pathname: string
  tagged?: boolean
}) {
  const active = isActive(pathname, item.href)
  const TabLink = tagged ? AdTagLink : Link
  return (
    <TabLink
      href={item.href}
      aria-current={active ? "page" : undefined}
      className={cn(tabBase, active && tabActive)}
    >
      <HugeiconsIcon icon={item.icon} size={22} />
      {item.label}
    </TabLink>
  )
}

/** Returns to this page, its query included. Its own component because useSearchParams needs a Suspense boundary. */
function SignInTab({ pathname }: { pathname: string }) {
  const query = useSearchParams()?.toString()
  const href = signInHref(query ? `${pathname}?${query}` : pathname)
  return <Tab item={{ ...signInNav, href }} pathname={pathname} />
}

/** The destinations with no tab of their own. Mounted only while the menu is open. */
function MoreItems({
  items,
  tagged,
}: {
  items: NavLinkItem[]
  tagged?: boolean
}) {
  const ItemLink = tagged ? AdTagLink : Link
  const { isFreeTier, isLoading } = useSubscriptionTier()
  const unread = useUnreadCount()
  const { state: credits } = useCredits()
  return (
    <>
      {credits.phase === "ready" && (
        <DropdownMenuItem asChild>
          <Link href={credits.balance.upgrade_url}>
            <HugeiconsIcon icon={Coins01Icon} />
            {formatCredits(credits.balance.balance)} credits remaining
          </Link>
        </DropdownMenuItem>
      )}
      {items.map((item) => (
        <DropdownMenuItem key={item.id} asChild>
          <ItemLink href={item.href}>
            <HugeiconsIcon icon={item.icon} />
            {item.label}
            {item.pro && isFreeTier && !isLoading && (
              <Badge variant="secondary" className="ml-auto">
                Pro
              </Badge>
            )}
            {item.id === "notifications" && unread > 0 && (
              <Badge className="ml-auto">
                {unread > 99 ? "99+" : unread}
                <span className="sr-only"> unread</span>
              </Badge>
            )}
          </ItemLink>
        </DropdownMenuItem>
      ))}
    </>
  )
}

/** The phone navigation: a tab bar at the bottom of the screen in place of the sidebar (#810). */
export function MobileNav() {
  const pathname = usePathname()
  // Read directly, not through useAuth, so the shell still renders outside an AuthProvider.
  const auth = useContext(AuthContext)
  const signedOut = !!auth && !auth.isLoading && !auth.isAuthenticated
  const unread = useUnreadCount()

  const available = signedOut ? mainNav.filter((item) => item.public) : mainNav
  const tabs = available.filter((item) => TAB_IDS.includes(item.id))
  const rest = available.filter((item) => !TAB_IDS.includes(item.id))
  const beyondTabs = signedOut ? rest : [...rest, ...bottomNav]

  return (
    <nav
      aria-label="Mobile"
      data-testid="app-tabbar"
      style={{ height: "var(--tabbar-height)" }}
      className="fixed inset-x-0 bottom-0 z-40 flex border-t border-border bg-sidebar md:hidden"
    >
      {tabs.map((item) => (
        <Tab key={item.id} item={item} pathname={pathname} tagged={signedOut} />
      ))}
      {signedOut && (
        <>
          <Tab item={pricingNav} pathname={pathname} tagged />
          <Suspense>
            <SignInTab pathname={pathname} />
          </Suspense>
        </>
      )}
      <DropdownMenu>
        <DropdownMenuTrigger
          className={cn(
            tabBase,
            beyondTabs.some((item) => isActive(pathname, item.href)) &&
              tabActive
          )}
        >
          <span className="relative">
            <HugeiconsIcon
              icon={signedOut ? Menu01Icon : UserCircleIcon}
              size={22}
            />
            {unread > 0 && (
              <span className="absolute -top-0.5 -right-0.5 size-2 rounded-full bg-primary">
                <span className="sr-only">{unread} unread</span>
              </span>
            )}
          </span>
          {signedOut ? "More" : "Account"}
        </DropdownMenuTrigger>
        <DropdownMenuContent
          side="top"
          align="end"
          collisionPadding={8}
          className="w-64 [&_[role=menuitem]]:min-h-11 [&_[role=menuitem]]:px-3"
        >
          {/* The account menu below has the settings link. */}
          <MoreItems
            items={beyondTabs.filter((item) => item.id !== "account")}
            tagged={signedOut}
          />
          <DropdownMenuSeparator />
          <AccountMenuItems />
        </DropdownMenuContent>
      </DropdownMenu>
    </nav>
  )
}
