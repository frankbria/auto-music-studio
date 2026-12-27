<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/readme/banner-dark.svg">
  <img alt="Auto Music Studio: write, produce and release original music with AI" src="docs/readme/banner-light.svg" width="100%">
</picture>

<br>

**Describe a song. Hear it in minutes. Shape it, master it, and release it — all in one studio.**

<a href="https://www.automusicstudio.com"><b>Start free →</b></a>
&nbsp;·&nbsp;
<a href="#run-it-yourself">Run it yourself</a>
&nbsp;·&nbsp;
<a href="#plans">Plans</a>
&nbsp;·&nbsp;
<a href="docs/development.md">Developer guide</a>

<br>

[![CI](https://github.com/frankbria/auto-music-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/frankbria/auto-music-studio/actions/workflows/ci.yml)
[![VST3 plugin](https://github.com/frankbria/auto-music-studio/actions/workflows/plugin.yml/badge.svg)](https://github.com/frankbria/auto-music-studio/actions/workflows/plugin.yml)
![ACE-Step 1.5](https://img.shields.io/badge/model-ACE--Step%201.5-7c3aed)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab?logo=python&logoColor=white)
![Next.js](https://img.shields.io/badge/web-Next.js-000000?logo=nextdotjs&logoColor=white)
![VST3 · AU](https://img.shields.io/badge/DAW-VST3%20%C2%B7%20AU-06b6d4)

<br>

<img src="docs/readme/create.gif" alt="Typing a prompt on the Create page, generating, and playing the new song" width="100%">

</div>

> **On automusicstudio.com today:** song making is coming soon. The hosted service has no song engine live
> yet, so it says "Song making is coming soon" and charges nothing, and upgrades and credit top-ups are paused
> until it is. This README describes the code on `main`. To make songs now, [run it yourself](#run-it-yourself)
> with your own ACE-Step server.

---

## One studio, from idea to listeners

Most AI music tools stop at "here's a clip". Auto Music Studio is built for what comes next: turning a
first take into a finished song, and getting that song in front of people.

| | |
| --- | --- |
| 🎼 **Create** | Full songs from a sentence, with your own lyrics, BPM, key and length. Loops and one-shots for producers. |
| ✂️ **Shape** | Split stems and pull out MIDI. Extend, repaint, add a vocal, cover and mashup are coming soon in the web app. |
| 🎛️ **Arrange** | A multi-track studio in the browser, with mixdown and export straight into your DAW. |
| 🎚️ **Master** | Hosted mastering (Dolby, LANDR or Bakuage, whichever the server has keys for), or a one-click loudness remaster. |
| 🚀 **Release** | Cover art, release metadata, publishing to SoundCloud, and guided prep for DistroKid, TuneCore and LANDR. |
| 🎬 **Video** | Music videos in six visual styles, up to 4K, with lyric sync. |
| 🎤 **Your voice** | Coming soon: train a custom voice model and hear your songs sung in it. |
| 🔌 **Everywhere** | The web app and a VST3/AU plugin inside your DAW share one account; a command-line tool runs against your own ACE-Step server. |

---

## Create

Write what you hear in your head. Simple mode takes one sentence; Advanced mode adds lyrics, structure,
tempo, key, seed and model choice; Sounds mode makes loops and one-shots for your own productions.
A generation that fails refunds its credits.

Generation runs on **ACE-Step 1.5**, an open music model you can run on your own GPU or on serverless GPUs.

## Shape every section

A first take is a starting point. Keep the parts you love and redo the rest.

> **Coming soon in the web app:** extend, full song, repaint and replace, cover, add vocal and mashup (and custom
> voices) need the ACE-Step engine on the same host as the API. On `main` they are switched off, and the app shows
> them as "Coming soon" and refuses them before charging. Stems and MIDI work today. Self-hosters can switch them on:
> see [Run it yourself](#run-it-yourself). The `acemusic` CLI runs them against your own ACE-Step server.

- **Extend** a clip from its end or any timestamp, and **Full song** grows a short idea into a complete
  intro → verse → chorus → bridge → outro arrangement.
- **Repaint** or **replace** a section with new instructions, blended in with crossfades.
- **Cover** a song in a new style, **add a vocal** to an instrumental, or **mash up** two songs with BPM alignment.
- **Stems and MIDI**: split a track into vocals, drums, bass and other, or pull melody, chords, drums and bass out as MIDI.

<img src="docs/readme/editor.gif" alt="Setting up an edit on a song" width="100%">

<sub>Recorded with the editing tools switched on, as a self-hosted install can run them. On `main` and the
hosted service, Replace section and the other editing tools show "Coming soon".</sub>

## Arrange in the Studio

Lay clips out on tracks, set volume and pan, solo and mute, and hear the whole arrangement play back.
Mix it down to WAV, FLAC or MP3, or export a DAW bundle with every track as a separate stem.

<img src="docs/readme/studio.gif" alt="The multi-track Studio playing an arrangement" width="100%">

## Master it, release it

Send a finished song to hosted mastering (**Dolby**, **LANDR** or **Bakuage**, tried in that order among those the server has keys for), or run a quick
loudness remaster in place. Upload cover art or reuse the song's own (AI cover art is coming soon), fill in the release metadata, and publish to
**SoundCloud** directly, or download a ready-to-submit bundle for **DistroKid**, **TuneCore** or **LANDR**.
Distribution status is tracked for you.

<img src="docs/readme/release.gif" alt="Preparing a release with cover art and distribution targets" width="100%">

## Make the video

Turn a song into a music video: pick a style (cinematic, abstract, animated, lyric video, live performance
or nature), describe the look, sync the lyrics, and render in 16:9, 9:16 or square, up to 4K.

<img src="docs/readme/video.gif" alt="Setting up a cinematic, lyric-synced vertical music video" width="100%">

## Share and discover

Every song gets its own page with a waveform player. Make it public and it shows up on your artist profile,
in Search and in Explore's New Releases and genre channels. Trending and Charts rank songs by real plays,
likes and shares, and Staff Picks highlight hand-picked favourites. Playlists, a playback queue and a global player follow you around the app.

<img src="docs/readme/song.gif" alt="A song page playing, with waveform and details" width="100%">

<img src="docs/readme/discover.gif" alt="Browsing public music on Explore and searching" width="100%">

## In your DAW

The **Auto Music Studio plugin** (VST3 on Windows, macOS and Linux; AU on macOS) puts generation inside
your session. It follows the host tempo, generates to fit your selection, takes MIDI and sidechain audio
as input, builds a track layer by layer, and lets you drag results straight onto a track. Sign in to sync
clips with your workspace (custom voices are coming soon).

## From the terminal

The `acemusic` CLI talks straight to your ACE-Step server: generate, extend, repaint, cover, mash up,
split stems, manage workspaces and export, from a script or a headless box. Install it from a clone with
`uv sync` and run it as `uv run acemusic`. Point it at your server with `ACEMUSIC_BASE_URL`, and set
`ELEVENLABS_API_KEY` to use ElevenLabs as a second backend (composition plans, and a fallback for `generate`).

<img src="docs/readme/cli.gif" alt="Running acemusic health and acemusic generate in a terminal" width="100%">

```bash
acemusic generate "dark electro" --bpm 128 --key "C minor" --duration 60
acemusic extend 42 --duration 30s --style "add a bridge feel"
acemusic full-song 42 --auto
acemusic export 42 --format flac
```

---

## Plans

Start free. Upgrade when your music needs more. On the hosted service, upgrades and top-ups are paused until
song making is live (`ACEMUSIC_API_SALES_PAUSED`); existing subscriptions and the billing portal keep working.

| | **Free** | **Pro** | **Enterprise** |
| --- | :---: | :---: | :---: |
| **Price** | $0 | **$24**/month<br>or $228/year | **$99**/month<br>or $998/year |
| **Credits every month** | 10 | 500 | 2,500 |
| Song and sound generation | ✓ | ✓ | ✓ |
| Extend, cover, repaint, mashup, add vocal (coming soon) | ✓ | ✓ | ✓ |
| Studio | View only | Full editing and mixdown | Full editing and mixdown |
| Convert and export to WAV / FLAC | | ✓ | ✓ |
| Stem separation and MIDI extraction | | ✓ | ✓ |
| Mastering | | ✓ | ✓ |
| Distribution and SoundCloud publishing | | ✓ | ✓ |
| Custom voice models (coming soon) | | ✓ | ✓ |
| XL models (coming soon) | | ✓ | ✓ |
| Music video | 720p, watermarked | Up to 1080p | Up to **4K** |
| Rate limits | Standard | 3× | 10× |
| Priority job queue | | | ✓ |

Need more credits mid-month? While sales are open, any plan can buy a top-up: **50 credits for $5**, **100 for $9** or
**250 for $20**. Prices in USD.

<p align="center"><a href="https://www.automusicstudio.com"><b>Start free at automusicstudio.com →</b></a></p>

---

## Built to be trusted

- **Your music is yours.** Songs are private until you publish them, and you choose who sees each one: private, unlisted or public.
- **Content screening.** Prompts, styles and lyrics are checked against an admin-editable list of blocked and flagged
  phrases (English) before any credit is charged. Blocked requests aren't generated or charged; flagged ones generate
  and go to review. Titles and release metadata are checked before anything is published. Listeners can report content, and a
  removal, content warning or video takedown can be appealed.
- **Fair billing.** Failed jobs refund their credits automatically, and the usage dashboard shows where every credit went.
- **Open foundations.** Generation runs on the open ACE-Step model, on your own GPU or on serverless GPUs through RunPod.

---

## Run it yourself

The whole platform (web app, API and database) runs from one Compose file:

```bash
cp .env.docker.example .env.docker
sed -i "s|^ACEMUSIC_API_JWT_SECRET_KEY=.*|ACEMUSIC_API_JWT_SECRET_KEY=$(openssl rand -hex 32)|" .env.docker
docker compose --env-file .env.docker up --build
```

The web app is at <http://localhost:3000> and the API at <http://localhost:8000> (Swagger at `/docs`).
Before anyone can use it, fill in `.env.docker`:
- **Sign-in:** Google or Discord OAuth credentials, or a Resend key and sender address for email codes
  (`ACEMUSIC_API_RESEND_API_KEY`, `ACEMUSIC_API_EMAIL_FROM`). Without one of these, nobody can sign in.
- **Generation:** an ACE-Step server, local (`ACEMUSIC_API_LOCAL_URL`) or on RunPod. See
  [model-deployment.md](model-deployment.md).
- **Editing tools and custom voices:** off by default. They need ACE-Step on the same host, plus
  `ACEMUSIC_API_EDITING_TOOLS_ENABLED=true` and `EDITING_TOOLS_COMING_SOON = false` in `web/lib/coming-soon.ts`.

New accounts start on the Free plan. Upgrades need your own Stripe keys and prices.

### How it fits together

```mermaid
flowchart LR
    Web["Web studio<br/>Next.js"] --> API
    Plugin["DAW plugin<br/>VST3 / AU"] --> API
    Plugin --> ACE
    CLI["acemusic CLI"] --> ACE
    CLI --> Cloud["ElevenLabs"]
    API["Platform API<br/>FastAPI + MongoDB"] --> Jobs["Job queue"]
    Jobs --> ACE["ACE-Step 1.5<br/>local GPU or RunPod"]
    Jobs --> Master["Mastering<br/>Dolby · LANDR · Bakuage"]
    API --> SC["SoundCloud"]
```

---

## Documentation

| Guide | What's in it |
| --- | --- |
| [Developer guide](docs/development.md) | Running from source, tests, the full API reference, backends, storage |
| [Deployment](docs/deployment.md) | Container images, CI/CD, staging and production |
| [Model deployment](model-deployment.md) | Running ACE-Step locally or on RunPod |
| [Voice models](docs/voice-models.md) | Training and using custom voices |
| [DAW plugin](plugin/README.md) | Building and installing the VST3/AU plugin |
| [Accessibility](docs/accessibility.md) · [Performance](docs/performance.md) | Audits and budgets for the web app |
| [Platform spec](ai-music-spec.md) | The full product specification |

## Licensing

Auto Music Studio is licensed under the [Functional Source License, Version 1.1, ALv2 Future
License](LICENSE.md) (FSL-1.1-ALv2). You may use, modify and self-host it for any purpose other than
offering a competing commercial product or service. Each version becomes available under the
Apache License 2.0 two years after it is released.

The licences chosen for dual-licensed dependencies (JUCE and the VST3 SDK) are in the
[developer guide](docs/development.md#licensing) and [`plugin/LICENSE.md`](plugin/LICENSE.md).
