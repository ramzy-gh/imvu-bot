import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot import Bot, Radio
from permissions import OWNER_ID, Permissions
from room_moderation import protected


RAMSEI_ID = "330286535"


class OwnerAccountTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "permissions.json"
        env = patch.dict(os.environ, {"DATABASE_URL": "", "PERMISSIONS_PATH": str(self.path)})
        env.start()
        self.addCleanup(env.stop)

    def test_ramsei_has_owner_rights_even_with_old_role_entries(self):
        self.path.write_text(json.dumps({
            "admins": [RAMSEI_ID], "blocked": [RAMSEI_ID], "mods": [RAMSEI_ID],
            "owner_blocked": [RAMSEI_ID], "owner_only": True,
        }))
        perms = Permissions(default_room="1-1")
        for uid in (OWNER_ID, RAMSEI_ID):
            self.assertTrue(perms.is_admin(uid, "2-1"))
            self.assertTrue(perms.is_mod(uid))
            self.assertTrue(perms.allowed(uid, "1-1"))
            for command in ("!owneronly", "!addmod", "!language", "!join", "!boot"):
                self.assertIsNone(perms.authorization_error(uid, True, command, "2-1"))
                self.assertIsNotNone(perms.authorization_error(uid, False, command, "2-1"))
            self.assertTrue(protected(Bot(Radio(), room="2-1", permissions=perms), uid, set()))
        self.assertFalse(perms.allowed("22", "1-1"))
        self.assertNotIn(RAMSEI_ID, perms.mods)
        self.assertNotIn(RAMSEI_ID, perms.owner_blocked)
        self.assertNotIn(RAMSEI_ID, perms.moderation("1-1")[1])
        perms.manage(OWNER_ID, True, "!ownerblock", RAMSEI_ID)
        self.assertNotIn(RAMSEI_ID, perms.owner_blocked)

    async def test_requester_can_skip_own_song_and_stop_stays_staff_only(self):
        perms = Permissions(default_room="1-1")
        perms.manage(OWNER_ID, True, "!addmod", "11", "Moderator")
        perms.manage(OWNER_ID, True, "!addadmin", "22", "RoomAdmin")
        cases = (
            ("11", True, "!skip", RAMSEI_ID, None, False),
            (RAMSEI_ID, False, "!stop", RAMSEI_ID, None, False),
            ("11", True, "!stop", "33", RAMSEI_ID, False),
            (RAMSEI_ID, True, "!skip", OWNER_ID, None, True),
            (OWNER_ID, True, "!stop", RAMSEI_ID, None, True),
            ("11", True, "!skip", "33", RAMSEI_ID, True),
            ("11", True, "!stop", "33", None, True),
            ("11", False, "!skip", "33", None, False),
            ("22", True, "!skip", "33", None, False),
            ("22", True, "!stop", "33", "33", False),
            ("33", True, "!skip", "33", "44", True),
            ("33", False, "!skip", "33", None, False),
            ("33", True, "!skip", "44", "33", False),
            ("33", True, "!skip", None, "33", False),
            ("33", True, "!stop", "33", "33", False),
        )
        for actor, verified, command, current, queued, allowed in cases:
            with self.subTest(actor=actor, verified=verified, command=command, current=current, queued=queued):
                radio = Radio()
                if current is not None:
                    radio.current = {"requester_id": current}
                if queued:
                    radio.queue.put_nowait({"requester_id": queued})
                radio.interrupt = Mock()
                bot = Bot(radio, room="1-1", permissions=perms)
                bot.say = AsyncMock()
                worker = asyncio.create_task(bot.command_worker())
                try:
                    bot.commands.put_nowait((actor, command, verified))
                    await asyncio.wait_for(bot.commands.join(), 2)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                self.assertEqual(radio.interrupt.call_count, int(allowed))
                self.assertEqual(radio.queue.qsize(), int(queued is not None))
