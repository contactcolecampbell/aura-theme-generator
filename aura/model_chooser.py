"""Pick a heavier local model for a scene: take turns at first, then follow the votes.

Every AI wallpaper remembers the model that drew it. While it is still saved, a Save counts as a
like for that model; a Never show counts as a dislike. To choose a model for a new scene, each past
vote is weighted by how much its picture resembles the new one (same theme, same time of day,
shared subjects such as city streets, snow or vehicles), giving each model a Beta posterior over
"pictures like this get liked". Until the votes for scenes like this add up to a little evidence the
models simply take turns. After that, Thompson sampling picks the model more likely to be liked
while still giving the other one an occasional turn, so the preference keeps up as votes come in.
"""

from __future__ import annotations

import random
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

# Subjects that make two scenes "alike" for the models (whole words, lowercase).
STYLE_GROUPS: dict[str, frozenset[str]] = {
    name: frozenset(words.split())
    for name, words in {
        "city": "street streets alley alleys alleyway city skyline tower towers skyscraper skyscrapers "
        "building buildings megabuilding megabuildings crossing storefront storefronts shop shops "
        "izakaya rooftop rooftops downtown",
        "neon": "neon billboard billboards hologram holograms holographic sign signs signage led leds",
        "snow": "snow snowy snowfall snowfield ski skiing skier skiers winter powder frost frozen ice "
        "icy glacier chalet chalets",
        "landscape": "mountain mountains peak peaks ridge valley lake forest meadow desert dunes coast "
        "cliff cliffs field fields canyon hills alps alpine",
        "water": "rain rainy wet puddle puddles river sea ocean waves waterfall reflections",
        "machines": "car cars vehicle vehicles scooter drone drones train tram robot pod ship ships boat "
        "gondola chairlift lift cable truck bus bike bicycle aircraft plane",
        "people": "people person figure figures crowd pedestrians couple walker hiker skier skiers",
        "night sky": "stars starry milky aurora moon moonlit constellations",
        "interior": "room interior inside cafe kitchen fireplace bar",
        "festive": "christmas garland garlands wreath ornaments festive market decorated",
    }.items()
}

# How much a past vote counts for a new scene: always a little (it says something about the model),
# more for the same theme, the same time of day and shared subjects. A vote on an identical kind of
# scene weighs 1.0.
W_BASE, W_THEME, W_PHASE, W_STYLE = 0.15, 0.45, 0.2, 0.2
# Weighted votes needed (all models together) before the votes take over from taking turns.
MIN_EVIDENCE = 2.0

_WORD_RE = re.compile(r"[a-z]+")


@dataclass(frozen=True)
class ModelVote:
    """A current verdict on a picture one model drew."""

    model: str
    vote: int  # +1 liked (still saved), -1 Never show
    theme_id: int | None = None
    phase: str = ""
    scene: str = ""


@dataclass(frozen=True)
class ModelStats:
    liked: float = 0.0  # context-weighted
    disliked: float = 0.0
    votes: int = 0  # raw number of votes on this model's pictures

    @property
    def evidence(self) -> float:
        return self.liked + self.disliked

    @property
    def like_rate(self) -> float:
        """Posterior mean of "a picture like this gets liked" (uniform prior)."""
        return (1.0 + self.liked) / (2.0 + self.liked + self.disliked)


@dataclass(frozen=True)
class ModelChoice:
    ranked: tuple[str, ...]  # best first; the caller takes the first one that fits in free RAM
    reason: str
    learning: bool  # False while the models take turns
    stats: dict[str, ModelStats] = field(default_factory=dict)

    @property
    def model(self) -> str:
        return self.ranked[0]


def style_tags(text: str) -> frozenset[str]:
    words = set(_WORD_RE.findall(text.lower()))
    return frozenset(name for name, keys in STYLE_GROUPS.items() if words & keys)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def vote_weight(
    vote: ModelVote, *, theme_id: int | None, phase: str, tags: frozenset[str]
) -> float:
    w = W_BASE
    if theme_id is not None and vote.theme_id == theme_id:
        w += W_THEME
    if phase and vote.phase == phase:
        w += W_PHASE
    return w + W_STYLE * _jaccard(tags, style_tags(vote.scene))


def model_stats(
    candidates: Sequence[str],
    votes: Iterable[ModelVote],
    *,
    theme_id: int | None,
    phase: str,
    scene: str,
) -> dict[str, ModelStats]:
    tags = style_tags(scene)
    acc: dict[str, list[float]] = {m: [0.0, 0.0, 0.0] for m in candidates}
    for vote in votes:
        if vote.model not in acc or vote.vote == 0:
            continue
        w = vote_weight(vote, theme_id=theme_id, phase=phase, tags=tags)
        acc[vote.model][0 if vote.vote > 0 else 1] += w
        acc[vote.model][2] += 1
    return {m: ModelStats(liked=a[0], disliked=a[1], votes=int(a[2])) for m, a in acc.items()}


def choose_model(
    candidates: Sequence[str],
    *,
    theme_id: int | None,
    phase: str,
    scene: str,
    votes: Iterable[ModelVote],
    last_used: Mapping[str, float],
    rng: random.Random,
    labels: Mapping[str, str] | None = None,
) -> ModelChoice:
    """Rank `candidates` for a scene (see the module docstring)."""
    if not candidates:
        raise ValueError("no candidate models")
    names = dict(labels or {})
    stats = model_stats(candidates, votes, theme_id=theme_id, phase=phase, scene=scene)
    if len(candidates) == 1:
        only = candidates[0]
        return ModelChoice((only,), f"only {names.get(only, only)} is downloaded", False, stats)

    if sum(s.evidence for s in stats.values()) < MIN_EVIDENCE:
        # Taking turns: the model that drew least recently goes first.
        order = sorted(candidates, key=lambda m: (last_used.get(m, 0.0), candidates.index(m)))
        return ModelChoice(tuple(order), "taking turns until your votes say more", False, stats)

    draws = {m: rng.betavariate(1.0 + stats[m].liked, 1.0 + stats[m].disliked) for m in candidates}
    order = sorted(candidates, key=lambda m: -draws[m])
    summary = ", ".join(
        f"{names.get(m, m)} {stats[m].like_rate:.0%} of {stats[m].votes} vote{'s' if stats[m].votes != 1 else ''}"
        for m in sorted(candidates, key=lambda m: -stats[m].like_rate)
    )
    return ModelChoice(tuple(order), f"liked for scenes like this: {summary}", True, stats)
