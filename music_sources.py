"""Shared, in-memory provider state. Never persist search terms or signed media URLs."""
import asyncio
import contextlib
import hashlib
import json
import logging
import shutil
import os
import stat
import tempfile
import warnings
from http.cookiejar import MozillaCookieJar
from pathlib import Path
import math
import re
import time
from collections import OrderedDict
from urllib.parse import parse_qs, urlparse


LOG = logging.getLogger(__name__)

@contextlib.contextmanager
def youtube_cookie_args():
    """Use a validated YouTube-only copy. yt-dlp can rewrite its cookie jar."""
    path = Path(os.getenv("RAMSEI_YOUTUBE_COOKIES", "/app/data/ramsei/youtube.cookies.txt"))
    try:
        if path.is_symlink() or path.parent.stat().st_mode & 0o077:
            raise ValueError
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 524288:
                raise ValueError
            data = source.read(524289)
            if len(data) > 524288:
                raise ValueError
    except FileNotFoundError:
        yield ()
        return
    except (OSError, ValueError):
        LOG.warning("YouTube session file could not be used")
        yield ()
        return

    with tempfile.TemporaryDirectory(prefix="ramsei-youtube-") as directory:
        copy = Path(directory) / "session.txt"
        copy.write_bytes(data)
        copy.chmod(0o600)
        jar = MozillaCookieJar(str(copy))
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                jar.load(ignore_discard=True, ignore_expires=True)
            if not jar or any(c.domain.lstrip(".").lower() != "youtube.com"
                              and not c.domain.lower().endswith(".youtube.com") for c in jar):
                raise ValueError
            if not any(c.value and not c.is_expired() for c in jar):
                raise ValueError
        except (OSError, ValueError):
            LOG.warning("YouTube session file did not pass validation")
            yield ()
        else:
            yield ("--cookies", str(copy))


class MusicLookupError(RuntimeError):
    def __init__(self, reason, retry_after=0):
        self.reason = reason
        self.retry_after = math.ceil(retry_after)
        messages = {
            "youtube_blocked": "YouTube requested verification.",
            "rate_limited": "The music provider is limiting requests.",
            "source_unavailable": "This track is unavailable. Try another result.",
            "restricted": "This track is restricted. Please choose another one.",
            "lookup_failed": "Music lookup failed. Please try again later.",
            "no_results": "No matching tracks found. Try the artist and song title.",
            "sc_limit": "SoundCloud needs nine YouTube starts in this room since the last SoundCloud song.",
            "sc_disabled": "SoundCloud is disabled.",
            "invalid_source": "Use a song title or a supported HTTPS track link.",
        }
        delay = f" Try again in {self.retry_after}s." if self.retry_after else ""
        super().__init__(messages[reason] + delay)


def classify(detail):
    if "confirm you" in detail and "bot" in detail:
        return "youtube_blocked"
    if "http error 429" in detail or "too many requests" in detail or "rate-limited" in detail:
        return "rate_limited"
    if any(v in detail for v in ("sign in", "private video", "members-only", "age-restricted",
                                 "not available in your country", "copyright", "login required")):
        return "restricted"
    if any(v in detail for v in ("video unavailable", "not available", "http error 403",
                                 "no video formats", "http error 404")):
        return "source_unavailable"
    return "lookup_failed"


class Backoff:
    """Only real user demand can trigger a probe after the deadline."""
    def __init__(self):
        self.until = 0
        self.failures = 0
        self.reason = None

    @property
    def remaining(self):
        return max(0, math.ceil(self.until - time.monotonic()))

    def check(self):
        if self.remaining:
            raise MusicLookupError(self.reason, self.remaining)

    def fail(self, reason):
        self.failures = min(6, self.failures + 1)
        self.reason = reason
        seconds = min(900, (300 if reason == "rate_limited" else 45) * 2 ** (self.failures - 1))
        self.until = time.monotonic() + seconds
        return MusicLookupError(reason, seconds)

    def reset(self):
        self.until = self.failures = 0
        self.reason = None


class Cache:
    def __init__(self, limit):
        self.limit = limit
        self.values = OrderedDict()

    def get(self, key):
        entry = self.values.get(key)
        if entry and entry[0] > time.monotonic():
            self.values.move_to_end(key)
            return entry[1]
        self.values.pop(key, None)

    def put(self, key, value, ttl):
        self.values[key] = (time.monotonic() + ttl, value)
        self.values.move_to_end(key)
        while len(self.values) > self.limit:
            self.values.popitem(last=False)



