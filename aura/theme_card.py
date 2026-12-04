"""A theme's card: its name, its brief and its description (Cole, 2026-12-04).

- **Name**: only a label. Typing a name creates the theme, and it can be renamed any time without
  changing what the theme shows.
- **Brief** (`themes.prompt`): what the wallpapers should show, used for photo searches, the art
  director and the vision check. It starts as the name and is rewritten from the theme's chat and
  steering notes whenever they change its direction.
- **Description**: one or two plain sentences for the user, written by the curator model from the
  same inputs unless the user wrote their own (`description_source = 'user'`), which then also counts
  as direction for the brief.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import aiohttp

LOG = logging.getLogger(__name__)

NAME_MAX = 40
BRIEF_MAX = 140
DESCRIPTION_MAX = 240
DIRECTION_MAX = 1200

_SYSTEM = (
    "You keep the card of a desktop wallpaper theme in Aura, an app that shows real photos and "
    "AI-drawn wallpapers for a theme. The theme's name is only a label the user chose; what the "
    "theme shows comes from what they asked for in its chat and notes.\n"
    "Write three things:\n"
    "1. brief: what the wallpapers should show, as one short phrase of 3 to 14 words: the theme's "
    "subject and setting, the most important first, in plain words a photo search understands. "
    "Start from the current brief and keep its kind of scene (for example 'cyberpunk landscapes', "
    "'Christmas', 'ski slopes', 'city streets') unless the user clearly moved away from it; a place "
    "they moved it to replaces the old place (Tokyo streets moved to Sapporo are Sapporo streets). "
    "Fold in what they changed; where they changed their mind, the newer request wins. Never mention "
    "time of day or light ('day and night', 'at night', 'sunset'): Aura matches the light to the sun. "
    "Also leave out occasional variations ('some', 'a few', '25%'), things to avoid, names of games "
    "or films, camera framing, and style or quality words like 'photorealistic'. Also ignore "
    "one-off engineering, anatomy, or defect complaints about a single bad render (e.g. broken "
    "tram rails, glitched hulls, floating lights) — never let a single bad image hijack the long-term "
    "brief. Examples: brief 'tokyo streets' + 'shift it toward snowy Sapporo' -> 'snowy Sapporo streets "
    "and alleys'; brief 'cyberpunk landscapes' + 'a military spin on 25% of them' + 'less brutalism, "
    "more varied architecture' -> 'cyberpunk landscapes with varied futuristic architecture' (the 25% "
    "stays out); brief 'cyberpunk landscapes' + 'the cable tram has broken rails' -> 'cyberpunk landscapes' "
    "(the defect stays out).\n"
    "2. description: one or two plain sentences, at most 200 characters, telling the user what the "
    "theme shows now. No marketing words, no 'this theme', no quotes.\n"
    "3. direction: notes for the artist who writes each new AI picture, at most 1000 characters of "
    "plain sentences, summarizing every lasting wish in their notes, chat and previous direction: "
    "subjects and how often (keep shares such as '25%' or 'not every picture'), style, things to "
    "avoid, and what to learn from defects they reported. Where wishes conflict the newer one wins. "
    "Add nothing they did not ask for or praise.\n"
    'Return strict JSON: {"brief": "...", "description": "...", "direction": "..."}'
)


# "This theme shows ..." -> "...": the description sits right under the theme's name.
_THIS_THEME = re.compile(r"^(?:this|the) theme (?:shows|displays|depicts|features|showcases|offers|is about|captures|brings|has)\s+", re.I)


def clean_name(text: str) -> str:
    """A theme name as typed: one line, at most NAME_MAX characters; all-lowercase is title-cased."""
    name = " ".join(str(text or "").split())[:NAME_MAX].strip()
    return name.title() if name and name == name.lower() else name


def _clean_line(text: Any, limit: int) -> str:
    line = " ".join(str(text or "").split()).strip().strip("\"'“”‘’").strip()
    if len(line) > limit:
        line = line[:limit].rsplit(" ", 1)[0].rstrip(",;:-")
    return line


def card_inputs(theme: dict[str, Any], chat_messages: list[dict[str, Any]]) -> dict[str, Any]:
    """What the card is written from: name, current brief, the user's own description, steering
    notes and the user's recent chat messages (oldest first)."""
    taste = theme.get("taste_profile") or {}
    return {
        "name": str(theme.get("name") or ""),
        "brief": str(theme.get("prompt") or ""),
        "user_description": (
            str(theme.get("description") or "") if theme.get("description_source") == "user" else ""
        ),
        "steering_notes": [str(n) for n in (taste.get("steering_notes") or []) if str(n).strip()][-6:],
        "chat": [
            str(m.get("text") or "")[:600]
            for m in chat_messages
            if m.get("role") == "user" and str(m.get("text") or "").strip()
        ][-50:],
    }


async def write_theme_card(
    llm: Any,
    session: aiohttp.ClientSession,
    inputs: dict[str, Any],
    *,
    rewrite_brief: bool,
) -> dict[str, str] | None:
    """Ask the curator model for the theme's brief and description. `rewrite_brief=False` keeps the
    current brief (a new theme, whose brief is its name). None when no model answers usefully."""
    if llm.resolve_backend()[0] == "none":
        return None
    lines = [f'Theme name: "{inputs["name"]}"', f'Current brief: "{inputs["brief"]}"']
    if inputs.get("user_description"):
        lines.append(f'The user\'s own description (their direction): "{inputs["user_description"]}"')
    if inputs.get("steering_notes"):
        lines.append("Their standing notes: " + "; ".join(inputs["steering_notes"]))
    if inputs.get("chat"):
        lines.append("Their chat messages, oldest first:\n" + "\n".join(f"- {c}" for c in inputs["chat"]))
    if inputs.get("direction"):
        lines.append(f'Previous direction (older than the notes above): "{inputs["direction"]}"')
    if not rewrite_brief:
        lines.append("Keep the current brief as it is; only write the description.")
    parsed, provider = await llm.chat_json(
        session,
        system_prompt=_SYSTEM,
        messages=[{"role": "user", "content": "\n".join(lines)}],
        temperature=0.3,
        timeout_s=30.0,
        thinking="medium",
    )
    if not isinstance(parsed, dict):
        return None
    brief = _clean_line(parsed.get("brief"), BRIEF_MAX) if rewrite_brief else inputs["brief"]
    words = len(re.findall(r"[\w'-]+", brief))
    if rewrite_brief and not 2 <= words <= 20:
        brief = inputs["brief"]  # unusable: keep the old one
    description = _THIS_THEME.sub("", _clean_line(parsed.get("description"), DESCRIPTION_MAX))
    description = description[:1].upper() + description[1:]
    if not brief and not description:
        return None
    LOG.info("Theme card for %s via %s: brief %r", inputs["name"], provider, brief)
    direction = _clean_line(parsed.get("direction"), DIRECTION_MAX)
    return {"brief": brief, "description": description, "direction": direction}
