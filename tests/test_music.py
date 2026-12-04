"""Unit tests for live music detection, the mood state machine and the Spotify client."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import numpy as np
from dbus_fast import MessageType, Variant
from PIL import Image

from aura import music, spotify
from aura.config import AuraConfig
from aura.db import AuraDB
from aura.music import (
    DSPFeatures,
    MoodVector,
    MusicTracker,
    TrackInfo,
    build_music_queries,
    classify_l1_l2,
    dsp_looks_like_music,
    mood_distance,
    parse_player,
)
from aura.spotify import SpotifyClient, parse_spotify_ref

BRAVE = "org.mpris.MediaPlayer2.brave.instance4242"
PBI = "org.mpris.MediaPlayer2.plasma-browser-integration"
SPOTIFY = "org.mpris.MediaPlayer2.spotify"


def player(
    bus=SPOTIFY,
    title="Song",
    artist="Band",
    album="Record",
    url="",
    status="Playing",
    length=200.0,
    track_id="/com/spotify/track/abc123",
    identity="Spotify",
    art="",
):
    metadata = {
        "xesam:title": title,
        "xesam:artist": [artist] if artist else [],
        "xesam:album": album,
        "xesam:url": url,
        "mpris:length": int(length * 1_000_000),
        "mpris:trackid": track_id,
        "mpris:artUrl": art,
    }
    return {
        "bus_name": bus,
        "identity": identity,
        "desktop_entry": "",
        "playback_status": status,
        "metadata": metadata,
    }


def youtube(title="Video", artist="Channel", length=300.0, status="Playing", video="xyz"):
    return player(
        bus=PBI,
        identity="Brave",
        title=title,
        artist=artist,
        album="",
        url=f"https://www.youtube.com/watch?v={video}",
        length=length,
        status=status,
        track_id="/org/kde/plasma/browser_integration/1",
    )


def verdict_json(is_music=True, confidence=0.95, kind="music_track", **mood):
    base = {"label": "calm", "energy": 0.3, "valence": 0.5, "warmth": 0.5, "hue_bias_deg": 200}
    base.update(mood)
    return {"is_music": is_music, "confidence": confidence, "content_kind": kind, "mood": base}


class FakeLLM:
    """Answers by track title; ``None`` simulates being offline."""

    def __init__(self, answers=None, default=None):
        self.answers = answers or {}
        self.default = default
        self.calls = []

    async def chat_json(self, session, *, system_prompt, messages, **kwargs):
        facts = json.loads(messages[-1]["content"])
        self.calls.append(facts)
        answer = self.answers.get(facts.get("title"), self.default)
        return (answer, "fake") if answer is not None else (None, "none")


class FakeSecrets:
    def __init__(self):
        self.store = {}

    def get_key(self, name):
        return self.store.get(name)

    def set_key(self, name, value):
        self.store[name] = value
        return True

    def delete_key(self, name):
        return self.store.pop(name, None) is not None


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status = status
        self.body = body if body is not None else {}
        self.headers = headers or {}

    async def json(self, content_type=None):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeHttp:
    """Maps URL -> response or list of responses; records every request."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def _reply(self, method, url, kwargs):
        self.requests.append((method, url, kwargs))
        entry = self.routes.get(url, FakeResponse(404))
        if isinstance(entry, list):
            return entry.pop(0) if len(entry) > 1 else entry[0]
        return entry

    def get(self, url, **kwargs):
        return self._reply("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._reply("POST", url, kwargs)


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {
            f"AURA_{name}_DIR": str(self.tmp / name.lower())
            for name in ("CONFIG", "DATA", "CACHE", "COLOR_SCHEMES")
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = AuraDB(self.tmp / "state.db")
        self.addCleanup(self.db.close)
        self.config = AuraConfig().normalize()
        self.dsp_queue: list[DSPFeatures] = []
        self.probes = []

        async def probe(name, identity=""):
            self.probes.append((name, identity))
            return "77"

        async def sample(node_id, duration_s=4.0):
            if not self.dsp_queue:
                return DSPFeatures()
            return self.dsp_queue.pop(0) if len(self.dsp_queue) > 1 else self.dsp_queue[0]

        for name, fake in (("probe_pipewire_stream", probe), ("sample_pipewire_pcm", sample)):
            p = mock.patch.object(music, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def tracker(self, llm=None, **kwargs):
        return MusicTracker(self.config, self.db, llm, **kwargs)

    @staticmethod
    def kinds(decisions):
        return [d.kind for d in decisions]

    async def play(self, tracker, snapshot, start):
        """Feed one player until it has settled; returns the commit tick's decisions."""
        await tracker.process_snapshot([snapshot], now=start)
        return await tracker.process_snapshot([snapshot], now=start + 15)


# ---- Gates -----------------------------------------------------------------------------------


class GateTests(Base):
    def verdict(self, snapshot):
        return classify_l1_l2(parse_player(snapshot), self.config, self.db)[0]

    def test_spotify_track_allowed_episode_and_ad_dropped(self):
        self.assertEqual(self.verdict(player()), "allow")
        for kind in ("episode", "ad", "chapter"):
            self.assertEqual(self.verdict(player(track_id=f"/com/spotify/{kind}/abc")), "drop", kind)
        self.config.music_sources_apps = False
        self.assertEqual(self.verdict(player()), "drop")

    def test_calls_games_and_editors_rejected_without_false_substring_hits(self):
        for bus, identity in (
            ("org.mpris.MediaPlayer2.chromium.instance9", "Discord"),
            ("org.mpris.MediaPlayer2.com.obsproject.Studio", "OBS Studio"),
            ("org.mpris.MediaPlayer2.kdenlive", "Kdenlive"),
        ):
            self.assertEqual(self.verdict(player(bus=bus, identity=identity, track_id="")), "drop", identity)
        obsidian = player(bus="org.mpris.MediaPlayer2.obsidian", identity="Obsidian", track_id="")
        self.assertEqual(self.verdict(obsidian), "needs_llm")

    def test_dedicated_players_including_electron_and_reverse_dns_names(self):
        for bus, identity in (
            ("org.mpris.MediaPlayer2.io.bassi.Amberol", "Amberol"),
            ("org.mpris.MediaPlayer2.chromium.instance7", "YouTube Music"),
            ("org.mpris.MediaPlayer2.elisa", "Elisa"),
        ):
            track = parse_player(player(bus=bus, identity=identity, track_id=""))
            self.assertEqual(track.source_tier, "app", identity)
            self.assertEqual(classify_l1_l2(track, self.config, self.db)[0], "allow")

    def test_domain_rules_short_clips_and_toggles(self):
        def web(url, length=200.0):
            return player(bus=BRAVE, identity="Brave", url=url, length=length, track_id="/org/x")

        self.assertEqual(self.verdict(web("https://music.youtube.com/watch?v=1")), "allow")
        self.assertEqual(self.verdict(web("https://artist.bandcamp.com/track/a")), "allow")
        self.assertEqual(self.verdict(web("https://open.spotify.com/episode/abc")), "drop")
        for url in (
            "https://meet.google.com/abc",
            "https://us02web.zoom.us/j/1",
            "https://www.netflix.com/watch/1",
            "https://x.com/user/status/1",
            "https://www.youtube.com/shorts/abc",
        ):
            self.assertEqual(self.verdict(web(url)), "drop", url)
        self.assertEqual(self.verdict(web("https://www.youtube.com/watch?v=1")), "needs_llm")
        self.assertEqual(self.verdict(web("https://example.org/clip")), "needs_llm")
        self.assertEqual(self.verdict(web("https://www.youtube.com/watch?v=1", length=12)), "drop")
        self.assertEqual(self.verdict(web("", length=0)), "needs_llm")
        self.config.music_sources_youtube = False
        self.config.music_sources_web_music = False
        self.assertEqual(self.verdict(web("https://www.youtube.com/watch?v=1")), "drop")
        self.assertEqual(self.verdict(web("https://soundcloud.com/a/b")), "drop")

    async def test_podcast_episode_never_commits(self):
        llm = FakeLLM(default=verdict_json())
        tracker = self.tracker(llm)
        events = await self.play(tracker, player(track_id="/com/spotify/episode/abc"), 1000)
        self.assertNotIn("wallpaper_shift", self.kinds(events))
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        self.assertIsNone(tracker.current_mood_dict())
        self.assertEqual(llm.calls, [])

    async def test_browser_short_clip_dropped(self):
        llm = FakeLLM(default=verdict_json())
        tracker = self.tracker(llm)
        first = await tracker.process_snapshot([youtube(length=12)], now=1000)
        later = await tracker.process_snapshot([youtube(length=12)], now=1030)
        self.assertEqual(self.kinds(first), ["state_changed", "ignored"])
        self.assertEqual(later, [])
        self.assertEqual(llm.calls, [])


# ---- MPRIS -----------------------------------------------------------------------------------


class _Reply:
    def __init__(self, body, error=False):
        self.body = body
        self.message_type = MessageType.ERROR if error else MessageType.METHOD_RETURN


class RawBraveBus:
    """Behaves like Brave: GetAll works, introspection is unusable."""

    def __init__(self, fail=False):
        self.messages = []
        self.fail = fail

    async def introspect(self, *args):
        raise AssertionError("introspection must not be used")

    async def call(self, message):
        self.messages.append(message)
        if self.fail:
            return _Reply(["org.freedesktop.DBus.Error.ServiceUnknown"], error=True)
        if message.body[0] == music.MPRIS_PLAYER_IFACE:
            metadata = {
                "xesam:title": Variant("s", "Night Drive Mix"),
                "xesam:artist": Variant("as", ["Some Channel"]),
                "mpris:length": Variant("x", 7_200_000_000),
                "mpris:trackid": Variant("o", "/org/chromium/MediaPlayer2/TrackList/1"),
            }
            return _Reply(
                [{"PlaybackStatus": Variant("s", "Playing"), "Metadata": Variant("a{sv}", metadata)}]
            )
        return _Reply([{"Identity": Variant("s", "Brave")}])


class MprisTests(Base):
    async def test_raw_brave_is_read_with_get_all_messages(self):
        bus = RawBraveBus()
        snapshot = await music.read_mpris_player(bus, BRAVE)
        self.assertEqual([m.member for m in bus.messages], ["GetAll", "GetAll"])
        for message in bus.messages:
            self.assertEqual(message.interface, "org.freedesktop.DBus.Properties")
            self.assertEqual(message.path, "/org/mpris/MediaPlayer2")
            self.assertEqual(message.destination, BRAVE)
            self.assertEqual(message.signature, "s")
        track = parse_player(snapshot)
        self.assertEqual((track.player_name, track.title, track.artist), ("brave", "Night Drive Mix", "Some Channel"))
        self.assertEqual(track.length_s, 7200.0)
        self.assertEqual(track.playback_status, "Playing")
        self.assertEqual(track.source_tier, "browser")

    async def test_vanished_player_reads_as_none(self):
        self.assertIsNone(await music.read_mpris_player(RawBraveBus(fail=True), BRAVE))

    async def test_browser_integration_preferred_over_raw_brave(self):
        raw = player(bus=BRAVE, identity="Brave", title="Night Drive Mix", url="", track_id="/org/x")
        bridge = youtube(title="Night Drive Mix")
        merged = music.merge_browser_players([parse_player(raw), parse_player(bridge)])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].player_name, "plasma-browser-integration")
        self.assertEqual(merged[0].domain, "youtube.com")
        self.assertEqual(merged[0].source_tier, "youtube")

        llm = FakeLLM(default=verdict_json())
        tracker = self.tracker(llm)
        await self.play(tracker, raw, 0)  # raw alone: no URL
        await tracker.process_snapshot([raw, bridge], now=100)
        await tracker.process_snapshot([raw, bridge], now=120)
        payload = tracker.get_state_payload()
        self.assertTrue(payload["plasma_browser_integration_detected"])
        self.assertEqual(payload["player_bus"], PBI)
        self.assertIn("youtube.com", payload["track"]["url"])

    def test_url_only_bridge_is_merged_into_raw_player(self):
        raw = player(bus=BRAVE, identity="Brave", title="A Mix", url="", track_id="/org/x")
        bridge = player(bus=PBI, identity="Brave", title="", url="https://music.youtube.com/watch?v=1")
        merged = music.merge_browser_players([parse_player(raw), parse_player(bridge)])
        self.assertEqual([(t.bus_name, t.domain, t.source_tier) for t in merged], [(BRAVE, "music.youtube.com", "web_music")])


# ---- L3 / L4 through the tracker ------------------------------------------------------------


class ClassificationTests(Base):
    async def test_youtube_speech_video_dropped(self):
        llm = FakeLLM(default=verdict_json(is_music=False, confidence=0.15, kind="speech_video"))
        tracker = self.tracker(llm)
        events = await self.play(tracker, youtube(title="Tax tips explained"), 0)
        self.assertIn("ignored", self.kinds(events))
        self.assertEqual(await tracker.process_snapshot([youtube(title="Tax tips explained")], now=40), [])
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        self.assertIsNone(tracker.current_mood_dict())

    async def test_llm_receives_no_url(self):
        llm = FakeLLM(default=verdict_json())
        await self.play(self.tracker(llm), youtube(video="SECRETID"), 0)
        self.assertNotIn("SECRETID", json.dumps(llm.calls))

    async def test_classification_is_cached_across_trackers(self):
        llm = FakeLLM(default=verdict_json())
        await self.play(self.tracker(llm), youtube(), 0)
        offline = self.tracker(FakeLLM())
        await self.play(offline, youtube(), 100)
        self.assertEqual(offline.get_state_payload()["status"], "listening")

    async def test_settle_guard_cancels_quick_skips(self):
        llm = FakeLLM(default=verdict_json())
        tracker = self.tracker(llm)
        events = await tracker.process_snapshot([player(title="One")], now=0)
        self.assertEqual(tracker.get_state_payload()["status"], "settling")
        events += await tracker.process_snapshot([player(title="Two")], now=10)
        events += await tracker.process_snapshot([player(title="Two")], now=20)
        self.assertNotIn("wallpaper_shift", self.kinds(events))
        self.assertEqual(llm.calls, [])
        events = await tracker.process_snapshot([player(title="Two")], now=25)
        self.assertEqual(self.kinds(events), ["state_changed", "wallpaper_shift"])
        self.assertEqual([c["title"] for c in llm.calls], ["Two"])

    async def test_borderline_youtube_passes_when_audio_sounds_like_music(self):
        llm = FakeLLM(default=verdict_json(confidence=0.65))
        tracker = self.tracker(llm)
        self.dsp_queue = [DSPFeatures(True, 0.7, 0.3, 0.02, 0.6)]
        await self.play(tracker, youtube(), 0)
        self.assertEqual(tracker.get_state_payload()["status"], "listening")
        self.assertEqual(self.probes[0], ("plasma-browser-integration", "Brave"))

    async def test_borderline_youtube_dropped_when_speech_like_then_retried(self):
        llm = FakeLLM(default=verdict_json(confidence=0.65))
        tracker = self.tracker(llm)
        self.dsp_queue = [DSPFeatures(True, 0.6, 0.3, 0.38, 0.2)]
        await self.play(tracker, youtube(), 0)
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        self.dsp_queue = [DSPFeatures(True, 0.7, 0.3, 0.02, 0.6)]
        await tracker.process_snapshot([youtube()], now=40)
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        await tracker.process_snapshot([youtube()], now=80)
        self.assertEqual(tracker.get_state_payload()["status"], "listening")

    async def test_borderline_dropped_without_dsp_and_low_confidence_never_sampled(self):
        self.config.music_pipewire_dsp = False
        tracker = self.tracker(FakeLLM(default=verdict_json(confidence=0.65)))
        await self.play(tracker, youtube(), 0)
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        self.config.music_pipewire_dsp = True
        tracker = self.tracker(FakeLLM(default=verdict_json(confidence=0.4)))
        await self.play(tracker, youtube(title="Other"), 100)
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        self.assertEqual(self.probes, [])

    async def test_offline_fails_closed_for_ambiguous_sources(self):
        for llm in (None, FakeLLM()):
            tracker = self.tracker(llm)
            await self.play(tracker, youtube(title="lofi beats to study"), 0)
            self.assertEqual(tracker.get_state_payload()["status"], "ignored")

    async def test_offline_trusted_app_uses_keywords_and_album_art(self):
        art = self.tmp / "cover.png"
        Image.new("RGB", (300, 300), (230, 110, 20)).save(art)
        tracker = self.tracker(None)
        await self.play(tracker, player(title="Midnight Rain Piano", art=art.as_uri()), 0)
        mood = tracker.current_mood_dict()
        self.assertLess(mood["energy"], 0.5)
        self.assertIsNotNone(mood["hue_bias_deg"])
        self.assertTrue(20 <= mood["hue_bias_deg"] <= 90, mood["hue_bias_deg"])
        self.assertIn("rain", mood["keywords"])

    async def test_youtube_live_set_follows_pipewire_energy(self):
        llm = FakeLLM(default=verdict_json(kind="live_set", energy=0.3))
        tracker = self.tracker(llm)
        mix = youtube(title="2 hour live set", length=7200)
        quiet = DSPFeatures(True, 0.3, 0.2, 0.0, 0.2)
        loud = DSPFeatures(True, 0.95, 0.6, 0.0, 0.8)
        self.dsp_queue = [quiet]
        await self.play(tracker, mix, 0)
        self.assertEqual(tracker.get_state_payload()["track"]["content_kind"], "live_set")
        self.assertEqual(await tracker.process_snapshot([mix], now=28), [])  # baseline
        self.dsp_queue = [loud]
        self.assertEqual(await tracker.process_snapshot([mix], now=60), [])  # not due yet
        first = await tracker.process_snapshot([mix], now=104)
        self.assertEqual(self.kinds(first), ["tint_drift"])
        self.assertGreater(tracker.current_mood_dict()["energy"], 0.6)
        later = []
        for now in (180, 256):
            later += await tracker.process_snapshot([mix], now=now)
        self.assertIn("wallpaper_shift", self.kinds(later))
        self.assertTrue(tracker.get_state_payload()["dsp"]["active"])
        self.assertEqual(len(llm.calls), 1)

    async def test_normal_length_track_is_not_sampled(self):
        tracker = self.tracker(FakeLLM(default=verdict_json()))
        await self.play(tracker, player(), 0)
        await tracker.process_snapshot([player()], now=200)
        self.assertEqual(self.probes, [])


# ---- Anti-whiplash, priority, pause, ignore --------------------------------------------------


class StateMachineTests(Base):
    def llm(self, **tracks):
        return FakeLLM({k: verdict_json(**v) for k, v in tracks.items()}, default=verdict_json())

    async def test_small_delta_tints_large_delta_after_cooldown_shifts_wallpaper(self):
        tracker = self.tracker(
            self.llm(
                a={"energy": 0.2},
                b={"energy": 0.22},
                c={"energy": 0.7},
                d={"energy": 1.0, "valence": 0.9, "warmth": 0.9, "hue_bias_deg": 30},
            )
        )
        events = await self.play(tracker, player(title="a"), 0)
        self.assertIn("wallpaper_shift", self.kinds(events))
        self.assertEqual(self.kinds(await self.play(tracker, player(title="b"), 40)), ["state_changed"])
        self.assertEqual(self.kinds(await self.play(tracker, player(title="c"), 80)), ["state_changed", "tint_drift"])
        events = await self.play(tracker, player(title="d"), 300)
        self.assertEqual(self.kinds(events), ["state_changed", "wallpaper_shift"])
        self.assertEqual(tracker.get_state_payload()["last_shift"]["kind"], "wallpaper_shift")

    async def test_large_delta_inside_cooldown_only_tints(self):
        tracker = self.tracker(
            self.llm(a={"energy": 0.1, "warmth": 0.1}, b={"energy": 1.0, "warmth": 1.0, "hue_bias_deg": 30})
        )
        await self.play(tracker, player(title="a"), 0)
        self.assertEqual(self.kinds(await self.play(tracker, player(title="b"), 30)), ["state_changed", "tint_drift"])

    async def test_ema_alpha_follows_sensitivity(self):
        for name, alpha in (("calm", 0.35), ("smooth", 0.55), ("reactive", 0.80)):
            self.config.music_shift_sensitivity = name
            tracker = self.tracker(self.llm(**{f"{name}1": {"energy": 0.2}, f"{name}2": {"energy": 0.8}}))
            await self.play(tracker, player(title=f"{name}1"), 0)
            await self.play(tracker, player(title=f"{name}2"), 30)
            self.assertAlmostEqual(tracker.current_mood_dict()["energy"], 0.2 + alpha * 0.6, places=5)

    async def test_shuffle_does_not_shift_but_leaving_an_album_does(self):
        tracker = self.tracker(self.llm())
        await self.play(tracker, player(title="1", album="A"), 0)
        shuffled = await self.play(tracker, player(title="2", album="B"), 30)
        self.assertNotIn("wallpaper_shift", self.kinds(shuffled))
        await self.play(tracker, player(title="3", album="B"), 60)
        left = await self.play(tracker, player(title="4", album="C"), 90)
        self.assertIn("wallpaper_shift", self.kinds(left))

    async def test_source_switch_shifts_and_app_outranks_youtube(self):
        tracker = self.tracker(self.llm())
        both = [youtube(), player()]
        await tracker.process_snapshot(both, now=0)
        await tracker.process_snapshot(both, now=15)
        self.assertEqual(tracker.get_state_payload()["source_tier"], "app")
        paused = [youtube(), player(status="Paused")]
        # The video has been playing long enough already, so no second settle wait.
        events = await tracker.process_snapshot(paused, now=30)
        self.assertEqual(self.kinds(events), ["state_changed", "wallpaper_shift"])
        self.assertEqual(tracker.get_state_payload()["source_tier"], "youtube")

    async def test_rejected_video_keeps_paused_music_mood(self):
        llm = FakeLLM({"talk": verdict_json(is_music=False, confidence=0.1, kind="podcast")}, verdict_json())
        tracker = self.tracker(llm)
        await self.play(tracker, player(), 0)
        both = [player(status="Paused"), youtube(title="talk")]
        await tracker.process_snapshot(both, now=30)
        await tracker.process_snapshot(both, now=50)
        payload = tracker.get_state_payload()
        self.assertEqual((payload["status"], payload["track"]["title"]), ("paused_grace", "Song"))

    async def test_pause_grace_then_idle_and_quick_resume(self):
        tracker = self.tracker(self.llm())
        await self.play(tracker, player(), 0)
        await tracker.process_snapshot([player(status="Paused")], now=20)
        self.assertEqual(tracker.get_state_payload()["status"], "paused_grace")
        self.assertIsNotNone(tracker.current_mood_dict())
        events = await tracker.process_snapshot([player()], now=60)
        self.assertEqual(self.kinds(events), ["state_changed"])
        self.assertEqual(tracker.get_state_payload()["status"], "listening")
        await tracker.process_snapshot([], now=70)
        await tracker.process_snapshot([], now=70 + 15 * 60 - 1)
        self.assertEqual(tracker.get_state_payload()["status"], "paused_grace")
        events = await tracker.process_snapshot([], now=70 + 15 * 60)
        self.assertEqual(self.kinds(events), ["state_changed"])
        self.assertEqual(tracker.get_state_payload()["status"], "idle")
        self.assertIsNone(tracker.current_mood_dict())

    async def test_ignored_channel_drops_until_unignored(self):
        tracker = self.tracker(self.llm())
        await self.play(tracker, youtube(), 0)
        result = tracker.ignore_current()
        self.assertTrue(result["ok"])
        self.assertEqual((result["ignored"]["match_kind"], result["ignored"]["match_value"]), ("channel", "channel"))
        self.assertIsNone(tracker.current_mood_dict())
        await self.play(tracker, youtube(title="Another", video="2"), 30)
        payload = tracker.get_state_payload()
        self.assertEqual(payload["status"], "ignored")
        self.assertEqual(len(payload["ignored_sources"]), 1)
        self.assertTrue(tracker.unignore(result["ignored"]["id"]))
        await self.play(tracker, youtube(title="Another", video="2"), 60)
        self.assertEqual(tracker.get_state_payload()["status"], "listening")

    async def test_ignored_domain_drops_committed_track_and_can_be_removed(self):
        tracker = self.tracker(self.llm())
        site = player(bus=BRAVE, identity="Brave", url="https://soundcloud.com/a/b", track_id="/org/x")
        await self.play(tracker, site, 0)
        rule = self.db.add_ignored_music_source("domain", "soundcloud.com")
        await tracker.process_snapshot([site], now=30)
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        tracker.unignore(rule["id"])
        await self.play(tracker, site, 60)
        self.assertEqual(tracker.get_state_payload()["status"], "listening")

    async def test_late_metadata_can_disqualify_the_committed_track(self):
        tracker = self.tracker(self.llm())
        await self.play(tracker, youtube(length=0), 0)
        await tracker.process_snapshot([youtube(length=20)], now=30)
        self.assertEqual(tracker.get_state_payload()["status"], "ignored")
        self.assertIsNone(tracker.current_mood_dict())

    def test_ignore_with_nothing_playing(self):
        self.assertFalse(self.tracker().ignore_current()["ok"])

    async def test_ignore_during_classification_discards_the_result(self):
        tracker = None

        class Interrupting(FakeLLM):
            async def chat_json(self, session, **kwargs):
                tracker.ignore_current()
                return verdict_json(), "fake"

        tracker = self.tracker(Interrupting())
        await tracker.process_snapshot([youtube()], now=0)
        self.assertEqual(await tracker.process_snapshot([youtube()], now=15), [])
        self.assertIsNone(tracker.current_mood_dict())

    async def test_handlers_sync_and_async(self):
        seen, awaited = [], []

        async def slow(decision):
            awaited.append(decision.kind)

        for handler, bucket in ((lambda d: seen.append(d.kind), seen), (slow, awaited)):
            tracker = self.tracker(self.llm(), on_event=handler)
            await self.play(tracker, player(), 0)
            await asyncio.sleep(0)
            self.assertIn("wallpaper_shift", bucket)
            await tracker.stop()

    async def test_disabling_music_clears_state(self):
        events = []
        tracker = self.tracker(self.llm(), on_event=events.append)
        await self.play(tracker, player(), 0)
        tracker.on_config_updated(AuraConfig(music_enabled=False).normalize())
        payload = tracker.get_state_payload()
        self.assertEqual((payload["enabled"], payload["active"], payload["status"]), (False, False, "disabled"))
        self.assertEqual(events[-1].kind, "state_changed")
        self.assertIsNone(tracker.current_mood_dict())

    async def test_state_payload_schema(self):
        tracker = self.tracker(self.llm())
        expected = {
            "enabled", "active", "status", "source_tier", "player_name", "player_bus", "track",
            "playlist_context", "mood", "dsp", "last_shift", "spotify_connected",
            "spotify_client_id_set", "ignored_sources", "sensitivity", "override_solar",
            "plasma_browser_integration_detected",
        }
        for _ in range(2):
            payload = tracker.get_state_payload()
            self.assertEqual(set(payload), expected)
            self.assertEqual(
                set(payload["track"]),
                {"title", "artist", "album", "url", "art_url", "track_id", "length_s", "content_kind", "confidence"},
            )
            self.assertEqual(set(payload["playlist_context"]), {"type", "uri", "name", "subtitle"})
            self.assertEqual(
                set(payload["mood"]),
                {"label", "energy", "valence", "warmth", "hue_bias_deg", "texture", "visual_motifs", "keywords"},
            )
            self.assertEqual(
                set(payload["dsp"]), {"active", "rms_energy", "brightness", "pause_ratio", "updated_at"}
            )
            self.assertEqual(set(payload["last_shift"]), {"kind", "reason", "at"})
            json.dumps(payload)
            await self.play(tracker, player(), 0)

    async def test_spotify_playback_adds_playlist_context_and_remote_devices(self):
        tracker = self.tracker(self.llm())
        playback = {
            "is_playing": True, "type": "track", "track_id": "abc123", "title": "Song",
            "artist": "Band", "album": "Record", "context_uri": "spotify:playlist:PL12345",
            "context_name": "Focus", "device_name": "Phone", "length_s": 200,
        }
        tracker.set_spotify_playback(playback)
        await self.play(tracker, player(), 0)
        payload = tracker.get_state_payload()
        self.assertEqual(payload["source_tier"], "app")
        self.assertEqual(
            (payload["playlist_context"]["type"], payload["playlist_context"]["name"]), ("playlist", "Focus")
        )
        remote = self.tracker(self.llm())
        remote.set_spotify_playback(playback)
        await remote.process_snapshot([], now=0)
        await remote.process_snapshot([], now=15)
        payload = remote.get_state_payload()
        self.assertEqual((payload["status"], payload["source_tier"]), ("listening", "spotify_connect"))

    async def test_start_and_stop_with_a_disabled_config(self):
        self.config.music_enabled = False
        tracker = self.tracker()
        await tracker.start(None)
        await asyncio.sleep(0)
        await tracker.stop()


# ---- PipeWire ---------------------------------------------------------------------------------


def tone(gate, seconds=4):
    t = np.arange(16000 * seconds) / 16000
    return (8000 * np.sin(2 * math.pi * 440 * t) * gate(t)).astype(np.int16)


class FakeProc:
    def __init__(self, stdout=b"", hang=False):
        self.returncode = None
        self.terminated = False
        self.output = stdout
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        if not hang:
            self.stdout.feed_eof()

    def terminate(self):
        self.terminated = True
        if not self.stdout.at_eof():
            self.stdout.feed_eof()

    kill = terminate

    async def communicate(self):
        self.returncode = 0
        return self.output, b""


class PipeWireTests(unittest.IsolatedAsyncioTestCase):
    def spawn(self, proc):
        calls = []

        async def fake_exec(*args, **kwargs):
            calls.append(args)
            if isinstance(proc, Exception):
                raise proc
            return proc

        patcher = mock.patch.object(music.asyncio, "create_subprocess_exec", fake_exec)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    async def test_probe_picks_playback_stream_never_a_source(self):
        def node(ident, serial, media_class, app, binary, state="running"):
            props = {
                "media.class": media_class, "object.serial": serial,
                "application.name": app, "application.process.binary": binary,
            }
            return {"id": ident, "info": {"state": state, "props": props}}

        dump = [
            node(10, 500, "Audio/Source", "Brave", "brave"),
            node(11, 501, "Stream/Input/Audio", "Brave input", "brave"),
            node(12, 502, "Stream/Output/Video", "Brave", "brave"),
            node(13, 503, "Stream/Output/Audio", "Brave", "brave", "suspended"),
            node(14, 504, "Stream/Output/Audio", "Brave", "brave"),
            node(15, 505, "Stream/Output/Audio", "spotify", "spotify"),
        ]
        self.spawn(FakeProc(json.dumps(dump).encode()))
        self.assertEqual(await music.probe_pipewire_stream("plasma-browser-integration", "Brave"), "504")
        self.spawn(FakeProc(json.dumps(dump[:3]).encode()))
        self.assertIsNone(await music.probe_pipewire_stream("brave", "Brave"))

    async def test_missing_tools_are_graceful(self):
        self.spawn(FileNotFoundError("pw-dump"))
        self.assertIsNone(await music.probe_pipewire_stream("brave", "Brave"))
        self.assertFalse((await music.sample_pipewire_pcm("42")).active)

    async def test_sample_command_is_pinned_to_the_target(self):
        proc = FakeProc(tone(np.ones_like).tobytes(), hang=True)
        calls = self.spawn(proc)
        features = await music.sample_pipewire_pcm(504, duration_s=4.0)
        self.assertTrue(features.active)
        self.assertTrue(proc.terminated)
        args = calls[0]
        self.assertEqual(args[0], "pw-record")
        self.assertEqual(args[args.index("--target") + 1], "504")
        self.assertIn("--raw", args)
        self.assertIn("node.dont-fallback = true", args[args.index("-P") + 1])
        self.assertEqual(args[-1], "-")

    async def test_non_numeric_targets_never_launch_a_recorder(self):
        calls = self.spawn(FakeProc())
        for target in ("auto", "0", "-1", "alsa_input.mic", ""):
            self.assertFalse((await music.sample_pipewire_pcm(target)).active)
        self.assertEqual(calls, [])

    async def test_stalled_stream_times_out_and_is_terminated(self):
        proc = FakeProc(hang=True)
        self.spawn(proc)
        features = await music.sample_pipewire_pcm("9", duration_s=0.05)
        self.assertFalse(features.active)
        self.assertTrue(proc.terminated)

    async def test_cancel_terminates_recorder(self):
        proc = FakeProc(hang=True)
        self.spawn(proc)
        task = asyncio.create_task(music.sample_pipewire_pcm("9", duration_s=30))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(proc.terminated)

    def test_features_separate_music_from_speech_and_silence(self):
        steady = music.compute_dsp_features(tone(np.ones_like))
        self.assertTrue(dsp_looks_like_music(steady))
        rng = np.random.default_rng(3)
        blocks = np.repeat(rng.random(40) > 0.55, 1600)
        speech = music.compute_dsp_features(tone(lambda t: blocks[: t.size]))
        self.assertGreater(speech.pause_ratio, 0.3)
        self.assertFalse(dsp_looks_like_music(speech))
        beat = music.compute_dsp_features(tone(lambda t: np.exp(-((t % 0.5) * 6))))
        self.assertGreater(beat.onset_regularity, 0.5)
        self.assertFalse(music.compute_dsp_features(tone(np.zeros_like)).active)
        self.assertFalse(dsp_looks_like_music(DSPFeatures()))


# ---- Spotify ----------------------------------------------------------------------------------


class SpotifyTests(Base):
    def client(self, connected=True):
        self.config.spotify_client_id = "client123"
        secrets = FakeSecrets()
        if connected:
            secrets.store["spotify_tokens"] = json.dumps(
                {"access_token": "AT", "refresh_token": "RT", "expires_at": time.time() + 3600, "client_id": "client123"}
            )
        return SpotifyClient(self.config, secrets)

    def test_url_and_uri_parsing(self):
        ident = "37i9dQZF1DXcBWIGoYBM5M"
        for text, kind in (
            (f"https://open.spotify.com/playlist/{ident}?si=abc", "playlist"),
            (f"https://open.spotify.com/intl-fr/track/{ident}", "track"),
            (f"open.spotify.com/album/{ident}", "album"),
            (f"spotify:track:{ident}", "track"),
        ):
            self.assertEqual(parse_spotify_ref(text), (kind, ident), text)
        for text in (
            f"https://evil.example/open.spotify.com/track/{ident}",
            f"https://open.spotify.com/episode/{ident}",
            "spotify:track:../../me",
            "",
        ):
            self.assertIsNone(parse_spotify_ref(text), text)

    async def test_pkce_sign_in_and_disconnect(self):
        client = self.client(connected=False)
        url = client.create_auth_url()
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertEqual(query["redirect_uri"], "http://127.0.0.1:49731/api/music/spotify/callback")
        self.assertEqual(query["scope"], spotify.SCOPES)
        self.assertNotIn("client_secret", url)
        http = FakeHttp({spotify.TOKEN_URL: FakeResponse(200, {"access_token": "A", "refresh_token": "R", "expires_in": 3600})})
        self.assertFalse((await client.exchange_code(http, "code", "wrong-state"))["ok"])
        self.assertTrue((await client.exchange_code(http, "code", query["state"]))["ok"])
        form = http.requests[0][2]["data"]
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        self.assertEqual(base64.urlsafe_b64encode(digest).decode().rstrip("="), query["code_challenge"])
        self.assertTrue(client.is_connected())
        self.assertFalse((await client.exchange_code(http, "code", query["state"]))["ok"])  # single use
        self.assertTrue(client.disconnect())
        self.assertFalse(client.is_connected())

    def test_no_client_id_gives_no_url(self):
        client = SpotifyClient(self.config, FakeSecrets())
        self.assertEqual(client.create_auth_url(), "")
        self.assertTrue(client.last_error)

    async def test_expired_token_is_refreshed_once_and_revocation_disconnects(self):
        client = self.client()
        client.secrets.store["spotify_tokens"] = json.dumps(
            {"access_token": "old", "refresh_token": "RT", "expires_at": 0, "client_id": "client123"}
        )
        http = FakeHttp({spotify.TOKEN_URL: FakeResponse(200, {"access_token": "new", "expires_in": 3600})})
        results = await asyncio.gather(client.get_valid_access_token(http), client.get_valid_access_token(http))
        self.assertEqual(results, ["new", "new"])
        self.assertEqual(len(http.requests), 1)
        self.assertEqual(json.loads(client.secrets.store["spotify_tokens"])["refresh_token"], "RT")
        http = FakeHttp({spotify.TOKEN_URL: FakeResponse(400, {"error": "invalid_grant"})})
        self.assertIsNone(await client.get_valid_access_token(http, force_refresh=True))
        self.assertFalse(client.is_connected())

    async def test_seed_metadata_for_each_kind_and_restricted_playlist(self):
        api = spotify.API_BASE
        track = {"name": "Tune", "type": "track", "artists": [{"name": "Act"}]}
        art = [{"url": "https://i.scdn.co/image/x"}]
        http = FakeHttp(
            {
                f"{api}/playlists/PLAYLIST1": FakeResponse(200, {
                    "name": "Rainy Day", "owner": {"display_name": "Me"}, "images": art,
                    "description": "Soft &amp; <a href='x'>slow</a>", "tracks": {"items": [{"track": track}, {"track": None}]},
                }),
                f"{api}/playlists/PLAYLIST2": FakeResponse(200, {"name": "New shape", "items": {"items": [{"item": track}]}}),
                f"{api}/playlists/EDITORIAL": FakeResponse(403),
                f"{api}/albums/ALBUM1": FakeResponse(200, {
                    "name": "LP", "artists": [{"name": "Act"}], "release_date": "2001-02-03",
                    "images": art, "tracks": {"items": [track]},
                }),
                f"{api}/tracks/TRACK1": FakeResponse(200, {**track, "album": {"name": "LP", "images": art}}),
            }
        )
        client = self.client()
        playlist = await client.fetch_seed_metadata(http, "spotify:playlist:PLAYLIST1")
        self.assertEqual(
            playlist,
            {
                "ok": True, "source_type": "playlist", "uri": "spotify:playlist:PLAYLIST1",
                "title": "Rainy Day", "subtitle": "Playlist · Me", "description": "Soft & slow",
                "sample_tracks": ["Tune — Act"], "art_url": art[0]["url"],
            },
        )
        self.assertEqual((await client.fetch_seed_metadata(http, "spotify:playlist:PLAYLIST2"))["sample_tracks"], ["Tune — Act"])
        album = await client.fetch_seed_metadata(http, "https://open.spotify.com/album/ALBUM1")
        self.assertEqual((album["source_type"], album["subtitle"]), ("album", "Album · Act"))
        single = await client.fetch_seed_metadata(http, "spotify:track:TRACK1")
        self.assertEqual((single["title"], single["art_url"]), ("Tune", art[0]["url"]))
        refused = await client.fetch_seed_metadata(http, "spotify:playlist:EDITORIAL")
        self.assertFalse(refused["ok"])
        self.assertIn("editorial", refused["error"])
        self.assertIn("404", (await client.fetch_seed_metadata(http, "spotify:track:MISSING1"))["error"])
        self.assertFalse((await client.fetch_seed_metadata(http, "https://example.org/x"))["ok"])
        for _, url, _kwargs in http.requests:
            self.assertNotIn("audio-features", url)
            self.assertNotIn("audio-analysis", url)
        for module in (spotify, music):
            source = Path(module.__file__).read_text()
            self.assertNotIn("/audio-features", source)
            self.assertNotIn("/audio-analysis", source)

    async def test_unauthorised_refreshes_and_retries(self):
        url = f"{spotify.API_BASE}/tracks/TRACK1"
        http = FakeHttp(
            {
                url: [FakeResponse(401), FakeResponse(200, {"name": "Tune"})],
                spotify.TOKEN_URL: FakeResponse(200, {"access_token": "fresh"}),
            }
        )
        self.assertTrue((await self.client().fetch_seed_metadata(http, "spotify:track:TRACK1"))["ok"])
        self.assertEqual(http.requests[-1][2]["headers"]["Authorization"], "Bearer fresh")

    async def test_current_playback(self):
        url = f"{spotify.API_BASE}/me/player"
        body = {
            "is_playing": True, "currently_playing_type": "track",
            "context": {"type": "playlist", "uri": "spotify:playlist:PL12345"},
            "device": {"name": "Phone"},
            "item": {"id": "abc", "name": "Tune", "duration_ms": 1000, "artists": [{"name": "Act"}], "album": {"name": "LP"}},
        }
        playback = await self.client().get_current_playback(FakeHttp({url: FakeResponse(200, body)}))
        self.assertEqual((playback["title"], playback["context_uri"], playback["length_s"]), ("Tune", "spotify:playlist:PL12345", 1.0))
        self.assertIsNone(await self.client().get_current_playback(FakeHttp({url: FakeResponse(204)})))
        client = self.client()
        self.assertIsNone(await client.get_current_playback(FakeHttp({url: FakeResponse(403), f"{url}/currently-playing": FakeResponse(403)})))
        self.assertIn("403", client.last_error)
        self.assertIsNone(await self.client(connected=False).get_current_playback(FakeHttp({})))

    async def test_tracker_seeds_from_spotify_link(self):
        http = FakeHttp({f"{spotify.API_BASE}/albums/ALBUM1": FakeResponse(200, {"name": "Winter Piano", "artists": [{"name": "Act"}]})})
        tracker = self.tracker(None, spotify=self.client())
        seeded = await tracker.seed_from_spotify_url(http, "spotify:album:ALBUM1")
        self.assertTrue(seeded["ok"])
        self.assertLess(seeded["mood"]["energy"], 0.5)
        self.assertTrue(seeded["queries"]["day"])
        self.assertTrue(tracker.get_state_payload()["spotify_connected"])
        self.assertIsNone(tracker.current_mood_dict())
        self.assertFalse((await self.tracker().seed_from_spotify_url(http, "spotify:album:ALBUM1"))["ok"])

    async def test_disconnect_mid_exchange_aborts_without_storing_tokens(self):
        client = self.client(connected=False)
        url = client.create_auth_url()
        state = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}["state"]

        class _DisconnectingHttp:
            def post(self, _url, **_kwargs):
                client.disconnect()
                return FakeResponse(200, {"access_token": "A", "refresh_token": "R", "expires_in": 3600})

        res = await client.exchange_code(_DisconnectingHttp(), "code123", state)
        self.assertFalse(res["ok"])
        self.assertFalse(client.is_connected())

    async def test_tracker_stays_idle_when_no_consumer_active(self):
        t = self.tracker(is_consumer_active=lambda: False)
        t._track = TrackInfo(player_name="spotify", title="Midnight City", artist="M83")
        t._display = t._track
        t._status = "listening"
        connect_mock = unittest.mock.AsyncMock()
        t._connect_bus = connect_mock  # type: ignore[method-assign]
        t._wait_for_wake = unittest.mock.AsyncMock(side_effect=asyncio.CancelledError)  # type: ignore[method-assign]
        with self.assertRaises(asyncio.CancelledError):
            await t._run()
        connect_mock.assert_not_awaited()
        self.assertEqual(t._status, "idle")
        self.assertIsNone(t._display)