class AudioArchive:
    """Shared cache of the first 300 completed tracks cleared for reuse."""

    IDLE_TTL = 10 * 24 * 60 * 60

    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else None
        self.tracks = {}
        self.pending = {}
        self.loaded = False
        self.hits = 0

    @staticmethod
    def key(source):
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    def load(self):
        if self.loaded or self.directory is None:
            return
        self.loaded = True
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            for path in self.directory.glob("*.json"):
                try:
                    if path.is_symlink() or path.stat().st_size > 4096:
                        continue
                    entry = json.loads(path.read_text(encoding="utf-8"))
                    if (path.stem == self.key(entry["source"]) and isinstance(entry["title"], str)
                            and entry["provider"] in {"youtube", "soundcloud"}
                            and 0 < entry["duration"] <= 900):
                        entry["last_used"] = path.stat().st_mtime
                        self.tracks[entry["source"]] = entry
                except (TypeError, AttributeError, ValueError, KeyError, OSError):
                    continue
        except OSError:
            LOG.warning("Music archive could not be opened")

    def expire(self, source, now):
        entry = self.tracks.get(source)
        if entry is None or now - entry["last_used"] < self.IDLE_TTL:
            return False
        key = self.key(source)
        try:
            (self.directory / (key + ".mp3")).unlink(missing_ok=True)
            (self.directory / (key + ".json")).unlink(missing_ok=True)
        except OSError:
            LOG.warning("Music archive could not remove an expired track")
            return True
        self.tracks.pop(source)
        return True

    def prune(self):
        self.load()
        now = time.time()
        for source in tuple(self.tracks):
            self.expire(source, now)

    async def maintain(self):
        while True:
            self.prune()
            await asyncio.sleep(300)

    def played(self, source):
        entry = self.tracks.get(source)
        if entry is None:
            return
        try:
            metadata = self.directory / (self.key(source) + ".json")
            now = time.time()
            if metadata.is_symlink():
                return
            os.utime(metadata, (now, now))
            entry["last_used"] = now
        except OSError:
            LOG.warning("Music archive could not refresh a track's last-play time")

    def get(self, source):
        if not isinstance(source, str):
            return None
        self.load()
        entry = self.tracks.get(source)
        if entry and not self.expire(source, time.time()):
            path = self.directory / (self.key(source) + ".mp3")
            if not path.is_symlink() and path.is_file():
                return dict(entry, local_audio=str(path))

    def search(self, query):
        self.prune()
        title = clean_title(query)
        if len(title.split()) < 2:
            return []
        return [{"title": entry["title"], "url": entry["source"], "duration": entry["duration"]}
                for source, entry in tuple(self.tracks.items())
                if clean_title(entry["title"].removeprefix("[SC] ")) == title
                and self.get(source)][:10]

    def reserve(self, track):
        source = track.get("source")
        if self.directory is None or not source or not track.get("cache_allowed") or track.get("local_audio"):
            return None
        self.prune()
        if source in self.pending or self.get(source) or len(self.tracks) + len(self.pending) >= 300:
            return None
        try:
            if shutil.disk_usage(self.directory).free < 128 * 1024 * 1024:
                return None
            fd, name = tempfile.mkstemp(prefix="recording-", suffix=".part", dir=self.directory)
            os.close(fd)
            self.pending[source] = Path(name)
            return Path(name)
        except OSError:
            LOG.warning("Music archive could not start saving a track")

    def finish(self, track, temp, *, complete=False):
        source = track["source"]
        metadata = None
        self.pending.pop(source, None)
        try:
            if not complete or temp.stat().st_size < 1024:
                return
            key = self.key(source)
            entry = {field: track[field] for field in ("source", "title", "provider", "duration")}
            metadata = temp.with_suffix(".json.part")
            metadata.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            temp.replace(self.directory / (key + ".mp3"))
            metadata.replace(self.directory / (key + ".json"))
            entry["last_used"] = (self.directory / (key + ".json")).stat().st_mtime
            self.tracks[source] = entry
            LOG.info("Music archive saved a complete track (%s/300)", len(self.tracks))
        except (OSError, KeyError):
            LOG.warning("Music archive could not save a track")
        finally:
            for path in (temp, metadata):
                if path is not None:
                    with contextlib.suppress(OSError):
                        path.unlink(missing_ok=True)


class MusicSources:
    """One per host process. Rooms never share queues, requester IDs or playback counters."""
    def __init__(self, archive_dir=None):
        self.archive = AudioArchive(archive_dir)
        self.searches = Cache(128)
        self.choices = Cache(1024)
        self.media = Cache(96)
        self.failed = Cache(96)
        self.audio = Backoff()
        self.search = Backoff()
        self.youtube_lock = asyncio.Lock()
        self.search_lock = asyncio.Lock()
        self.sc_lock = asyncio.Lock()
        self.attempts = self.resolved = self.hits = 0
        self.last_failure = None
        self.youtube_session = False

    def forget(self, track):
        source = track.get("source")
        if source and (self.media.get(source) or {}).get("url") == track.get("url"):
            self.media.values.pop(source, None)


def media_ttl(url, duration):
    # Leave enough time for a complete play plus startup, even at the end of the TTL.
    try:
        expiry = parse_qs(urlparse(url).query).get("expire", [None])[0]
        if expiry is not None:
            return max(0, min(300, int(expiry) - time.time() - duration - 60))
    except (ValueError, TypeError, OverflowError):
        return 0
    return 180


def clean_title(title):
    # Keep version qualifiers (remix, cover, live, acoustic, sped up...) and Arabic text.
    title = re.sub(r"\b(?:official\s+)?(?:music\s+video|audio|video|lyric[s]?(?:\s+video)?)\b",
                   " ", title, flags=re.I)
    return " ".join(re.findall(r"[^\W_]+", title.casefold()))


def same_recording(original, candidate):
    title = clean_title(original["title"])
    duration = original.get("duration")
    other = candidate.get("duration")
    # Require artist and title plus near-identical length. Don't guess from search rank.
    return (len(title.split()) >= 2 and bool(re.search(r"\s[-–—|]\s", original["title"]))
            and title == clean_title(candidate["title"])
            and isinstance(duration, (int, float)) and isinstance(other, (int, float))
            and abs(duration - other) <= 4 and candidate["url"] != original["url"])
