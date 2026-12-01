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
  - **👍 Thumbs Up:** Saves wallpaper persistently in `~/.local/share/aura/favorites/`. Multiple upvotes over separate appearances increase replay frequency sublinearly (`1 + 0.8 ln(u)`), bounded by a hard cooldown (`>= 48h` AND `>= 18` other wallpapers) and capped replay probability (`<= 35%`).
  - **👎 Thumbs Down:** Permanently bans the source ID and 64-bit `dHash` across all themes, deletes the file immediately, and fades to the next wallpaper.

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
- Tray Popover → `⚙ Settings`, or
- `aura keys set unsplash` / `aura keys set pexels` / `aura keys set pixabay`

## System Tray (`aura-tray`)
- **Left-click:** Opens the native-themed control popover (thumbnail preview, palette dots, 👍/👎 + optional reason, theme prompt input, theme pills, solar/tint controls, Settings).
- **Middle-click:** Instant next wallpaper.
- **Right-click:** Quick menu (👍, 👎, Next, Themes, Solar Mode, Theme Tint, Pause/Resume, Restore Desktop).

## Rollback / Uninstall
```bash
aura restore
systemctl --user disable --now aura-tray.service aurad.service
kpackagetool6 -t Plasma/Wallpaper -r io.aura.fade
```