# ---- Mood helpers -----------------------------------------------------------------------------


class MoodTests(unittest.TestCase):
    ABSTRACT = {"melancholic", "dreamy", "energetic", "euphoric", "calm", "nostalgic", "vibe", "mood", "music"}

    def assert_concrete(self, queries):
        for phase in ("day", "twilight", "night"):
            self.assertTrue(queries[phase], phase)
            for query in queries[phase]:
                words = query.split()
                self.assertTrue(2 <= len(words) <= 4, query)
                self.assertFalse(self.ABSTRACT.intersection(words), query)

    def test_queries_are_concrete_two_to_four_words(self):
        mood = MoodVector(
            label="dreamy nostalgic", energy=0.2, valence=0.3,
            visual_motifs=["neon signs reflecting on wet asphalt", "melancholic dreamy vibe", "lighthouse"],
            keywords=["euphoric", "energetic"],
        )
        queries = build_music_queries(mood)
        self.assert_concrete(queries)
        self.assertTrue(any("neon" in q for q in queries["night"]))
        self.assertTrue(any("lighthouse" in q for phase in ("day", "twilight") for q in queries[phase]))

    def test_queries_from_empty_mood_prompt_and_taste(self):
        self.assert_concrete(build_music_queries({"label": "calm", "keywords": ["calm"]}))
        taste = {"subject_boosts": ["waterfalls"], "avoid_subjects": ["forest"]}
        queries = build_music_queries(MoodVector(energy=0.1, valence=0.1), taste, base_prompt="alpine mountains")
        self.assert_concrete(queries)
        self.assertTrue(any("alpine" in q for q in queries["day"]))
        self.assertIn("forest", queries["negative"])
        self.assertFalse(any("forest" in q for q in queries["day"]))

    def test_mood_vector_clamps_and_distance(self):
        mood = MoodVector.from_dict(
            {"energy": 7, "valence": -1, "warmth": "nan", "hue_bias_deg": 390, "keywords": "x", "junk": 1}
        )
        self.assertEqual((mood.energy, mood.valence, mood.warmth, mood.hue_bias_deg, mood.keywords), (1.0, 0.0, 0.5, 30.0, []))
        self.assertEqual(mood_distance(mood, mood), 0.0)
        self.assertAlmostEqual(
            mood_distance(MoodVector(hue_bias_deg=350), MoodVector(hue_bias_deg=10)),
            math.sqrt(0.15) * 20 / 180,
        )
        self.assertIsInstance(TrackInfo().raw_metadata, dict)


if __name__ == "__main__":
    unittest.main()
