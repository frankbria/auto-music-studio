import type { MetadataRoute } from "next"

/** The install manifest: the app's name and its icons (drawn by the same mark as app/icon.svg). */
export default function manifest(): MetadataRoute.Manifest {
  return {
    name: "Auto Music Studio",
    short_name: "Auto Music",
    description: "Make original songs with AI",
    start_url: "/",
    display: "standalone",
    background_color: "#14121f",
    theme_color: "#14121f",
    icons: [
      { src: "/icon-192.png", sizes: "192x192", type: "image/png" },
      { src: "/icon-512.png", sizes: "512x512", type: "image/png" },
    ],
  }
}
