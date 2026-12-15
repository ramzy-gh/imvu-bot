"""Room lifecycle and private local terminal control (never an HTTP admin API)."""
import asyncio
import contextlib
import logging
import os
import re
import sys
import stat
import time
from urllib.parse import urlparse

from aiohttp import web
from yarl import URL

from music_sources import MusicSources
from bot import API, Bot, Radio, LoginPaused, supervise
from permissions import Permissions, actor_present
from state_store import StateStore

LOG = logging.getLogger("ramsei.rooms")
MAX_ROOMS = 30


def room_id(value):
    value = value.strip()
    if len(value) > 300:
        raise ValueError("Use a room ID or an IMVU room link.")
    if value.startswith("https://"):
        parsed = urlparse(value)
        if parsed.netloc not in {"www.imvu.com", "imvu.com"}:
            raise ValueError("Use an HTTPS IMVU room link, not another website.")
        match = re.fullmatch(r"/next/chat/room-([1-9]\d*-\d+)/?", parsed.path)
        if not match:
            raise ValueError("Use a room ID such as 47377071-5395 or its IMVU room link.")
        value = match[1]
    if not re.fullmatch(r"[1-9]\d*-\d+", value):
        raise ValueError("Room ID must look like 47377071-5395")
    return value


class Authentication:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.saved = None
        self.failure = None
        self.retry_at = 0

    async def login(self, bot, force=False):
        async with self.lock:
            if self.failure is not None:
                raise self.failure
            if time.monotonic() < self.retry_at:
                raise OSError("Account login is cooling down after a connection failure")
            # Reuse the account login across rooms, including concurrent joins.
            stale = force and self.saved and bot.session.headers.get("X-Imvu-Sauce") == self.saved[2]
            if self.saved is None or stale:
                try:
                    await bot._login(force=force)
                except (LoginPaused, RuntimeError, ValueError) as error:
                    self.failure = error
                    raise
                except Exception:
                    # A brief network outage must not poison shared login for
                    # every room until a manual process restart.
                    self.retry_at = time.monotonic() + 5
                    raise
                self.retry_at = 0
                self.saved = (bot.user_id,
                    {k: v.value for k, v in bot.session.cookie_jar.filter_cookies(URL(API)).items()},
                    bot.session.headers["X-Imvu-Sauce"])
            uid, cookies, sauce = self.saved
            bot.user_id = uid
            bot.session.cookie_jar.clear(lambda cookie: cookie.key in cookies)
            bot.session.cookie_jar.update_cookies(cookies, response_url=URL(API))
            bot.cookie = bot.session.cookie_jar.filter_cookies(URL(API)).get("osCsid")
            bot.session.headers.update({"X-Imvu-Sauce": sauce, "X-Imvu-Application": "next_desktop/1"})


