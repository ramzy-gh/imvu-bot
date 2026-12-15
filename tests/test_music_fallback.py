"""Provider, admission, decoder and command regressions. No network or bot login."""
import asyncio
import json
import tempfile
import time
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import Radio, Bot, MusicLookupError, capture
from music_sources import AudioArchive, MusicSources, media_ttl, youtube_cookie_args
from permissions import OWNER_ID

YT = "https://www.youtube.com/watch?v=abcdefghijk"
SC = "https://soundcloud.com/artist/song"
AUDIO = {"title": "Artist - Song", "url": "https://audio.example/music", "duration": 120}
ENTRY = {"title": "Artist - Song (Official Audio)", "id": "abcdefghijk", "duration": 120}
SEARCH = json.dumps({"entries": [ENTRY]})


class MusicTests(unittest.IsolatedAsyncioTestCase):
    def make_bot(self, radio):
        b = Bot(radio, permissions=SimpleNamespace(allowed=lambda uid, room: True))
        b.members = {"1", OWNER_ID}
        b.say = AsyncMock()
        return b

    async def test_source_links_normalized_or_rejected(self):
        for link in ["https://youtu.be/abcdefghijk?t=18", YT + "&list=x",
                     "https://music.youtube.com/watch?v=abcdefghijk",
                     "https://www.youtube.com/shorts/abcdefghijk"]:
            self.assertEqual(Radio.lookup_target(link), YT)
        for link in ["https://bad.invalid/song", "https://evil@youtube.com/watch?v=abcdefghijk",
                     "https://soundcloud.com:8000/artist/song", "https://youtube.com/playlist?list=x",
                     "https://youtube.com/redirect?q=url", "https://soundcloud.com.evil.invalid/a/b"]:
            with self.assertRaises((ValueError, MusicLookupError)):
                Radio.lookup_target(link)

    async def test_extractor_classifies_without_exposing_urls(self):
        for text, reason in (("Sign in to confirm you're not a bot", "youtube_blocked"),
                             ("HTTP Error 429", "rate_limited"), ("Private video", "restricted"),
                             ("Video unavailable", "source_unavailable")):
            proc = SimpleNamespace(returncode=1, communicate=AsyncMock(
                return_value=(b"", (text + " https://secret.invalid/key").encode())))
            with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)):
                with self.assertLogs("ramsei", level="WARNING") as logs:
                    with self.assertRaises(MusicLookupError) as err:
                        await capture("extractor")
                self.assertEqual(err.exception.reason, reason)
                self.assertNotIn("secret.invalid", str(logs.output) + str(err.exception))

    async def test_shared_backoff_immediate_rejection_then_resets(self):
        state = MusicSources()
        r, second = Radio(state), Radio(state)
        blocked = MusicLookupError("youtube_blocked")
        with patch("bot.capture", AsyncMock(side_effect=[blocked, blocked, json.dumps(AUDIO)])) as run:
            waiting = await r.request_track(YT)
            self.assertEqual(waiting["wait_seconds"], 45)
            self.assertNotIn("url", waiting)
            with self.assertRaises(MusicLookupError):
                await second.lookup(YT)
            run.assert_awaited_once()
            state.audio.until = 0
            with self.assertRaises(MusicLookupError) as exc:
                await second.lookup(YT)
            self.assertEqual(exc.exception.retry_after, 90)
            state.audio.until = 0
            await r.lookup(YT)
            self.assertEqual(state.audio.failures, 0)
            self.assertEqual(state.attempts, 3)
            self.assertEqual(state.resolved, 1)
            self.assertNotIn("secret", r.music_status())

    async def test_one_delayed_retry_when_recovered(self):
        r = Radio()
        with patch("bot.capture", AsyncMock(side_effect=[MusicLookupError("youtube_blocked"),
                                                        json.dumps(AUDIO)])) as run:
            pending = await r.request_track(YT)
            task = asyncio.create_task(r.start_source(pending))
            await asyncio.sleep(.02)
            self.assertFalse(task.done())
            r.sources.audio.until = 0
            r.queue_changed.set()
            await asyncio.wait_for(task, 1)
            self.assertEqual(run.await_count, 2)
            self.assertEqual(pending["url"], AUDIO["url"])

    async def test_skip_during_cooldown_does_not_count_or_announce(self):
        r = Radio()
        announce = AsyncMock()
        with patch("bot.capture", AsyncMock(side_effect=MusicLookupError("youtube_blocked"))) as run:
            r.queue.put_nowait(await r.request_track(YT))
            worker = asyncio.create_task(r.produce_pcm(announce))
            try:
                async with asyncio.timeout(2):
                    while not r.preparing:
                        await asyncio.sleep(.01)
                    self.assertIsNone(r.current)
                    r.interrupt()
                    await r.queue.join()
                run.assert_awaited_once()
                self.assertEqual(r.track_starts, 0)
                self.assertFalse(any("Now playing" in call.args[0] for call in announce.await_args_list))
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_concurrent_search_and_resolution_share_no_requesters(self):
        shared = MusicSources()
        a, b = Radio(shared), Radio(shared)
        for term in ("أرسينك روميل", "Artist Song"):
            with patch("bot.capture", AsyncMock(return_value=SEARCH)) as run:
                x, y = await asyncio.gather(a.search(term), b.search(term.upper()))
                x[0]["title"] = "mutated"
                self.assertEqual(y[0]["title"], ENTRY["title"])
                run.assert_awaited_once()
        with patch("bot.capture", AsyncMock(return_value=json.dumps(AUDIO))) as run:
            one, two = await asyncio.gather(a.request_track(YT), b.request_track("https://youtu.be/abcdefghijk"))
            one["requester_id"] = "1"
            self.assertNotIn("requester_id", two)
            self.assertEqual(shared.hits, 1)
            run.assert_awaited_once()
            shared.forget(two)
            await b.request_track(YT)
            self.assertEqual(run.await_count, 2)
        self.assertIsNot(a.queue, b.queue)

    async def test_alternate_requires_exact_title_and_duration_and_no_challenge(self):
        r = Radio()
        results = [dict(ENTRY, id="abcdefghij1", title="Artist - Song Remix"),
                   dict(ENTRY, id="abcdefghij2", duration=160),
                   dict(ENTRY, id="abcdefghij3", title="Artist - Song", duration=122)]
        with patch("bot.capture", AsyncMock(side_effect=[
            SEARCH, MusicLookupError("source_unavailable"), json.dumps({"entries": results}),
            json.dumps(AUDIO)])) as run:
            await r.search("artist")
            track = await r.request_track(YT)
            self.assertEqual(track["source"], YT[:-1] + "3")
            self.assertEqual(run.await_count, 4)
        other = Radio()
        with patch("bot.capture", AsyncMock(side_effect=[SEARCH, MusicLookupError("youtube_blocked")])) as run:
            await other.search("artist")
            await other.request_track(YT)
            self.assertEqual(run.await_count, 2)

    async def test_only_next_song_preloads_and_stale_links_refresh(self):
        r = Radio()
        r.idle = False
        with patch("bot.capture", AsyncMock(return_value=json.dumps(AUDIO))) as run:
            first = await r.request_track(YT)
            second = await r.request_track(YT[:-1] + "2")
            r.queue.put_nowait(first)
            r.queue.put_nowait(second)
            run.assert_not_awaited()
            r.preload_next()
            await r.preload
            self.assertIn("url", first)
            self.assertNotIn("url", second)
            run.assert_awaited_once()
            await r.stop_preload()
            first["refresh_at"] = 0
            r.sources.forget(first)
            await r.prepare(first)
            self.assertEqual(run.await_count, 2)
        self.assertEqual(media_ttl("https://a.example/f?expire=1", 10), 0)

    async def test_soundcloud_explicit_only_one_start_per_ten_even_direct(self):
        r = Radio()
        b = self.make_bot(r)
        with patch("bot.capture", AsyncMock(return_value=json.dumps(AUDIO))) as run:
            for n in range(9):
                with self.assertRaises(MusicLookupError):
                    await b.play_request("1", SC)
                r.started({"provider": "youtube"})
            run.assert_not_awaited()
            await b.play_request("1", SC)
            self.assertEqual(r.sc_starts, 0)
            with self.assertRaises(MusicLookupError):
                await r.request_track("soundcloud-track:123")
            track = r.queue.get_nowait()
            await r.start_source(track)
            r.started(track)
            self.assertEqual(r.sc_starts, 1)
            self.assertEqual(r.track_starts, 10)
            with self.assertRaises(MusicLookupError):
                await r.start_source(track)
            with self.assertRaises(MusicLookupError):
                await r.search_soundcloud("artist")
            r.sc_enabled = False
            r.youtube_streak = 9
            with self.assertRaises(MusicLookupError):
                await r.request_track(SC)
            run.assert_awaited_once()

    async def test_exact_soundcloud_match_queues_during_youtube_outage(self):
        r = Radio()
        b = self.make_bot(r)
        r.sources.audio.fail("youtube_blocked")
        r.search_soundcloud = AsyncMock(return_value=[
            {"title": "[SC] Artist - Song", "url": "soundcloud-track:123", "duration": 120},
            {"title": "[SC] Artist - Song Remix", "url": "soundcloud-track:124", "duration": 120},
        ])
        with patch("bot.capture", AsyncMock(return_value=json.dumps(AUDIO))):
            await b.play_request("1", "artist song")
        r.search_soundcloud.assert_awaited_once()
        self.assertEqual(r.queue.get_nowait()["provider"], "soundcloud")
        self.assertNotIn("1", b.song_choices)

    async def test_soundcloud_mismatch_keeps_choices_and_does_not_queue(self):
        r = Radio()
        b = self.make_bot(r)
        r.sources.audio.fail("youtube_blocked")
        r.search_soundcloud = AsyncMock(return_value=[
            {"title": "[SC] Artist - Song Remix", "url": "soundcloud-track:124", "duration": 120},
        ])
        await b.play_request("1", "artist song")
        self.assertTrue(r.queue.empty())
        self.assertIn("1", b.song_choices)

    async def test_ready_track_can_pass_held_track(self):
        r = Radio()
        r.sources.audio.fail("youtube_blocked")
        held = {"title": "Held", "source": YT, "provider": "youtube"}
        ready = {"title": "Ready", "url": SC, "provider": "soundcloud", "sc_fallback": True}
        r.decode_track = AsyncMock()
        r.queue.put_nowait(held)
        worker = asyncio.create_task(r.produce_pcm(AsyncMock()))
        try:
            async with asyncio.timeout(2):
                while r.preparing is not held:
                    await asyncio.sleep(.01)
                r.queue.put_nowait(ready)
                r.queue_changed.set()
                while not r.decode_track.await_count:
                    await asyncio.sleep(.01)
                self.assertIs(r.decode_track.await_args.args[0], ready)
                self.assertTrue(r.preparing is held or any(t is held for t in r.queue._queue))
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_saved_track_plays_during_cooldown_without_extractor(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = AudioArchive(Path(directory) / "music")
            track = dict(AUDIO, source=YT, provider="youtube", cache_allowed=True)
            partial = archive.reserve(track)
            self.assertIsNotNone(partial)
            self.assertIsNone(archive.reserve(track))
            partial.write_bytes(b"test audio" * 200)
            archive.finish(track, partial, complete=True)
            radio = Radio(MusicSources(archive.directory))
            radio.sources.audio.fail("youtube_blocked")
            bot = self.make_bot(radio)
            with patch("bot.capture", AsyncMock()) as extractor:
                await bot.play_request("1", "Artist Song")
                queued = radio.queue.get_nowait()
                self.assertTrue(await radio.start_source(queued))
                extractor.assert_not_awaited()
            self.assertIn("-protocol_whitelist", radio.decoder_args(queued))
            self.assertIn("file", radio.decoder_args(queued))
            self.assertEqual(len(radio.sources.archive.tracks), 1)

    def test_archive_expires_ten_days_after_last_play_across_restarts(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = AudioArchive(Path(directory) / "music")
            track = dict(AUDIO, source=YT, provider="youtube", cache_allowed=True)
            partial = archive.reserve(track)
            partial.write_bytes(b"test audio" * 200)
            archive.finish(track, partial, complete=True)
            saved_at = archive.tracks[YT]["last_used"]
            replayed_at = saved_at + 9 * 86400
            with patch("music_sources.time.time", return_value=replayed_at):
                archive.played(YT)
            restarted = AudioArchive(archive.directory)
            with patch("music_sources.time.time", return_value=replayed_at + 9 * 86400):
                self.assertIsNotNone(restarted.get(YT))
            with patch("music_sources.time.time", return_value=replayed_at + 10 * 86400 + 1):
                restarted.prune()
                self.assertIsNone(restarted.get(YT))
            self.assertEqual(list(archive.directory.iterdir()), [])

    def test_partial_unlicensed_and_over_limit_tracks_are_not_saved(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = AudioArchive(Path(directory) / "music")
            track = dict(AUDIO, source=YT, provider="youtube")
            self.assertIsNone(archive.reserve(track))
            track["cache_allowed"] = True
            partial = archive.reserve(track)
            partial.write_bytes(b"test audio" * 200)
            archive.finish(track, partial, complete=False)
            self.assertFalse(partial.exists())
            self.assertIsNone(archive.get(YT))
            archive.tracks = {f"source-{index}": dict(track, last_used=time.time()) for index in range(300)}
            self.assertIsNone(archive.reserve(track))

    def test_cookie_validation_only_provides_private_youtube_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "youtube.cookies.txt"
            path.parent.chmod(0o700)
            template = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2100000000\tdummy\tfake\n"
            path.write_text(template, encoding="utf-8")
            with patch.dict("os.environ", {"RAMSEI_YOUTUBE_COOKIES": str(path)}):
                with patch("music_sources.Path.stat", autospec=True) as stat_mock:
                    # Windows has synthetic mode bits. Exercise the Linux directory gate.
                    real = __import__("os").stat
                    stat_mock.side_effect = lambda p, **kw: (
                        SimpleNamespace(st_mode=0o40700) if p == path.parent else real(p, **kw)
                    )
                    with youtube_cookie_args() as options:
                        self.assertEqual(options[0], "--cookies")
                        copy = Path(options[1])
                        self.assertEqual(copy.read_text(encoding="utf-8"), template)
                    self.assertFalse(copy.exists())
                    path.write_text(template.replace(".youtube.com", ".example.com"), encoding="utf-8")
                    with youtube_cookie_args() as options:
                        self.assertEqual(options, ())

    async def test_opt_in_sc_needs_a_number_even_for_one_match(self):
        r = Radio()
        r.youtube_streak = 9
        b = self.make_bot(r)
        choices = [{"title": "Good", "id": "123", "webpage_url": SC, "duration": 123},
                   {"id": "124", "webpage_url": "https://127.0.0.1/private"},
                   {"id": "125", "webpage_url": SC, "duration": 1000}]
        with patch("bot.capture", AsyncMock(return_value=json.dumps({"entries": choices}))):
            await b.play_request("1", "sc artist")
        self.assertTrue(r.queue.empty())
        self.assertEqual(b.song_choices["1"][1], [{"title": "[SC] Good", "url": "soundcloud-track:123", "duration": 123}])

    async def test_status_only_verified_owner(self):
        for uid, verified, allowed in [("1", True, False), (OWNER_ID, False, False), (OWNER_ID, True, True)]:
            b = self.make_bot(Radio())
            worker = asyncio.create_task(b.command_worker())
            try:
                b.commands.put_nowait((uid, "!musicstatus", verified))
                await asyncio.wait_for(b.commands.join(), 1)
                self.assertEqual(bool(b.say.await_count), allowed)
                if allowed:
                    self.assertIn("Room starts", b.say.await_args.args[0])
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_no_now_playing_on_empty_403_and_no_false_cache_hit(self):
        r = Radio()
        announce = AsyncMock()
        track = dict(AUDIO, provider="youtube", source=YT)
        r.sources.media.put(YT, track, 120)
        r.queue.put_nowait(track)
        output = asyncio.StreamReader()
        output.feed_eof()
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"HTTP error 403 Forbidden")
        stderr.feed_eof()
        proc = SimpleNamespace(stdout=output, stderr=stderr, returncode=1, wait=AsyncMock(), communicate=AsyncMock())
        with patch("bot.asyncio.create_subprocess_exec", AsyncMock(return_value=proc)), \
             patch("bot.capture", AsyncMock(side_effect=MusicLookupError("rate_limited"))) as run:
            worker = asyncio.create_task(r.produce_pcm(announce))
            try:
                await asyncio.wait_for(r.queue.join(), 2)
                run.assert_awaited_once()
                self.assertEqual(r.track_starts, 0)
                self.assertTrue(r.sources.audio.remaining > 0)
                self.assertFalse(any("Now playing" in c.args[0] for c in announce.await_args_list))
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_hls_seeking_decodes_before_discarding_samples(self):
        args = Radio().decoder_args({"url": "https://source.invalid/audio", "offset": .35})
        self.assertLess(args.index("-i"), args.index("-ss"))
        self.assertEqual(args[args.index("-ss") + 1], "0.35")

    async def test_preload_handoff_uses_same_lookup_and_clears_after_skip(self):
        radio = Radio()
        radio.idle = False
        track = await radio.request_track(YT)
        radio.queue.put_nowait(track)
        pending = asyncio.Event()
        async def late(url):
            await pending.wait()
            return dict(AUDIO, source=url, provider="youtube")
        radio.lookup = AsyncMock(side_effect=late)
        radio.preload_next()
        handed_off = asyncio.create_task(radio.start_source(radio.queue.get_nowait()))
        await asyncio.sleep(.02)
        pending.set()
        await asyncio.wait_for(handed_off, 1)
        radio.lookup.assert_awaited_once_with(YT)
        self.assertEqual(track["url"], AUDIO["url"])
        self.assertIsNone(radio.preload)
        self.assertIsNone(radio.preload_track)

    async def test_multiple_queued_tracks_dont_disappear_during_rate_limit(self):
        r = Radio()
        r.idle = False
        for url in (YT, YT[:-1] + "2"):
            r.queue.put_nowait(await r.request_track(url))
        r.sources.audio.fail("rate_limited")
        announce = AsyncMock()
        worker = asyncio.create_task(r.produce_pcm(announce))
        try:
            async with asyncio.timeout(2):
                while not announce.await_count:
                    await asyncio.sleep(.01)
                self.assertEqual(r.queue.qsize(), 1)
                self.assertIsNotNone(r.preparing)
                self.assertEqual(r.track_starts, 0)
                r.queue.get_nowait()
                r.queue.task_done()
                r.interrupt()
                await r.queue.join()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_live_check_cli_runs_in_isolation(self):
        import music_check
        from test_radio_continuity import ToneRadio, FFMPEG
        import os
        if not FFMPEG:
            self.skipTest("FFmpeg unavailable")
        r = ToneRadio()
        r.request_track = AsyncMock(return_value={"frequency": 440, "duration": 3, "title": "probe"})
        with patch.dict(os.environ, {"FFMPEG_BINARY": FFMPEG}), patch("music_check.Radio", return_value=r):
            self.assertEqual(await asyncio.wait_for(music_check.check(YT), 4), 0)
            self.assertFalse(r.listeners)
            self.assertIsNone(r.proc)
