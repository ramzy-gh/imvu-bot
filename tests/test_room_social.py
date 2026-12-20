import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from personality import Social, ALIASES
from room_social import Roster, restart_notice, hint


class SocialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"GROQ_API_KEY": "", "GEMINI_API_KEY": "", "DATA_DIR": tmp.name, "DATABASE_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        self.say = AsyncMock()
        self.s = Social(self.say, room="121-2")

    async def ask(self, msg, uid="1"):
        self.s.cooldowns.clear()
        self.say.reset_mock()
        await self.s.handle(uid, msg)
        return self.say.call_args.args[0]

    async def test_picks(self):
        b = SimpleNamespace(user_id="0", members={"0","1","2","3","4"}, allowed_in_room=lambda x:x!="4")
        self.s.roster = Roster(b)
        for i, name in enumerate(["Ramsei","Amina","Omar","Ali","Hassan"]):
            self.s.roster.remember(str(i), {"username":name})
        q = "Which guy in the room is the sexist?"
        self.assertTrue(self.s.interested(q))
        a, c = await self.ask(q), await self.ask(q)
        self.assertEqual({name for name in ("Omar","Ali") if name in a+c}, {"Omar","Ali"})
        b.members.remove("2")
        self.assertIn("@Ali",await self.ask(q))
        self.assertIn("@Amina",await self.ask("رامسي مين احلى بنت هنا؟"))
        self.assertIn("@Ali",await self.ask("Кто самый красивый парень?"))
        self.assertIsNone(hint({"username":"Alicia"}))
        self.assertEqual(hint({"username":"Omar","gender":"female"}),"f")

    async def test_jokes(self):
        for cmd in ("!joke","!نكتة","!шутка"):
            self.assertEqual(len({await self.ask(cmd) for _ in range(16)}),16)
        self.assertEqual(self.s.history,{})

    async def test_riddles(self):
        for cmd, lang in (("!لغز","ar"),("!загадка","ru"),("!riddle","en")):
            self.s.language_policy = lambda: lang
            await self.ask(cmd)
            self.assertEqual(self.s.game["language"],lang)
            await self.ask("!hint")
            await self.ask(self.s.game["display"],"2")
            self.assertIsNone(self.s.game)
        self.assertEqual(self.s.scores["2"],3)

    async def test_memory(self):
        await self.ask("!remember I like jazz")
        await self.s.memory.record("1","song","Blue Train")
        self.assertIn("Blue Train",await self.ask("!memory"))
        self.assertNotIn("jazz",await self.ask("!memory","2"))
        self.s = Social(self.say,room="121-3")
        self.assertNotIn("jazz",await self.ask("!memory"))
        self.s = Social(self.say,room="121-2")
        self.assertIn("jazz",await self.ask("!memory"))
        self.assertIn("Blue Train",await self.ask("!memory"))
        await self.ask("!forgetme")
        self.s = Social(self.say,room="121-2")
        self.assertNotIn("jazz",await self.ask("!memory"))

    async def test_auto_and_commands(self):
        self.assertEqual(self.s.language("1","рамсей привет"),"ru")
        self.assertEqual(self.s.language("2","!riddle"),"ru")
        self.assertEqual(self.s.language("1","رامسي ازيك"),"ar")
        self.assertEqual(self.s.language("1","Ramsei hello"),"en")
        self.assertNotEqual(await self.ask("Ramsei you idiot"), await self.ask("Ramsei you idiot"))
        self.assertIn("you idiot",await self.ask("Ramsei what did I say?"))
        self.assertEqual(ALIASES["!играй"],"!play")
        self.assertEqual(ALIASES["!شغل"],"!play")
        self.assertIn("UTC+5",restart_notice())

    async def test_database_restart_and_delete(self):
        import sqlite3
        import asyncio
        memory = self.s.memory
        await asyncio.gather(*(memory.record("1", "chat", "message " + str(i)) for i in range(12)))
        await memory.record("2", "win", "echo")
        self.s = Social(self.say,room="121-2")
        await self.s.memory.load("1")
        self.assertEqual(len(self.s.memory.events["1"]),10)
        self.assertNotIn('"message 0"', self.s.memory.context("1"))
        self.assertIn("message 11", self.s.memory.context("1"))
        await self.ask("!forgetme")
        from contextlib import closing
        with closing(sqlite3.connect(memory.db.path)) as db:
            self.assertEqual(db.execute("SELECT uid FROM ramsei_social_memory").fetchall(), [("2",)])
        self.assertIn("echo",await self.ask("!memory","2"))

    async def test_movies(self):
        from movie_game import Movies, FILMS
        deck = Movies()
        for lang, rows in FILMS.items():
            n = len(rows.splitlines())
            self.assertEqual(len({deck.next(lang,"en")[2][0] for _ in range(n)}),n)
        for cmd, lang in (("!فيلم","ar"),("!кино","ru"),("!movie en","en")):
            self.s.language_policy = lambda: lang
            await self.ask(cmd)
            game = self.s.game
            self.assertIn(game["year"],await self.ask("!hint"))
            self.assertIn("💡",await self.ask("!hint"))
            self.assertIn("🏆",await self.ask(game["display"],"2"))
            self.assertIsNone(self.s.game)
        self.assertEqual(self.s.scores["2"],3)
