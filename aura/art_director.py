"""Art direction for AI wallpapers: one specific, believable photograph per generated image.

The house rules come from Cole's review of 25 test images (2026-12-02) and his later notes (no
quadcopter drones, 2026-12-03: flying things are rare, futuristic and part of the scene). Realism
comes first.
An imaginative touch is a made object, light or vehicle, or a real natural effect, that could
physically be there. Creatures out of their habitat, planets and broken physics are never
allowed. Every verdict on an AI wallpaper (the review, then each later Save / Never show on one)
is shown to the model as an example, so the direction keeps learning.
"""

from __future__ import annotations

import logging
import random
import re
from dataclasses import dataclass
from typing import Any

import aiohttp

LOG = logging.getLogger(__name__)

# Chance that an AI wallpaper gets one imaginative touch (Configure → "Imaginative touches").
IMAGINATION_ODDS = {"never": 0.0, "sometimes": 0.33, "often": 0.66}
# Share of those touches that are a flying thing. Cole, 2026-12-03: drones had become a habit and
# "stand out too much ... especially at night"; flying things should blend into the scene. Left to
# the model, they were in nearly every touch or in none, so the code decides, and only from the
# TOUCH_FLYING below.
# Cole, 2026-12-04 (`flying-live5/`): flying things "should be placed only as relevant to the photo
# and don't need to be in every render"; they are not what the app is about. So they are rarer,
# only for themes whose places call for one, and the art director may leave one out.
FLYING_SHARE = 0.15

HOUSE_RULES = """\
You are the art director of Aura, a desktop wallpaper app. Describe ONE photograph for an image \
model to render as the user's wallpaper.

The user's favourite AI wallpapers are believable real places with layered detail and \
atmosphere, for example: a quiet lantern-lit Tokyo side street at night in the rain; a rainy \
alley at 2 a.m. with a figure under a clear umbrella and red neon blooming on wet asphalt; an \
overhead view of a scramble crossing full of glowing umbrellas; a neon megacity street in heavy \
rain with steam and street-food stalls.

Rules:
1. Photorealistic and physically believable: real light, materials, weather and scale.
2. Be specific: one particular place and moment, the weather, a few concrete details in the \
foreground, middle and background, and a camera or film choice ("35mm on Cinestill 800T", \
"50mm f/1.8", "aerial photograph").
3. People, if any, are small, seen from behind or at a distance, at natural scale.
4. Compose for a desktop: layered depth with calm areas. Never a single object alone in an \
empty landscape. Everything in the frame has a reason to be where it is.
5. Describe only what is in the frame. Never write negations like "no people" or "without \
cars": image models draw every noun you name.
6. Screens and signs glow as colored light, out of focus or far away, never readable text.
7. No flying craft unless the theme is about them or the next paragraph asks for one. Never a \
drone or quadcopter: they stand out, above all at night. Never write the words drone, \
quadcopter, rotor, propeller, air taxi or VTOL, because image models draw any of them as a \
quadcopter. No spotlights or searchlights: their beams glare. Other vehicles look like \
plausible real engineering (trains, trams, industrial machines), never like movie spaceships.
8. Never: animals or creatures outside their real habitat (koi in the air, jellyfish in a \
street, a whale in the clouds); planets, extra moons, galaxies or outer space; impossible \
physics or light (floating rocks, upward rain or waterfalls, house-sized snowflakes, a galaxy \
as a lighthouse beam); sheer cliff faces as the main subject; distant city skylines in \
telephoto (they render fake); stacked cliches (a lone rider on an empty road under \
searchlights).
"""

TOUCH_ON = """\
Add exactly ONE imaginative touch: something that does not exist today but could physically \
stand, hang or fly there, lit by the scene's own light and at a believable scale. It must be a \
made thing (an object, structure, artwork, lantern or vehicle designed for that world) or a \
rare but real natural effect (bioluminescence, aurora). Touches the user loved: a colossal ancient stone face \
half-buried in an alpine snowfield with ski tracks curving past it; thousands of paper sky \
lanterns rising from a snowbound village under an aurora; a giant glass snow globe holding a \
tiny Christmas market, standing in a moonlit meadow; a weathered derelict hull half-buried in \
desert dunes with a camel caravan crossing its shadow. It shares the place's age and weather \
(worn, weathered, dusted with the same snow, rain or haze), never clean or brand-new against a \
rough scene. It has a purpose there that the frame shows: it is in use, moored, tended or part \
of the place's life, the way ski tracks curve past the stone face, the village releases the \
lanterns, the market fills the globe and the caravan crosses the hull's shadow; never set down \
in the scene or the sky only as decoration. Keep it subtle enough that the photo still reads as \
real.\
"""



