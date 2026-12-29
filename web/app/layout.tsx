import type { Metadata } from "next"
import { Space_Grotesk } from "next/font/google"

import "./globals.css"
import { AppShell, BottomPlaybar } from "@/components/layout"
import { ConnectionBanner } from "@/components/layout/ConnectionBanner"
import { SignupSourceCapture } from "@/components/layout/SignupSourceCapture"
import { ThemeProvider } from "@/components/theme-provider"
import { AuthProvider } from "@/contexts/auth-context"
import { CreditsProvider } from "@/contexts/credits-context"
import { NotificationsProvider } from "@/contexts/notifications-context"
import { PlayerProvider } from "@/contexts/player-context"
import { VideoJobsProvider } from "@/contexts/video-jobs-context"
import { GenerationJobsProvider } from "@/contexts/generation-jobs-context"
import { cn } from "@/lib/utils"

export const metadata: Metadata = {
  title: "Auto Music Studio",
  description: "AI-powered music creation studio",
}

const spaceGrotesk = Space_Grotesk({
  subsets: ["latin"],
  variable: "--font-sans",
})

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode
}>) {
  return (
    <html
      lang="en"
      suppressHydrationWarning
      className={cn("antialiased", spaceGrotesk.variable)}
    >
      <body>
        <ThemeProvider>
          <ConnectionBanner />
          <SignupSourceCapture />
          <AuthProvider>
            {/* The balance renders in the Sidebar on every page while the actions
                that spend credits live all over the app (US-26.1), so it sits at the
                root. Inside Auth — it needs the token. */}
            <CreditsProvider>
              <NotificationsProvider>
                {/* Watches in-flight video renders across navigation so completion
                  notifies globally (US-22.3). Inside Notifications (needs notify)
                  and Auth (needs the token). */}
                <VideoJobsProvider>
                  {/* The same for songs still being made (a cold start can take minutes), across
                    navigation and reloads. */}
                  <GenerationJobsProvider>
                    <PlayerProvider>
                      <AppShell>{children}</AppShell>
                      {/* Sibling of AppShell so the fixed playbar stays viewport-anchored. */}
                      <BottomPlaybar />
                    </PlayerProvider>
                  </GenerationJobsProvider>
                </VideoJobsProvider>
              </NotificationsProvider>
            </CreditsProvider>
          </AuthProvider>
        </ThemeProvider>
      </body>
    </html>
  )
}
