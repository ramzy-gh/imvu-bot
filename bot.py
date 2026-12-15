"""RAMSEI v12: recoverable music workers and continuous per-room radio."""
import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import sys
import time
from collections import OrderedDict, deque
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import aiohttp
from music_sources import (MusicLookupError, MusicSources, classify, clean_title,
                           media_ttl, same_recording, youtube_cookie_args)
from aiohttp import web
from yarl import URL
from personality import ALIASES, Social
from permissions import OwnerCommand, REMOTE_OWNER_ROOM, actor_present, OWNER_ID, is_owner, Permissions, MANAGEMENT_COMMANDS, ROOM_COMMANDS, normalize_management_message, canonical_management_command
from identity import resolve_username, UserLookupError
from state_store import StateStore
from wardrobe import load_named_outfit, OutfitError
from movement import Movement, legacy_seat_message

LOG = logging.getLogger("ramsei")
API = "https://api.imvu.com"
IMQ = "wss://wss-imq.imvu.com/streaming/imvu_pre"


async def supervise(factory, label, delay=5):
    """Restart only a failed worker; cancellation always means shutdown."""
    while True:
        try:
            await factory()
            LOG.warning("Worker %s exited; restarting in %ss", label, delay)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Exceptions can contain credentials or signed audio URLs.
            LOG.warning("Worker %s failed: type=%s; restarting in %ss",
                        label, type(error).__name__, delay)
        await asyncio.sleep(delay)


class AuthenticationRequired(RuntimeError):
    pass


class IMVURequestError(RuntimeError):
    def __init__(self, status, path):
        self.status = status
        super().__init__(f"IMVU request failed: HTTP {status} at {path.split('?')[0]}")


