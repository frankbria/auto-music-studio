// The phone layout in a real browser (#810): jsdom has no layout, so only this sees overflow or a button off screen.
// Run after `npm run build`: `npm run test:phone`. Uses the installed Chrome, or CHROME_PATH.
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { after, before, test } from "node:test"

import { chromium } from "playwright-core"

const PORT = process.env.PORT ?? "3199"
const BASE = `http://localhost:${PORT}`
const VIEWPORT = { width: 375, height: 667 }

// The app reads the user from the token's payload; nothing here verifies its signature.
const TOKEN = `e30.${Buffer.from(JSON.stringify({ sub: "layout-test", email: "layout@example.com" })).toString("base64url")}.x`

let server, browser

before(async () => {
  server = spawn(
    process.execPath,
    ["node_modules/next/dist/bin/next", "start", "-p", PORT],
    { stdio: ["ignore", "ignore", "inherit"] }
  )
  for (let i = 0; ; i++) {
    if (server.exitCode !== null) throw new Error("next start exited early")
    if (
      await fetch(`${BASE}/login`).then(
        (r) => r.ok,
        () => false
      )
    )
      break
    if (i === 60) throw new Error("next start did not answer within 30 s")
    await new Promise((resolve) => setTimeout(resolve, 500))
  }
  browser = await chromium.launch(
    process.env.CHROME_PATH
      ? { executablePath: process.env.CHROME_PATH }
      : { channel: "chrome" }
  )
})

after(async () => {
  await browser?.close()
  server?.kill()
})

// The job has no API, so its answers are stubbed: this checks layout, not data.
async function open(path, { signedIn = false } = {}) {
  const context = await browser.newContext({
    viewport: VIEWPORT,
    isMobile: true,
    hasTouch: true,
  })
  if (signedIn) {
    // proxy.ts sends a visitor without this cookie to /login before the page loads.
    await context.addCookies([
      { name: "ams_refresh_token", value: "layout-test", url: BASE },
    ])
  }
  const page = await context.newPage()
  await page.route("**/api/**", (route) => {
    if (signedIn && route.request().url().endsWith("/api/auth/refresh")) {
      return route.fulfill({ json: { access_token: TOKEN } })
    }
    return route.fulfill({ status: signedIn ? 503 : 401, json: {} })
  })
  await page.goto(BASE + path)
  return page
}

async function assertFits(page) {
  // Not only the document: <main> and panes inside it scroll on their own, so each hides an overflow from its parent.
  const overflowing = await page.evaluate(() =>
    [document.documentElement, ...document.querySelectorAll("main, main *")]
      .filter(
        (el) =>
          el.scrollWidth > el.clientWidth &&
          (el === document.documentElement ||
            /auto|scroll/.test(getComputedStyle(el).overflowX))
      )
      .map((el) => `${el.tagName} ${el.className}`)
  )
  assert.deepEqual(overflowing, [], "horizontal scroll")
  assert.equal(await page.getByTestId("app-sidebar").isVisible(), false)
  const tabs = await page.getByTestId("app-tabbar").boundingBox()
  assert.equal(tabs.y + tabs.height, VIEWPORT.height, "tab bar at the bottom")
  // With nothing loaded the player bar is hidden (no box) and takes no room: the content ends at the tab bar.
  const playbar = await page.getByTestId("app-playbar").boundingBox()
  if (!playbar) return tabs.y
  assert.equal(playbar.y + playbar.height, tabs.y, "playbar on the tab bar")
  return playbar.y
}

for (const path of ["/", "/login"]) {
  test(`${path} fits a phone`, async () => {
    const page = await open(path)
    await page
      .getByTestId("app-tabbar")
      .getByRole("link", { name: "Sign in" })
      .waitFor()
    await assertFits(page)
  })
}

test("/create fits a phone, with Create on screen without scrolling", async () => {
  const page = await open("/create", { signedIn: true })
  const create = page.getByRole("button", { name: "Create", exact: true })
  await create.waitFor()
  const contentBottom = await assertFits(page)
  const box = await create.boundingBox()
  assert.ok(
    box.y + box.height <= contentBottom,
    `Create ends at ${box.y + box.height}, under the bars at ${contentBottom}`
  )
})
