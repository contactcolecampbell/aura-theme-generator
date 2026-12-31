# Getting started with Aura

Aura changes your KDE Plasma wallpaper through the day and tints your desktop colours to match
each one. It follows the sun: brighter photos and a light desktop by day, darker photos and a dark
desktop at night. This guide gets you from nothing to a working setup in about five minutes, then
shows what the buttons do.

![Aura's widget open over a northern lights wallpaper](images/controls.jpg)

*The widget's Controls tab, with a "Northern Lights" theme at night.*

## What you need

- KDE Plasma 6 on Wayland
- Python 3.12 or newer, and `git`
- `uv` or `pipx` (Arch: `sudo pacman -S uv`, Fedora: `sudo dnf install uv`,
  Debian/Ubuntu: `sudo apt install pipx`)

You do not need an account, an API key or root access.

## 1. Install

Open a terminal inside your Plasma session (Konsole is fine) and run:

```bash
git clone https://github.com/contactcolecampbell/aura-theme-generator.git
cd aura-theme-generator
./install.sh
```

The installer asks three questions. Pressing Enter takes the answer in brackets.

```text
1. AI features
     1) No AI: photos only (you can add it later)
     2) Cloud model: your own API key from Anthropic, Google or OpenAI
     3) Local model: runs on this computer with Ollama (free, private, 6.6 GB download)
   Choice [1]:

2. First theme
   What should your wallpapers show? A few words, like "misty forests" or
   "Tokyo streets at night". You can add more themes later.
   Theme [mountains]: misty forests

3. Panel
   Add the Aura widget to your panel? [Y/n]:
```

If you are not sure, press Enter for questions 1 and 3 and type a few words for question 2. You
can change all three later.

When it ends with `Aura is set up.`, the Aura icon is on your panel and your wallpaper changes
within about a minute.

> **"command not found"?** `uv` puts programs in `~/.local/bin`. If your terminal does not look
> there, run `uv tool update-shell` and open a new terminal, or type the full path:
> `~/.local/bin/aura-theme-generator`.

Two commands tell you how things stand:

```bash
aura-theme-generator doctor    # what this computer has, and anything that is missing
aura-theme-generator status    # the current theme, wallpaper and time of day
```

## 2. The widget

Click the Aura icon on the panel. The line at the top right shows the time of day Aura is working
to, when the sun next rises or sets, and how long until the next wallpaper. The button beside it
opens the settings.

**Controls** is the tab to start with. From top to bottom:

- **The current wallpaper**, with its title, photographer, source and licence. The links open the
  photo's own page. The five dots are the colours Aura took from it.
- **Themes.** One button for each theme, and **New theme** to add one.
- **Pause** and **Next.**
- **Light/Dark.** Auto follows the sun. Light or Dark keeps one all day.
- **Tint.** How strongly your desktop takes on the wallpaper's colours: Off, Subtle or Balanced.
- **Drift.** How the colours move to those of a new wallpaper: at once (Off), over about 20
  seconds, or slowly across the whole time until the next wallpaper.

**Chat** shows the current wallpaper with **Save** and **Never show**, and a box for steering your
wallpapers in plain words, such as "darker and moodier" or "less cluttered". The chat needs an AI
model (see [Adding AI](#5-adding-ai-optional)). Save and Never show work without one.

![The Chat tab](images/chat.jpg)

**Saved** is the gallery of wallpapers you have saved.

Two shortcuts on the panel icon: middle-click for the next wallpaper, right-click for a menu with
Next Wallpaper, Save Wallpaper, Never Show Again, Pause 1 Hour, Restore Original Desktop and
Configure Aura Wallpaper.

## 3. Everyday use

### Tell it what you like

- **Save** keeps the wallpaper. Saved wallpapers come back from time to time, and what you save
  shapes what Aura picks next.
- **Never show** removes the wallpaper for good and moves to the next one. You have 10 seconds to
  press **Undo**. Later, the eye button on the Saved tab lists everything you have hidden and can
  bring a wallpaper back.
- **Why?** is an optional note sent with either button, such as "love the fog" or "too
  cluttered". Aura learns from it.

### Themes

A theme is a few words for what you want to see. On the Controls tab press **New theme**, type
something like `Tokyo streets`, and press **Create**. Click a theme's button to switch to it. The
pencil renames or describes the current theme, and the ✕ on a button deletes that theme.

Three themes are built in:

- **Favorites** shows only wallpapers you have saved.
- **Discover** shows wallpapers you have not seen, chosen from what you have saved and said.
- **Live Music** shows scenes that follow the music you are playing.

Short, concrete themes work best: "desert dunes", "autumn leaves", "northern lights". If a theme
finds few photos, use fewer or simpler words.

### Day and night

Aura splits the day into dawn, day, dusk and night, and shows photos whose brightness fits. Around
sunrise and sunset it switches your desktop between light and dark. It waits for a quiet moment to
do that, such as a locked screen or a pause in typing, so the change does not happen under your
hands.

The sun times come from Plasma's own day and night settings if you have set your location there.
Otherwise Aura works them out from your time zone. To stay dark all day, set **Light/Dark** to
Dark.

If you have switched on Plasma's own automatic light and dark theme, switch it off, or the two
will disagree.

## 4. Settings

Right-click the panel icon and choose **Configure Aura Wallpaper**, or press the settings button
in the widget.

![The General page of the settings](images/settings-general.jpg)

On the **General** page:

- **Change wallpaper every** sets how often the wallpaper changes. It starts at 15 minutes.
- **Crossfade** sets how long the fade between two wallpapers takes.
- **Local folders** are folders of your own pictures that Aura mixes in. `~/Pictures/Wallpapers`
  is there from the start.
- **Also recolor** picks the apps that follow the wallpaper's colours along with Plasma. GTK 4
  apps are on from the start. Konsole, Alacritty and the others are off until you tick them.
- Further down are the options for music, AI and wallpapers drawn overnight.

The **API Keys** page is where optional keys go. Free keys for Unsplash, Pexels or Pixabay give
Aura more photos to choose from. Keys are kept in your KDE wallet, never in a file.

![The API Keys page of the settings](images/settings-keys.jpg)

## 5. Adding AI (optional)

Aura does its main job without AI. A model adds three things: the chat, better picks, and a check
that each photo fits your theme before you see it.

- **A cloud model.** Get an API key from Google (Gemini), Anthropic or OpenAI. Add it on the API
  Keys page, or run `aura-theme-generator setup --ask` and choose 2. What you use goes on your
  own account with that service.
- **A local model.** Free and private, through [Ollama](https://ollama.com). Install Ollama, then
  run `aura-theme-generator setup --ask` and choose 3. It offers to download the model (6.6 GB).

With a model in place, Aura can also draw some of your wallpapers: tick **Mix in AI-generated
wallpapers** on the General page. Drawing them on your own graphics card is possible too. That is
a separate, larger setup, described in the [README](../README.md).

## 6. The same from a terminal

Everything in the widget has a command.

```bash
aura-theme-generator status                        # theme, wallpaper, time of day
aura-theme-generator next                          # next wallpaper now
aura-theme-generator up "love the fog"             # save, with an optional note
aura-theme-generator down "too busy"               # never show again, with an optional note
aura-theme-generator theme "tokyo streets"         # make a theme, or switch to it
aura-theme-generator theme favorites               # only saved wallpapers (or: discover)
aura-theme-generator themes                        # list your themes
aura-theme-generator steer "more fog, no people"   # nudge the current theme
aura-theme-generator delete-theme tokyo-streets    # the short name from `themes`
aura-theme-generator pause 30                      # hold this wallpaper for 30 minutes
aura-theme-generator resume
aura-theme-generator mode dark                     # auto, light or dark
aura-theme-generator tint balanced                 # off, subtle or balanced
aura-theme-generator favorites                     # list saved wallpapers
aura-theme-generator history                       # what was shown lately
aura-theme-generator keys list                     # which keys are set
aura-theme-generator keys set unsplash             # add a key; it asks for it, hidden
```

`aura-theme-generator --help` lists the rest.

## 7. If something is not right

| What you see | What to do |
|---|---|
| `command not found` | See the note in step 1 about `~/.local/bin`. |
| No new wallpaper after a few minutes | Run `aura-theme-generator status`, then `doctor`. Aura does not change the wallpaper while the screen is locked. |
| "No matching wallpapers found" | The theme's words found too few photos. Try simpler words. The free photo sources also limit how much they are asked in an hour, so try again later, or add a free key on the API Keys page for more sources. |
| An app does not change colour | Only Plasma and the apps ticked under **Also recolor** follow the wallpaper. |
| The chat says it needs an AI model | See [Adding AI](#5-adding-ai-optional). Everything else works without one. |
| You want your old desktop back for a while | Pause, then right-click the icon and choose Restore Original Desktop. |
| You want to see what Aura is doing | `journalctl --user -u aura-theme-generator -f` |

## 8. Update and remove

To update, go back to the folder you cloned:

```bash
cd aura-theme-generator
git pull
./install.sh
```

Your settings, themes and saved wallpapers are kept, and the questions are not asked again. If it
says the widget was updated, log out and back in to load the new one.

To remove Aura:

```bash
./install.sh --uninstall            # switch Aura off, give your wallpaper and colours back, remove the program
./install.sh --uninstall --purge    # the same, and delete settings, saved wallpapers and stored keys
```

Without `--purge`, your settings stay in `~/.config/aura-theme-generator`, your saved wallpapers
in `~/.local/share/aura-theme-generator` and downloaded photos in `~/.cache/aura-theme-generator`.

## Photo credit

The wallpaper in the screenshots is
[Northern lights over Mývatn (Iceland)](https://commons.wikimedia.org/wiki/File:039_Northern_lights_over_M%C3%BDvatn_(Iceland)_Photo_by_Giles_Laurent.jpg)
by Giles Laurent, [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0), from Wikimedia
Commons. The screenshots that include it are shared under the same licence.
