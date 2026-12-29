"""A theme whose own queries find too few photos gets one broader search.

Found on a clean install in the evening: the default theme asked the free photo sources for
"alpine mountains night", got one photo back, and "Next" had nothing to show. "mountains night"
returned dozens.
"""

from __future__ import annotations

import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from aura.daemon import AuraDaemon
from aura.intelligence import build_broader_queries, build_deterministic_queries
from aura.paths import get_paths
from aura.providers.base import Candidate


class _MemorySecrets:
    def __init__(self, allow_keyring: bool = True) -> None:
        self._data: dict[str, str] = {}

    def get_key(self, provider: str) -> str | None:
        return self._data.get(provider)

    def set_key(self, provider: str, value: str) -> bool:
        self._data[provider] = value
        return True

    def delete_key(self, provider: str) -> bool:
        return self._data.pop(provider, None) is not None

    def configured_providers(self, names: tuple[str, ...] | None = None) -> dict[str, bool]:
        return {name: bool(self._data.get(name)) for name in (names or tuple(self._data))}


class BroaderQueriesTest(unittest.TestCase):
    def test_two_word_theme_at_night_offers_the_subject_alone(self) -> None:
        tried = build_deterministic_queries("alpine mountains")["night"]
        self.assertIn("alpine mountains night", tried)
        self.assertEqual(build_broader_queries("alpine mountains", "night", tried), ["mountains night"])

    def test_day_has_no_suffix_and_puts_the_last_word_first(self) -> None:
        tried = build_deterministic_queries("misty forests")["day"]
        self.assertEqual(build_broader_queries("misty forests", "", tried), ["forests", "misty"])

    def test_one_word_theme_has_nothing_broader(self) -> None:
        tried = build_deterministic_queries("forest")["night"]
        self.assertEqual(build_broader_queries("forest", "night", tried), [])

    def test_filler_words_are_never_searched(self) -> None:
        self.assertEqual(
            build_broader_queries("nice photos of the mountains", "night"), ["mountains night"]
        )

    def test_empty_prompt_gives_nothing(self) -> None:
        self.assertEqual(build_broader_queries("", "night"), [])


def _candidate(n: int) -> Candidate:
    return Candidate(
        source="wallhaven",
        external_id=f"photo{n}",
        title=f"Night photo {n}",
        author="",
        author_url="",
        source_url=f"https://example.invalid/w/{n}",
        license_name="",
        url_full=f"https://example.invalid/full/{n}.png",
        url_thumb=f"https://example.invalid/thumb/{n}.png",
        width=1920,
        height=1080,
        tags=["mountains", "night"],
    )


def _night_photo(dest: Path, seed: int) -> None:
    """A dark picture with its own large shapes, so every seed has a different fingerprint."""
    rng = random.Random(seed)
    small = Image.new("RGB", (16, 9))
    small.putdata(
        [(rng.randrange(0, 70), rng.randrange(0, 70), rng.randrange(10, 90)) for _ in range(16 * 9)]
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    small.resize((1920, 1080), Image.Resampling.BICUBIC).save(dest, format="PNG")


class _FakeProviders:
    """Stands in for the photo sources: answers by query and writes generated pictures."""

    def __init__(self, answers: dict[str, list[Candidate]]) -> None:
        self.answers = answers
        self.searched: list[list[str]] = []

    async def search_all(self, session, queries, **kwargs) -> list[Candidate]:
        asked = list(queries)
        self.searched.append(asked)
        found: list[Candidate] = []
        for query in asked:
            for cand in self.answers.get(query, []):
                if cand not in found:
                    found.append(cand)
        return found

    async def download_image(self, session, url, dest_path, *, candidate=None) -> Path | None:
        _night_photo(Path(dest_path), seed=int("".join(c for c in url if c.isdigit()) or 0))
        return Path(dest_path)


class PoolBroaderSearchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        env = {
            "AURA_CONFIG_DIR": str(root / "cfg"),
            "AURA_DATA_DIR": str(root / "data"),
            "AURA_CACHE_DIR": str(root / "cache"),
            "AURA_COLOR_SCHEMES_DIR": str(root / "schemes"),
            "XDG_CONFIG_HOME": str(root / "xdg_cfg"),
            "XDG_DATA_HOME": str(root / "xdg_data"),
            "XDG_CACHE_HOME": str(root / "xdg_cache"),
        }
        self._env_patch = patch.dict(os.environ, env)
        self._sec_patch = patch("aura.daemon.SecretStore", _MemorySecrets)
        self._env_patch.start()
        self._sec_patch.start()
        self.daemon = AuraDaemon(get_paths())
        self.daemon.session = object()  # the fake sources never use it
        self.daemon.rng = random.Random(7)
        self._llm_patch = patch.object(
            self.daemon.llm, "status", return_value={"vision_enabled": False}
        )
        self._llm_patch.start()  # no model: photos are queued without a vision check
        self.theme = self.daemon.db.get_theme("mountains")
        assert self.theme is not None and self.theme["prompt"] == "alpine mountains"

    async def asyncTearDown(self) -> None:
        self._llm_patch.stop()
        self.daemon.db.close()
        self._sec_patch.stop()
        self._env_patch.stop()
        self.tmp.cleanup()

    def _ready(self) -> int:
        return len(
            self.daemon._ready_queued_candidates(
                self.theme["id"], "night", True, require_unseen=True, limit=40
            )
        )

    async def test_thin_night_search_is_widened_and_the_pool_fills(self) -> None:
        fake = _FakeProviders(
            {
                "alpine mountains night": [_candidate(1)],
                "mountains night": [_candidate(n) for n in range(2, 9)],
            }
        )
        self.daemon.providers = fake
        with self.assertLogs("aurad", level="INFO") as logs:
            await self.daemon.ensure_pool(self.theme, "night", target=4)
        self.assertIn(["mountains night"], fake.searched)
        self.assertTrue(any("also searching 'mountains night'" in line for line in logs.output))
        self.assertEqual(self._ready(), 4)

    async def test_enough_photos_means_no_extra_search(self) -> None:
        fake = _FakeProviders({"alpine mountains night": [_candidate(n) for n in range(1, 9)]})
        self.daemon.providers = fake
        await self.daemon.ensure_pool(self.theme, "night", target=4)
        self.assertNotIn(["mountains night"], fake.searched)
        self.assertEqual(len(fake.searched), 1)
        self.assertEqual(self._ready(), 4)

    async def test_the_same_sources_without_the_broader_search_give_one_photo(self) -> None:
        """What the clean install did before: proof that the broader search is what fills the pool."""
        fake = _FakeProviders(
            {
                "alpine mountains night": [_candidate(1)],
                "mountains night": [_candidate(n) for n in range(2, 9)],
            }
        )
        self.daemon.providers = fake
        with patch("aura.daemon.build_broader_queries", return_value=[]):
            await self.daemon.ensure_pool(self.theme, "night", target=4)
        self.assertNotIn(["mountains night"], fake.searched)
        self.assertEqual(self._ready(), 1)

    async def test_a_broader_search_that_finds_nothing_keeps_what_there_is(self) -> None:
        fake = _FakeProviders({"alpine mountains night": [_candidate(1)]})
        self.daemon.providers = fake
        await self.daemon.ensure_pool(self.theme, "night", target=4)
        self.assertIn(["mountains night"], fake.searched)
        self.assertEqual(self._ready(), 1)

if __name__ == "__main__":
    unittest.main()
