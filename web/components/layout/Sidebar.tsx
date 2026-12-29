"use client"

import { Suspense, useContext, useState } from "react"
import Link from "next/link"
import { usePathname, useSearchParams } from "next/navigation"
import { HugeiconsIcon } from "@hugeicons/react"
import {
  Coins01Icon,
  SidebarLeftIcon,
  UserIcon,
} from "@hugeicons/core-free-icons"

import { LAYOUT } from "@/lib/constants/layout"
import {
  bottomNav,
  mainNav,
  pricingNav,
  signInNav,
  type NavLinkItem,
} from "@/config/navigation"
import { AuthContext } from "@/contexts/auth-context"
import { useCredits } from "@/contexts/credits-context"
import { useUnreadCount } from "@/contexts/notifications-context"
import { signInHref } from "@/lib/auth"
import { formatCredits } from "@/lib/credits"
import { useAuth } from "@/hooks/use-auth"
import { useIsAdmin } from "@/hooks/use-is-admin"
import { useSubscriptionTier } from "@/hooks/use-subscription-tier"
import { cn } from "@/lib/utils"
import { BrandLink } from "@/components/brand/BrandMark"
import { AdTagLink } from "@/components/home/AdTags"
import { Badge } from "@/components/ui/badge"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"

/** Shared base styling for every interactive sidebar item (links, triggers). */
const sidebarItemBase =
  "flex h-10 shrink-0 pointer-coarse:h-11 items-center gap-3 rounded-md px-3 text-sidebar-foreground/70 outline-none transition-colors hover:bg-sidebar-accent hover:text-sidebar-foreground focus-visible:ring-3 focus-visible:ring-ring/50"

/** Active when the path equals the route, or sits under it (root matches exactly). */
export function isActive(pathname: string, href: string): boolean {
  if (href === "/") return pathname === "/"
  return pathname === href || pathname.startsWith(`${href}/`)
}

function NavLink({
  item,
  expanded,
  active,
  badge,
  pro,
  tagged,
}: {
  item: NavLinkItem
  expanded: boolean
  active: boolean
  /** Unread count overlaid on the icon (0/undefined hides it). Used by the bell. */
  badge?: number
  /** Mark the destination as a Pro feature (#809). */
  pro?: boolean
  /** Carry this page's ad tags, for a signed-out visitor (lib/signup-source). */
  tagged?: boolean
}) {
  const ItemLink = tagged ? AdTagLink : Link
  return (
    <ItemLink
      href={item.href}
      // Collapsed items have no visible text, so the label must come from
      // aria-label; expanded, the visible span is the accessible name already.
      aria-label={
        expanded ? undefined : pro ? `${item.label} (Pro)` : item.label
      }
      aria-current={active ? "page" : undefined}
      className={cn(
        sidebarItemBase,
        active &&
          "bg-sidebar-accent font-medium text-sidebar-foreground [&_svg]:text-sidebar-primary",
        !expanded && "justify-center px-0"
      )}
    >
      <span className="relative shrink-0">
        <HugeiconsIcon icon={item.icon} size={22} />
        {badge ? (
          <span
            data-testid="nav-unread-badge"
            aria-label={`${badge} unread`}
            className="absolute -top-1.5 -right-1.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-primary px-1 text-[10px] leading-none font-semibold text-primary-foreground"
          >
            {badge > 99 ? "99+" : badge}
          </span>
        ) : null}
        {pro && !expanded && (
          <span className="absolute -right-3 -bottom-1.5 rounded-sm bg-secondary px-0.5 text-[10px] leading-3 font-semibold text-secondary-foreground">
            Pro
          </span>
        )}
      </span>
      {expanded && <span className="truncate text-sm">{item.label}</span>}
      {expanded && pro && (
        <Badge variant="secondary" className="ml-auto">
          Pro
        </Badge>
      )}
    </ItemLink>
  )
}

/**
 * Account menu body. Kept separate from the trigger so it (and its `useAuth`
 * call) only mounts when the dropdown opens — components rendering the Sidebar
 * without an AuthProvider stay unaffected unless they open this menu.
 */
