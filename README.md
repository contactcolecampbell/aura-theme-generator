# Aura — Sun-Tracking Adaptive Wallpaper & Subtle Theme Engine

Aura is a lightweight KDE Plasma 6 (Wayland) wallpaper & adaptive color engine with sun-tracking Dark/Light transitions, multi-source discovery, thumbs-up/down preference learning, and smooth GPU crossfading.

## Features
- **Smooth Crossfades:** Custom Plasma 6 QML wallpaper plugin (`io.aura.fade`) performs dual-slot GPU opacity fades (default `1800ms`) and waits for the fade to finish before updating KDE colors so transitions never stutter.
- **Follows the Sun:** Subscribes to KDE's `org.kde.NightTime.Manager` (`knighttimed`) with local NOAA solar fallback, automatically tracking `dawn`, `day`, `dusk`, and `night` luminance targets and Dark/Light color schemes.
- **Subtle OKLCH Theme Tinting:** Shifts Plasma (`AuraDynamicA`/`B`), GTK4 accents, and optional Alacritty/Konsole tokens gently toward the wallpaper's hues while locking neutral surface lightness and enforcing WCAG AA contrast (`>= 4.5:1`).
- **Built-in Meta-Themes + Custom Prompts:**
  - `favorites` (`★ Favorites`): cycles only wallpapers you have thumbs-upped.
  - `discover` (`✦ Discover`): fetches **all-new** wallpapers inspired by your favorites and written feedback, never replaying previously shown or banned images.
  - Custom prompts (e.g., `"skiing"`, `"mountains"`, `"cyberpunk"`, `"dogs"`): expanded into phase-aware queries (optionally enhanced via local Ollama `qwen3.5:9b`).
- **Feedback Learning & Replay Bounds:**
  - **Save (thumbs up):** Saves wallpaper persistently in `~/.local/share/aura/favorites/`. Multiple upvotes over separate appearances increase replay frequency sublinearly (`1 + 0.8 ln(u)`), bounded by a hard cooldown (`>= 48h` AND `>= 18` other wallpapers) and capped replay probability (`<= 35%`).
  - **Never show (thumbs down):** Permanently bans the source ID and 64-bit `dHash` across all themes and fades to the next wallpaper. For 10 seconds the applet offers **Undo** (`POST /api/undo_ban`); the files wait in `~/.local/share/aura/pending-delete/` and are deleted when that window closes.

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
- **Left-click:** Opens the popup with three tabs: **Chat** (AI curator), **Saved** (gallery) and **Controls** (preview, optional "Why?" note with Save / Never show, Refine, theme chips, Pause / Next, Tint and Light/Dark).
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