class RoomManager:
    def __init__(self):
        self.default_room = room_id(os.getenv("IMVU_ROOM_ID", "330286535-177"))
        self.permissions = Permissions(self.default_room)
        self.authentication = Authentication()
        self.rooms = {}
        archive_dir = os.getenv("RAMSEI_MUSIC_ARCHIVE", "/app/data/ramsei/music-archive")
        self.music_sources = MusicSources(archive_dir or None)
        self.room_access_check = None
        self.room_registered = None
        self.room_paused = None
        self.room_health_changed = None
        self.room_lock = asyncio.Lock()
        self.pending = set()
        self.closing = False
        self.telegram = None
        self.discord = None
        from room_settings import RoomSettings
        self.settings = RoomSettings(self.permissions.path.with_name("room-settings.json"))
        self.language_store = StateStore("room-languages", str(self.permissions.path.with_name("room-languages.json")))
        try:
            from room_language import normalize_language
            language_data = self.language_store.load() or {"version": 1, "rooms": {}}
            if not isinstance(language_data.get("rooms"), dict):
                raise ValueError("Invalid room languages")
            self.room_languages = {room_id(r): normalize_language(code) for r, code in language_data["rooms"].items()}
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            raise RuntimeError("Cannot load saved room languages; repair language storage before starting.") from None
        self.room_store = StateStore("rooms", os.getenv("ROOMS_PATH", str(self.permissions.path.with_name("rooms.json"))))
        try:
            saved = self.room_store.load()
            configured = os.getenv("IMVU_ROOM_IDS", "").strip()
            values = saved["rooms"] if saved is not None else [r.strip() for r in configured.split(",") if r.strip()]
            if not isinstance(values, list) or any(not isinstance(r, str) for r in values):
                raise ValueError("Invalid room list")
            self.desired_rooms = {room_id(r) for r in values} | {self.default_room}
            if len(self.desired_rooms) > MAX_ROOMS:
                raise ValueError(f"Maximum {MAX_ROOMS} rooms")
        except (OSError, ValueError, TypeError, KeyError):
            raise RuntimeError("Cannot load saved rooms; repair rooms storage before starting.") from None

    async def save_rooms(self, rooms):
        try:
            await asyncio.to_thread(self.room_store.save, {"version": 1, "rooms": sorted(rooms)})
        except OSError:
            raise ValueError("Could not save room selection. No room change was applied; check persistent storage.") from None

    async def set_language(self, source, value):
        return await self.set_room_language(source.room, value, source.say_lock)

    async def set_room_language(self, room, value, say_lock=None):
        from room_language import normalize_language
        room = room_id(room)
        code = normalize_language(value)
        async with self.room_lock:
            async with say_lock if say_lock is not None else contextlib.nullcontext():
                await self.save_room_language(room, code)
        return code

    async def save_room_language(self, room, code):
        updated = dict(self.room_languages)
        if code == "auto":
            updated.pop(room, None)
        else:
            updated[room] = code
        try:
            await asyncio.to_thread(self.language_store.save, {"version": 1, "rooms": updated})
        except OSError:
            raise ValueError("Language could not be saved. The previous room setting remains active.") from None
        self.room_languages = updated

    async def start(self):
        await self.save_rooms(self.desired_rooms)
        for room in [self.default_room, *sorted(self.desired_rooms - {self.default_room})]:
            LOG.info("%s", await self.join(room))
        from telegram_bridge import TelegramBridge
        self.telegram = TelegramBridge(self)
        if os.getenv("CHAT_RELAY", "telegram").strip().lower() != "discord":
            await self.telegram.start()
        else:
            self.telegram.enabled = False
            self.telegram.state = "disabled"
        from discord_bridge import DiscordBridge
        self.discord = DiscordBridge(self)
        await self.discord.start()

    async def join(self, room):
        room = room_id(room)
        async with self.room_lock:
            if self.closing:
                raise ValueError("Bot is shutting down; try again after restart.")
            if self.room_access_check and not self.room_access_check(room):
                raise ValueError("This room's access has expired. The website owner can renew it.")
            if room in self.rooms and not self.rooms[room][1].done():
                return "Already joining/joined " + room
            desired = self.desired_rooms | {room}
            if len(desired) > MAX_ROOMS:
                raise ValueError(f"Maximum {MAX_ROOMS} rooms including the main room. Leave an extra room first.")
            await self.save_rooms(desired)
            self.desired_rooms = desired
            bot = Bot(Radio(self.music_sources), room, self.permissions, self.authentication, room_manager=self)
            task = asyncio.create_task(self.serve(bot), name="room-" + room)
            self.rooms[room] = (bot, task)
            if self.room_registered:
                self.room_registered(room)
            return "Join requested for " + room + "; use !rooms to check readiness."

    async def serve(self, bot):
        async def audio():
            await bot.authenticated.wait()
            await bot.radio.run(bot.say)
        tasks = [asyncio.create_task(supervise(factory, bot.room + ":" + name))
                 for name, factory in (("connection", bot.run), ("commands", bot.command_worker),
                                       ("social", bot.social.run), ("audio", audio))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if self.room_health_changed:
                self.room_health_changed(bot.room, "worker_stopped")
            for task in done:
                task.result()
        except Exception as error:
            bot.status = "failed"
            bot.status_message = "Room task failed: " + type(error).__name__
            LOG.error("Room %s failed: %s", bot.room, type(error).__name__)
        finally:
            # Remove presence before closing the authenticated HTTP session.
            if bot.session and not bot.session.closed and hasattr(bot, "user_id"):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(bot.api("DELETE", f"/chat/chat-{bot.room}/participants/user-{bot.user_id}"), 10)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await bot.radio.broadcast(None)

    async def leave(self, room, *, manual=False):
        room = room_id(room)
        async with self.room_lock:
            if room == self.default_room:
                raise ValueError("Main room " + self.default_room + " is protected and always stays connected.")
            if room not in self.rooms and room not in self.desired_rooms:
                if manual and self.room_paused:
                    self.room_paused(room)
                return "Room is not active: " + room
            desired = self.desired_rooms - {room}
            await self.save_rooms(desired)
            self.desired_rooms = desired
            await self.stop_room(room)
            if manual and self.room_paused:
                self.room_paused(room)
            return "Stopped room " + room + " (IMVU presence removal requested)"

    async def remove_room(self, room):
        room = room_id(room)
        async with self.room_lock:
            if room == self.default_room:
                raise ValueError("The main room is protected and cannot be removed.")
            removal = asyncio.create_task(self._remove_room(room))
            try:
                await asyncio.shield(removal)
            except asyncio.CancelledError:
                await removal
                raise

    async def _remove_room(self, room):
        if room in self.desired_rooms:
            desired = self.desired_rooms - {room}
            await self.save_rooms(desired)
            self.desired_rooms = desired
        await self.stop_room(room)
        try:
            if room in self.room_languages:
                await self.save_room_language(room, "auto")
            await self.settings.remove(room)
            await asyncio.to_thread(self.permissions.remove_room, room)
            if self.telegram:
                await self.telegram.remove_room(room)
            if self.discord:
                await self.discord.remove_room(room)
        except (OSError, ValueError):
            raise ValueError("The room is disconnected, but some saved data could not be removed. Try Remove room again.") from None

    async def stop_room(self, room):
        entry = self.rooms.get(room)
        if entry is None:
            return
        _, task = entry
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.rooms.pop(room, None)

    async def chat_command(self, source, uid, verified, cmd, query):
        error = self.permissions.authorization_error(uid, verified, cmd, source.room)
        if error:
            await source.say(error)
            return
        if not actor_present(source, uid) or not source.connected or not source.chat_ready:
            await source.say("You must be present in this connected room to use room controls.")
            return
        try:
            if cmd == "!language":
                if not query:
                    await source.say("Room language: " + self.room_languages.get(source.room, "auto") + ". Owner: !language ar-eg | en | ru | another ISO language code | auto.")
                else:
                    code = await self.set_language(source, query)
                    await source.say("Room language saved: " + code + ". Only this room changed. This setting survives restarts.")
            elif cmd == "!mainroom":
                await source.say("Main room: " + self.default_room + " (protected; always connected).")
            elif cmd == "!rooms":
                await source.say("Rooms: " + " | ".join(
                    ("[MAIN] " if bot.room == self.default_room else "") + bot.room + ": " + self.snapshot(bot)["status"]
                    for bot, _ in self.rooms.values()))
            elif cmd == "!join":
                if not query:
                    await source.say("Usage: !join ROOM_ID or !join https://www.imvu.com/next/chat/room-OWNER-NUMBER/")
                    return
                await source.say(await self.join(query))
            elif cmd == "!leave":
                target = room_id(query) if query and query.lower() != "here" else source.room
                if target == self.default_room:
                    raise ValueError("Main room " + self.default_room + " is protected and always stays connected.")
                # A separate task must leave the source room: awaiting it here
                # would cancel this command worker while it waits on itself.
                await source.say("Leave requested for " + target + ". Main room remains connected.")
                async def finish_leave():
                    try:
                        result = await self.leave(target, manual=True)
                        if source.room != target:
                            await source.say(result)
                    except ValueError as error:
                        await source.say(str(error))
                task = asyncio.create_task(finish_leave())
                self.pending.add(task)
                task.add_done_callback(self.pending.discard)
        except ValueError as error:
            await source.say(str(error))

    def snapshot(self, bot):
        radio = bot.radio
        return {"room": bot.room, "language": self.room_languages.get(bot.room, "auto"),
            "quiet": self.settings.get(bot.room)["quiet"],
            "welcomes": self.settings.get(bot.room)["welcomes"],
            "language_output": getattr(getattr(bot, "speech", None), "status", "automatic"),
            "status": "connected" if bot.connected and bot.chat_ready else "transport_connected" if bot.connected else bot.status,
            "message": bot.status_message, "chat_ready": bot.chat_ready and bot.connected,
            "participants_recognized": len(bot.members), "chat_diagnostics": bot.diagnostics,
            "ai": bot.social.ai_status, "avatar": bot.appearance,
            "account_presence": bot.account_presence,
            "playing": radio.current["title"] if radio.current else None,
            "queued": radio.queue.qsize(), "listeners": len(radio.listeners),
            "audio_bytes": radio.bytes_sent, "audio_error": radio.last_error,
            "encoder_starts": radio.encoder_starts, "track_starts": radio.track_starts,
            "listener_resyncs": radio.listener_resyncs,
            "source_retries": radio.source_retries,
            "audio_recoveries": radio.recoveries,
            "audio_frame_age": (round(time.monotonic() - radio.last_frame_at, 1)
                                if radio.last_frame_at is not None else None),
            "stream_path": f"/rooms/{bot.room}/stream.mp3"}

    async def health(self, request):
        rooms = [self.snapshot(bot) for bot, _ in self.rooms.values()]
        default = next((room for room in rooms if room["room"] == self.default_room), {"status": "not_joined"})
        return web.json_response({**default, "main_room": self.default_room, "rooms": rooms,
                                  "telegram": self.telegram.snapshot() if self.telegram else {"state": "disabled"},
                                  "discord": self.discord.snapshot() if self.discord else {"state": "disabled"}})

    async def stream(self, request):
        room = request.match_info.get("room", self.default_room)
        entry = self.rooms.get(room)
        if entry is None or entry[1].done() or (self.room_access_check and not self.room_access_check(room)):
            raise web.HTTPNotFound(text="Room is not active")
        return await entry[0].radio.stream(request)

    async def command(self, line):
        parts = line.strip().split()
        if not parts:
            return "Commands: rooms | join ROOM_ID | leave ROOM_ID | help"
        if parts == ["rooms"]:
            return "\n".join(f"{bot.room}: {self.snapshot(bot)['status']} | listeners={len(bot.radio.listeners)}" for bot, _ in self.rooms.values()) or "No active rooms"
        if len(parts) == 2 and parts[0] == "join":
            return await self.join(parts[1])
        if len(parts) == 2 and parts[0] == "leave":
            return await self.leave(parts[1], manual=True)
        return "Commands: rooms | join ROOM_ID | leave ROOM_ID | help"

    async def terminal(self):
        LOG.info("Terminal controls: rooms | join ROOM_ID | leave ROOM_ID | help")
        transport = None
        if os.name == "nt":
            if not sys.stdin.isatty():
                LOG.warning("Windows terminal controls require an interactive console")
                return
            import msvcrt
            async def readline():
                chars = []
                while True:
                    if not msvcrt.kbhit():
                        await asyncio.sleep(0.05)
                        continue
                    char = msvcrt.getwch()
                    if char in ("\x00", "\xe0"):
                        msvcrt.getwch()
                    elif char in ("\r", "\n"):
                        print(flush=True)
                        return "".join(chars) + "\n"
                    elif char == "\x03":
                        return ""
                    elif char == "\b":
                        if chars:
                            chars.pop()
                            print("\b \b", end="", flush=True)
                    else:
                        chars.append(char)
                        print(char, end="", flush=True)
        else:
            # Docker normally supplies /dev/null, which epoll cannot watch.
            if not sys.stdin.isatty() and not stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode):
                LOG.info("stdin unavailable; use python botctl.py from the container shell")
                return
            reader = asyncio.StreamReader()
            try:
                transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
            except (OSError, ValueError):
                LOG.warning("stdin is not an interactive pipe/console; controls disabled")
                return
            async def readline():
                return (await reader.readline()).decode(errors="replace")
        try:
            while True:
                line = await readline()
                if not line:
                    LOG.info("stdin closed; terminal controls disabled, bot remains running")
                    return
                try:
                    print(await self.command(line), flush=True)
                except ValueError as error:
                    print(str(error), flush=True)
        finally:
            if transport:
                transport.close()

    async def close(self):
        self.closing = True
        if self.telegram:
            await self.telegram.close()
        if self.discord:
            await self.discord.close()
        for task in tuple(self.pending):
            task.cancel()
        await asyncio.gather(*self.pending, return_exceptions=True)
        for room, (bot, _) in list(self.rooms.items()):
            if self.room_health_changed and getattr(bot, "connected", False) and getattr(bot, "chat_ready", False):
                self.room_health_changed(room, "service_restart")
            await self.stop_room(room)