class LoginPaused(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def encode(value):
    return base64.b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()


def transport_user_id(value):
    """IMQ encodes sender IDs as base64; support already-decoded numeric IDs too."""
    text = str(value)
    if re.fullmatch(r"\d+", text):
        return text
    try:
        decoded = base64.b64decode(text, validate=True).decode("ascii")
        return decoded if re.fullmatch(r"\d+", decoded) else None
    except (ValueError, UnicodeError):
        return None


def appearance_products(data, uid):
    node = data.get("denormalized", {}).get(API + f"/profile_outfit/profile_outfit-{uid}", {})
    look = node.get("data", {}).get("look_url", "")
    if not isinstance(look, str):
        raise ValueError("Saved profile has no supported look URL")
    parsed = urlparse(look)
    if parsed.scheme != "https" or parsed.netloc != "api.imvu.com" or not parsed.path.startswith("/look/"):
        raise ValueError("Saved profile has no supported look URL")
    values = unquote(parsed.path[len("/look/"):]).split(",")
    if not values or len(values) > 100 or any(not re.fullmatch(r"[1-9]\d*", v) for v in values):
        raise ValueError("Saved profile has invalid product IDs")
    products = list(dict.fromkeys(values))
    if len(" ".join(products)) > 400:
        raise ValueError("Saved outfit exceeds supported announcement length")
    return products


def participant_ids(data, collection_url):
    """Read membership from participant nodes and authoritative collection items."""
    nodes = data.get("denormalized", {})
    found = set()
    for url in nodes:
        match = re.fullmatch(re.escape(collection_url) + r"/user-(\d+)(?:[/?#].*)?", url)
        if match:
            found.add(match[1])
    collection = nodes.get(collection_url, {}).get("data", {})
    for item in collection.get("items", []):
        url = item.get("id", "") if isinstance(item, dict) else item
        if not isinstance(url, str):
            continue
        match = re.fullmatch(r"https://api\.imvu\.com/(?:user/|chat/chat-[0-9-]+/participants/)user-(\d+)(?:[/?#].*)?", url)
        if match:
            found.add(match[1])
    return found


def rejection_reason(packet, queue, members, own_id):
    if packet.get("record") != "msg_g2c_send_message":
        return "not_message"
    if packet.get("queue") != queue:
        return "other_queue"
    if packet.get("mount") != "messages":
        return "other_mount"
    try:
        payload = json.loads(base64.b64decode(packet.get("message", ""), validate=True))
        if not isinstance(payload, dict):
            return "payload_not_object"
        if "userId" not in payload or "message" not in payload:
            return "payload_fields_changed"
        sender = str(payload["userId"])
        if sender == own_id:
            return "self_message"
        if sender not in members:
            return "sender_missing_from_participants"
        if payload.get("to", 0) not in (0, "0", None):
            return "private_or_unknown_recipient"
        return "system_or_sender_validation"
    except (ValueError, TypeError, UnicodeError):
        return "payload_encoding_changed"


def decode_message(packet, queue, members, own_id):
    """Accept only public messages in the joined queue from present participants."""
    if packet.get("record") != "msg_g2c_send_message" or packet.get("queue") != queue:
        return None
    if packet.get("mount") != "messages":
        return None
    try:
        payload = json.loads(base64.b64decode(packet["message"], validate=True))
        if not isinstance(payload, dict):
            return None
        sender = str(payload["userId"])
        text = payload["message"]
        # Bind sender to server identity when IMQ supplies it.
        verified = packet.get("user_id", packet.get("sender_id"))
        if verified is not None and transport_user_id(verified) != sender:
            return None
        if sender == own_id or sender not in members or payload.get("to", 0) not in (0, "0", None):
            return None
        if not isinstance(text, str) or text.startswith("*") or len(text) > 600:
            return None
        return sender, text, verified is not None
    except (ValueError, KeyError, TypeError, UnicodeError):
        return None


async def capture(*args, timeout=60):
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
        if proc.returncode:
            # Classify internally; never log raw extractor stderr or signed URLs.
            detail = err.decode("utf-8", errors="replace").lower()
            reason = classify(detail)
            LOG.warning("Music extraction failed: reason=%s exit=%s", reason, proc.returncode)
            raise MusicLookupError(reason)
        return out
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await asyncio.wait_for(proc.communicate(), 5)


class Radio:
    IO_TIMEOUT = 20
    LOOKUP_TIMEOUT = 32
    RECOVERY_DELAY = 2

    def __init__(self, sources=None):
        self.sources = sources or MusicSources()
        self.preparing = None
        self.preload = self.preload_track = None
        self.notice = None
        self.announce = None
        self.youtube_streak = 0
        self.sc_starts = 0
        self.sc_enabled = os.getenv("RAMSEI_SOUNDCLOUD", "1") != "0"
        # One slot is reserved for a track returned to the queue during backoff.
        self.queue = asyncio.Queue(maxsize=31)
        self.queue_changed = asyncio.Event()
        self.soundcloud_fallback = None
        self.listeners = set()
        self.current = None
        self.proc = None
        self.idle = True
        self.skip = asyncio.Event()
        self.accepting = False
        self.last_error = None
        self.bytes_sent = 0
        self.pcm = asyncio.Queue(maxsize=5)
        self.encoder_starts = 0
        self.track_starts = 0
        self.recent_frames = deque(maxlen=10)  # About 260 ms for decoder startup.
        self.listener_resyncs = 0
        self.source_retries = 0
        self.last_frame_at = None
        self.recoveries = 0

    @staticmethod
    def lookup_target(query):
        if not query.strip() or len(query) > 250 or any(ord(c) < 32 for c in query):
            raise ValueError("Use a shorter song name.")
        if re.search(r"\w+://", query):
            from urllib.parse import urlparse
            parsed = urlparse(query)
            if parsed.scheme != "https" or parsed.hostname not in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com", "soundcloud.com", "www.soundcloud.com"}:
                raise ValueError("Use a song name or an HTTPS YouTube/SoundCloud link.")
            if parsed.username is not None or parsed.password is not None or parsed.port not in (443, None):
                raise ValueError("Invalid media URL.")
            if parsed.hostname in {"soundcloud.com", "www.soundcloud.com"}:
                if not re.fullmatch(r"/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?", parsed.path):
                    raise MusicLookupError("invalid_source")
                target = "https://soundcloud.com" + parsed.path.rstrip("/")
            else:
                video_id = Radio.youtube_video_id(query)
                if not video_id:
                    raise MusicLookupError("invalid_source")
                target = "https://www.youtube.com/watch?v=" + video_id
        elif re.fullmatch(r"soundcloud-track:[0-9]+", query):
            target = "https://api.soundcloud.com/tracks/" + query.split(":")[1]
        else:
            target = "ytsearch1:" + query
        return target

    def require_sc(self, *, playback=False, fallback=False):
        if not self.sc_enabled:
            raise MusicLookupError("sc_disabled")
        outage = fallback or self.sources.audio.remaining or self.sources.search.remaining
        if not outage and (self.youtube_streak < 9 or (not playback and any(
                t and t.get("provider") == "soundcloud"
                for t in (self.preparing, *self.queue._queue)))):
            raise MusicLookupError("sc_limit")

    async def search_soundcloud(self, query):
        self.require_sc()
        if not self.lookup_target(query).startswith("ytsearch1:"):
            raise MusicLookupError("invalid_source")
        async with self.sources.sc_lock:
            data = json.loads(await capture(sys.executable, "-m", "yt_dlp", "--no-warnings",
                "--flat-playlist", "--skip-download", "--dump-single-json",
                "--socket-timeout", "10", "--retries", "0", "--", "scsearch10:" + query, timeout=16))
        choices, seen = [], set()
        for item in data.get("entries", []) or []:
            if not isinstance(item, dict):
                continue
            url = item.get("webpage_url") or ""
            track_id = str(item.get("id") or "")
            parsed = urlparse(url)
            duration = item.get("duration")
            if (parsed.scheme != "https" or parsed.hostname not in {"soundcloud.com", "www.soundcloud.com"}
                    or not parsed.path.strip("/") or not track_id.isdigit() or track_id in seen
                    or (isinstance(duration, (int, float)) and not 0 < duration <= 900)):
                continue
            seen.add(track_id)
            choices.append({"title": "[SC] " + " ".join(str(item.get("title") or "Unknown track").split())[:130],
                            "url": "soundcloud-track:" + track_id, "duration": duration})
            if len(choices) == 10:
                break
        if not choices:
            raise MusicLookupError("no_results")
        return choices

    async def search(self, query):
        key = " ".join(query.casefold().split())
        self.lookup_target(query)
        async with asyncio.timeout(22), self.sources.search_lock:
            cached = self.sources.searches.get(key)
            if cached:
                return [dict(item) for item in cached]
            gate = self.sources.search
            gate.check()
            try:
                choices = await self._search(query)
            except MusicLookupError as error:
                if error.reason in {"youtube_blocked", "rate_limited"}:
                    raise gate.fail(error.reason) from None
                raise
            gate.reset()
            self.sources.searches.put(key, choices, 300)
            for item in choices:
                self.sources.choices.put(item["url"], item, 900)
            return [dict(item) for item in choices]

    async def _search(self, query):
        target = self.lookup_target(query)
        if not target.startswith("ytsearch1:"):
            raise ValueError("Search using a song or artist name.")
        data = json.loads(await capture(sys.executable, "-m", "yt_dlp", "--no-warnings",
            "--flat-playlist", "--skip-download", "--dump-single-json",
            "--socket-timeout", "10", "--retries", "0", "--", "ytsearch10:" + query, timeout=16))
        choices, seen = [], set()
        for item in data.get("entries", []) or []:
            if not isinstance(item, dict):
                continue
            video_id = item.get("id", "")
            duration = item.get("duration")
            if (not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id)
                    or video_id in seen or item.get("is_live")
                    or item.get("live_status") in {"is_live", "is_upcoming", "post_live"}
                    or (isinstance(duration, (int, float)) and (duration <= 0 or duration > 900))):
                continue
            seen.add(video_id)
            choices.append({"title": " ".join(str(item.get("title") or "Unknown track").split())[:140],
                            "url": "https://www.youtube.com/watch?v=" + video_id, "duration": duration})
            if len(choices) == 10:
                break
        if not choices:
            raise ValueError("No matching YouTube songs. Try an artist and song title.")
        return choices

    @staticmethod
    def youtube_video_id(target):
        parsed = urlparse(target)
        if parsed.scheme != "https":
            return None
        if parsed.hostname == "youtu.be":
            candidate = parsed.path.strip("/")
        elif parsed.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
            parts = parsed.path.strip("/").split("/")
            candidate = (parse_qs(parsed.query).get("v", [""])[0] if parsed.path == "/watch" else
                         parts[1] if len(parts) == 2 and parts[0] in {"shorts", "embed", "live"} else "")
        else:
            return None
        return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else None

    async def lookup(self, query):
        """Resolve a single canonical source. Never pass a login or a signed URL to a relay."""
        target = self.lookup_target(query)
        if target.startswith("ytsearch1:"):
            target = (await self.search(query))[0]["url"]
        local = self.sources.archive.get(target) or self.sources.archive.get(query)
        if local:
            self.sources.archive.hits += 1
            return local
        if not self.youtube_video_id(target):
            async with self.sources.sc_lock:
                return await self._extract(target, "soundcloud")
        state = self.sources
        cached = state.media.get(target)
        if cached:
            state.hits += 1
            return dict(cached)
        async with state.youtube_lock:
            # Re-check after waiting for another room's lookup.
            cached = state.media.get(target)
            if cached:
                state.hits += 1
                return dict(cached)
            failed = state.failed.get(target)
            if failed:
                raise MusicLookupError(failed)
            state.audio.check()
            state.attempts += 1
            try:
                track = await self._extract(target, "youtube")
            except MusicLookupError as error:
                state.last_failure = error.reason
                if error.reason in {"youtube_blocked", "rate_limited"}:
                    raise state.audio.fail(error.reason) from None
                state.failed.put(target, error.reason, 30)
                raise
            state.audio.reset()
            state.resolved += 1
            state.media.put(target, dict(track), media_ttl(track["url"], track["duration"]))
            return track

    async def _extract(self, target, provider):
        try:
            cookie_context = youtube_cookie_args() if provider == "youtube" else contextlib.nullcontext(())
            with cookie_context as cookies:
                if provider == "youtube":
                    self.sources.youtube_session = bool(cookies)
                raw = await capture(sys.executable, "-m", "yt_dlp", "--ignore-config", *cookies, "--no-warnings",
                    "--no-playlist", "--skip-download", "--dump-single-json", "--js-runtimes", "node",
                    "--socket-timeout", "10", "--retries", "0", "--extractor-retries", "0",
                    "-f", "bestaudio/best", "--", target, timeout=18)
            data = json.loads(raw)
        except (ValueError, asyncio.TimeoutError):
            raise MusicLookupError("lookup_failed") from None
        if not isinstance(data, dict) or data.get("is_live") or "entries" in data:
            raise MusicLookupError("source_unavailable")
        duration = data.get("duration")
        if not isinstance(duration, (int, float)) or not 0 < duration <= 900:
            raise MusicLookupError("source_unavailable")
        url = data.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise MusicLookupError("source_unavailable")
        if provider == "youtube":
            if data.get("id") and data["id"] != self.youtube_video_id(target):
                raise MusicLookupError("source_unavailable")
            if data.get("availability") not in {None, "public", "unlisted"} or (data.get("age_limit") or 0) >= 18:
                raise MusicLookupError("restricted")
        ttl = media_ttl(url, duration)
        license_name = str(data.get("license") or "").casefold()
        canonical = target if provider == "youtube" else self._sc_source(target)
        approved = set(os.getenv("RAMSEI_ARCHIVE_APPROVED_SOURCES", "").split())
        cache_allowed = (canonical in approved or license_name in {"creative commons attribution license (reuse allowed)", "creative commons attribution"}
                         or license_name in {"cc-by", "cc-by-sa", "cc0", "public domain"})
        title = " ".join(str(data.get("title") or "Unknown track").split())[:140]
        return {"title": ("[SC] " if provider == "soundcloud" else "") + title,
                "url": url, "duration": duration, "provider": provider,
                "http_headers": self.media_headers(data.get("http_headers")),
                "source": canonical, "cache_allowed": cache_allowed,
                "refresh_at": time.monotonic() + ttl}

    @staticmethod
    def _sc_source(target):
        if target.startswith("https://api.soundcloud.com/tracks/"):
            return "soundcloud-track:" + target.rsplit("/", 1)[-1]
        return target

    async def resolve(self, source, allow_alternate=True):
        try:
            return await self.lookup(source)
        except MusicLookupError as error:
            original = self.sources.choices.get(source)
            if not (allow_alternate and original and error.reason == "source_unavailable"):
                raise
            # A different upload is only useful for a missing track, never a service challenge.
            query = clean_title(original["title"])
            if not query:
                raise
            try:
                options = await self.search(query)
            except ValueError:
                raise error from None
            matches = [item for item in options if same_recording(original, item)]
            if not matches:
                raise
            return await self.lookup(matches[0]["url"])

    async def request_track(self, query, *, sc_fallback=False):
        target = self.lookup_target(query)
        video_id = self.youtube_video_id(target)
        if not video_id:
            if target.startswith("ytsearch1:"):
                raise MusicLookupError("invalid_source")
            self.require_sc(fallback=sc_fallback)
            track = await asyncio.wait_for(self.lookup(query), self.LOOKUP_TIMEOUT)
            track["sc_fallback"] = bool(sc_fallback or self.sources.audio.remaining or self.sources.search.remaining)
            return track
        # Keep stable IDs in a long queue. Only the next song needs a live URL.
        choice = self.sources.choices.get(target) or {}
        pending = {"title": choice.get("title") or "YouTube " + video_id,
                   "duration": choice.get("duration"),
                   "source": target, "provider": "youtube"}
        if not self.idle or not self.queue.empty():
            pending["deferred"] = True
            return pending
        try:
            return await asyncio.wait_for(self.resolve(target), self.LOOKUP_TIMEOUT)
        except MusicLookupError as error:
            if error.reason not in {"youtube_blocked", "rate_limited"} or not error.retry_after:
                raise
            pending["wait_seconds"] = error.retry_after
            return pending

    @staticmethod
    def needs_refresh(track):
        return bool(track.get("source") and not track.get("local_audio")) and (not track.get("url") or
                time.monotonic() >= track.get("refresh_at", float("inf")))

    async def prepare(self, track):
        cached = track.pop("local_audio", None)
        local = self.sources.archive.get(track.get("source"))
        if local:
            if not cached:
                self.sources.archive.hits += 1
            track.update(local)
        if self.needs_refresh(track):
            fresh = await asyncio.wait_for(self.resolve(track["source"]), self.LOOKUP_TIMEOUT)
            track.update(fresh)

    def preload_next(self):
        if self.queue.empty() or self.preload is not None:
            return
        track = self.queue._queue[0]
        if self.needs_refresh(track) and not self.sources.audio.remaining:
            self.preload_track = track
            self.preload = asyncio.create_task(self.prepare(track))

    async def stop_preload(self):
        task, self.preload = self.preload, None
        self.preload_track = None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def playable_index(self):
        for index, track in enumerate(self.queue._queue):
            if (track.get("replaced") or track.get("provider") != "youtube" or not self.needs_refresh(track)
                    or self.sources.archive.get(track.get("source")) or self.sources.media.get(track.get("source"))):
                return index
        return None

    async def next_track(self):
        if not self.sources.audio.remaining or self.queue.empty():
            return await self.queue.get()
        index = self.playable_index()
        if index is None:
            return self.queue.get_nowait()
        # Preserve the relative order of all tracks left in the queue.
        self.queue._queue.rotate(-index)
        track = self.queue.get_nowait()
        self.queue._queue.rotate(index)
        return track

    async def start_source(self, track):
        if track.get("provider") == "soundcloud":
            self.require_sc(playback=True, fallback=track.get("sc_fallback", False))
        while True:
            if track is self.preload_track:
                task = self.preload
                self.preload = self.preload_track = None
            else:
                task = None
            try:
                if task is not None:
                    await task
                else:
                    await self.prepare(track)
                return True
            except MusicLookupError as error:
                if track.get("provider") != "youtube" or not error.retry_after:
                    raise
                if self.playable_index() is not None:
                    return False
                if self.soundcloud_fallback and not track.get("offered_fallback"):
                    track["offered_fallback"] = True
                    alternate = await self.soundcloud_fallback(track)
                    if alternate:
                        track.update(alternate)
                        return True
                if not track.get("announced_hold"):
                    track["announced_hold"] = True
                    await self.tell("YouTube is temporarily unavailable. Keeping your song queued.")
                # Wake as soon as a playable source is added, or when YouTube can be checked again.
                self.queue_changed.clear()
                if self.playable_index() is not None:
                    return False
                if self.sources.audio.remaining:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self.queue_changed.wait(), self.sources.audio.remaining)

    def music_status(self):
        state = self.sources
        total = state.attempts
        ok = f"{state.resolved}/{total}" if total else "no attempts"
        delay = state.audio.remaining
        health = f"retry in {delay}s" if delay else "ready for requests"
        frames = self.last_frame_at is not None and time.monotonic() - self.last_frame_at < 5
        return (f"Radio {'online' if frames else 'waiting'} | {len(self.listeners)} listeners | "
                f"{self.queue.qsize()} queued | encoder restarts {max(0, self.encoder_starts - 1)} | "
                f"Room starts {self.track_starts} (SC {self.sc_starts}) | "
                f"YouTube host: {health}, resolved {ok}, cache hits {state.hits} | "
                f"Last YouTube lookup: {'cookies supplied' if state.youtube_session else 'no cookies supplied'} | "
                f"Saved tracks {len(state.archive.tracks)}/300, local plays {state.archive.hits} | "
                f"Last error: {self.last_error or state.last_failure or 'none'}")

    def interrupt(self):
        self.skip.set()
        while not self.pcm.empty():
            self.pcm.get_nowait()
            self.pcm.task_done()

    async def broadcast(self, chunk):
        if chunk is not None:
            self.last_frame_at = time.monotonic()
            self.bytes_sent += len(chunk)
            self.recent_frames.append(chunk)
        for listener in tuple(self.listeners):
            if listener.full():
                # Classic may stay ON AIR after EOF without reconnecting. Drop
                # stale complete MP3 frames, not the listener's HTTP connection.
                while not listener.empty():
                    listener.get_nowait()
                self.listener_resyncs += 1
            listener.put_nowait(chunk)

    async def stream(self, request):
        if request.method != "HEAD" and len(self.listeners) >= 50:
            raise web.HTTPServiceUnavailable(text="Listener limit reached")
        response = web.StreamResponse(headers={"Content-Type": "audio/mpeg",
            "Cache-Control": "no-store, no-cache, must-revalidate, no-transform",
            "Pragma": "no-cache", "Expires": "0", "Accept-Ranges": "none",
            "X-Accel-Buffering": "no", "icy-name": "RAMSEI Radio", "icy-br": "128"})
        await response.prepare(request)
        if request.method == "HEAD":
            return response
        listener = asyncio.Queue(maxsize=64)
        for frame in self.recent_frames:
            listener.put_nowait(frame)
        self.listeners.add(listener)
        try:
            while True:
                chunk = await listener.get()
                if chunk is None:
                    break
                await asyncio.wait_for(response.write(chunk), 15)
        except (ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            self.listeners.discard(listener)
        return response

    @staticmethod
    def media_headers(headers=None):
        # Media hosts can reject FFmpeg's default Lavf User-Agent. Preserve the
        # extractor's media headers without forwarding login cookies or secrets.
        result = {"User-Agent": "Mozilla/5.0"}
        allowed = {name.lower(): name for name in
                   ("User-Agent", "Referer", "Origin", "Accept", "Accept-Language")}
        if isinstance(headers, dict):
            for name, value in headers.items():
                canonical = allowed.get(str(name).lower())
                if (canonical and isinstance(value, str) and 0 < len(value) <= 2048
                        and not any(ord(char) < 32 or ord(char) == 127 for char in value)):
                    result[canonical] = value
        return result

    def decoder_args(self, track):
        if track.get("local_audio"):
            return [os.getenv("FFMPEG_BINARY", "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-protocol_whitelist", "file", "-i", track["local_audio"],
                    "-ss", str(track.get("offset", 0)), "-vn", "-ac", "2", "-ar", "44100", "-f", "s16le", "pipe:1"]
        headers = self.media_headers(track.get("http_headers"))
        args = [os.getenv("FFMPEG_BINARY", "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
                "-protocol_whitelist", "https,tls,tcp,crypto", "-rw_timeout", "15000000",
                "-reconnect", "1", "-reconnect_on_network_error", "1",
                "-reconnect_on_http_error", "429,5xx", "-reconnect_delay_max", "5",
                "-user_agent", headers.pop("User-Agent")]
        if headers:
            args.extend(["-headers", "".join(f"{name}: {value}\r\n" for name, value in headers.items())])
        args.extend(["-i", track["url"], "-ss", str(track.get("offset", 0)),
                     "-t", str(max(0.1, 900 - track.get("offset", 0))), "-vn", "-ac", "2", "-ar", "44100",
                     "-f", "s16le", "pipe:1"])
        if track.get("archive_output"):
            args.insert(1, "-y")
            args.extend(["-t", "900", "-map", "0:a:0", "-vn", "-map_metadata", "-1",
                         "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "96k",
                         "-f", "mp3", track["archive_output"]])
        return args

    @staticmethod
    async def collect_decoder_errors(reader, tail):
        # Drain concurrently so a noisy decoder cannot block on a full stderr
        # pipe. Retain only a small tail for classification, never raw logging.
        while chunk := await reader.read(4096):
            tail.extend(chunk)
            del tail[:-8192]

    @staticmethod
    def decoder_error_reason(tail):
        detail = tail.decode("utf-8", errors="replace").lower()
        match = re.search(r"(?:http (?:error |status )?|server returned )(4\d\d|5\d\d)", detail)
        if match:
            return "http_" + match[1]
        for token, reason in (("not on whitelist", "protocol_not_allowed"),
                              ("invalid data", "invalid_media"),
                              ("timed out", "source_timeout"),
                              ("certificate", "tls_error"),
                              ("option not found", "decoder_option_error")):
            if token in detail:
                return reason
        return "decoder_error" if detail else "early_eof_or_stall"

    @staticmethod
    async def stop_process(proc):
        if proc:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
            try:
                await asyncio.wait_for(proc.communicate(), 3)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await asyncio.wait_for(proc.communicate(), 3)

    async def tell(self, text):
        if self.announce:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.announce(text), 10)

    def started(self, track):
        self.preparing = None
        self.current = track
        if track.get("local_audio"):
            self.sources.archive.played(track["source"])
        self.track_starts += 1
        if track.get("provider") == "soundcloud":
            self.sc_starts += 1
            self.youtube_streak = 0
        elif track.get("provider") == "youtube":
            self.youtube_streak = min(9, self.youtube_streak + 1)
        if self.announce:
            self.notice = asyncio.create_task(self.tell("Now playing: " + track["title"]))

    async def produce_pcm(self, announce):
        """Keep silence flowing during preparation. Count only real decoder output."""
        self.announce = announce
        try:
            while True:
                track = await self.next_track()
                if track.get("replaced"):
                    self.queue.task_done()
                    continue
                self.preparing = track
                self.idle = False
                self.skip.clear()
                self.last_error = None
                stop_task = asyncio.create_task(self.skip.wait())
                prepare = asyncio.create_task(self.start_source(track))
                try:
                    await asyncio.wait({prepare, stop_task}, return_when=asyncio.FIRST_COMPLETED)
                    if self.skip.is_set():
                        continue
                    if prepare.result() is False:
                        self.queue.put_nowait(track)
                        self.queue._queue.rotate(1)
                        continue
                    await self.decode_track(track, stop_task)
                    await self.pcm.join()
                    if self.last_error and not self.skip.is_set():
                        if self.last_error in {"youtube_blocked", "rate_limited"}:
                            await self.tell(str(MusicLookupError(self.last_error, self.sources.audio.remaining)))
                        else:
                            await self.tell("Audio unavailable. The radio is still connected.")
                except MusicLookupError as error:
                    self.last_error = error.reason
                    LOG.warning("Audio preparation failed: reason=%s", error.reason)
                    await self.tell(f"Could not start {track['title'][:72]}. {error}")
                except Exception as error:
                    self.last_error = "Song failed; the next queued song will be tried automatically."
                    LOG.warning("Audio track failed: type=%s; continuing queue", type(error).__name__)
                    await self.tell(self.last_error)
                finally:
                    tasks = [prepare, stop_task]
                    if self.notice:
                        tasks.append(self.notice)
                        self.notice = None
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if self.queue.empty() or self.preload_track is not self.queue._queue[0]:
                        await self.stop_preload()
                    try:
                        await self.stop_process(self.proc)
                    finally:
                        self.proc = self.current = self.preparing = None
                        self.idle = True
                        self.queue.task_done()
        finally:
            self.announce = None
            await self.stop_preload()

    async def decode_track(self, track, stop_task):
        original = dict(track)
        temp = self.sources.archive.reserve(original)
        complete = False
        try:
            complete = await self.decode_audio(track, stop_task, temp)
        finally:
            if temp is not None:
                self.sources.archive.finish(original, temp, complete=complete)

    async def decode_audio(self, track, stop_task, temp):
        """Resume truncated sources at the number of PCM samples already queued."""
        decoded_bytes = 0
        self.last_error = None
        for attempt in range(4):
            if self.skip.is_set():
                return
            source = dict(track, offset=decoded_bytes / 176400)
            if attempt == 0 and temp is not None:
                source["archive_output"] = str(temp)
            read_task = None
            error_task = None
            error_tail = bytearray()
            try:
                self.proc = await asyncio.create_subprocess_exec(*self.decoder_args(source),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                if getattr(self.proc, "stderr", None) is not None:
                    error_task = asyncio.create_task(self.collect_decoder_errors(self.proc.stderr, error_tail))
                while not self.skip.is_set():
                    read_task = asyncio.create_task(self.proc.stdout.readexactly(17640))
                    done, _ = await asyncio.wait({read_task, stop_task}, timeout=20 if decoded_bytes else 12,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if self.skip.is_set():
                        return
                    if read_task not in done:
                        break  # Bounded stall recovery; keep the radio connection alive.
                    ended = False
                    try:
                        chunk = read_task.result()
                    except asyncio.IncompleteReadError as error:
                        chunk, ended = error.partial, True
                    if chunk:
                        if not decoded_bytes:
                            if track.get("provider") == "soundcloud":
                                self.require_sc(playback=True, fallback=track.get("sc_fallback", False))
                            self.started(track)
                        await self.pcm.put(chunk.ljust(17640, b"\0"))
                        decoded_bytes += len(chunk)
                        if track.get("duration", 900) - decoded_bytes / 176400 <= 20:
                            self.preload_next()
                    if ended:
                        await asyncio.wait_for(self.proc.wait(), self.IO_TIMEOUT)
                        break
            finally:
                if read_task:
                    read_task.cancel()
                    await asyncio.gather(read_task, return_exceptions=True)
                returncode = self.proc.returncode if self.proc else None
                try:
                    if error_task:
                        if self.proc.returncode is None:
                            with contextlib.suppress(ProcessLookupError):
                                self.proc.terminate()
                        with contextlib.suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(error_task, 1)
                finally:
                    if error_task:
                        error_task.cancel()
                        await asyncio.gather(error_task, return_exceptions=True)
                    try:
                        await self.stop_process(self.proc)
                    finally:
                        self.proc = None
            if self.skip.is_set():
                return
            position = decoded_bytes / 176400
            duration = min(float(track.get("duration", 900)), 900)
            # Extractor durations can round down by a second. Clean EOF near the
            # expected end is normal; clean EOF far before it is truncation too.
            if position >= duration or (position > 0 and returncode == 0 and
                                        ("duration" not in track or position >= duration - 1)):
                return attempt == 0 and returncode == 0
            LOG.warning("Audio decoder ended early: reason=%s exit=%s decoded=%.1fs",
                        self.decoder_error_reason(error_tail), returncode, position)
            self.sources.forget(track)
            reason = self.decoder_error_reason(error_tail)
            if track.get("provider") == "youtube" and reason == "http_429":
                if not self.sources.audio.remaining:
                    self.sources.audio.fail("rate_limited")
                self.last_error = "YouTube rate limited playback."
                return
            if attempt == 3 or (not decoded_bytes and attempt and track.get("provider")):
                self.last_error = "Song source ended early after bounded retries."
                LOG.warning("Audio source incomplete: decoded=%.1fs expected=%.1fs", position, duration)
                return
            self.source_retries += 1
            LOG.warning("Resuming interrupted audio source at %.1fs (attempt %s)", position, attempt + 1)
            # Fresh URLs also recover tracks whose signed link expired in queue.
            if track.get("source"):
                refresh = asyncio.create_task(self.resolve(track["source"], allow_alternate=not decoded_bytes))
                try:
                    done, _ = await asyncio.wait({refresh, stop_task}, timeout=self.LOOKUP_TIMEOUT,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if self.skip.is_set():
                        return
                    if refresh not in done:
                        raise asyncio.TimeoutError
                    fresh = refresh.result()
                    track.update(fresh)
                    track["http_headers"] = self.media_headers(fresh.get("http_headers"))
                except MusicLookupError as error:
                    if error.reason in {"youtube_blocked", "rate_limited", "restricted"} or not decoded_bytes:
                        self.last_error = error.reason
                        return
                except (RuntimeError, ValueError, OSError, asyncio.TimeoutError):
                    pass  # The original URL may still recover on the next attempt.
                finally:
                    refresh.cancel()
                    await asyncio.gather(refresh, return_exceptions=True)
            try:
                await asyncio.wait_for(self.skip.wait(), 1)
                return
            except asyncio.TimeoutError:
                pass

    async def run(self, announce):
        # Keep the song producer alive while replacing a broken encoder. Its
        # bounded PCM queue pauses decoding until the replacement consumes it.
        producer = asyncio.create_task(supervise(lambda: self.produce_pcm(announce), "audio-producer"))
        try:
            await self.encode_forever()
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    async def encode_forever(self):
        """One continuous MP3 encoder per room, across all tracks and idle silence."""
        while True:
            encoder = None
            tasks = []
            try:
                encoder = await asyncio.create_subprocess_exec(os.getenv("FFMPEG_BINARY", "ffmpeg"),
                    "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "s16le",
                    "-ar", "44100", "-ac", "2", "-probesize", "32", "-analyzeduration", "0", "-i", "pipe:0", "-vn", "-c:a", "libmp3lame",
                    "-b:a", "128k", "-reservoir", "0", "-write_xing", "0", "-id3v2_version", "0",
                    "-flush_packets", "1", "-f", "mp3", "pipe:1",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
                self.encoder_starts += 1

                async def feed():
                    deadline = asyncio.get_running_loop().time()
                    while True:
                        try:
                            chunk = self.pcm.get_nowait()
                            queued = True
                        except asyncio.QueueEmpty:
                            chunk = bytes(17640)  # 100 ms of 44.1 kHz stereo s16 PCM
                            queued = False
                        try:
                            encoder.stdin.write(chunk)
                            await asyncio.wait_for(encoder.stdin.drain(), self.IO_TIMEOUT)
                        finally:
                            if queued:
                                self.pcm.task_done()
                        deadline += 0.1
                        now = asyncio.get_running_loop().time()
                        if deadline < now:
                            deadline = now
                        await asyncio.sleep(max(0, deadline - now))

                async def pump():
                    # Our encoder emits MPEG-1 Layer III, 128 kb/s, 44.1 kHz.
                    # Keep frame boundaries so resyncs and late joins never
                    # start halfway through a frame (bit reservoir is disabled).
                    while True:
                        try:
                            header = await asyncio.wait_for(encoder.stdout.readexactly(4), self.IO_TIMEOUT)
                            bits = int.from_bytes(header, "big")
                            if (bits & 0xFFFEFC00) != 0xFFFA9000:
                                raise RuntimeError("Unexpected MP3 encoder format")
                            frame_size = 144000 * 128 // 44100 + ((bits >> 9) & 1)
                            frame = header + await asyncio.wait_for(
                                encoder.stdout.readexactly(frame_size - 4), self.IO_TIMEOUT)
                        except asyncio.IncompleteReadError as error:
                            raise RuntimeError("Continuous audio encoder stopped") from error
                        await self.broadcast(frame)

                tasks = [asyncio.create_task(coro) for coro in (feed(), pump())]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            except Exception as error:
                self.recoveries += 1
                LOG.warning("Continuous audio encoder failed: type=%s; replacing encoder",
                            type(error).__name__)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await self.stop_process(encoder)
                self.recent_frames.clear()
            await asyncio.sleep(self.RECOVERY_DELAY)


class Bot:
    def __init__(self, radio, room=None, permissions=None, authentication=None, room_manager=None):
        self.radio = radio
        self.radio.soundcloud_fallback = self.recover_song
        self.room = room or os.getenv("IMVU_ROOM_ID", "330286535-177")
        self.room_name = self.room
        self.authentication = authentication
        self.room_manager = room_manager
        if not re.fullmatch(r"\d+-\d+", self.room):
            raise ValueError("IMVU_ROOM_ID must look like 330286535-177")
        self.permissions = permissions if permissions is not None else Permissions()
        self.members = set()
        self.greeted = OrderedDict()
        self.pending_welcomes = OrderedDict()
        self.members_initialized = False
        self.welcome_lock = asyncio.Lock()
        self.movement = Movement(self)
        self.last_seat_announcement = -1000
        self.cooldowns = {}
        self.song_choices = OrderedDict()
        self.commands = asyncio.Queue(maxsize=50)
        self.ws = None
        self.connected = False
        self.status = "starting"
        self.status_message = ""
        self.room_http_error = None
        self.authenticated = asyncio.Event()
        self.chat_ready = False
        self.announced = False
        self.room_subscription_op = None
        self.pending_chat_ops = set()
        self.diagnostics = {"packets_received": 0, "message_packets": 0,
            "accepted_messages": 0, "commands_received": 0, "messages_sent": 0,
            "messages_acked": 0, "last_rejection": "none"}
        self.last_diagnostic = 0
        self.last_membership_refresh = 0
        self.last_account_presence = 0
        self.account_presence = {"state": "not_updated", "online": None}
        self.appearance = {"state": "not_announced", "product_count": 0}
        self.outfit_products = []
        self.last_appearance = 0
        self.appearance_pending = False
        self.outfit_loaded_at = 0
        self.next_outfit_attempt = 0
        self.outfit_name = os.getenv("IMVU_OUTFIT_NAME", "Bot").strip() or "Bot"
        self.session = None
        self.op = 0
        self.last_said = 0
        self.say_lock = asyncio.Lock()
        from room_language import RoomSpeech
        self.speech = RoomSpeech(self.room_language)
        self.social = Social(self.say, allowed=self.allowed_in_room, language_policy=self.room_language, chat_say=self.say_chat, room=self.room)
        self.social.quiet_policy = lambda: self.room_preferences()["quiet"]

    def allowed_in_room(self, uid):
        return self.permissions.allowed(uid, self.room)

    async def api(self, method, path, **kwargs):
        async with self.session.request(method, API + path, **kwargs) as response:
            if response.status == 401:
                raise AuthenticationRequired("IMVU session expired; a fresh password login is required.")
            if response.status not in (200, 201, 204):
                raise IMVURequestError(response.status, path)
            return await response.json() if response.status != 204 else {}

    def session_path(self):
        return Path(os.getenv("SESSION_PATH", "/app/data/ramsei/imvu-session.json"))

    def restore_session(self):
        try:
            saved = StateStore("session:" + os.getenv("IMVU_USERNAME", "Ramsei").lower(), self.session_path()).load()
            if saved is None:
                return False
            if saved.get("username", "").lower() != os.getenv("IMVU_USERNAME", "Ramsei").lower():
                return False
            if not re.fullmatch(r"\d+", str(saved["user_id"])):
                return False
            self.user_id = str(saved["user_id"])
            self.session.cookie_jar.update_cookies(saved["cookies"], response_url=URL(API))
            self.cookie = self.session.cookie_jar.filter_cookies(URL(API)).get("osCsid")
            if not self.cookie:
                return False
            self.session.headers.update({"X-Imvu-Sauce": saved["sauce"], "X-Imvu-Application": "next_desktop/1"})
            LOG.info("Restored saved session; IMVU will validate it when joining the room")
            return True
        except OSError:
            if os.getenv("DATABASE_URL", "").strip():
                raise RuntimeError("External session database unavailable; check DATABASE_URL privately.") from None
            return False
        except (ValueError, KeyError, TypeError):
            return False

    def persist_session(self, sauce):
        saved = {"username": os.getenv("IMVU_USERNAME", "Ramsei"), "user_id": self.user_id,
                 "sauce": sauce, "cookies": {k: v.value for k, v in self.session.cookie_jar.filter_cookies(URL(API)).items()}}
        try:
            StateStore("session:" + saved["username"].lower(), self.session_path()).save(saved)
            LOG.info("Authenticated session saved")
        except OSError:
            if os.getenv("DATABASE_URL", "").strip():
                raise RuntimeError("Could not save the session to the external database.") from None
            LOG.warning("Session could not be saved; ensure SESSION_PATH points to writable persistent storage")

    async def login(self, force=False):
        if self.authentication is not None:
            await self.authentication.login(self, force)
        else:
            await self._login(force)

    async def _login(self, force=False):
        if not force and self.restore_session():
            return
        username = os.getenv("IMVU_USERNAME", "Ramsei")
        password = os.getenv("IMVU_PASSWORD", "")
        if not password:
            raise RuntimeError("Set IMVU_PASSWORD privately in Bothost environment variables.")
        payload = {"username": username, "password": password, "gdpr_cookie_acceptance": False}
        # A restored host-only cookie overrides a fresh .imvu.com cookie.
        # Remove stale credentials before refreshing, including the old sauce.
        self.session.cookie_jar.clear(lambda cookie: cookie.key == "osCsid")
        self.session.headers.pop("X-Imvu-Sauce", None)
        async with self.session.post(API + "/login", json=payload) as response:
            if response.status == 202:
                raise LoginPaused("verification_required", "IMVU requires additional verification. V6 supports password-only login and cannot complete this challenge. Login is paused; no automatic retries. Resolve account verification through IMVU before restarting.")
            if response.status == 429:
                retry_after = response.headers.get("Retry-After", "")
                wait = f" Server requests a wait of {retry_after} seconds." if retry_after.isdigit() else ""
                raise LoginPaused("rate_limited", "IMVU rate-limited login (HTTP 429). Login is paused; no automatic retries." + wait)
            if response.status >= 500:
                raise aiohttp.ClientConnectionError("IMVU login service temporarily unavailable")
            if response.status not in (200, 201):
                raise LoginPaused("login_rejected", f"Login rejected: HTTP {response.status}. Check credentials/verification privately. Login is paused; restart only after resolving it.")
            data = await response.json()
        nodes = data.get("denormalized", {}).values()
        auth = next((node.get("data", {}) for node in nodes if node.get("data", {}).get("sauce")), {})
        user = auth.get("user", {})
        user_url = user.get("id", "") if isinstance(user, dict) else str(user)
        match = re.search(r"(?:cid/|user-)(\d+)", user_url)
        if not match or not auth.get("sauce"):
            raise RuntimeError("Unrecognized IMVU login response; connector needs adjustment.")
        self.user_id = match[1]
        cookies = self.session.cookie_jar.filter_cookies(URL(API))
        self.cookie = cookies.get("osCsid")
        if self.cookie is None:
            raise RuntimeError("IMVU did not issue the expected session cookie.")
        self.session.headers.update({"X-Imvu-Sauce": auth["sauce"], "X-Imvu-Application": "next_desktop/1"})
        await asyncio.to_thread(self.persist_session, auth["sauce"])

    async def login_or_pause(self, force=False):
        """Keep the web process alive on auth failure so hosting cannot restart-loop login."""
        delay = 5
        while True:
            try:
                await self.login(force=force)
                break
            except (LoginPaused, RuntimeError, ValueError) as error:
                self.connected = False
                self.authenticated.clear()
                self.status = error.status if isinstance(error, LoginPaused) else "login_paused"
                self.status_message = str(error) if isinstance(error, RuntimeError) else "Login response invalid; check configuration."
                self.report_room_health("sign_in_failed")
                LOG.warning("%s", self.status_message)
                await asyncio.Event().wait()  # Credentials/security challenges require intervention.
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
                self.connected = False
                self.authenticated.clear()
                self.status = "login_retrying"
                self.status_message = "Temporary login connection problem; retrying automatically."
                LOG.warning("Login connection failed: type=%s; retrying in %ss", type(error).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)
        self.status = "room_connecting"
        self.status_message = ""
        self.authenticated.set()

    async def packet(self, record, **fields):
        if self.ws is None or self.ws.closed:
            raise ConnectionError("IMVU chat is disconnected")
        self.op += 1
        payload = {"record": record, **fields}
        # These control records have no top-level operation field in IMQ.
        # Subscribe acknowledgement IDs live inside queues_with_results instead.
        if record == "msg_c2g_send_message":
            payload["op_id"] = self.op
        await asyncio.wait_for(self.ws.send_json(payload), 15)
        return self.op

    def room_language(self):
        manager = getattr(self, "room_manager", None)
        return getattr(manager, "room_languages", {}).get(self.room, "auto")

    def room_preferences(self):
        settings = getattr(getattr(self, "room_manager", None), "settings", None)
        return settings.get(self.room) if settings else {"quiet": False, "welcomes": True, "welcome": ""}

    async def say_chat(self, text):
        rendered = await self.speech.render(text)
        return await self.say(rendered) if rendered else False

    async def say(self, text):
        if not self.connected:
            return False
        async with self.say_lock:
            await asyncio.sleep(max(0, self.last_said + 1.5 - time.monotonic()))
            if not self.connected:
                return False
            operation = await self.packet("msg_c2g_send_message", queue=self.queue, mount="messages",
                message=encode({"chatId": self.queue.rsplit("/", 1)[-1], "message": text[:450],
                                "to": 0, "userId": self.user_id}))
            self.pending_chat_ops.add(operation)
            # Outstanding acknowledgements are diagnostic only; keep memory bounded.
            if len(self.pending_chat_ops) > 100:
                self.pending_chat_ops.discard(min(self.pending_chat_ops))
            self.diagnostics["messages_sent"] += 1
            self.last_said = time.monotonic()
            for provider in ("telegram", "discord"):
                bridge = getattr(self.room_manager, provider, None)
                if bridge:
                    bridge.record(self.room, self.user_id, text, os.getenv("IMVU_USERNAME", "Ramsei"))
            return True

    async def load_room_name(self, data=None):
        room_url = API + f"/room/room-{self.room}"
        try:
            info = (data or {}).get("denormalized", {}).get(room_url, {}).get("data", {})
            if not info.get("name"):
                result = await asyncio.wait_for(self.api("GET", f"/room/room-{self.room}"), 8)
                info = result.get("denormalized", {}).get(room_url, {}).get("data", {})
            name = info.get("name")
            if isinstance(name, str) and name.strip():
                self.room_name = name.strip()[:100]
        except (RuntimeError, ValueError, aiohttp.ClientError, asyncio.TimeoutError, ConnectionError):
            LOG.warning("Room title lookup deferred in %s", self.room)

    async def participants(self, greet=False):
        path = f"/chat/chat-{self.room}/participants"
        data = await self.api("GET", path)
        new = participant_ids(data, API + path)
        if self.members_initialized and self.user_id in self.members and self.user_id not in new:
            raise RuntimeError("Membership snapshot omitted the bot; no join/leave events recorded.")
        self.last_membership_refresh = time.monotonic()
        if self.members_initialized:
            for provider in ("telegram", "discord"):
                bridge = getattr(self.room_manager, provider, None)
                if bridge:
                    for uid in sorted(new - self.members - {self.user_id}):
                        bridge.record_membership(self.room, uid, "joined")
                    for uid in sorted(self.members - new - {self.user_id}):
                        bridge.record_membership(self.room, uid, "left")
            if new - self.members - {self.user_id}:
                self.appearance_pending = True
            for uid in sorted(new - self.members - {self.user_id}):
                self.pending_welcomes[uid] = time.monotonic()
        self.members_initialized = True
        # Update membership before profile lookups or chat sends. Even a refresh
        # from receive() must retain arrivals for the next greeting pass.
        self.members = new
        self.pending_welcomes = OrderedDict((uid, joined) for uid, joined in self.pending_welcomes.items()
                                           if uid in new and time.monotonic() - joined < 120)
        while len(self.pending_welcomes) > 500:
            self.pending_welcomes.popitem(last=False)
        if not greet:
            LOG.info("Membership loaded: %s participants recognized", len(new))
        if greet:
            await self.send_welcomes()

    async def send_welcomes(self):
        async with self.welcome_lock:
            prefs = self.room_preferences()
            if not prefs["welcomes"]:
                self.pending_welcomes.clear()
                return
            if not self.connected or not self.chat_ready:
                return
            if self.pending_welcomes:
                with contextlib.suppress(RuntimeError, ValueError, aiohttp.ClientError, asyncio.TimeoutError, ConnectionError):
                    await self.announce_seat()
            for uid in list(self.pending_welcomes):
                if uid not in self.members or uid == self.user_id or not self.allowed_in_room(uid):
                    self.pending_welcomes.pop(uid, None)
                    continue
                if time.monotonic() - self.greeted.get(uid, -1000) < 300:
                    self.pending_welcomes.pop(uid, None)
                    continue
                try:
                    user = await self.api("GET", f"/user/user-{uid}")
                    info = user.get("denormalized", {}).get(API + f"/user/user-{uid}", {}).get("data", {})
                    name = info.get("username")
                    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,40}", name):
                        continue
                    if uid not in self.members or not self.allowed_in_room(uid):
                        self.pending_welcomes.pop(uid, None)
                        continue
                    room_name = getattr(self, "room_name", self.room)
                    prefs = self.room_preferences()
                    if not prefs["welcomes"]:
                        self.pending_welcomes.clear()
                        return
                    from room_language import welcome_message
                    greeting = welcome_message(self.room_language(), prefs["welcome"], name, room_name,
                                               display_name=info.get("display_name"))
                    sent = await self.say(greeting)
                    if not sent:
                        continue
                    self.pending_welcomes.pop(uid, None)
                    self.greeted[uid] = time.monotonic()
                    self.greeted.move_to_end(uid)
                    while len(self.greeted) > 500:
                        self.greeted.popitem(last=False)
                except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, ValueError):
                    # Retry this greeting later without disconnecting the room
                    # or preventing other arrivals from being welcomed.
                    LOG.warning("Welcome deferred in room %s; will retry.", self.room)

    async def announce_seat(self):
        if not self.connected or not self.chat_ready or time.monotonic() - self.last_seat_announcement < 5:
            return
        data = await self.api("GET", f"/chat/chat-{self.room}/participants/user-{self.user_id}")
        if await self.say(legacy_seat_message(data, self.room, self.user_id)):
            self.last_seat_announcement = time.monotonic()

    async def update_account_presence(self):
        try:
            data = await self.api("POST", f"/presence/presence-{self.user_id}", json={"online": True})
            online = data.get("denormalized", {}).get(API + f"/presence/presence-{self.user_id}", {}).get("data", {}).get("online")
            self.account_presence = {"state": "updated", "online": online if isinstance(online, bool) else None}
            self.last_account_presence = time.monotonic()
        except AuthenticationRequired:
            raise
        except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            self.account_presence = {"state": "update_failed", "online": None}
            LOG.warning("Account presence update failed; will retry on the next heartbeat")

    async def presence(self):
        last_keepalive = -1000
        while True:
            await asyncio.sleep(5)
            now = time.monotonic()
            if now - last_keepalive >= 15:
                await self.packet("msg_c2g_ping")
                if await self.room_maintenance(self.api("POST", f"/chat/chat-{self.room}/participants/user-{self.user_id}", json={})):
                    last_keepalive = now
            if now - self.last_account_presence >= 45:
                await self.update_account_presence()
            # Seat announcements are for arrival/movement. Re-sending an
            # unchanged seat on a timer can make Classic rebuild the avatar.
            await self.room_maintenance(self.participants(greet=True))
            if self.appearance_pending:
                await self.announce_appearance()

    async def room_maintenance(self, operation):
        """An API hiccup must not tear down a healthy IMQ socket and reload the avatar."""
        try:
            await operation
            return True
        except IMVURequestError as error:
            if error.status not in (408, 429) and error.status < 500:
                raise  # Missing membership or denied access needs real recovery.
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError):
            pass
        LOG.warning("Room maintenance deferred in %s; keeping the chat connection", self.room)
        return False

    async def announce_appearance(self):
        if time.monotonic() - self.last_appearance < 10 or time.monotonic() < self.next_outfit_attempt:
            return
        try:
            if not self.outfit_products or time.monotonic() - self.outfit_loaded_at > 300:
                selected = await load_named_outfit(self.api, self.user_id, self.outfit_name)
                self.outfit_products = selected["products"]
                self.outfit_loaded_at = time.monotonic()
            ids = " ".join(self.outfit_products)
            # Announce only the named outfit from this account's own wardrobe.
            # No room/global settings, seats, or other avatars are modified.
            if not await self.say("*putOnOutfit " + ids):
                return
            await self.announce_seat()
            self.last_appearance = time.monotonic()
            self.appearance_pending = False
            self.appearance = {"state": "announced_not_render_verified", "product_count": len(self.outfit_products),
                                 "source": "named_saved_outfit", "name": self.outfit_name}
            LOG.info("Named saved outfit selected and announced: %s products; client rendering requires visual verification", len(self.outfit_products))
        except (RuntimeError, ValueError, aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as error:
            self.appearance_pending = True
            self.next_outfit_attempt = time.monotonic() + 60
            reason = str(error) if isinstance(error, OutfitError) else type(error).__name__
            self.appearance = {"state": "announcement_failed", "product_count": 0,
                               "source": "named_saved_outfit", "name": self.outfit_name, "reason": reason}
            LOG.warning("Named outfit not announced: reason=%s; no profile/default substitution", reason)

    def report_room_health(self, reason=None):
        report = getattr(self.room_manager, "room_health_changed", None)
        if report:
            report(self.room, reason)

    async def confirm_chat_ready(self):
        self.room_http_error = None
        if self.chat_ready:
            return
        self.chat_ready = True
        self.report_room_health()
        LOG.info("Room chat subscription confirmed; checking message delivery")
        await self.announce_appearance()
        if not self.announced:
            self.announced = True
            await self.say("Ramsei is here! رامسي معاكم يا نجوم 😎💛 Try !help / !game")

    async def receive(self):
        async for message in self.ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                continue
            try:
                packet = json.loads(message.data)
            except ValueError:
                continue
            if not isinstance(packet, dict):
                continue
            self.diagnostics["packets_received"] += 1
            operation = packet.get("op_id")
            if isinstance(operation, str) and operation.isdigit():
                operation = int(operation)
            if packet.get("record") == "msg_g2c_result" and packet.get("status", 0) != 0:
                purpose = "send_chat" if operation in self.pending_chat_ops else "subscribe_or_control"
                LOG.warning("IMVU rejected operation: purpose=%s status=%s", purpose, packet.get("status"))
                raise RuntimeError("IMVU rejected a chat operation; see purpose/status diagnostic.")
            if packet.get("record") == "msg_g2c_result" and packet.get("status") == 0:
                if operation in self.pending_chat_ops:
                    self.pending_chat_ops.discard(operation)
                    self.diagnostics["messages_acked"] += 1
                    LOG.info("IMVU acknowledged outgoing chat message")
                if operation == self.room_subscription_op and not self.chat_ready:
                    await self.confirm_chat_ready()
            if packet.get("record") == "msg_g2c_create_mount" and packet.get("queue") == self.queue and packet.get("mount") == "messages":
                await self.confirm_chat_ready()
            if packet.get("record") == "msg_g2c_send_message":
                self.diagnostics["message_packets"] += 1
                if packet.get("queue") == self.queue and packet.get("mount") == "messages":
                    await self.confirm_chat_ready()
            command = decode_message(packet, self.queue, self.members, self.user_id)
            if command is None and rejection_reason(packet, self.queue, self.members, self.user_id) == "sender_missing_from_participants":
                if time.monotonic() - self.last_membership_refresh >= 5:
                    await self.room_maintenance(self.participants())
                    command = decode_message(packet, self.queue, self.members, self.user_id)
            if command is None and packet.get("record") == "msg_g2c_send_message":
                reason = rejection_reason(packet, self.queue, self.members, self.user_id)
                if reason != "self_message":
                    self.diagnostics["last_rejection"] = reason
                    if time.monotonic() - self.last_diagnostic >= 10:
                        LOG.info("Chat diagnostic: reason=%s members=%s packets=%s", reason, len(self.members), self.diagnostics["message_packets"])
                        self.last_diagnostic = time.monotonic()
            if command:
                self.diagnostics["accepted_messages"] += 1
                uid, text, verified = command
                for provider in ("telegram", "discord"):
                    bridge = getattr(self.room_manager, provider, None)
                    if bridge:
                        # Relay public chat before feature blocks or command aliases
                        # change it. Private whispers and system actions are excluded
                        # by decode_message, and own messages are relayed by say().
                        bridge.record(self.room, uid, text)
                text = normalize_management_message(text)
                command = uid, text, verified
                if not self.allowed_in_room(uid):
                    continue
                picking_song = uid in self.song_choices and self.is_song_number(text)
                if (text.startswith("!") or picking_song) and not self.commands.full():
                    self.diagnostics["commands_received"] += 1
                    LOG.info("Room command received and queued")
                    self.commands.put_nowait(command)
                if not picking_song and self.social.interested(text, uid) and not self.social.inbox.full():
                    self.social.inbox.put_nowait((uid, text))

    async def management_command(self, uid, verified, cmd, query):
        cmd = canonical_management_command(cmd)
        target_room = self.room
        if cmd in {"!addadmin", "!removeadmin", "!admins"}:
            args = query.split()
            listing = cmd == "!admins"
            if (listing and len(args) > 1) or (not listing and len(args) not in (1, 2)):
                await self.say("Usage: !admins [ROOM_ID]" if listing else f"Usage: {cmd} Username [ROOM_ID]")
                return
            if (listing and args) or (not listing and len(args) == 2):
                target_room = args[-1]
                if not re.fullmatch(r"[1-9]\d*-\d+", target_room):
                    await self.say("Use a numeric room ID such as 330286535-177.")
                    return
            query = "" if listing else args[0]
            if target_room != self.room:
                if not verified or not self.permissions.is_mod(uid):
                    await self.say("Only bot owners and Mods can manage admins in another room.")
                    return
                manager = self.room_manager
                known_rooms = (set(getattr(manager, "desired_rooms", ())) |
                               set(getattr(manager, "rooms", ())) | {self.room})
                if target_room not in known_rooms:
                    await self.say("That room is not saved for this bot. Use !rooms to see the room IDs.")
                    return
        error = self.permissions.authorization_error(uid, verified, cmd, target_room)
        if error:
            await self.say(error)
            return
        if cmd == "!owneronly":
            await self.say(await asyncio.to_thread(self.permissions.manage, uid, verified, cmd, query, room=self.room))
            return
        if cmd in {"!admins", "!blocked", "!mods", "!ownerblocked"}:
            admins, blocked = self.permissions.moderation(target_room)
            ids = {"!admins": admins, "!blocked": blocked,
                   "!mods": self.permissions.mods, "!ownerblocked": self.permissions.owner_blocked}[cmd]
            for target in sorted(ids)[:12]:
                try:
                    data = await self.api("GET", f"/user/user-{target}")
                    info = data.get("denormalized", {}).get(API + f"/user/user-{target}", {}).get("data", {})
                    name = info.get("username")
                    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_]{1,40}", name):
                        self.permissions.names[target] = name
                except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError):
                    pass  # Fall back to saved usernames when lookup is unavailable.
            await self.say(self.permissions.manage(uid, verified, cmd, room=target_room))
            return
        try:
            target, username = await resolve_username(self.api, query)
        except UserLookupError as error:
            await self.say(str(error))
            return
        await self.say(await asyncio.to_thread(self.permissions.manage, uid, verified, cmd, target, username=username, room=target_room))

    @staticmethod
    def is_song_number(text):
        return re.fullmatch(r"[0-9٠-٩]{1,2}", text.strip()) is not None

    async def queue_song(self, uid, url, *, sc_fallback=False):
        if not actor_present(self, uid) or not self.allowed_in_room(uid):
            return False
        if self.radio.queue.qsize() >= 30:
            await self.say("The music queue is full. Please try later.")
            return False
        track = (await self.radio.request_track(url, sc_fallback=True) if sc_fallback
                 else await self.radio.request_track(url))
        if not actor_present(self, uid) or not self.allowed_in_room(uid):
            return False
        if self.radio.queue.qsize() >= 30:
            await self.say("The music queue is full. Please try later.")
            return False
        track["requester_id"] = str(uid)
        self.radio.queue.put_nowait(track)
        self.radio.queue_changed.set()
        if self.radio.idle:
            self.radio.interrupt()
        if track.get("wait_seconds"):
            await self.say("Queued: " + track["title"] + " (YouTube temporarily unavailable)")
        else:
            await self.say("Queued: " + track["title"])
        if not self.radio.listeners:
            await self.say("No radio listeners connected. Use !radio for the stream setup.")
        return True

    async def pick_song(self, uid, text):
        pending = self.song_choices.get(uid)
        if pending is None:
            return
        expires, choices = pending
        if time.monotonic() >= expires:
            self.song_choices.pop(uid, None)
            await self.say("Your song choices expired. Search again with !play <song or artist>.")
            return
        number = int(text.strip())
        if not 1 <= number <= len(choices):
            await self.say(f"Pick a number from 1 to {len(choices)} for your song search.")
            return
        choice = choices[number - 1]
        original = choice.get("replaces")
        if original is not None:
            added = await self.queue_song(uid, choice["url"], sc_fallback=True)
        else:
            added = await self.queue_song(uid, choice["url"])
        if added:
            self.song_choices.pop(uid, None)
            if original is not None and self.radio.preparing is original:
                self.radio.interrupt()
            elif original is not None and any(t is original for t in self.radio.queue._queue):
                original["replaced"] = True
                self.radio.queue_changed.set()

    async def soundcloud_matches(self, query, duration=None):
        choices = await asyncio.wait_for(self.radio.search_soundcloud(query), 22)
        title = clean_title(query)
        matches = [
            choice for choice in choices
            if len(title.split()) >= 2 and clean_title(choice["title"].removeprefix("[SC] ")) == title
            and (duration is None or (isinstance(choice.get("duration"), (int, float))
                                      and abs(duration - choice["duration"]) <= 4))
        ]
        return choices, matches[0] if len(matches) == 1 else None

    async def recover_song(self, track):
        uid = track.get("requester_id")
        title = track["title"]
        if not uid or not self.radio.sc_enabled or title.startswith("YouTube "):
            return None
        if not actor_present(self, uid) or not self.allowed_in_room(uid):
            return None
        try:
            choices, match = await self.soundcloud_matches(title, track.get("duration"))
            if match and actor_present(self, uid) and self.allowed_in_room(uid):
                return await self.radio.request_track(match["url"], sc_fallback=True)
            if uid not in self.song_choices:
                await self.offer_song_choices(uid, "SoundCloud alternatives", choices, replaces=track)
        except (MusicLookupError, ValueError, asyncio.TimeoutError, ConnectionError):
            LOG.info("Music fallback unavailable in this room")
        return None

    async def play_request(self, uid, query):
        self.song_choices.pop(uid, None)
        if not query:
            await self.say("Usage: !play <song name, artist or YouTube link>")
            return
        if self.radio.queue.qsize() >= 30:
            await self.say("The music queue is full. Please try later.")
            return
        target = self.radio.lookup_target(query)
        if not target.startswith("ytsearch1:"):
            await self.queue_song(uid, query)
            return
        sc = query.lower().startswith("sc ")
        local_choices = self.radio.sources.archive.search(query[3:].strip() if sc else query)
        if local_choices:
            if len(local_choices) == 1:
                await self.queue_song(uid, local_choices[0]["url"])
            else:
                await self.offer_song_choices(uid, query, local_choices)
            return
        if sc or self.radio.sources.audio.remaining or self.radio.sources.search.remaining:
            term = query[3:].strip() if sc else query
            try:
                choices, match = await self.soundcloud_matches(term)
            except MusicLookupError:
                if sc:
                    raise
            else:
                if match:
                    await self.queue_song(uid, match["url"])
                else:
                    await self.offer_song_choices(uid, term, choices)
                return
        try:
            choices = await self.radio.search(query)
        except MusicLookupError as error:
            if error.reason not in {"youtube_blocked", "rate_limited"}:
                raise
            choices, match = await self.soundcloud_matches(query)
            if match:
                await self.queue_song(uid, match["url"])
            else:
                await self.offer_song_choices(uid, query, choices)
            return
        except ValueError:
            raise MusicLookupError("no_results") from None
        if not actor_present(self, uid) or not self.allowed_in_room(uid):
            return
        if len(choices) == 1:
            await self.queue_song(uid, choices[0]["url"])
            return
        await self.offer_song_choices(uid, query, choices)

    async def offer_song_choices(self, uid, query, choices, *, replaces=None):
        if not actor_present(self, uid) or not self.allowed_in_room(uid):
            return
        now = time.monotonic()
        self.song_choices = OrderedDict((key, value) for key, value in self.song_choices.items() if value[0] > now)
        if replaces is not None:
            choices = [dict(choice, replaces=replaces) for choice in choices]
        self.song_choices[uid] = (now + 120, choices)
        while len(self.song_choices) > 100:
            self.song_choices.popitem(last=False)
        title = " ".join(query.split())[:40]
        lines = [f'Song choices for "{title}":']
        lines.extend(f'{number}. {choice["title"][:52]}' for number, choice in enumerate(choices, 1))
        lines.append(f"Requester: reply 1-{len(choices)} within 2 minutes.")
        chunk = lines[0]
        for line in lines[1:]:
            if len(chunk) + len(line) + 1 > 420:
                await self.say(chunk)
                chunk = line
            else:
                chunk += "\n" + line
        if chunk:
            await self.say(chunk)

    async def command_worker(self):
        while True:
            command = await self.commands.get()
            uid, text, verified = command
            remote = isinstance(command, OwnerCommand) and command.room == self.room and uid == OWNER_ID and verified
            token = REMOTE_OWNER_ROOM.set(self.room if remote else None)
            try:
                text = normalize_management_message(text)
                parts = text.split(maxsplit=1)
                cmd = parts[0] if parts else ""
                query = parts[1] if len(parts) > 1 else ""
                cmd = ALIASES.get(cmd.lower(), cmd.lower())
                if remote:
                    LOG.info("Discord owner command: room=%s command=%s", self.room, cmd)
                if not self.allowed_in_room(uid):
                    continue
                if self.is_song_number(text) and uid in self.song_choices:
                    # A selection must work immediately after its search; the
                    # normal five-second command cooldown does not apply.
                    await asyncio.wait_for(self.pick_song(uid, text), 100)
                    continue
                if cmd not in {"!musicstatus", "!play", "!queue", "!np", "!skip", "!stop", "!help", "!radio", "!move", "!boot"} | MANAGEMENT_COMMANDS | ROOM_COMMANDS:
                    if remote:
                        if self.social.interested(text, uid) and not self.social.inbox.full():
                            self.social.inbox.put_nowait((uid, text))
                        else:
                            await self.say("Unknown command. Use !help for available commands.")
                    continue
                now = time.monotonic()
                if now - self.cooldowns.get(uid, -1000) < 5:
                    if remote:
                        await self.say("Please wait five seconds between bot commands, then try again.")
                    continue
                self.cooldowns[uid] = now
                if len(self.cooldowns) > 500:
                    self.cooldowns = {k: v for k, v in self.cooldowns.items() if now - v < 60}
                if cmd in ROOM_COMMANDS:
                    if self.room_manager is None:
                        await self.say("Room controls are unavailable in this process.")
                    else:
                        await self.room_manager.chat_command(self, uid, verified, cmd, query.strip())
                elif cmd in MANAGEMENT_COMMANDS:
                    await self.management_command(uid, verified, cmd, query.strip())
                elif cmd == "!boot":
                    from room_moderation import boot_user
                    await boot_user(self, uid, verified, query.strip())
                elif cmd == "!radio":
                    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
                    path = f"/rooms/{self.room}/stream.mp3"
                    await self.say("Radio for this room (" + self.room + "): " +
                        (base + path if base else "your HTTPS host domain + " + path) +
                        "\nHost/mod: load this link in this room's IMVU Radio and press Play. " +
                        "Music and queue are separate for each room. Listeners: " + str(len(self.radio.listeners)))
                elif cmd == "!musicstatus":
                    if verified and is_owner(uid):
                        await self.say(self.radio.music_status())
                elif cmd == "!play":
                    await asyncio.wait_for(self.play_request(uid, query.strip()), 100)
                elif cmd == "!move":
                    if query.strip():
                        await self.say("Type !move by itself and I'll look for a free spot near you.")
                    else:
                        reply = await self.movement.move_near(uid)
                        if reply:
                            await self.say(reply)
                elif cmd in {"!skip", "!stop"}:
                    requester_id = (self.radio.current or self.radio.preparing or {}).get("requester_id")
                    skipping_own_track = cmd == "!skip" and requester_id == str(uid)
                    if not verified or not (skipping_own_track or self.permissions.is_mod(uid)):
                        await self.say("Only verified Mods and owners can use !stop. You can use !skip on your own playing song.")
                        continue
                    if not is_owner(uid):
                        protected = is_owner(requester_id)
                        if cmd == "!stop":
                            protected = protected or any(
                                is_owner(track.get("requester_id")) for track in self.radio.queue._queue
                            )
                        if protected:
                            await self.say("Only the bot owners can skip or stop music requested by an owner.")
                            continue
                    if cmd == "!stop":
                        while not self.radio.queue.empty():
                            self.radio.queue.get_nowait()
                            self.radio.queue.task_done()
                    self.radio.interrupt()
                    await self.say("Music stopped." if cmd == "!stop" else "Skipping track.")
                elif cmd == "!np":
                    await self.say("Now playing: " + self.radio.current["title"] if self.radio.current else
                                   "Preparing: " + self.radio.preparing["title"] if self.radio.preparing else "No song is playing.")
                elif cmd == "!queue":
                    # Queue inspection happens on the same asyncio thread.
                    titles = [t["title"] for t in list(self.radio.queue._queue)[:5]]
                    await self.say("Next: " + " | ".join(titles) if titles else "The queue is empty.")
                else:
                    await self.say("🎶 !play <song / اسم الأغنية> | !radio !queue !np | !move: come near you | 🎲 !game !guess !joke !dare !fortune !scores | Chat: Ramsei / رامسي 😎")
                    await self.say("Music search: !play <song or artist>, then reply 1-10 to choose. A YouTube link queues directly. Use !skip when your song is playing. Room admins: !boot Username (staff are protected).")
                    if self.permissions.authorization_error(uid, verified, "!rooms", self.room) is None:
                        await self.say("Music controls for Mods and owners: !skip | !stop. Owner requests are protected.")
                        await self.say("Room controls: !join <room ID/link> | !leave <room ID/here> | !rooms | !mainroom. Main room stays connected.")
                    if self.permissions.authorization_error(uid, verified, "!addadmin", self.room) is None:
                        await self.say("Admin management: !addadmin Username [ROOM_ID] | !removeadmin Username [ROOM_ID] | !admins [ROOM_ID]. Omit ROOM_ID for this room. !mods lists global Mods.")
                    if self.permissions.authorization_error(uid, verified, "!addmod", self.room) is None:
                        await self.say("Owner: !musicstatus | !addmod Username | !removemod Username | !mods. !ownerblock Username | !ownerunblock Username | !ownerblocked | !owneronly on/off. !language ar-eg | en | ru | auto (this room only).")
            except MusicLookupError as error:
                LOG.warning("Music command failed: reason=%s", error.reason)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.say(str(error)), 10)
            except Exception as error:
                LOG.warning("A command failed: type=%s; no credentials or media URLs logged.", type(error).__name__)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.say("Could not complete that request. Try another song; the bot is still running."), 10)
            finally:
                REMOTE_OWNER_ROOM.reset(token)
                self.commands.task_done()

    async def run(self):
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout, headers={"X-Imvu-Application": "welcome/1",
                "Origin": "https://www.imvu.com", "Accept": "application/json"}) as self.session:
            await self.login_or_pause()
            delay = 5
            while True:
                ready = False
                try:
                    await self.update_account_presence()
                    await self.api("POST", f"/chat/chat-{self.room}/participants", json={})
                    data = await self.api("GET", f"/chat/chat-{self.room}")
                    info = data.get("denormalized", {}).get(API + f"/chat/chat-{self.room}", {}).get("data", {})
                    await self.load_room_name(data)
                    self.queue = info.get("imq_queue")
                    if not self.queue:
                        raise RuntimeError("IMVU did not return a room queue.")
                    self.members_initialized = False  # Reconnect establishes a new baseline, not arrival spam.
                    self.pending_welcomes.clear()
                    await self.participants()
                    async with self.session.ws_connect(IMQ, origin="https://www.imvu.com", timeout=aiohttp.ClientWSTimeout(ws_receive=60)) as self.ws:
                        await self.ws.send_json({"record": "msg_c2g_connect", "op_id": 0,
                            "user_id": self.user_id, "cookie": base64.b64encode(self.cookie.value.encode()).decode(),
                            "metadata": [{"record": "metadata", "key": "app", "value": "aW12dV9uZXh0"},
                                         {"record": "metadata", "key": "platform_type", "value": "Ymln"}]})
                        auth = await self.ws.receive_json(timeout=20)
                        if auth.get("record") != "msg_g2c_result" or auth.get("op_id") != 0 or auth.get("status") != 0:
                            raise RuntimeError("IMQ authentication rejected or response changed.")
                        await self.packet("msg_c2g_open_floodgates")
                        self.chat_ready = False
                        self.last_appearance = 0
                        self.outfit_products = []
                        self.pending_chat_ops.clear()
                        for queue in (self.queue, f"inv:/chat/chat-{self.room}"):
                            operation = await self.packet("msg_c2g_subscribe", queues_with_results=[{"record": "subscription", "name": queue, "op_id": self.op + 1}])
                            if queue == self.queue:
                                self.room_subscription_op = operation
                        self.connected = True
                        LOG.info("Room transport authenticated for %s; waiting for subscription acknowledgement", self.room)
                        delay = 5
                        tasks = [asyncio.create_task(self.receive()), asyncio.create_task(self.presence())]
                        try:
                            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                            for task in done:
                                task.result()
                        finally:
                            ready = self.chat_ready
                            self.connected = False
                            self.chat_ready = False
                            for task in tasks:
                                task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                    self.report_room_health("connection_lost" if ready else "connection_failed")
                except AuthenticationRequired:
                    self.connected = False
                    self.report_room_health("session_expired")
                    LOG.warning("Saved login expired; trying password-only IMVU login")
                    await self.login_or_pause(force=True)
                except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, ValueError) as error:
                    self.room_http_error = error.status if isinstance(error, IMVURequestError) else None
                    if (isinstance(error, IMVURequestError) and error.status in (403, 404)
                            and f"/chat/chat-{self.room}" in str(error)):
                        reason = "room_unavailable"
                        # A persistent room denial needs moderation or a renewed invitation.
                        delay = max(delay, 300)
                    elif isinstance(error, IMVURequestError) and error.status in (403, 404):
                        reason = "room_unavailable"
                    elif isinstance(error, asyncio.TimeoutError):
                        reason = "connection_timeout"
                    else:
                        reason = "connection_lost" if ready else "connection_failed"
                    self.report_room_health(reason)
                    detail = str(error) if isinstance(error, RuntimeError) else type(error).__name__
                    LOG.warning("Room connection lost (%s); retrying in %s seconds", detail, delay)
                finally:
                    self.connected = False
                while not self.commands.empty():
                    self.commands.get_nowait()
                    self.commands.task_done()
                self.song_choices.clear()
                while not self.social.inbox.empty():
                    self.social.inbox.get_nowait()
                    self.social.inbox.task_done()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300 if delay >= 300 else 120)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    from room_control import RoomManager
    manager = RoomManager()
    app = web.Application()
    portal = None
    if os.getenv("RAMSEI_WEB_ENABLED") == "1":
        from ramsei_web import install_website
        portal = install_website(app, manager)
    else:
        app.router.add_get("/health", manager.health)
    app.router.add_get("/stream.mp3", manager.stream)
    app.router.add_get("/rooms/{room}/stream.mp3", manager.stream)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "3000"))).start()
    if not os.getenv("DATABASE_URL", "").strip():
        LOG.info("File state enabled; keep permissions and login paths on persistent storage (/app/data/ramsei).")
    LOG.info("Radio endpoint /stream.mp3; diagnostic status /health")
    LOG.info("Music build: retained queue, YouTube session support, SoundCloud matching")
    terminal = None
    control = None
    private_invites = None
    archive_task = None
    billing_task = None
    try:
        if portal and portal.billing_test:
            portal.filter_startup_rooms()
        elif portal:
            portal.prepare_owner_rooms()
        await manager.start()
        archive_task = asyncio.create_task(manager.music_sources.archive.maintain())
        if portal:
            billing_task = asyncio.create_task(portal.watch_access())
        from private_invites import PrivateInvites
        private_invites = asyncio.create_task(PrivateInvites(manager).run())
        if os.getenv("TERMINAL_CONTROL", "0") == "1":
            from local_control import LocalControl
            control = LocalControl(manager.command)
            await control.start()
            terminal = asyncio.create_task(manager.terminal())
        await asyncio.Event().wait()
    finally:
        if billing_task:
            billing_task.cancel()
            await asyncio.gather(billing_task, return_exceptions=True)
        if private_invites:
            private_invites.cancel()
            await asyncio.gather(private_invites, return_exceptions=True)
        if control:
            await control.close()
        if terminal:
            terminal.cancel()
            await asyncio.gather(terminal, return_exceptions=True)
        if archive_task:
            archive_task.cancel()
            await asyncio.gather(archive_task, return_exceptions=True)
        await manager.close()
        await runner.cleanup()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as error:
        # Deliberately avoid tracebacks containing authentication or signed media URLs.
        LOG.error("Startup stopped: %s", str(error) if isinstance(error, RuntimeError) else type(error).__name__)
        sys.exit(1)