# Cole's verdicts. On 16 test renders (2026-12-04, `model-bakeoff-2026-12-03/flying-test/`):
# floating lanterns "great", an airship "could be cool if used sparingly in appropriate context";
# kites and a glider "horrible", tethered aerostats "very weird". On 13 renders the art director
# wrote (`flying-live/`): the Japanese street lanterns "great"; hot-air balloons and lantern
# balloons in the Alps "very out of place. Too perfect against a very rough and weathering
# atmosphere"; the alpine airships "great, but again slightly out of place". So: lanterns only
# in town streets, a weathered airship veiled by the weather in the mountains and open country, both
# after dark (by day the airship looked pasted on), no balloons. Given both and asked to pick by
# place, the art director drew lanterns at alpine huts and airships "at roof height" in narrow
# alleys, so the code picks one from the theme and the scene is composed for it. On the next 8
# (`flying-live3/`): the Tokyo lanterns good; every airship, drifting far off over the Alps, "out of
# place. There needs to be a purpose for anything being in frame ... an airship over the city needs
# to be docked at a mast or something like that". So the airship is always moored at a mast, at
# work, and every touch has to show what it is there for (TOUCH_ON).
# Air-cars and other futuristic craft drew badly before that (craft-test/). What each looks like
# lives here, not in rule 7: described in the rules, the art director added flying things to
# scenes that had not asked.
_LANTERNS = (
    "a few small round paper lanterns drifting on their own at roof height, glowing as warm and "
    "soft as the scene's own lanterns and windows, some near and some far"
)
_AIRSHIP = (
    "one long, cigar-shaped working airship, as long as a row of houses but far enough away to take "
    "up only a small part of the frame, moored by its nose to the "
    "top of a tall, rust-streaked steel lattice mooring mast, its envelope of faded, stained grey "
    "canvas dusted by the same snow, rain or haze as everything around it, mooring lines running "
    "down to the ground and a row of small warm windows along its gondola. It is seen from the same "
    "eye level and lens as the rest of the photograph, at the size that distance gives it, and lit "
    "only by the scene's own light (its windows, the mast's work lamps, the sky) with soft shadows "
    "that match"
)
_ONLY_IF_IT_FITS = (
    "Use it only if the place you picture has a natural spot for it; otherwise leave it out and make "
    "the touch something on the ground instead."
)
TOUCH_FLYING = {
    "lanterns": (
        f"This time the touch is floating lanterns: {_LANTERNS}. Set the scene down in a town or "
        "city's streets, alleys, markets or harbor, where people hang lanterns; never in the "
        "mountains or open country, where they look too neat. " + _ONLY_IF_IT_FITS
    ),
    "airship": (
        f"This time the touch is {_AIRSHIP}. The mast belongs to the place and the airship is there "
        "to do a job: it supplies a mountain station or hut, carries passengers from a village or "
        "harbor, or calls at a mast on a tall building's roof above a city, seen from a rooftop or "
        "across open ground. The place is the subject and the airship a supporting detail in the "
        "background; a hint of the work at the mast's foot (crates, a lit gangway, a figure) is "
        "enough. Never an airship flying free across the sky, and never down in a narrow street, "
        "alley or courtyard. " + _ONLY_IF_IT_FITS
    ),
}
# The art director still set a moored airship's mast down in a narrow snowy alley once
# (`flying-live4/` #9), so such a scene is written again.
_AIRSHIP_CRAMPED = re.compile(r"\b(alley\w*|backstreets?|back streets?|narrow (?:streets?|lanes?)|courtyards?)\b")
# Which one suits a theme: lanterns for streets and towns, the airship for wild country.
_TOWN_THEME = re.compile(
    r"\b(streets?|alley\w*|lanes?|city|cities|towns?|urban|downtown|tokyo|kyoto|osaka|sapporo|"
    r"hokkaido|japan\w*|market\w*|harbou?rs?|neon|izakaya\w*)\b"
)
_WILD_THEME = re.compile(
    r"\b(alp\w*|ski\w*|mountain\w*|peaks?|valleys?|glacier\w*|ridges?|hik\w*|forests?|lakes?|"
    r"coast\w*|seas?|ocean\w*|desert\w*|tundra|wilderness|landscapes?|fjords?)\b"
)
# Only Krea 2 reliably draws them; ERNIE left most of them out of the picture (flying-test).
FLYING_TOUCH_MODEL = "krea2-turbo"