export function AccountMenuItems() {
  const { user, logout, isAuthenticated } = useAuth()
  const { isAdmin } = useIsAdmin()
  if (!isAuthenticated) {
    return (
      <>
        <DropdownMenuItem asChild>
          {/* Only mounted by a click, so the page's own query is there to return to. */}
          <Link
            href={signInHref(window.location.pathname + window.location.search)}
          >
            Sign in
          </Link>
        </DropdownMenuItem>
        <DropdownMenuItem asChild>
          <Link href="/help">Help</Link>
        </DropdownMenuItem>
      </>
    )
  }
  return (
    <>
      <DropdownMenuLabel className="truncate">
        {user?.email ?? "Account"}
      </DropdownMenuLabel>
      <DropdownMenuSeparator />
      <DropdownMenuItem asChild>
        <Link href="/me">Profile</Link>
      </DropdownMenuItem>
      <DropdownMenuItem asChild>
        <Link href="/settings">Account settings</Link>
      </DropdownMenuItem>
      <DropdownMenuItem asChild>
        <Link href="/settings/usage">Usage</Link>
      </DropdownMenuItem>
      <DropdownMenuItem asChild>
        <Link href="/settings/billing">Subscription</Link>
      </DropdownMenuItem>
      <DropdownMenuItem asChild>
        <Link href="/help">Help</Link>
      </DropdownMenuItem>
      {isAdmin && (
        <DropdownMenuItem asChild>
          <Link href="/admin/moderation">Moderation</Link>
        </DropdownMenuItem>
      )}
      {isAdmin && (
        <DropdownMenuItem asChild>
          <Link href="/admin/feature-flags">Feature flags</Link>
        </DropdownMenuItem>
      )}
      {isAdmin && (
        <DropdownMenuItem asChild>
          <Link href="/admin/sources">Sign-up sources</Link>
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator />
      <DropdownMenuItem variant="destructive" onSelect={() => logout()}>
        Log out
      </DropdownMenuItem>
    </>
  )
}

/** Profile avatar at the top; opens the account dropdown (spec section 1.4). */
function ProfileMenu({ expanded }: { expanded: boolean }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label="Open account menu"
        className={cn(sidebarItemBase, !expanded && "justify-center px-0")}
      >
        <span className="flex size-7 shrink-0 items-center justify-center rounded-full bg-sidebar-accent text-sidebar-foreground">
          <HugeiconsIcon icon={UserIcon} size={18} />
        </span>
        {expanded && <span className="truncate text-sm">Your account</span>}
      </DropdownMenuTrigger>
      <DropdownMenuContent side="right" align="start" className="w-48">
        <AccountMenuItems />
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/**
 * Primary sidebar navigation (US-15.3). Collapsed 64px icon bar by default;
 * the toggle expands it to an icon+label rail. Lives in the persistent App
 * Router layout, so the expand state survives route changes.
 */
/**
 * The credit balance, on screen wherever the musician is (US-26.1).
 *
 * Renders nothing when signed out or still loading rather than a placeholder number —
 * a wrong balance is worse than no balance when it is what someone budgets against.
 * The figure itself shows in both states; only the word "credits" is dropped when
 * collapsed, because "visible at all times" is the acceptance criterion and an icon
 * alone does not tell anyone what they have left.
 */
function CreditBalanceItem({ expanded }: { expanded: boolean }) {
  const { state } = useCredits()

  if (state.phase !== "ready") return null

  const { balance, upgrade_url: upgradeUrl, notice } = state.balance
  const formatted = formatCredits(balance)
  const label = notice
    ? `${formatted} credits remaining. ${notice}`
    : `${formatted} credits remaining`

  return (
    <Link
      href={upgradeUrl}
      aria-label={label}
      title={label}
      data-testid="credit-balance"
      className={cn(
        sidebarItemBase,
        !expanded && "flex-col justify-center gap-0 px-0 text-[11px]"
      )}
    >
      <HugeiconsIcon
        icon={Coins01Icon}
        size={expanded ? 22 : 18}
        className="shrink-0"
      />
      <span aria-hidden className="truncate text-sm tabular-nums">
        {expanded ? `${formatted} credits` : formatted}
      </span>
      <span className="sr-only">{label}</span>
    </Link>
  )
}

function MainNav({
  items,
  pathname,
  expanded,
  markPro = false,
  tagged,
}: {
  items: NavLinkItem[]
  pathname: string
  expanded: boolean
  markPro?: boolean
  tagged?: boolean
}) {
  const unreadCount = useUnreadCount()
  return (
    <nav aria-label="Main" className="flex flex-1 flex-col gap-1">
      {items.map((item) => (
        <NavLink
          key={item.id}
          item={item}
          expanded={expanded}
          active={isActive(pathname, item.href)}
          badge={item.id === "notifications" ? unreadCount : undefined}
          pro={markPro && item.pro}
          tagged={tagged}
        />
      ))}
    </nav>
  )
}

/** The signed-in navigation. Kept apart because reading the plan needs an AuthProvider. */
function AccountNav(props: { pathname: string; expanded: boolean }) {
  const { isFreeTier, isLoading } = useSubscriptionTier()
  return (
    <MainNav items={mainNav} markPro={isFreeTier && !isLoading} {...props} />
  )
}

/** Returns to this page, its query included. Its own component because useSearchParams needs a Suspense boundary. */
function SignInNavLink({
  pathname,
  expanded,
}: {
  pathname: string
  expanded: boolean
}) {
  const query = useSearchParams()?.toString()
  const href = signInHref(query ? `${pathname}?${query}` : pathname)
  return (
    <NavLink
      item={{ ...signInNav, href }}
      expanded={expanded}
      active={isActive(pathname, signInNav.href)}
    />
  )
}

export function Sidebar() {
  const pathname = usePathname()
  const [expanded, setExpanded] = useState(false)
  // Read directly, not through useAuth, so the sidebar still renders outside an AuthProvider.
  const auth = useContext(AuthContext)
  const signedOut = !!auth && !auth.isLoading && !auth.isAuthenticated

  return (
    <aside
      data-testid="app-sidebar"
      aria-label="Primary navigation"
      style={{
        width: expanded ? LAYOUT.sidebarExpandedWidth : LAYOUT.sidebarWidth,
      }}
      className="z-40 hidden h-full shrink-0 flex-col gap-2 overflow-x-hidden overflow-y-auto border-r border-border bg-sidebar px-2 py-4 transition-all duration-200 md:flex"
    >
      <BrandLink compact={!expanded} className="px-2" />

      <button
        type="button"
        aria-label={expanded ? "Collapse sidebar" : "Expand sidebar"}
        aria-expanded={expanded}
        onClick={() => setExpanded((v) => !v)}
        className={cn(sidebarItemBase, !expanded && "justify-center px-0")}
      >
        <HugeiconsIcon
          icon={SidebarLeftIcon}
          size={22}
          className={cn(
            "shrink-0 transition-transform",
            !expanded && "rotate-180"
          )}
        />
        {expanded && <span className="truncate text-sm">Collapse</span>}
      </button>

      <ProfileMenu expanded={expanded} />

      {auth?.isAuthenticated ? (
        <AccountNav pathname={pathname} expanded={expanded} />
      ) : (
        <MainNav
          items={signedOut ? mainNav.filter((item) => item.public) : mainNav}
          pathname={pathname}
          expanded={expanded}
          tagged={signedOut}
        />
      )}

      <div className="flex flex-col gap-1">
        <CreditBalanceItem expanded={expanded} />
        {(signedOut ? [pricingNav] : bottomNav).map((item) => (
          <NavLink
            key={item.id}
            item={item}
            expanded={expanded}
            active={isActive(pathname, item.href)}
            tagged={signedOut}
          />
        ))}
        {signedOut && (
          <Suspense>
            <SignInNavLink pathname={pathname} expanded={expanded} />
          </Suspense>
        )}
      </div>
    </aside>
  )
}
