"""Shared, in-memory provider state. Never persist search terms or signed media URLs."""
import asyncio
import contextlib
import logging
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


class MusicSources:
    """One per host process. Rooms never share queues, requester IDs or playback counters."""
    def __init__(self):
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
