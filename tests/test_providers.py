"""Unit tests for multi-source wallpaper providers, AR/res filtering, and partial failures."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from aura.config import AuraConfig, load_config, save_config
from aura.providers import ProviderManager, candidate_matches_display
from aura.providers.base import Candidate
from aura.providers.local import LocalFolderProvider
from aura.providers.nasa import NasaProvider
from aura.providers.openverse import OpenverseProvider
from aura.providers.pexels import PexelsProvider
from aura.providers.pixabay import PixabayProvider
from aura.providers.unsplash import UnsplashProvider
from aura.providers.wallhaven import WallhavenProvider
from aura.providers.wikimedia import WikimediaProvider
from aura.secrets import SecretStore


class _FakeHttpResp:
    def __init__(self, status: int, body: dict, headers: dict | None = None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def json(self, content_type=None):
        return self._body


class _MockSession:
    def __init__(self, routes: dict[str, _FakeHttpResp | Exception]):
        self.routes = routes

    def get(self, url: str, **kwargs):
        for substr, handler in self.routes.items():
            if substr in url:
                if isinstance(handler, Exception):
                    raise handler
                return handler
        return _FakeHttpResp(404, {})


class TestProviders(unittest.TestCase):
    def test_resolution_and_aspect_ratio_filtering(self) -> None:
        good = Candidate(
            source="wallhaven", external_id="1", title="", author="", author_url="",
            source_url="", license_name="", url_full="https://x/1.jpg", url_thumb="",
            width=2560, height=1600,
        )
        portrait = Candidate(
            source="wallhaven", external_id="2", title="", author="", author_url="",
            source_url="", license_name="", url_full="https://x/2.jpg", url_thumb="",
            width=1440, height=2560,
        )
        tiny = Candidate(
            source="wallhaven", external_id="3", title="", author="", author_url="",
            source_url="", license_name="", url_full="https://x/3.jpg", url_thumb="",
            width=800, height=600,
        )
        self.assertTrue(candidate_matches_display(good, display_w=2560, display_h=1600))
        self.assertFalse(candidate_matches_display(portrait, display_w=2560, display_h=1600))
        self.assertFalse(candidate_matches_display(tiny, display_w=2560, display_h=1600))

    def test_provider_adapters_parse_correctly(self) -> None:
        sess = _MockSession(
            {
                "wallhaven.cc": _FakeHttpResp(
                    200,
                    {
                        "data": [
                            {
                                "id": "wh1",
                                "path": "https://w.wallhaven.cc/full/wh1.jpg",
                                "url": "https://wallhaven.cc/w/wh1",
                                "dimension_x": 2560,
                                "dimension_y": 1440,
                                "category": "general",
                                "colors": ["#336699"],
                                "thumbs": {"large": "https://th.wallhaven.cc/wh1.jpg"},
                            }
                        ]
                    },
                ),
                "openverse.org": _FakeHttpResp(
                    200,
                    {
                        "results": [
                            {
                                "id": "ov1",
                                "title": "Alps",
                                "creator": "Jane",
                                "url": "https://ov/alps.jpg",
                                "thumbnail": "https://ov/alps_t.jpg",
                                "width": 3000,
                                "height": 2000,
                                "license": "cc0",
                                "tags": [{"name": "mountains"}],
                            }
                        ]
                    },
                ),
                "api.unsplash.com": _FakeHttpResp(
                    200,
                    {
                        "results": [
                            {
                                "id": "un1",
                                "width": 4000,
                                "height": 2500,
                                "urls": {"raw": "https://images.unsplash.com/photo-1?", "small": "https://s"},
                                "user": {"name": "Alex", "links": {"html": "https://u"}},
                                "links": {"html": "https://p", "download_location": "https://dl"},
                                "tags": [{"title": "snow"}],
                            }
                        ]
                    },
                ),
                "api.pexels.com": _FakeHttpResp(
                    200,
                    {
                        "photos": [
                            {
                                "id": 42,
                                "width": 3840,
                                "height": 2160,
                                "photographer": "Sam",
                                "src": {"large2x": "https://px/42.jpg", "medium": "https://px/m.jpg"},
                            }
                        ]
                    },
                ),
                "pixabay.com": _FakeHttpResp(
                    200,
                    {
                        "hits": [
                            {
                                "id": 77,
                                "imageWidth": 2560,
                                "imageHeight": 1600,
                                "largeImageURL": "https://pb/77.jpg",
                                "previewURL": "https://pb/77p.jpg",
                                "user": "Pat",
                                "tags": "dog, golden, park",
                            }
                        ]
                    },
                ),
                "wikimedia.org": _FakeHttpResp(429, {}, headers={"Retry-After": "120"}),
            }
        )

        async def _run():
            wh = await WallhavenProvider().search(sess, "mountains", min_width=1920, min_height=1080, solar_phase="day")
            ov = await OpenverseProvider().search(sess, "mountains", min_width=1920, min_height=1080, solar_phase="day")
            un = await UnsplashProvider().search(sess, "snow", min_width=1920, min_height=1080, solar_phase="day", api_key="k")
            px = await PexelsProvider().search(sess, "snow", min_width=1920, min_height=1080, solar_phase="day", api_key="k")
            pb = await PixabayProvider().search(sess, "dogs", min_width=1920, min_height=1080, solar_phase="day", api_key="k")
            wm = await WikimediaProvider().search(sess, "mountains", min_width=1920, min_height=1080, solar_phase="day")
            return wh, ov, un, px, pb, wm

        wh, ov, un, px, pb, wm = asyncio.run(_run())
        self.assertEqual(len(wh), 1)
        self.assertEqual(len(ov), 1)
        self.assertEqual(len(un), 1)
        self.assertEqual(len(px), 1)
        self.assertEqual(len(pb), 1)
        self.assertEqual(wm, [])  # 429 handled gracefully

    def test_local_folder_and_partial_provider_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "mountains_dawn.jpg"
            Image.new("RGB", (2560, 1600), (40, 80, 120)).save(img_path)

            local = LocalFolderProvider([tmpdir])
            res = asyncio.run(
                local.search(None, "mountains", min_width=1920, min_height=1080, solar_phase="dawn")
            )
            self.assertEqual(len(res), 1)
            self.assertEqual(res[0].source, "local")

            # ProviderManager isolates timeout in one provider and still returns others
            cfg = AuraConfig(
                enabled_providers=["wallhaven", "openverse", "local"],
                local_wallpaper_dirs=[tmpdir],
            )
            pm = ProviderManager(cfg, SecretStore(allow_keyring=False))
            sess = _MockSession(
                {
                    "wallhaven.cc": TimeoutError("network timeout"),
                    "openverse.org": _FakeHttpResp(
                        200,
                        {
                            "results": [
                                {
                                    "id": "ov2",
                                    "title": "Mountain pass",
                                    "url": "https://ov/pass.jpg",
                                    "width": 2560,
                                    "height": 1600,
                                }
                            ]
                        },
                    ),
                }
            )
            combined = asyncio.run(
                pm.search_all(sess, ["mountains"], solar_phase="day")
            )
            sources = {c.source for c in combined}
            self.assertIn("openverse", sources)
            self.assertIn("local", sources)

            # Verify round-robin interleaving across multiple providers
            img2_path = Path(tmpdir) / "mountains_lake.jpg"
            Image.new("RGB", (2560, 1600), (50, 90, 130)).save(img2_path)
            sess_multi = _MockSession(
                {
                    "openverse.org": _FakeHttpResp(
                        200,
                        {
                            "results": [
                                {"id": "ov_a", "title": "M1", "url": "https://ov/a.jpg", "width": 2560, "height": 1600},
                                {"id": "ov_b", "title": "M2", "url": "https://ov/b.jpg", "width": 2560, "height": 1600},
                            ]
                        },
                    ),
                }
            )
            interleaved = asyncio.run(
                pm.search_all(sess_multi, ["mountains"], solar_phase="day")
            )
            self.assertGreaterEqual(len(interleaved), 4)
            # First two items should come from two distinct sources (interleaved, not grouped)
            self.assertNotEqual(interleaved[0].source, interleaved[1].source)

    def test_nasa_and_config_roundtrip(self) -> None:
        sess = _MockSession(
            {
                "images-api.nasa.gov": _FakeHttpResp(
                    200,
                    {
                        "collection": {
                            "items": [
                                {
                                    "href": "https://images-assets.nasa.gov/image/PIA1/collection.json",
                                    "data": [{"nasa_id": "PIA1", "title": "Nebula", "center": "JPL", "keywords": ["space"]}],
                                    "links": [{"rel": "preview", "href": "https://images-assets.nasa.gov/image/PIA1/PIA1~thumb.jpg"}],
                                }
                            ]
                        }
                    },
                ),
                "collection.json": _FakeHttpResp(
                    200,
                    ["https://images-assets.nasa.gov/image/PIA1/PIA1~large.jpg"],
                ),
            }
        )
        res = asyncio.run(
            NasaProvider().search(sess, "nebula", min_width=1920, min_height=1080, solar_phase="night")
        )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].external_id, "PIA1")

        # Non-space themes must not return NASA space/KSC imagery
        res_ski = asyncio.run(
            NasaProvider().search(sess, "skiing the alps", min_width=1920, min_height=1080, solar_phase="day")
        )
        self.assertEqual(res_ski, [])

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.toml"
            cfg = AuraConfig(interval_minutes=45, tint_strength="balanced", solar_mode="dark")
            save_config(cfg, cfg_path)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.interval_minutes, 45)
            self.assertEqual(loaded.tint_strength, "balanced")
            self.assertEqual(loaded.solar_mode, "dark")

    def test_wikimedia_quality_filtering_and_thumburl(self) -> None:
        captured_params: list[dict] = []

        class _CapturingSession:
            def get(self, url: str, params=None, **kwargs):
                if params:
                    captured_params.append(dict(params))
                return _FakeHttpResp(
                    200,
                    {
                        "query": {
                            "pages": {
                                "1": {
                                    "pageid": 1,
                                    "title": "File:Indicazioni_Ski_Area_Alpe_Lusia.jpg",
                                    "imageinfo": [
                                        {
                                            "mime": "image/jpeg",
                                            "width": 3000,
                                            "height": 2000,
                                            "size": 2000000,
                                            "url": "https://upload.wikimedia.org/sign.jpg",
                                        }
                                    ],
                                },
                                "2": {
                                    "pageid": 2,
                                    "title": "File:Infrared_HDR_St_Andrew_church.jpg",
                                    "imageinfo": [
                                        {
                                            "mime": "image/jpeg",
                                            "width": 3000,
                                            "height": 2000,
                                            "size": 2000000,
                                            "url": "https://upload.wikimedia.org/hdr.jpg",
                                        }
                                    ],
                                },
                                "3": {
                                    "pageid": 3,
                                    "title": "File:Alps_snow_panorama.jpg",
                                    "imageinfo": [
                                        {
                                            "mime": "image/jpeg",
                                            "width": 7533,
                                            "height": 5022,
                                            "size": 27730719,
                                            "url": "https://upload.wikimedia.org/orig.jpg",
                                            "thumburl": "https://upload.wikimedia.org/3200px-Alps_snow_panorama.jpg",
                                        }
                                    ],
                                },
                            }
                        }
                    },
                )

        res = asyncio.run(
            WikimediaProvider().search(
                _CapturingSession(),
                "alps snow nice scene extra words",
                min_width=1920,
                min_height=1080,
                solar_phase="day",
            )
        )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].external_id, "3")
        self.assertEqual(res[0].url_full, "https://upload.wikimedia.org/3200px-Alps_snow_panorama.jpg")
        self.assertEqual(res[0].width, 3200)
        self.assertIn("incategory:Quality_images", captured_params[0]["gsrsearch"])


if __name__ == "__main__":
    unittest.main()
