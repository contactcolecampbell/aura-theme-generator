# Aura Theme Generator

**Sun-tracking adaptive wallpaper and subtle theme engine for KDE Plasma 6.**

Aura is a lightweight KDE Plasma 6 (Wayland) wallpaper & adaptive color engine with sun-tracking Dark/Light transitions, multi-source discovery, thumbs-up/down preference learning, and smooth GPU crossfading.

**New here?** [Getting started with Aura](docs/tutorial.md) walks through installing it and using the widget, with screenshots.

**Installing with an AI assistant?** Point it at [AGENTS.md](AGENTS.md), which tells it what to ask you first and how to install without a terminal.

## Install

Aura needs **KDE Plasma 6** (built and tested on Wayland) and Python 3.12 or newer. Nothing needs root.

**Any distribution**, with [uv](https://docs.astral.sh/uv/) or pipx:

```bash
git clone https://github.com/contactcolecampbell/aura-theme-generator.git
cd aura-theme-generator
./install.sh
```

That installs the `aura-theme-generator` program into your home folder and runs
`aura-theme-generator setup`, which adds the widget and the wallpaper fade plugin, starts the
background service and puts the widget on your panel. Run it in a terminal inside your Plasma
session. The first wallpaper arrives within a minute or two. To do the two steps yourself:

```bash
uv tool install .            # or: pipx install .
aura-theme-generator setup   # --no-panel leaves your panel alone
```

**Arch, CachyOS and other Arch-based systems:** `packaging/arch/PKGBUILD` builds a package with
its dependencies from the official repositories. After installing it, each user runs
`aura-theme-generator setup` once.

**First-time questions.** The first `setup` asks three things, each with a default you take by
pressing Enter:

1. **AI features:** none (photos only, the default), a cloud model with your own API key
   (Anthropic, Google or OpenAI; the key goes into your KDE wallet, never a file), or a local
   model through [Ollama](https://ollama.com).
2. **First theme:** a few words for what your wallpapers should show.
3. **Panel:** whether to add the widget to your panel.

Later runs of `setup` (which is also how an update is applied) keep your choices;
`aura-theme-generator setup --ask` asks again. For scripts, answer on the command line instead:

```bash
aura-theme-generator setup --yes                       # no questions, safe defaults
aura-theme-generator setup --ai cloud --provider gemini --theme "misty forests"
aura-theme-generator setup --ai local --no-panel
aura-theme-generator setup --ask --model gemma4:26b      # offer another Ollama model
```

The recommended local model can look at pictures, which Aura uses to check that a photo fits your
theme. A text-only model works for chat and picks; the photo check is skipped for it.

**What gets downloaded.** The installer fetches Aura's Python libraries and nothing else. It does
not install system programs: if you choose a local model and Ollama is missing, setup prints the
command for your distribution and carries on without AI. The one large download it can start is
the Ollama model (`qwen3.5:9b`, 6.6 GB), and only after you say yes. Drawing wallpapers on your
own graphics card is a separate step with its own command, described next.

**Drawing wallpapers on your own graphics card (optional).**

```bash
aura-theme-generator local-ai            # your graphics cards, and what is installed
aura-theme-generator local-ai install    # asks, then downloads the drawing program and a model
```

`install` fetches a ready-made `sd-cli` from [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp)'s
own releases (one pinned release, checked against its SHA-256) and the Z-Image Turbo model
(7.9 GB), into Aura's data folder. Nothing needs root.

| Graphics card | Build | State |
|---|---|---|
| NVIDIA | CUDA, built by hand | What Aura was developed on (RTX 5070 Laptop, 8 GB). The timings below are from it. |
| AMD, Intel, NVIDIA | Vulkan (40.7 MB), the default | **Not yet run on a real card.** The build installs, starts and accepts Aura's options on a clean Arch system. |
| AMD with ROCm 10.1 | ROCm (`--backend rocm`, 129 MB) | Not tried. |
| NVIDIA | CUDA 12 from upstream (`--backend cuda`, 1.1 GB) | Not tried. |
| none | Processor only (`--backend cpu`) | Not tried; expect many minutes a wallpaper. |

The Vulkan build needs your card's Vulkan driver (on Arch: `vulkan-radeon`, `vulkan-intel` or
`nvidia-utils`, plus `vulkan-icd-loader`); `install` says so when one is missing. On a computer
with two cards, `aura-theme-generator local-ai devices` lists what `sd-cli` can draw on and
`local-ai use DEVICE` picks one. Aura only draws while the computer is plugged in and idle, and
"idle" includes the graphics card: NVIDIA is asked through `nvidia-smi`, AMD through the driver's
`gpu_busy_percent`, Intel through the kernel's per-program counters. If you try an AMD or Intel
card, a report of how it went is very welcome.

`aura-theme-generator doctor` checks what your computer has and what is missing. Aura works
without any API keys; adding them is optional (see below).

**Remove:** `aura-theme-generator uninstall` switches Aura off and gives your desktop back the
wallpaper and colours it had (add `--purge` to delete settings, saved wallpapers and stored keys
too), then `uv tool uninstall aura-theme-generator` removes the program. `./install.sh --uninstall`
does both.

Settings live in `~/.config/aura-theme-generator`, data in `~/.local/share/aura-theme-generator`
and downloaded wallpapers in `~/.cache/aura-theme-generator`. (The shorter `aura` folders belong
to the Arch `aura` package manager and are not touched. An install from before the rename keeps
using them, and its command is still `aura`.)

`packaging/vm-test/vm.py` builds a throwaway Plasma VM to test all of this on a machine that has
never seen Aura.

## Features
- **Smooth Crossfades:** Custom Plasma 6 QML wallpaper plugin (`io.aura.fade`) performs dual-slot GPU opacity fades (default `1800ms`) and waits for the fade to finish before updating KDE colors so transitions never stutter.
- **Follows the Sun:** Subscribes to KDE's `org.kde.NightTime.Manager` (`knighttimed`) with local NOAA solar fallback, automatically tracking `dawn`, `day`, `dusk`, and `night` luminance targets and Dark/Light color schemes.
- **Subtle OKLCH Theme Tinting:** Shifts Plasma (`AuraDynamicA`/`B`), GTK4 accents, and optional Alacritty/Konsole tokens gently toward the wallpaper's hues while locking neutral surface lightness and enforcing WCAG AA contrast (`>= 4.5:1`).
- **Built-in Meta-Themes + Custom Prompts:**
  - `favorites` (`★ Favorites`): cycles only wallpapers you have thumbs-upped.
  - `discover` (`✦ Discover`): fetches **all-new** wallpapers inspired by your favorites and written feedback, never replaying previously shown or banned images.
  - Your own themes (e.g., `"Skiing"`, `"Cyberpunk"`, `"Dogs"`): typing a **name** creates one. Each theme has three parts:
    - **Name**: only a label. Rename it any time (Controls → the edit button under the theme chips, or `POST /api/theme/edit {"slug", "name"}`); what it shows stays the same, names stay unique.
    - **Brief** (`themes.prompt`, shown as "Looking for: …"): what the wallpapers should show, used for photo searches, the art director and the vision check. It starts as the name and is rewritten by the curator model (`aura/theme_card.py`) from the theme's chat and steering notes whenever they change its direction, e.g. Tokyo Streets steered north became "snowy Sapporo narrow streets and alleyways with neon". It keeps the theme's kind of scene and leaves out time of day (Aura matches the light to the sun) and occasional variations ("25% military").
    - **Description**: one or two plain sentences under the theme chips (and as the chip's tooltip), written by the model from the same inputs unless you write your own (`"description"` in the same call). Yours is kept and counts as direction for the brief; empty it to let the model write one again. `themes.description_source` is `ai`, `user` or empty.
    Searches are expanded into phase-aware queries (optionally enhanced via local Ollama `qwen3.5:9b`).
- **Feedback Learning & Replay Bounds:**
  - **Save (thumbs up):** Saves wallpaper persistently in `~/.local/share/aura/favorites/`. Multiple upvotes over separate appearances increase replay frequency sublinearly (`1 + 0.8 ln(u)`), bounded by a hard cooldown (`>= 48h` AND `>= 18` other wallpapers) and capped replay probability (`<= 35%`).
  - **Never show (thumbs down):** Permanently bans the source ID and 64-bit `dHash` across all themes and fades to the next wallpaper. For 10 seconds the applet offers **Undo** (`POST /api/undo_ban`); the files wait in `~/.local/share/aura/pending-delete/` and are deleted when that window closes.

## The Light/Dark Switch

In auto mode the switch does not have to happen at the sun's exact minute (`aura/dusk.py`):

- From 15 minutes before, the current palette softens toward the other side.
- It switches at the first good moment: screen locked or off, 30 s without keyboard or mouse, or a
  fullscreen video. While you are active it waits up to 30 minutes after the sun (2 hours if the
  processor is busy), and never switches during other fullscreen apps. **Next** brings an overdue
  switch with it.
- It comes with a new photo. T3 Code and the wallpaper fade over 15 s (T3's text swaps halfway
  through); KDE apps can only change at once, so they do at the halfway point.
- The new palette starts soft and deepens over 15 minutes.

Turn off KDE's own automatic day/night global theme (`AutomaticLookAndFeel` in `kdeglobals`), or it
switches at sunset regardless.

## AI Wallpapers (optional)
When "Mix in AI-generated wallpapers" is on, Aura tries each image generator in turn until one works:
1. **Gemini**, then **OpenAI** (if their keys are set; Gemini's free tier does not include image models).
2. **Cloudflare Workers AI**: free daily allowance of 10,000 "neurons" (resets 00:00 UTC), about 6 FLUX.2 klein 9B
   images at ~2 MP, then klein 4B and FLUX.1 schnell. Needs an account ID and an API token with Workers AI access
   (Configure → API Keys → Image generation).
3. **A local model** through stable-diffusion.cpp on the GPU, **only while plugged in and the computer is
   mostly idle**: 1-minute load under 35 % of the cores, CPU under 30 % over a 1 s sample, GPU under 25 %,
   and enough free RAM for the model (weights are offloaded to RAM on the 8 GB GPU). Times and RAM below were
   measured at 1792×1120 on the RTX 5070 Laptop; the RAM need is the measured use plus 2 GB headroom. Pick it
   in Configure → General → **Local model** or with `aura ai model <key>`:
   - `z-image-turbo` (default, lighter): Z-Image Turbo Q6_K, Apache-2.0, ~42 s per wallpaper, 8.5 GB RAM free.
   - `krea2-turbo` (heavier): Krea 2 Turbo Q6_K with Qwen3-VL 4B, ~84 s, 14.5 GB RAM free. Krea 2 Community
     License: free for personal use and under US$1M yearly revenue; asks for content filtering and its
     Acceptable Use Policy.
   - `ernie-image-turbo` (heavier): ERNIE-Image-Turbo Q8_0 with Ministral 3 3B, Apache-2.0, ~58 s,
     12.5 GB RAM free.
   - `auto` ("Alternate Krea 2 and ERNIE"): the two heavier models take turns, and every AI wallpaper
     remembers which model drew it (`wallpapers.gen_model`). A Save counts as a like for that model while
     the picture stays saved, a Never show as a dislike. Once the votes add up, each new scene goes to the
     model more likely to be liked for scenes like it: votes count most for the same theme and time of day
     and for shared subjects (city streets, neon, snow, landscapes, rain, vehicles, people, night sky,
     interiors, festive), and the other model still gets an occasional turn (Thompson sampling,
     `aura/model_chooser.py`). If the chosen model does not fit in the RAM free right now, the other one
     draws. Configure shows how many each drew and how they were voted on; the log says why each was picked.
   `aura-theme-generator local-ai install --model <key>` downloads and checksums a model (and the drawing
   program, if there is none yet) into the `local-model` folder of Aura's data folder; see Install above for
   which graphics cards that covers. It runs `scripts/setup-local-model.sh`, which also works by hand. The
   timings above are for a hand-built CUDA `sd-cli`; other builds are untimed and get three to ten times as
   long before a render is given up on. A heavy model that is not downloaded falls back to Z-Image Turbo.
A generator that hits its quota is skipped until its cooldown ends (Cloudflare: until its daily reset).

**How much AI:** `ai_wallpaper_ratio` (Configure → General → "At most", or `aura ai ratio 25`) is the most
AI-generated wallpapers Aura shows, as a share of the last 20 wallpapers. When one more would push the share
above it, AI candidates are skipped and a photo is shown instead; below it, AI wallpapers are favoured. 0% shows
none, 100% removes the limit. A photo-less pool still shows AI rather than nothing, and AI wallpapers you ask
for in chat are still shown. The overnight batch is sized to the same ceiling.

**Ready to flip through:** Aura keeps at least 4 unseen AI wallpapers ready for the active theme's current
time of day (`ai_ready_min`, 0-12), so pressing Next quickly never runs out. They are drawn one at a time,
30 s apart (doubling only after draws that produce no picture, up to 15 minutes), separately from photo fetching:
photos keep coming as before, and AI wallpapers beyond their share of the pool (`ai_wallpaper_ratio`) don't
count toward it. Next never waits for a drawing unless nothing at all is ready. Steering a custom theme keeps its unshown AI
pictures and re-checks them against the new brief (when vision checks are on), dropping only those that no
longer fit.

### Overnight full-size wallpapers
Daytime local renders stay at about 2 MP (1792×1120 on a 2560×1600 screen) so they finish in a minute or two.
**Overnight** (Configure → General → Overnight, or `aura ai overnight auto 1-6`) the local model draws
wallpapers at the screen's full size between 01:00 and 06:00 local time (configurable), one at a time, and
only while the session is locked, the computer is plugged in and it is otherwise idle (the same CPU/GPU/RAM
limits as above).

By default it runs in **Automatic** mode (`overnight_ai_mode = "auto"`): each night it predicts how many fresh
wallpapers you cycle in a day from the last 28 completed cycle days (70th percentile, 7-day half-life), scales
by your effective AI share (shrunk toward `ai_wallpaper_ratio`, and never above it) and learned solar-phase mix, subtracts unseen
AI wallpapers already queued for each phase, and caps the target cleanly to your overnight window and cache
budget (falling back to 4 before a full cycle day is logged; you can also switch to a fixed nightly count or
turn it off). Each render passes the same brightness and vision checks as any other and counts toward that
phase's AI share, so the day draws fewer. Cloud generators are never used overnight. Wallpapers from the batch
are marked `wallpapers.gen_batch = 'overnight'`; unseen AI wallpapers are the last to be evicted from the
cache. A night stops after twice its target of failed or rejected tries.

How big each model draws, measured on the RTX 5070 Laptop (8 GB) with a 2560×1600 screen:
- Krea 2 draws cleanly at the full 2560×1600: about 186 s, 10.6 GB of RAM in use. This is what the overnight
  batch uses it for.
- ERNIE and Z-Image start repeating objects above about 2 MP (ERNIE drew the same chalet several times at
  2560×1600), so they stay at 1792×1120 overnight too.
- 4K (3840×2400) does not run on this GPU: one Krea 2 sampling step needs about 12.4 GB of GPU memory, more
  than the card has, and `GGML_CUDA_ENABLE_UNIFIED_MEMORY=1` does not help because stable-diffusion.cpp
  still caps its memory plan at the card's size. On the CPU alone (`--backend diffusion=cpu`, 24 cores) a step
  takes about 83 s at 1024×640, which puts a 4K wallpaper at roughly 6-7 hours. A 4K wallpaper would need
  a tiled upscale-and-refine pass instead, which only pays off on a 4K screen.

## Art Direction for AI Wallpapers
Before each AI wallpaper the curator model writes one specific, photographable scene (place, weather,
foreground to background detail, lens or film) instead of a generic template. Its house rules come from a
review of 25 test images: realism first; no creatures outside their habitat, planets, impossible physics,
movie spaceships, cliff faces as the subject, telephoto skylines or stacked cliches. **Imaginative touches**
(Configure → General, or `aura ai imagination never|sometimes|often`) sets how often a wallpaper gets one
believable made-up detail, like sky lanterns under an aurora or a stone giant half-buried in the snow
(Sometimes = about 1 in 3). Every touch shares the scene's age and weather (worn, weathered, dusted with the
same snow or haze), never clean or brand-new against a rough scene, and has a purpose the frame shows: it is in
use, moored, tended or part of the place's life, never set down only as decoration. Flying things are a rare extra, never the
point: by day or night, about one touch in seven may be one, and only for street and town themes
(`TOUCH_FLYING` / `TOUCH_FLYING_DAY` in `aura/art_director.py`): a few paper lanterns drifting at roof
height, glowing after dark and unlit by day, with the scene set in streets, alleys, markets or a harbor.
Other themes get none, and the art director leaves them out when the place it pictures has no natural spot
for them. Hot-air balloons, tethered lanterns and airships (drifting free, then moored at a mast) were tried
and dropped (2026-12-04) as out of place. Flying touches only come when Krea 2 is installed and its RAM is free, and Krea 2 draws
them, since ERNIE leaves most flying things out. No drones or quadcopters anywhere
(image models draw the words drone, quadcopter, rotor, propeller, air taxi and VTOL as quadcopters, so a
scene that uses one is rewritten), and no air-cars: the local models drew them as floating minivans,
saucers or with headlight beams. Every Save / Never show on an AI wallpaper, with its note, becomes an example
the art director sees next time; undoing or unhiding removes it. `POST /api/ai/scenes`
(`{"theme": "tokyo-streets", "count": 3, "phase": "night", "imaginative": true, "flying": "lanterns"}`;
`"flying"` takes `"lanterns"`, `"airship"`, `true` (picked from the theme) or `false`) previews scenes without generating images. Without a curator model, the template prompt is used.

## Learning From Notes
The optional "Why?" note on Save / Never show is learned where it belongs: notes about the theme's subject stay
with that theme, notes about quality, composition, clutter, people or style go to the global taste, and mixed
notes go to both. A quick heuristic decides at once; the curator model refines it when one is available. The note
field briefly confirms where it went. A note says what you want whatever the vote: "focus on tight alleys
instead of wide panoramas" on a Never show boosts tight alleys and avoids wide panoramas.

## Hidden Wallpapers
Saved tab → eye button lists everything marked Never show (newest first, with your note) and can **Unhide** it,
which also removes that vote from the taste profiles.

## CLI Usage (`aura`)
```bash
aura status                    # Current theme, solar phase, wallpaper, and accent
aura next                      # Crossfade immediately to the next wallpaper
aura up "clean composition"    # Thumbs up (+ optional learning reason)
aura down "too cluttered"      # Permanent ban + skip immediately
aura theme "skiing"            # Create or activate a custom theme prompt
aura theme favorites           # Cycle only favorited wallpapers
aura theme discover            # All-new wallpapers similar to favorites
aura themes                    # List all themes
aura mode auto|light|dark      # Solar mode override
aura tint off|subtle|balanced  # Surface tint strength
aura pause [minutes]           # Pause automatic hourly rotation
aura resume                    # Resume rotation
aura favorites                 # List favorites
aura history                   # Recent rotation log
aura ai imagination sometimes  # Imaginative touches in AI wallpapers: never|sometimes|often
aura ai model auto             # Local model: z-image-turbo|krea2-turbo|ernie-image-turbo|auto
aura ai overnight auto 1-6     # Auto-predict overnight full-size AI wallpapers (or N / off), 01:00-06:00
aura ai overnight now          # Start drawing today's remaining predicted supply right now
aura ai reflect [theme]        # Run overnight post-mortem reflection immediately (heal prompt/taste drift)
aura keys list                 # Check provider API key status
aura keys set unsplash         # Store optional key securely in KWallet
aura restore                   # Restore original desktop wallpaper & color scheme
```

## Optional API Keys (Stored in KWallet)
Aura works immediately using keyless sources (**Wallhaven SFW**, **Openverse**, **Wikimedia Commons**, **NASA Images**, and local folders in `~/Pictures/Wallpapers`).
To also enable **Unsplash**, **Pexels**, or **Pixabay**, store free API keys securely in KWallet via:
- right-click Aura → **Configure Aura Wallpaper…** → **API Keys**, or
- `aura keys set unsplash` / `aura keys set pexels` / `aura keys set pixabay`

## Plasma Applet (`io.aura.applet`)
- **Left-click:** Opens the popup with three tabs: **Chat** (AI curator), **Saved** (gallery) and **Controls** (preview, theme chips, Pause / Next, Tint and Light/Dark).
- **Middle-click:** Instant next wallpaper.
- **Right-click:** Next, Save, Never Show Again, Pause/Resume, Restore Original Desktop, and **Configure Aura Wallpaper…** (General and API Keys pages; the gear in the popup header opens it too).
- Upgrade the installed copy with plasmashell stopped so the system tray keeps its applet order:
  `systemctl --user stop plasma-plasmashell && kpackagetool6 -t Plasma/Applet -u plasma-applet/io.aura.applet && systemctl --user restart aurad && systemctl --user start plasma-plasmashell`

## Rollback / Uninstall
```bash
aura restore
systemctl --user disable --now aurad.service
kpackagetool6 -t Plasma/Applet -r io.aura.applet
kpackagetool6 -t Plasma/Wallpaper -r io.aura.fade
```

## Licence

Aura Theme Generator is free software under the GNU General Public License, version 2 or (at your
option) any later version. See [LICENSE](LICENSE). It comes with no warranty.

Wallpapers are fetched from their own sources (Wikimedia Commons, Wallhaven, Openverse and
others) and keep their own licences; Aura shows each photo's title, author and source in the widget.

