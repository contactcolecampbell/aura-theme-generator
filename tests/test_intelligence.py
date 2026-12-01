"""Unit tests for query expansion, Discover query synthesis, and taste distillation."""

from __future__ import annotations

import asyncio
import json
import unittest

from aura.config import AuraConfig
from aura.intelligence import (
    apply_steer_deterministic,
    build_deterministic_queries,
    build_discover_queries,
    distill_taste_profile_deterministic,
    expand_theme_queries_ollama,
    remove_steer_deterministic,
)


class _FakeResp:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def json(self, content_type=None):
        return self._body


class _FakeSession:
    def __init__(self, status: int, body: dict, raise_exc: bool = False):
        self.status = status
        self.body = body
        self.raise_exc = raise_exc

    def post(self, *args, **kwargs):
        if self.raise_exc:
            raise TimeoutError("simulated timeout")
        return _FakeResp(self.status, self.body)


class TestIntelligence(unittest.TestCase):
    def test_deterministic_queries_and_taste_distillation(self) -> None:
        events = [
            {
                "vote": 1,
                "reason_text": "love the minimalist alpine mist and soft blue light",
                "tags": ["minimal", "alpine", "fog"],
            },
            {
                "vote": -1,
                "reason_text": "hate people in foreground and neon hdr clutter",
                "tags": ["crowd", "hdr"],
            },
        ]
        profile = distill_taste_profile_deterministic({}, events)
        self.assertIn("minimalist", profile["boost_tags"])
        self.assertIn("alpine", profile["boost_tags"])
        self.assertIn("clutter", profile["avoid_tags"])
        self.assertIn("crowd", profile["avoid_tags"])

        qs = build_deterministic_queries("skiing", profile)
        self.assertGreaterEqual(len(qs["day"]), 3)
        self.assertGreaterEqual(len(qs["night"]), 3)
        self.assertIn("clutter", qs["negative"])

    def test_discover_query_synthesis_from_favorites(self) -> None:
        favs = [
            {"title": "Cyberpunk rainy neon alley", "tags": ["cyberpunk", "neon", "rain"], "upvotes": 4},
            {"title": "Tokyo midnight street reflection", "tags": ["tokyo", "night", "neon"], "upvotes": 2},
        ]
        qs = build_discover_queries(favs, [], {})
        joined = " ".join(qs["night"] + qs["day"]).lower()
        self.assertTrue("neon" in joined or "cyberpunk" in joined)

    def test_ollama_query_expansion_and_malformed_fallback(self) -> None:
        cfg = AuraConfig(ollama_enabled=True)
        valid_body = {
            "message": {
                "content": json.dumps(
                    {
                        "day": ["powder backcountry skiing"],
                        "twilight": ["alpenglow ski ridge"],
                        "night": ["alpine cabin snow night"],
                        "negative": ["crowd", "selfie"],
                    }
                )
            }
        }
        res_ok = asyncio.run(
            expand_theme_queries_ollama(_FakeSession(200, valid_body), "skiing", {}, cfg)
        )
        self.assertEqual(res_ok["day"], ["powder backcountry skiing"])
        self.assertEqual(res_ok["negative"], ["crowd", "selfie"])

        # Malformed JSON triggers graceful deterministic fallback
        bad_body = {"message": {"content": "not json at all"}}
        res_bad = asyncio.run(
            expand_theme_queries_ollama(_FakeSession(200, bad_body), "skiing", {}, cfg)
        )
        self.assertGreaterEqual(len(res_bad["day"]), 3)
        self.assertTrue(any("skiing" in q for q in res_bad["day"]))

        # Timeout fallback
        res_to = asyncio.run(
            expand_theme_queries_ollama(_FakeSession(200, {}, raise_exc=True), "dogs", {}, cfg)
        )
        self.assertTrue(any("dogs" in q for q in res_to["day"]))

    def test_steer_deterministic_and_query_refinement(self) -> None:
        prof = apply_steer_deterministic(
            {}, "more aerial powder, no people or drawings"
        )
        self.assertEqual(prof["steering_notes"], ["more aerial powder, no people or drawings"])
        self.assertIn("aerial", prof["boost_tags"])
        self.assertIn("powder", prof["boost_tags"])
        self.assertIn("people", prof["avoid_tags"])
        self.assertIn("drawings", prof["avoid_tags"])

        qs = build_deterministic_queries("skiing the alps", prof)
        self.assertTrue(any("aerial" in q or "powder" in q for q in qs["day"]))
        self.assertIn("people", qs["negative"])

        prof2 = apply_steer_deterministic(prof, "bluebird glaciers")
        self.assertEqual(len(prof2["steering_notes"]), 2)
        removed_one = remove_steer_deterministic(prof2, "bluebird glaciers")
        self.assertEqual(removed_one["steering_notes"], ["more aerial powder, no people or drawings"])
        cleared = remove_steer_deterministic(removed_one, "")
        self.assertEqual(cleared["steering_notes"], [])


if __name__ == "__main__":
    unittest.main()