TOUCH_GROUNDED = """\
This time the touch stands on the ground, hangs or glows in place, like the touches above; it is \
not a flying craft.\
"""

TOUCH_OFF = """\
No imaginative touch this time: everything in the frame exists in the theme's world (today's \
world, or plausible near-future technology for a futuristic theme).\
"""

OUTPUT_FORMAT = (
    'Reply with JSON only: {"scene": "<the photograph in one paragraph of 60-110 words>", '
    '"title": "<a 3-6 word title>"}'
)

# What the picture must look like at each time of day. The daemon rejects images whose
# brightness does not match the sun, so the scene and the final prompt both carry this.
_PHASE_CUES = {
    "dawn": "Early morning just before sunrise: soft low light, a pastel sky, gentle mist.",
    "dawn_dark": (
        "Pre-dawn twilight: dim deep-blue light with a faint warm glow on the horizon, "
        "a muted, dark exposure."
    ),
    "day": "Bright natural daylight with an open, well-lit exposure.",
    "dusk": (
        "Blue hour just after sunset: a deep blue sky with a last warm glow on the horizon, "
        "a darker exposure."
    ),
    "night": "Night: a low-key dark exposure with deep blacks and a few strong light sources.",
}

PROMPT_SUFFIX = (
    "Photorealistic full-bleed widescreen photograph. Strictly no text overlays, captions, "
    "logos, watermarks, borders or split panels."
)

# Words that always break the house rules unless the theme itself asks for them, with the rule.
_FORBIDDEN: dict[str, int] = {
    "planet": 8,
    "galaxy": 8,
    "galaxies": 8,
    "nebula": 8,
    "astronaut": 8,
    "spaceship": 8,
    "starship": 8,
    "two moons": 8,
    "second moon": 8,
    "ringed": 8,
    # Image models draw these as quadcopters, whatever shape the scene asks for (2026-12-03,
    # `model-bakeoff-2026-12-03/craft-test/`: "air-taxi" came out as one, "air-car with a smooth
    # glass canopy" as a rotorless pod).
    "drone": 7,
    "quadcopter": 7,
    "quadrotor": 7,
    "multicopter": 7,
    "multirotor": 7,
    "rotor": 7,
    "propeller": 7,
    "air taxi": 7,  # rendered as a multirotor, like most of today's air taxis
    "air-taxi": 7,
    "evtol": 7,
    "vtol": 7,
    "flying saucer": 7,  # small smooth craft at night came out as one
    "ufo": 7,
    "spotlight": 7,  # drones and craft with spotlights glare at night
    "searchlight": 7,
}

# Futuristic flying craft, which no touch asks for any more (rule 7). Whole words only: "the air
# carries", "a craft beer bar" and "the sky caravan" are fine.
_UNASKED_CRAFT = re.compile(
    r"\b(air[- ]?cars?|flying (?:cars?|craft|vehicles?|taxis?)|hover[- ]?cars?|sky[- ]?cars?|"
    r"sky[- ]?taxis?|aerial taxis?|wingless)\b"
)


@dataclass(frozen=True)
class Scene:
    """One art-directed AI wallpaper."""

    prompt: str  # full prompt for the image model
    scene: str  # the art director's description, kept for learning from votes
    title: str  # display title
    imaginative: bool
    provider: str
    flying: str = ""  # the flying touch it drew: "lanterns", "airship" or ""


def wants_imaginative_touch(level: str, rng: random.Random | None = None) -> bool:
    """Roll whether this AI wallpaper gets an imaginative touch at the configured level."""
    odds = IMAGINATION_ODDS.get(str(level or "").lower(), IMAGINATION_ODDS["sometimes"])
    return (rng or random.Random()).random() < odds


def wants_flying_touch(rng: random.Random | None = None) -> bool:
    """Roll whether an imaginative touch is a flying thing (FLYING_SHARE of touches)."""
    return (rng or random.Random()).random() < FLYING_SHARE


def pick_flying_touch(theme_text: str) -> str:
    """Lanterns for a street or town theme, the airship for wild country, and nothing for a theme
    that is both or neither: a flying thing only where the theme's places call for one."""
    text = theme_text.lower()
    town, wild = bool(_TOWN_THEME.search(text)), bool(_WILD_THEME.search(text))
    if town == wild:
        return ""
    return "lanterns" if town else "airship"


def drawn_flying_touch(scene: str) -> str:
    """Which flying touch a scene ended up with: "airship", "lanterns" or ""."""
    low = scene.lower()
    if "airship" in low:
        return "airship"
    return "lanterns" if re.search(r"\blanterns?\b[^.]*\b(drift|float|hover|ris)", low) else ""


def phase_cue(solar_phase: str, is_dark: bool) -> str:
    phase = (solar_phase or "day").lower()
    if phase == "dawn" and is_dark:
        return _PHASE_CUES["dawn_dark"]
    return _PHASE_CUES.get(phase, _PHASE_CUES["night" if is_dark else "day"])


def compose_prompt(scene: str, solar_phase: str, is_dark: bool) -> str:
    return f"{scene} {phase_cue(solar_phase, is_dark)} {PROMPT_SUFFIX}"


def select_examples(
    examples: list[dict[str, Any]],
    *,
    theme_id: int | None,
    theme_name: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Pick past verdicts to show: this theme's first, then loved and rejected ones from others.

    `examples` come newest first (AuraDB.get_ai_examples).
    """
    name = theme_name.strip().lower()

    def same_theme(ex: dict[str, Any]) -> bool:
        if theme_id is not None and ex.get("theme_id") == theme_id:
            return True
        return bool(name) and str(ex.get("theme_name") or "").strip().lower() == name

    same = [ex for ex in examples if same_theme(ex)]
    picked = same[: max(1, (limit * 6) // 10)]
    loved = [ex for ex in examples if ex not in same and int(ex.get("vote") or 0) > 0]
    rejected = [ex for ex in examples if ex not in same and int(ex.get("vote") or 0) < 0]
    while len(picked) < limit and (loved or rejected):
        if rejected:
            picked.append(rejected.pop(0))
        if len(picked) < limit and loved:
            picked.append(loved.pop(0))
    return picked


def _short(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def format_examples(examples: list[dict[str, Any]]) -> str:
    lines = []
    for ex in examples:
        verdict = "LOVED" if int(ex.get("vote") or 0) > 0 else "REJECTED"
        theme = str(ex.get("theme_name") or "").strip() or "Other"
        note = _short(str(ex.get("note") or ""), 160)
        line = f"{verdict} [{theme}] {_short(str(ex.get('scene') or ''), 230)}"
        lines.append(f'{line} (their note: "{note}")' if note else line)
    return "\n".join(lines)


def _taste_lines(theme_taste: dict[str, Any], global_taste: dict[str, Any]) -> list[str]:
    def terms(profile: dict[str, Any], key: str, limit: int) -> list[str]:
        raw = profile.get(key) or []
        return [_short(str(t), 80) for t in raw if str(t).strip()][:limit] if isinstance(raw, list) else []

    lines = []
    for label, key in (
        ("They like", "likes"),
        ("They dislike", "dislikes"),
        ("Favour these subjects", "subject_boosts"),
        ("Avoid these subjects", "avoid_subjects"),
        ("Style rules", "aesthetic_rubric"),
        ("Their direction for this theme", "steering_notes"),
    ):
        vals = terms(theme_taste, key, 6)
        if vals:
            lines.append(f"{label}: {'; '.join(vals)}.")
    general = terms(global_taste, "aesthetic_rubric", 4) + terms(global_taste, "dislikes", 4)
    if general:
        lines.append(f"General taste across all themes (the theme's own taste wins): {'; '.join(general)}.")
    return lines


def build_request(
    *,
    theme_name: str,
    theme_prompt: str,
    theme_kind: str,
    solar_phase: str,
    is_dark: bool,
    theme_taste: dict[str, Any],
    global_taste: dict[str, Any],
    examples: list[dict[str, Any]],
    recent_scenes: list[str],
    favorite_titles: list[str],
    imaginative: bool,
    flying: str = "",
) -> tuple[str, str]:
    """Return the (system, user) messages for the art director."""
    touch = TOUCH_OFF
    if imaginative:
        touch = TOUCH_ON + "\n" + ((TOUCH_FLYING.get(flying) if is_dark else None) or TOUCH_GROUNDED)
    system = "\n\n".join([HOUSE_RULES.strip(), touch, OUTPUT_FORMAT])
    if theme_kind == "custom":
        parts = [f'Theme: "{theme_name}" (their words: "{_short(theme_prompt, 200)}").']
    else:
        titles = "; ".join(_short(t, 60) for t in favorite_titles[:8] if t)
        parts = [
            "Theme: something new they would love, inspired by their saved wallpapers"
            + (f" ({titles})." if titles else ".")
        ]
    parts.append(f"Time of day (the picture must match it): {phase_cue(solar_phase, is_dark)}")
    parts.extend(_taste_lines(theme_taste, global_taste))
    if examples:
        parts.append("Their verdicts on earlier AI wallpapers (learn from the notes):\n" + format_examples(examples))
    if recent_scenes:
        recent = "\n".join(f"- {_short(s, 160)}" for s in recent_scenes[:4])
        parts.append(f"Recent wallpapers for this theme (make this one clearly different):\n{recent}")
    return system, "\n\n".join(parts)


def _forbidden_word(scene: str, allowed_text: str) -> tuple[str, int] | None:
    """The first house-rule word in the scene and its rule, unless the theme asks for it."""
    lowered = scene.lower()
    allowed = allowed_text.lower()
    for word, rule in _FORBIDDEN.items():
        if word in allowed:
            continue
        if re.search(rf"\b{re.escape(word)}", lowered):
            return word, rule
    if not _UNASKED_CRAFT.search(allowed):
        found = _UNASKED_CRAFT.search(lowered)
        if found:
            return found.group(0), 7
    return None


async def direct_scene(
    session: aiohttp.ClientSession,
    llm: Any,
    *,
    theme_name: str,
    theme_prompt: str,
    theme_kind: str = "custom",
    theme_id: int | None = None,
    solar_phase: str,
    is_dark: bool,
    theme_taste: dict[str, Any] | None = None,
    global_taste: dict[str, Any] | None = None,
    examples: list[dict[str, Any]] | None = None,
    recent_scenes: list[str] | None = None,
    favorite_titles: list[str] | None = None,
    imaginative: bool = False,
    flying: str | bool | None = None,
    timeout_s: float = 25.0,
) -> Scene | None:
    """Ask the curator model for one scene. Returns None when no usable scene comes back.
    `flying`: a TOUCH_FLYING key, True for the one that suits the theme, False for none; None
    rolls FLYING_SHARE. Flying touches come after dark only."""
    if flying is None:
        flying = wants_flying_touch()
    if flying is True:
        flying = pick_flying_touch(f"{theme_name} {theme_prompt}")
    flying = flying if flying in TOUCH_FLYING and imaginative and is_dark else ""
    system, user = build_request(
        theme_name=theme_name,
        theme_prompt=theme_prompt,
        theme_kind=theme_kind,
        solar_phase=solar_phase,
        is_dark=is_dark,
        theme_taste=theme_taste or {},
        global_taste=global_taste or {},
        examples=select_examples(examples or [], theme_id=theme_id, theme_name=theme_name),
        recent_scenes=list(recent_scenes or []),
        favorite_titles=list(favorite_titles or []),
        imaginative=imaginative,
        flying=flying,
    )
    messages = [{"role": "user", "content": user}]
    for _attempt in range(2):
        parsed, provider = await llm.chat_json(
            session,
            system_prompt=system,
            messages=messages,
            temperature=0.9,
            timeout_s=timeout_s,
            keep_alive="0s",  # free the GPU for a local image job that may follow
        )
        if not isinstance(parsed, dict):
            return None
        scene = " ".join(str(parsed.get("scene") or "").split()).strip().strip('"')
        if len(scene) < 40:
            return None
        bad = _forbidden_word(scene, f"{theme_name} {theme_prompt}")
        if bad:
            word, rule = bad
            LOG.info("Art director wrote %r, which the house rules forbid; asking again", word)
            messages = [
                *messages,
                {"role": "assistant", "content": scene},
                {"role": "user", "content": f'That breaks rule {rule} ("{word}"). Write a different scene.'},
            ]
            continue
        cramped = _AIRSHIP_CRAMPED.search(scene.lower()) if flying == "airship" else None
        if cramped:
            LOG.info("Art director put the airship's mast in %r; asking again", cramped.group(0))
            messages = [
                *messages,
                {"role": "assistant", "content": scene},
                {"role": "user", "content": (
                    f'The airship\'s mast cannot stand there ("{cramped.group(0)}"): set the scene where '
                    "it has room (a rooftop, a station, a harbor or open ground). Write a different scene."
                )},
            ]
            continue
        title = _short(str(parsed.get("title") or "").strip().strip('"') or theme_name, 48)
        return Scene(
            prompt=compose_prompt(scene, solar_phase, is_dark),
            scene=scene,
            title=f"AI: {title}"[:60],
            imaginative=imaginative,
            provider=str(provider or ""),
            flying=drawn_flying_touch(scene) if flying else "",
        )
    return None
